import os
import sys
import logging
import json
import time
import queue
import secrets
from flask import Flask, render_template, request, jsonify, session, Response, g
from flask_cors import CORS
from dotenv import load_dotenv
import bcrypt
import argparse
import threading

from audio_streamer import AudioStreamer, list_input_devices
from transcription_service import TranscriptionService, sanitize_api_key
from translation_service import TranslationService, LANG_CODE_MAP

# Load environment variables from the app's directory (not CWD)
_app_dir = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_app_dir, ".env"))

# Configure logging for production
from logging.handlers import RotatingFileHandler
log_dir = os.path.dirname(os.path.abspath(__file__))
log_file = os.path.join(log_dir, "app.log")
os.makedirs(log_dir, exist_ok=True)

file_handler = RotatingFileHandler(
    log_file, maxBytes=10 * 1024 * 1024, backupCount=5
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
)

stream_handler = logging.StreamHandler(sys.stdout)
stream_handler.setLevel(logging.INFO)
stream_handler.setFormatter(
    logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
)

logging.basicConfig(
    level=logging.INFO,
    handlers=[],
)
logger = logging.getLogger(__name__)
logger.addHandler(file_handler)
logger.addHandler(stream_handler)

app = Flask(__name__)

# CORS – allow the user-interface port and any QR-code-redirected origin
allowed_origins_raw = os.getenv(
    "ALLOWED_ORIGINS", "http://localhost:5123,http://localhost:5001"
)
allowed_origins = [
    o.strip() for o in allowed_origins_raw.split(",") if o.strip()
]
CORS(
    app,
    resources={r"/*": {"origins": allowed_origins}},
    supports_credentials=True,
)

# Secret key – persist across restarts so sessions survive
_secret_key_path = os.path.join(log_dir, ".secret_key")
_raw_key = os.getenv("SECRET_KEY", "")
if _raw_key:
    app.secret_key = _raw_key
elif os.path.isfile(_secret_key_path):
    with open(_secret_key_path) as f:
        app.secret_key = f.read().strip()
else:
    app.secret_key = secrets.token_hex(32)
    with open(_secret_key_path, "w") as f:
        f.write(app.secret_key)


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# ---------------------------------------------------------------------------
# Admin app — a SEPARATE Flask app, served on its OWN port (ADMIN_PORT,
# default 5124) by serve.py (production) or the __main__ block (dev), but
# in the SAME process as the user app above: the admin panel controls the
# shared pipeline state (service_running, session queues, start/stop), so
# it cannot be a separate process. The user app deliberately has NO
# /admin routes at all — the user port answers 404 for them — so the
# admin port can be firewalled off from end users (block inbound on
# ADMIN_PORT, or set ADMIN_HOST=127.0.0.1 to bind it to this machine
# only) while the user port stays open.
# ---------------------------------------------------------------------------
admin_app = Flask(__name__)
admin_app.secret_key = app.secret_key


@admin_app.after_request
def add_security_headers_admin(response):
    return add_security_headers(response)


def get_admin_port():
    try:
        return int(os.getenv("ADMIN_PORT", "5124"))
    except (TypeError, ValueError):
        return 5124


def get_admin_host():
    return os.getenv("ADMIN_HOST", "0.0.0.0")


# ---------------------------------------------------------------------------
# Global state  (single-process, single-worker only)
# ---------------------------------------------------------------------------
audio_streamer = None
transcription_service = TranscriptionService()
translation_service = TranslationService()

service_running = False
service_thread = None
session_queues = {}          # session_id -> queue.Queue
session_lock = threading.Lock()
service_lock = threading.Lock()  # protects start/stop transitions

TRANSLATION_LANGUAGES = [
    "English", "French", "Spanish", "Arabic", "German",
    "Italian", "Japanese", "Korean",
]

# Per-language translation routing (admin-configurable, persisted as
# JSON in TRANSLATION_ROUTES): "google" (default), "assemblyai"
# (AssemblyAI speech-understanding translation on audio segments), or
# "off" (nothing is sent anywhere for that language; for English, "off"
# means the audience sees the original transcript text).
TRANSLATION_PROVIDERS = ("google", "assemblyai", "off")


def get_translation_routes():
    routes = {
        lang: ("off" if lang == "English" else "google")
        for lang in TRANSLATION_LANGUAGES
    }
    raw = os.getenv("TRANSLATION_ROUTES", "")
    if raw:
        try:
            saved = json.loads(raw)
            for lang, provider in saved.items():
                if lang in routes and provider in TRANSLATION_PROVIDERS:
                    routes[lang] = provider
        except Exception as e:
            logger.warning("Ignoring invalid TRANSLATION_ROUTES: %s", e)
    return routes


def get_aai_targets():
    """[(lang_name, lang_code)] for languages routed to AssemblyAI."""
    routes = get_translation_routes()
    return [
        (lang, LANG_CODE_MAP[lang])
        for lang in TRANSLATION_LANGUAGES
        if routes.get(lang) == "assemblyai"
    ]


# ---------------------------------------------------------------------------
# Audio devices
# ---------------------------------------------------------------------------
def get_audio_devices():
    """Input devices only — output devices can never record, and the old
    list offered them in the admin dropdown anyway."""
    return list_input_devices()


# ---------------------------------------------------------------------------
# Service lifecycle
# ---------------------------------------------------------------------------
def start_service():
    """Start the transcription/translation pipeline. Thread-safe."""
    global service_running, service_thread, audio_streamer

    with service_lock:
        if service_running:
            logger.info("Service is already running")
            return "Service is already running"

        # Re-read config so an API key / bias words saved in the admin
        # panel take effect on this start — no app restart needed.
        transcription_service.configure()

        device_name = os.getenv("DEFAULT_AUDIO_DEVICE", "Default Audio Device")
        try:
            audio_streamer = AudioStreamer(device_name=device_name)
            audio_streamer.start()
        except Exception as e:
            logger.error("Failed to start audio streamer: %s", e)
            return f"Failed to start audio streamer: {e}"

        service_running = True

        def _broadcast_transcription(text):
            """Send transcription text to all connected session queues."""
            with session_lock:
                for q in session_queues.values():
                    try:
                        q.put_nowait(
                            {"type": "transcription", "text": text}
                        )
                    except Exception:
                        pass

        def _broadcast_translation(lang, text):
            """Send translated text for one language to all session queues."""
            with session_lock:
                for q in session_queues.values():
                    try:
                        q.put_nowait(
                            {
                                "type": "translation",
                                "lang": lang,
                                "text": text,
                            }
                        )
                    except Exception:
                        pass

        def worker():
            global service_running
            try:
                if not audio_streamer:
                    logger.error("Audio streamer not initialized")
                    return
                for text in transcription_service.stream_transcription(
                    audio_streamer,
                    get_aai_targets=get_aai_targets,
                    on_aai_translation=_broadcast_translation,
                ):
                    if not service_running:
                        break
                    logger.info("Transcription: %s", text)

                    # Broadcast transcription immediately (non-blocking)
                    _broadcast_transcription(text)

                    # Route each language per the admin's settings.
                    # "assemblyai" languages are handled inside the
                    # transcription service (segment pipeline); "off"
                    # sends nothing (English "off" = show the original).
                    routes = get_translation_routes()
                    for lang in TRANSLATION_LANGUAGES:
                        provider = routes.get(lang, "google")
                        if provider == "off":
                            if lang == "English":
                                _broadcast_translation(lang, text)
                            continue
                        if provider == "assemblyai":
                            continue
                        translation_service.translate_async(
                            text, lang,
                            lambda t, l=lang: _broadcast_translation(l, t)
                        )
            except Exception as e:
                logger.error("Service worker error: %s", e)
            finally:
                service_running = False

        service_thread = threading.Thread(target=worker, daemon=True)
        service_thread.start()
        logger.info("Service started")
        return None  # success


def stop_service():
    """Stop the transcription/translation pipeline. Thread-safe."""
    global service_running, audio_streamer

    with service_lock:
        if not service_running:
            return "Service is not running"

        service_running = False
        try:
            transcription_service.stop()
        except Exception as e:
            logger.error("Error stopping transcription service: %s", e)
        if audio_streamer:
            try:
                audio_streamer.stop()
            except Exception as e:
                logger.error("Error stopping audio streamer: %s", e)
            audio_streamer = None

        # Drain session queues
        with session_lock:
            session_queues.clear()

        logger.info("Service stopped")
        return None  # success


def generate_session_id():
    return f"session_{int(time.time())}_{secrets.token_urlsafe(16)}"


# ---------------------------------------------------------------------------
# Transcription persistence
# ---------------------------------------------------------------------------
def save_transcription(session_id, text):
    save_location = os.getenv("SAVE_LOCATION", "./transcriptions")
    os.makedirs(save_location, exist_ok=True)
    filename = os.path.join(save_location, f"{session_id}.txt")
    with open(filename, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} - {text}\n")


def get_transcription(session_id):
    save_location = os.getenv("SAVE_LOCATION", "./transcriptions")
    filename = os.path.join(save_location, f"{session_id}.txt")
    if os.path.exists(filename):
        with open(filename, "r") as f:
            return f.read()
    return ""


# ---------------------------------------------------------------------------
# Config persistence  (rewrites .env)
# ---------------------------------------------------------------------------
def persist_config(config):
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    existing = {}
    if os.path.isfile(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    existing[k.strip()] = v.strip()

    # The API key gets human-proofed: pasted quotes/whitespace are
    # stripped, and a masked/empty submission ("***" or blank) means
    # "keep the key already on file" — never overwrite a working key
    # with a placeholder.
    submitted_key = sanitize_api_key(config.get("ASSEMBLYAI_API_KEY", ""))
    if submitted_key and submitted_key != "***":
        api_key_value = submitted_key
    else:
        api_key_value = existing.get("ASSEMBLYAI_API_KEY", "")

    # Keys that the config form explicitly manages
    managed_keys = {
        "ASSEMBLYAI_API_KEY": api_key_value,
        "DEFAULT_AUDIO_DEVICE": config.get("audio_device", "Default Audio Device"),
        "TRANSCRIPTION_PORT": str(config.get("transcription_port", 5123)),
        "TRANSLATION_PORT": str(config.get("translation_port", 5001)),
        "ADMIN_PORT": str(config.get("admin_port", 5124)),
        "BIAS_WORDS": ",".join(
            w.strip() for w in config.get("bias_words", []) if w.strip()
        ),
        "SAVE_LOCATION": config.get("save_location", "./transcriptions"),
    }
    # Translation routing (per-language provider choices), when the
    # form submits it; otherwise the preserve-loop below keeps the
    # existing value untouched.
    if isinstance(config.get("translation_routes"), dict):
        cleaned_routes = {
            lang: provider
            for lang, provider in config["translation_routes"].items()
            if lang in TRANSLATION_LANGUAGES
            and provider in TRANSLATION_PROVIDERS
        }
        managed_keys["TRANSLATION_ROUTES"] = json.dumps(cleaned_routes)
    # Max turn silence (streaming chunk cap), when the form submits
    # it; clamped to the same range the service itself enforces.
    if config.get("max_turn_silence_ms") not in (None, ""):
        try:
            managed_keys["MAX_TURN_SILENCE_MS"] = str(
                max(500, min(60000, int(config["max_turn_silence_ms"])))
            )
        except (TypeError, ValueError):
            pass
    # Preserve password hash / secret key if not being changed
    if config.get("admin_password_hash"):
        managed_keys["ADMIN_PASSWORD_HASH"] = config["admin_password_hash"]
    elif "ADMIN_PASSWORD_HASH" in existing:
        managed_keys["ADMIN_PASSWORD_HASH"] = existing["ADMIN_PASSWORD_HASH"]

    if config.get("secret_key"):
        managed_keys["SECRET_KEY"] = config["secret_key"]
    elif "SECRET_KEY" in existing:
        managed_keys["SECRET_KEY"] = existing["SECRET_KEY"]

    # Preserve ALL other existing keys (ALLOWED_ORIGINS, GUNICORN_WORKERS, etc.)
    # so saving config never wipes them out
    preserve_keys = {"ADMIN_PASSWORD_HASH", "SECRET_KEY"}
    for k, v in existing.items():
        if k not in managed_keys and k not in preserve_keys:
            managed_keys[k] = v

    with open(env_path, "w") as f:
        for key, value in managed_keys.items():
            f.write(f"{key}={value}\n")

    # Reload into os.environ
    load_dotenv(env_path, override=True)


# ---------------------------------------------------------------------------
# Routes – public
# ---------------------------------------------------------------------------
@app.route("/health")
@admin_app.route("/health")
def health_check():
    return jsonify(
        {
            "status": "healthy",
            "service_running": service_running,
            "sessions_active": len(session_queues),
        }
    ), 200


@app.route("/")
def index():
    return render_template("user_interface.html")


# ---------------------------------------------------------------------------
# Routes – admin (registered ONLY on admin_app, i.e. only on ADMIN_PORT)
# ---------------------------------------------------------------------------
@admin_app.route("/admin")
def admin():
    if "authenticated" not in session:
        return render_template("admin_login.html")
    return render_template("admin_interface.html")


@admin_app.route("/admin/auth", methods=["POST"])
def authenticate():
    password = request.json.get("password", "")
    stored_hash = os.getenv("ADMIN_PASSWORD_HASH", "")

    if stored_hash:
        try:
            if bcrypt.checkpw(
                password.encode("utf-8"), stored_hash.encode("utf-8")
            ):
                session["authenticated"] = True
                return jsonify({"authenticated": True})
        except Exception as e:
            logger.error("Auth error: %s", e)
            return jsonify({"error": "Authentication service error"}), 500
    else:
        # Legacy plain-text fallback – log a warning
        plain = os.getenv("ADMIN_PASSWORD", "")
        if plain and password == plain:
            logger.warning(
                "Using legacy plain-text password. "
                "Run setup_admin.py to migrate to hashed password."
            )
            session["authenticated"] = True
            return jsonify({"authenticated": True})

    return jsonify({"authenticated": False}), 401


@admin_app.route("/admin/logout", methods=["POST"])
def logout():
    session.pop("authenticated", None)
    return jsonify({"status": "Logged out"})


@admin_app.route("/admin/config", methods=["GET"])
def admin_config():
    if "authenticated" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify(
        {
            "audio_device": os.getenv("DEFAULT_AUDIO_DEVICE", "Default Audio Device"),
            "transcription_port": os.getenv("TRANSCRIPTION_PORT", "5123"),
            "translation_port": os.getenv("TRANSLATION_PORT", "5001"),
            "admin_port": os.getenv("ADMIN_PORT", "5124"),
            "bias_words": [
                w.strip()
                for w in os.getenv("BIAS_WORDS", "").split(",")
                if w.strip()
            ],
            "save_location": os.getenv("SAVE_LOCATION", "./transcriptions"),
            "max_turn_silence_ms": os.getenv("MAX_TURN_SILENCE_MS", "5000"),
            "ASSEMBLYAI_API_KEY": os.getenv("ASSEMBLYAI_API_KEY", ""),
            "translation_routes": get_translation_routes(),
            "service_running": service_running,
        }
    )


@admin_app.route("/admin/config", methods=["POST"])
def update_config():
    if "authenticated" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    config = request.json
    try:
        persist_config(config)
        # Apply immediately — a corrected key must not need a restart.
        transcription_service.configure()
        logger.info("Configuration updated and persisted")
        return jsonify({"status": "Configuration updated successfully"})
    except Exception as e:
        logger.error("Config update error: %s", e)
        return jsonify({"error": "Failed to update configuration"}), 500


@admin_app.route("/admin/service", methods=["POST"])
def control_service():
    if "authenticated" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    action = request.json.get("action", "")
    if action == "start":
        err = start_service()
        if err:
            return jsonify({"error": err}), 500
        return jsonify({"status": "Service started"})
    elif action == "stop":
        err = stop_service()
        if err:
            return jsonify({"error": err}), 500
        return jsonify({"status": "Service stopped"})
    return jsonify({"error": "Invalid action"}), 400


@admin_app.route("/admin/connections", methods=["GET"])
def get_connections():
    if "authenticated" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify(
        {
            "internal": [
                {"name": "Assembly AI API", "status": "ok"},
                {"name": "Transcription Service", "status": "ok"},
                {"name": "Translation Service", "status": "ok"},
            ],
            "external": [
                {
                    "name": f"User Interface {i}",
                    "status": "connected" if service_running else "disconnected",
                }
                for i in range(1, len(session_queues) + 1)
            ]
            or [{"name": "No active connections", "status": "disconnected"}],
        }
    )


@admin_app.route("/admin/audio_devices", methods=["GET"])
def admin_audio_devices():
    if "authenticated" not in session:
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({"devices": get_audio_devices()})


# ---------------------------------------------------------------------------
# Routes – user streams
# ---------------------------------------------------------------------------
@app.route("/api/audio_devices", methods=["GET"])
def get_audio_devices_public():
    return jsonify({"devices": get_audio_devices()})


@app.route("/api/translation_languages", methods=["GET"])
def get_translation_languages():
    return jsonify({"languages": TRANSLATION_LANGUAGES})


@app.route("/api/transcription/stream", methods=["GET"])
def transcription_stream():
    session_id = generate_session_id()
    q = queue.Queue()
    with session_lock:
        session_queues[session_id] = q
    try:
        def generate():
            while True:
                try:
                    data = q.get(timeout=30)
                    if data is None:
                        break
                    yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    # Send keepalive to prevent timeout
                    yield ": keepalive\n\n"
        return Response(generate(), mimetype="text/event-stream")
    except GeneratorExit:
        with session_lock:
            session_queues.pop(session_id, None)
        logger.info("Transcription stream closed: %s", session_id)


@app.route("/api/translation/stream/<lang>", methods=["GET"])
def translation_stream(lang):
    session_id = generate_session_id()
    q = queue.Queue()
    with session_lock:
        session_queues[session_id] = q
    try:
        def generate():
            while True:
                try:
                    data = q.get(timeout=30)
                    if data is None:
                        break
                    if (
                        data.get("type") == "translation"
                        and data.get("lang") == lang
                    ):
                        yield f"data: {json.dumps(data)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        return Response(generate(), mimetype="text/event-stream")
    except GeneratorExit:
        with session_lock:
            session_queues.pop(session_id, None)
        logger.info("Translation stream closed: %s", session_id)


# ---------------------------------------------------------------------------
# Signal handlers (for direct python app.py execution and Waitress on
# Windows, NOT gunicorn — gunicorn manages its own worker signals)
# ---------------------------------------------------------------------------
import signal
import atexit


def _shutdown():
    logger.info("Shutdown signal received. Stopping service...")
    stop_service()


atexit.register(_shutdown)


def _handle_signal(signum, frame):
    logger.info("Signal %d received. Stopping service...", signum)
    stop_service()
    # Actually exit. The old handler only stopped the pipeline and returned,
    # which swallowed Ctrl-C (SIGINT): the web server kept running and the
    # process never terminated on its own. Raise SystemExit to unwind the
    # server loop, with a hard-exit timer as a backstop in case the server
    # framework catches it.
    threading.Timer(2.0, os._exit, args=(0,)).start()
    raise SystemExit(0)


# Only register for direct execution (gunicorn handles its own signals)
if __name__ == "__main__" or "GUNICORN" not in os.environ:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TranscriptionService")
    parser.add_argument(
        "--mock", action="store_true", help="Enable mock endpoints"
    )
    parser.add_argument(
        "--port", type=int, default=5123, help="Port to run on"
    )
    args = parser.parse_args()

    if args.mock:
        logger.warning(
            "Running in mock mode. Real functionality requires API keys."
        )

    # Dev mode keeps the production split: the admin panel is served on
    # ADMIN_PORT by a Werkzeug server in a thread, never on the user port.
    def _run_admin_dev():
        from werkzeug.serving import make_server

        try:
            srv = make_server(
                get_admin_host(), get_admin_port(), admin_app, threaded=True
            )
        except OSError as e:
            logger.error(
                "Admin panel could not bind %s:%d (%s); "
                "continuing without it in this run.",
                get_admin_host(), get_admin_port(), e,
            )
            return
        logger.info(
            "Admin panel: http://%s:%d/admin", get_admin_host(), get_admin_port()
        )
        srv.serve_forever()

    threading.Thread(target=_run_admin_dev, daemon=True).start()

    app.run(debug=args.mock, host="0.0.0.0", port=args.port)

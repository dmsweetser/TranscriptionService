"""Round-2 regression tests for TranscriptionService (Dec 14, 2026).

Covers FEEDBACK.md items 1-4 on the Python side: the max-turn-silence
plumbing (item 4) end to end — env -> service -> admin config -> .env —
plus round-1 regressions (sanitize_api_key). The user-UI items (1-3)
are covered by ui_test.js (node, fake DOM).
"""
import os
import sys
import types

# --- stub sounddevice before any app module imports it ---
sd = types.ModuleType("sounddevice")
sd.query_devices = lambda *a, **k: []
sd.query_hostapis = lambda *a, **k: []
sd.default = types.SimpleNamespace(device=(None, None))
sd.PortAudioError = type("PortAudioError", (Exception,), {})
sd.InputStream = object
sys.modules["sounddevice"] = sd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


print("== sanitize_api_key (round-1 regression) ==")
from transcription_service import TranscriptionService, sanitize_api_key

check("plain key untouched", sanitize_api_key("abc123") == "abc123")
check("quotes stripped", sanitize_api_key('"abc123"') == "abc123")
check("whitespace stripped", sanitize_api_key("  abc123 \n") == "abc123")
check("empty stays empty", sanitize_api_key("") == "")

print("== _parse_max_turn_silence (item 4) ==")
p = TranscriptionService._parse_max_turn_silence
check("empty -> default 5000", p("") == 5000)
check("None -> default 5000", p(None) == 5000)
check("garbage -> default 5000", p("soon") == 5000)
check("7500 -> 7500", p("7500") == 7500)
check("100 -> clamped 500", p("100") == 500)
check("999999 -> clamped 60000", p("999999") == 60000)
check("' 3000 ' -> 3000", p(" 3000 ") == 3000)

print("== configure() reads MAX_TURN_SILENCE_MS ==")
os.environ.pop("ASSEMBLYAI_API_KEY", None)
os.environ["MAX_TURN_SILENCE_MS"] = "7500"
svc = TranscriptionService()
check("env 7500 picked up", svc.max_turn_silence_ms == 7500)
del os.environ["MAX_TURN_SILENCE_MS"]
svc2 = TranscriptionService()
check("unset env -> default 5000", svc2.max_turn_silence_ms == 5000)

print("== SDK accepts max_turn_silence (item 4) ==")
from assemblyai.streaming.v3 import StreamingParameters

params = StreamingParameters(
    sample_rate=16000, format_turns=True, max_turn_silence=5000
)
check("field retained by SDK model", params.max_turn_silence == 5000)

print("== Flask smoke + admin config plumbing (item 4) ==")
import app as app_module

client = app_module.app.test_client()
r = client.get("/health")
check("GET /health 200", r.status_code == 200)
r = client.get("/")
body = r.get_data(as_text=True)
check("GET / 200", r.status_code == 200)
check("user UI has isNearBottom follow logic", "isNearBottom" in body)
check("user UI has English passthrough guard", "passthrough copy" in body)
r = client.get("/admin/config")
check("user app has no /admin/config (404 — admin lives on its own port)",
      r.status_code == 404)

# Admin routes live on the separate admin app (served on ADMIN_PORT).
client = app_module.admin_app.test_client()
r = client.get("/admin/config")
check("GET /admin/config unauthenticated -> 401", r.status_code == 401)

with client.session_transaction() as sess:
    sess["authenticated"] = True

r = client.get("/admin/config")
data = r.get_json()
check("config exposes max_turn_silence_ms", "max_turn_silence_ms" in data)
check("default is '5000'", data.get("max_turn_silence_ms") == "5000")

base = {
    "audio_device": "Default Audio Device",
    "ASSEMBLYAI_API_KEY": "",
    "transcription_port": "5123",
    "translation_port": "5001",
    "bias_words": [],
    "save_location": "./transcriptions",
}
r = client.post("/admin/config", json={**base, "max_turn_silence_ms": "8000"})
check("POST config 200", r.status_code == 200)
# persist_config writes the .env beside app.py (repo root), not the cwd
env_path = os.path.join(
    os.path.dirname(os.path.abspath(app_module.__file__)), ".env"
)
env_text = open(env_path).read()
check(".env persisted MAX_TURN_SILENCE_MS=8000",
      "MAX_TURN_SILENCE_MS=8000" in env_text)
r = client.get("/admin/config")
check("GET reflects 8000", r.get_json().get("max_turn_silence_ms") == "8000")
check("service reconfigured to 8000",
      app_module.transcription_service.max_turn_silence_ms == 8000)

r = client.post("/admin/config", json={**base, "max_turn_silence_ms": "999999"})
check("POST clamp 200", r.status_code == 200)
check(".env clamped to 60000",
      "MAX_TURN_SILENCE_MS=60000" in open(env_path).read())

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

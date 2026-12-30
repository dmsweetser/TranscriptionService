# TranscriptionService

Real-time transcription and translation service with admin controls. Captures computer audio, transcribes it via Assembly AI, and broadcasts live results in multiple languages.

## Quick Start

### Prerequisites
- Python 3.11–3.13 (64-bit). **Python 3.14+ is not yet supported** — the Pillow dependency does not support it yet.
- **Windows only:** Microsoft Visual Studio 2022 (or the standalone Build Tools for Visual Studio) with the **"Desktop development with C++"** workload installed. Some dependencies (bcrypt, numpy, sounddevice) build native extensions when no prebuilt wheel matches your Python version, and they fail to install without the C++ build tools.
- Linux/macOS: a C compiler available (gcc or clang) for the same native dependencies. On Linux, sounddevice also needs the system PortAudio library — e.g. `sudo apt install libportaudio2` on Debian/Ubuntu (the Windows wheel bundles it, which is why Windows doesn't need this step).
- An audio input device (microphone, loopback capture, etc.)
- Assembly AI API key ([get one here](https://assemblyai.com))

### Installation

```bash
# Linux/macOS
./install.sh

# Windows
install.bat
```

### Configuration

Edit `.env` with your settings:

```env
ASSEMBLYAI_API_KEY=your_assembly_ai_key_here
ADMIN_PASSWORD=your_strong_password_here
TRANSCRIPTION_PORT=5123
TRANSLATION_PORT=5001
ADMIN_PORT=5124
DEFAULT_AUDIO_DEVICE=Default Audio Device
BIAS_WORDS=transcription,translation
SAVE_LOCATION=./transcriptions
```

Then generate the secure password hash:
```bash
python setup_admin.py
```

### Running

```bash
# Linux/macOS
./run.sh

# Windows
run.bat
```

The service starts two servers in one process: the user interface on port 5123 and the admin panel on its own port, 5124, by default.

## Accessing the Service

| Interface | URL | Description |
|-----------|-----|-------------|
| User (transcription) | `http://localhost:5123/` | Live transcription display |
| Admin panel | `http://localhost:5124/admin` | Service control & configuration |
| Health check | `http://localhost:5123/health` | JSON status endpoint |

### Remote Access
To access from other devices on your network, find your machine's IP address and navigate to `http://<IP>:5123/`. Users can scan the QR code on the user interface page to open the stream on their mobile device.

### Firewalling the admin panel
The admin panel is served **only** on `ADMIN_PORT` — the user port has no admin pages at all (it answers 404 for them). To keep end users out of the admin panel, allow inbound traffic on the user port (5123) but block inbound traffic on the admin port (5124) in your firewall, or set `ADMIN_HOST=127.0.0.1` in `.env` to bind the admin panel to this machine only. The admin panel still runs in the same process, so service start/stop and configuration work exactly as before.

## Features

- **Real-time transcription** from computer audio via Assembly AI
- **Live translation** into English, French, Spanish, Arabic, German, Italian, Japanese, Korean
- **Admin dashboard** with service start/stop, device selection, and configuration
- **Secure admin authentication** with bcrypt password hashing
- **Word biasing** to improve transcription accuracy for domain-specific terms
- **Automatic transcription saving** to text files when the stream stops
- **Responsive UI** — works on desktop and mobile browsers
- **Auto-scroll** — newest text appears at bottom; scroll up to review history
- **Session-based access** — each user gets a unique session ID

## Architecture

```
Audio Input → AudioStreamer → TranscriptionService → TranslationService
                                    ↓                        ↓
                              Assembly AI API         Google Translate
                                    ↓                        ↓
                              SSE Streams (port 5123)   SSE Streams
                                    ↓                        ↓
                              Web Browsers (users)
```

The service runs as a single process with two Flask apps — one for the user interface, one for the admin panel — served by `serve.py` under Waitress on every platform, one server per port. Multi-worker mode is not supported because the audio streamer maintains global state, and the admin panel must share that state, which is why both apps live in the same process on different ports rather than in separate processes. (Gunicorn can still serve the user app alone via `gunicorn.conf.py`, but that runs with no admin panel.)

## Configuration Reference

| Variable | Default | Description |
|----------|---------|-------------|
| `ASSEMBLYAI_API_KEY` | *(empty)* | Your Assembly AI API key |
| `ADMIN_PASSWORD` | *(empty)* | Plain-text password (migrated to hash) |
| `ADMIN_PASSWORD_HASH` | *(empty)* | bcrypt hash of admin password |
| `TRANSCRIPTION_PORT` | `5123` | Port for transcription/translation streams |
| `TRANSLATION_PORT` | `5001` | Reserved for future use |
| `ADMIN_PORT` | `5124` | Port the admin panel is served on — and the only port it is served on, so it can be firewalled off from end users. Edited from the admin panel's Configuration card (takes effect on restart). |
| `ADMIN_HOST` | `0.0.0.0` | Interface the admin panel binds to. Set to `127.0.0.1` to make the admin panel reachable only from this machine. |
| `DEFAULT_AUDIO_DEVICE` | `Default Audio Device` | Audio input device: an index (e.g. `3`, as saved by the admin panel) or a device name |
| `TRANSLATION_ROUTES` | *(see description)* | JSON map of language -> translation provider: `"google"`, `"assemblyai"`, or `"off"`. Defaults: English `off` (shows the original transcript), all others `google`. Edited from the admin panel's Translation Routing card. |
| `BIAS_WORDS` | *(empty)* | Comma-separated words to boost transcription accuracy |
| `MAX_TURN_SILENCE_MS` | `5000` | Streaming only: the longest pause (ms) before AssemblyAI force-finalizes a chunk of speech so translation can start on it. Range 500-60000. Edited from the admin panel's Configuration card. |
| `SAVE_LOCATION` | `./transcriptions` | Directory for saved transcription files |
| `SECRET_KEY` | *(generated)* | Flask session secret key |
| `ALLOWED_ORIGINS` | `http://localhost:5123,http://localhost:5001` | CORS allowed origins |
| `GUNICORN_WORKERS` | `1` | Must be 1 (single-process required) |

## Admin Panel

The admin panel (on its own port: `http://localhost:5124/admin` by default) provides:

1. **Service Control** — Start/stop the transcription pipeline
2. **Audio Device Selection** — Choose from a list of detected audio input devices (saved by index; takes effect on the next service start)
3. **API Key Management** — Update your Assembly AI key without restarting (surrounding quotes/spaces are cleaned automatically; saving a blank field keeps the key on file)
4. **Translation Routing** — Per language, choose Google Translate, AssemblyAI translation, or Off
4. **Port Configuration** — Change the transcription port
5. **Word Biasing** — Add domain-specific vocabulary to improve accuracy
6. **Save Location** — Set where transcription text files are stored
7. **Connection Monitoring** — View active connections and service health

All admin actions require authentication.

## User Interface

The user interface (`/`) provides:

1. **Live transcription** — Newest text at the bottom, scroll up for history
2. **Language tabs** — Switch between English, French, Spanish, Arabic, etc.
3. **Auto-scroll** — Automatically follows new text; resume on scroll-down
4. **Connection status** — Visual indicator of stream connectivity
5. **QR code** — Scan to open the stream on a mobile device

Text is automatically saved to files when the service stops. Users cannot access saved text after the stream ends — only the admin can retrieve saved files.

## Development

Install the dependencies first — running `app.py` without this step fails with missing Flask-related packages (`flask`, `flask_cors`, `dotenv`, …), because they live in the project's virtual environment:

```bash
# Linux/macOS
./install.sh

# Windows
install.bat
```

Then activate the virtual environment and run with mock transcription (no API key needed):

```bash
# Linux/macOS
source venv/bin/activate

# Windows
venv\Scripts\activate.bat

python app.py --mock --port 5123
```

Press Ctrl-C to stop it — the app handles the signal and shuts down cleanly.

## Troubleshooting

- **`No module named 'fcntl'` on Windows**: you are running Gunicorn on Windows. Gunicorn is Unix-only — use `run.bat` instead, which runs the app under Waitress.
- **`ModuleNotFoundError: No module named 'flask'` (or `flask_cors`, `dotenv`)**: dependencies are not installed in the active environment. Run `install.bat` / `./install.sh`, or activate the venv and run `pip install -r requirements.txt`, before starting the app.
- **Audio device not found**: the app logs the input devices it can see when a saved device doesn't match. `DEFAULT_AUDIO_DEVICE` accepts a device index (preferred — the admin panel saves this) or a name; only input devices are used.
- **Permission denied on logs**: Ensure the service account has write access to the project directory.
- **CORS errors**: Update `ALLOWED_ORIGINS` in `.env` to include your domain.
- **Translation rate limits**: Live transcription uses a single AssemblyAI streaming connection, and Google Translate calls are coalesced (only the newest line per language is sent) and paced, with automatic backoff if Google refuses a request — a missed line is skipped, never queued up stale.
- **High CPU usage**: Reduce `BIAS_WORDS`.

## Maintenance

- **Logs**: `app.log` in the project directory
- **Transcriptions**: `./transcriptions/` as `.txt` files
- **Backups**: Regularly backup `.env`, `app.log`, and `./transcriptions/`

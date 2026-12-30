"""Admin-port split tests for TranscriptionService (Dec 30, 2026).

The admin panel is a separate Flask app (app_module.admin_app) served on
its own port (ADMIN_PORT, default 5124) so it can be firewalled off from
end users. The user app must expose NO admin surface at all. These tests
verify the split at the app level (test clients, no sockets): user app
404s every /admin route, admin app serves them with the same auth, and
the admin port is configurable and persisted like the other ports.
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


import bcrypt

import app as app_module

print("== user app has NO admin surface ==")
user = app_module.app.test_client()
check("GET / 200", user.get("/").status_code == 200)
check("GET /health 200", user.get("/health").status_code == 200)
check("GET /api/translation_languages 200",
      user.get("/api/translation_languages").status_code == 200)
for path in ("/admin", "/admin/config", "/admin/connections",
             "/admin/audio_devices"):
    check(f"user app GET {path} -> 404", user.get(path).status_code == 404)
for path in ("/admin/auth", "/admin/logout", "/admin/config",
             "/admin/service"):
    check(f"user app POST {path} -> 404",
          user.post(path, json={}).status_code == 404)

print("== admin app serves the panel ==")
admin = app_module.admin_app.test_client()
r = admin.get("/admin")
check("GET /admin 200 (login page)",
      r.status_code == 200 and "Admin Login" in r.get_data(as_text=True))
check("admin app GET /health 200 (panel polls it)",
      admin.get("/health").status_code == 200)
check("unauth GET /admin/config -> 401",
      admin.get("/admin/config").status_code == 401)
check("unauth GET /admin/connections -> 401",
      admin.get("/admin/connections").status_code == 401)
check("unauth GET /admin/audio_devices -> 401",
      admin.get("/admin/audio_devices").status_code == 401)
check("unauth POST /admin/service -> 401",
      admin.post("/admin/service", json={"action": "start"}).status_code
      == 401)

print("== auth flow on the admin app ==")
os.environ["ADMIN_PASSWORD_HASH"] = bcrypt.hashpw(
    b"test-pass", bcrypt.gensalt()
).decode()
r = admin.post("/admin/auth", json={"password": "wrong"})
check("wrong password -> 401", r.status_code == 401)
r = admin.post("/admin/auth", json={"password": "test-pass"})
check("right password -> 200 authenticated",
      r.status_code == 200 and r.get_json().get("authenticated") is True)
r = admin.get("/admin")
body = r.get_data(as_text=True)
check("authed GET /admin 200 (panel)", r.status_code == 200)
check("panel has the Admin Port field", "Admin Port" in body)

print("== admin port config ==")
os.environ.pop("ADMIN_PORT", None)
check("get_admin_port() default 5124", app_module.get_admin_port() == 5124)
os.environ["ADMIN_PORT"] = "5999"
check("get_admin_port() reads env", app_module.get_admin_port() == 5999)
os.environ["ADMIN_PORT"] = "abc"
check("get_admin_port() garbage -> 5124",
      app_module.get_admin_port() == 5124)
os.environ.pop("ADMIN_PORT", None)

r = admin.get("/admin/config")
data = r.get_json()
check("config exposes admin_port", "admin_port" in data)
check("config admin_port is '5124'", data.get("admin_port") == "5124")

base = {
    "audio_device": "Default Audio Device",
    "ASSEMBLYAI_API_KEY": "",
    "transcription_port": "5123",
    "translation_port": "5001",
    "bias_words": [],
    "save_location": "./transcriptions",
}
r = admin.post("/admin/config", json={**base, "admin_port": "5124"})
check("POST config with admin_port 200", r.status_code == 200)
env_path = os.path.join(
    os.path.dirname(os.path.abspath(app_module.__file__)), ".env"
)
check(".env persisted ADMIN_PORT=5124",
      "ADMIN_PORT=5124" in open(env_path).read())
r = admin.get("/admin/config")
check("GET reflects admin_port 5124",
      r.get_json().get("admin_port") == "5124")

print("== launcher ==")
import serve

check("serve.main exists", callable(getattr(serve, "main", None)))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

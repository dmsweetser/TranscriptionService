"""Production launcher — serves BOTH Flask apps in ONE process.

  * User interface -> TRANSCRIPTION_PORT (default 5123), all interfaces
  * Admin panel    -> ADMIN_PORT (default 5124), ADMIN_HOST
                      (default 0.0.0.0)

The admin panel must live in the same process as the user app — it
controls the shared transcription pipeline (start/stop, live session
state) — so this launcher runs two Waitress servers in one process, one
per app. Because the admin panel is on its own port, it can be
firewalled off from end users: block inbound traffic on ADMIN_PORT (or
set ADMIN_HOST=127.0.0.1 to bind the admin panel to this machine only)
while leaving the user port open. The user app itself has no /admin
routes at all, so the user port answers 404 for them.

Waitress is used on every platform: it has always been this app's
Windows production server, and it behaves the same on Linux/macOS.
(Gunicorn can still serve app:app alone, but that is the user interface
only — no admin panel.)
"""
import os
import threading

from waitress import create_server

import app as app_module


def main():
    user_port = int(os.getenv("TRANSCRIPTION_PORT", "5123"))
    admin_port = app_module.get_admin_port()
    admin_host = app_module.get_admin_host()

    admin_server = create_server(
        app_module.admin_app, host=admin_host, port=admin_port, threads=8
    )
    user_server = create_server(
        app_module.app, host="0.0.0.0", port=user_port, threads=16
    )

    threading.Thread(target=admin_server.run, daemon=True).start()
    app_module.logger.info(
        "Admin panel: http://%s:%d/admin "
        "(firewall this port off from end users)",
        admin_host,
        admin_port,
    )
    app_module.logger.info("User interface: http://0.0.0.0:%d/", user_port)
    user_server.run()


if __name__ == "__main__":
    main()

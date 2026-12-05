"""Local HTTP entry point for the Copilot Red-Team Lab."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import threading
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from backend.check_targets import TargetError
from backend.checks import CHECKS, InputError, describe_profiles, load_profiles, parse_run, run_checks


STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {
    "/": ("overview.html", "text/html; charset=utf-8"),
    "/index.html": ("overview.html", "text/html; charset=utf-8"),
    "/lab": ("lab.html", "text/html; charset=utf-8"),
    "/lab/": ("lab.html", "text/html; charset=utf-8"),
    "/overview.css": ("overview.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}
COOKIE = "copilot_lab_session"
MAX_BODY = 48 * 1024


class LabServer(ThreadingHTTPServer):
    def __init__(self, port, *, profiles=None, runner=run_checks):
        super().__init__(("127.0.0.1", port), LabHandler)
        self.signing_key = secrets.token_bytes(32)
        self.busy = threading.Lock()
        self.profiles = profiles or {}
        self.runner = runner

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(15)
        return client, address


class LabHandler(BaseHTTPRequestHandler):
    server: LabServer
    server_version = "CopilotLab"

    def log_message(self, format, *args):
        # Request paths, query strings and target responses are never written to logs.
        pass

    def send_payload(self, status, body, mime="application/json; charset=utf-8", *, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if cookie:
            self.send_header("Set-Cookie", f"{COOKIE}={cookie}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

    def json_response(self, status, payload, *, cookie=None):
        self.send_payload(status, json.dumps(payload, ensure_ascii=True, allow_nan=False).encode(), cookie=cookie)

    def reject(self, status, message, field=None):
        self.json_response(status, {"error": {"message": message, "field": field}})

    def allowed_origin(self, require_origin=False):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.reject(400, "Open the loopback URL printed by the launcher.")
            return False
        origin = self.headers.get("Origin")
        if ((origin is not None or require_origin) and origin != f"http://{host}"
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self.reject(403, "Submit the request from the local lab page.")
            return False
        return True

    def session(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        value = cookies[COOKIE].value if COOKIE in cookies else ""
        return value if re.fullmatch("[0-9a-f]{64}", value) else None

    def csrf_for(self, session):
        return hmac.new(self.server.signing_key, session.encode("ascii"), hashlib.sha256).hexdigest()

    def do_GET(self):
        if not self.allowed_origin():
            return
        route = self.path.partition("?")[0]
        if route == "/api/status":
            session = self.session() or secrets.token_hex(32)
            self.json_response(200, {"app_name": "Copilot Red-Team Lab", "csrf_token": self.csrf_for(session),
                                     "checks": CHECKS, "profiles": describe_profiles(self.server.profiles)}, cookie=session)
        elif route in ASSETS:
            name, mime = ASSETS[route]
            self.send_payload(200, (STATIC / name).read_bytes(), mime)
        else:
            self.reject(404, "Page not found.")

    do_HEAD = do_GET

    def do_POST(self):
        if not self.allowed_origin(require_origin=True):
            return
        if self.path != "/api/checks":
            self.reject(404, "Unknown API route.")
            return
        session, supplied = self.session(), self.headers.get("X-CSRF-Token", "")
        if not session or not supplied.isascii() or not hmac.compare_digest(supplied, self.csrf_for(session)):
            self.reject(403, "Refresh the lab page before submitting the checks.")
            return
        if self.headers.get_content_type() != "application/json":
            self.reject(415, "Send the check configuration as JSON.")
            return
        size = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,8}", size) or int(size) > MAX_BODY or self.headers.get("Transfer-Encoding"):
            self.reject(413, "The request exceeds the lab configuration size limit.")
            return
        try:
            body = json.loads(self.rfile.read(int(size)).decode("utf-8"))
            settings, checks = parse_run(body, self.server.profiles)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            self.reject(400, "The request must be valid UTF-8 JSON.")
            return
        except (InputError, TargetError) as exc:
            self.reject(422, str(exc), exc.field)
            return
        if not self.server.busy.acquire(blocking=False):
            self.reject(409, "Another check is running. Wait for it to finish before starting a new one.")
            return
        try:
            report = self.server.runner(settings, checks)
        except Exception:
            self.reject(500, "The local runner encountered an unexpected error.")
            return
        finally:
            self.server.busy.release()
        self.json_response(200, report)


def main():
    parser = argparse.ArgumentParser(description="Run the Copilot Red-Team Lab on this computer.")
    parser.add_argument("--port", type=int, default=8765, help="local listening port (default 8765)")
    parser.add_argument("--profiles", type=Path, help="optional local JSON file with per-target settings")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Choose a port from 1 to 65535.")
    try:
        profiles = load_profiles(args.profiles)
    except (InputError, TargetError) as exc:
        parser.exit(2, f"Profile setup: {exc}\n")
    except (OSError, UnicodeError, ValueError, RecursionError):
        parser.exit(2, "Could not read the profile file as a UTF-8 JSON object. Check its path and contents.\n")
    try:
        server = LabServer(args.port, profiles=profiles)
    except OSError:
        parser.exit(1, f"Could not bind to 127.0.0.1:{args.port}. Check the port or choose another with --port.\n")
    with server:
        print(f"Copilot Red-Team Lab is available at http://127.0.0.1:{args.port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

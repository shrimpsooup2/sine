"""One-shot OAuth callback listener on 127.0.0.1, plus PKCE helpers."""
import base64
import hashlib
import html
import http.server
import secrets
import time
import urllib.parse

PAGE = """<!doctype html><meta charset=utf-8><title>Sine</title>
<body style="font:18px sans-serif;text-align:center;margin-top:20vh">
<p>{}</p><p style="color:#888">You can close this tab.</p>"""


def pkce() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge)"""
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def random_token() -> str:
    return secrets.token_urlsafe(24)


class Loopback:
    """Binds the first free port in `ports` (0 = any) and serves `path` until a callback is handled."""

    def __init__(self, path: str, ports=(0,), host_name: str = "127.0.0.1"):
        self.path = path
        self.done = False
        self._handle = None
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                params = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                message = owner._handle(params) if url.path == owner.path and owner._handle else None
                if message is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(PAGE.format(html.escape(message)).encode())
                owner.done = True

            def log_message(self, *_):
                pass

        for port in ports:
            try:
                self.server = http.server.HTTPServer(("127.0.0.1", port), Handler)
                break
            except OSError:
                continue
        else:
            raise OSError("no free port for the sign-in callback")
        self.server.timeout = 1
        self.uri = f"http://{host_name}:{self.server.server_port}{path}"

    def run(self, handle, alive, timeout: float) -> bool:
        """Blocking. handle(params) -> message for the browser tab, or None to ignore the request.
        Stops after the first handled callback, when alive() turns false, or after `timeout` seconds."""
        self._handle = handle
        deadline = time.time() + timeout
        try:
            while alive() and not self.done and time.time() < deadline:
                self.server.handle_request()
        finally:
            self.server.server_close()
        return self.done

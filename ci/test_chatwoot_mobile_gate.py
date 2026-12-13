"""Tests of charts/chatwoot/files/mobile_gate.py: a fake Chatwoot behind the real proxy.

python3 -m unittest ci/test_chatwoot_mobile_gate.py
"""
import base64
import http.client
import http.server
import importlib.util
import json
import pathlib
import socket
import sys
import threading
import unittest
import unittest.mock

# the module lives in the chart: a __pycache__ there would be packaged with it
sys.dont_write_bytecode = True
SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "charts/chatwoot/files/mobile_gate.py"
SPEC = importlib.util.spec_from_file_location("mobile_gate", SCRIPT)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

TOKEN = "ab" * 32
SESSION = [("access-token", "at"), ("client", "cl"), ("uid", "ann@example.com")]


class FakeChatwoot(http.server.BaseHTTPRequestHandler):
    """Echoes what it received as JSON; GET /cable answers a WebSocket handshake and echoes."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def _echo(self):
        if self.path == "/cable":
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.end_headers()
            self.wfile.flush()
            FakeChatwoot.seen.append({"method": self.command, "path": self.path,
                                      "headers": {k.lower(): v for k, v in self.headers.items()}})
            data = self.connection.recv(1024)
            self.connection.sendall(b"echo:" + data)
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record = {"method": self.command, "path": self.path, "body": body.decode(),
                  "headers": {k.lower(): v for k, v in self.headers.items()}}
        FakeChatwoot.seen.append(record)
        out = json.dumps(record).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Set-Cookie", "_chatwoot_session=x; path=/")
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _echo


class MobileGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeChatwoot)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        gate.UPSTREAM_HOST, gate.UPSTREAM_PORT = "127.0.0.1", cls.upstream.server_address[1]
        cls.proxy = gate.Server(("127.0.0.1", 0), gate.Handler)
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.proxy.shutdown()
        cls.upstream.shutdown()

    def setUp(self):
        FakeChatwoot.seen.clear()

    def call(self, method, path, headers=(), body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.server_address[1], timeout=10)
        conn.putrequest(method, path, skip_accept_encoding=True)
        for k, v in headers:
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, resp, data

    def sign_in(self, fields, content_type="application/json"):
        body = json.dumps(fields).encode() if content_type == "application/json" else fields.encode()
        return self.call("POST", "/auth/sign_in", [("Content-Type", content_type)], body)

    # --- what passes

    def test_installation_check_passes(self):
        status, _, _ = self.call("GET", "/api")
        self.assertEqual(status, 200)
        self.assertEqual(FakeChatwoot.seen[-1]["path"], "/api")

    def test_token_sign_in_passes_unchanged(self):
        status, _, data = self.sign_in({"email": "ann@example.com", "sso_auth_token": TOKEN})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(json.loads(data)["body"]),
                         {"email": "ann@example.com", "sso_auth_token": TOKEN})

    def test_token_sign_in_as_form_passes(self):
        status, _, _ = self.sign_in("email=ann%40example.com&sso_auth_token=" + TOKEN,
                                    "application/x-www-form-urlencoded")
        self.assertEqual(status, 200)

    def test_session_api_call_passes_without_other_credentials(self):
        status, resp, data = self.call("GET", "/api/v1/profile", SESSION + [
            ("Authorization", "Bearer x"), ("api_access_token", "t"), ("Cookie", "_chatwoot_sso=x"),
            ("X-Forwarded-Email", "boss@example.com"), ("X-Forwarded-For", "203.0.113.9")])
        self.assertEqual(status, 200)
        seen = json.loads(data)["headers"]
        self.assertEqual((seen["access-token"], seen["client"], seen["uid"]), ("at", "cl", "ann@example.com"))
        for name in ("authorization", "api_access_token", "cookie", "x-forwarded-email"):
            self.assertNotIn(name, seen)
        self.assertEqual(seen["x-forwarded-for"], "203.0.113.9")
        self.assertIsNone(resp.getheader("Set-Cookie"))

    def test_session_calls_of_the_app_pass(self):
        for method, path in (("POST", "/api/v1/notification_subscriptions"),
                             ("GET", "/api/v1/accounts/1/conversations?page=1"),
                             ("GET", "/api/v2/accounts/1/reports"),
                             ("GET", "/auth/validate_token"), ("DELETE", "/auth/sign_out")):
            self.assertEqual(self.call(method, path, SESSION, b"{}" if method == "POST" else None)[0], 200, path)

    def test_websocket_is_tunnelled(self):
        sock = socket.create_connection(("127.0.0.1", self.proxy.server_address[1]), timeout=10)
        key = base64.b64encode(b"sixteen byte key")
        sock.sendall(b"GET /cable HTTP/1.1\r\nHost: app.example.com\r\nUpgrade: websocket\r\n"
                     b"Connection: Upgrade\r\nSec-WebSocket-Key: " + key + b"\r\n"
                     b"Sec-WebSocket-Version: 13\r\nCookie: x=y\r\n\r\n")
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(1024)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        sock.sendall(b"frame")
        rest = head.split(b"\r\n\r\n", 1)[1]
        while len(rest) < len(b"echo:frame"):
            rest += sock.recv(1024)
        self.assertEqual(rest, b"echo:frame")
        sock.close()
        self.assertNotIn("cookie", FakeChatwoot.seen[-1]["headers"])

    # --- what is refused

    def test_password_sign_in_is_refused(self):
        for fields in ({"email": "ann@example.com", "password": "secret"},
                       {"email": "ann@example.com", "sso_auth_token": TOKEN, "password": "secret"},
                       {"email": "ann@example.com", "mfa_token": "x", "otp_code": "123456"},
                       {"email": "ann@example.com", "sso_auth_token": "short"},
                       {"sso_auth_token": TOKEN}):
            self.assertEqual(self.sign_in(fields)[0], 403, fields)
        self.assertEqual(self.sign_in("email=a%40b.c&sso_auth_token=" + TOKEN + "&sso_auth_token=" + TOKEN,
                                      "application/x-www-form-urlencoded")[0], 403)
        self.assertEqual(self.sign_in(["email"])[0], 403)
        self.assertEqual(self.call("POST", "/auth/sign_in", [("Content-Type", "text/plain")], b"x")[0], 403)
        self.assertEqual(self.call("POST", "/auth/sign_in", [("Content-Type", "application/json")],
                                   b"{" + b" " * 5000 + b"}")[0], 403)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_api_without_session_is_401(self):
        for headers in ([], [("Authorization", "Bearer x")], [("api_access_token", "t")],
                        SESSION[:2], SESSION + [("uid", "again@example.com")], [(k, " ") for k, _ in SESSION]):
            self.assertEqual(self.call("GET", "/api/v1/profile", headers)[0], 401, headers)
        self.assertEqual(self.call("DELETE", "/auth/sign_out")[0], 401)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_dashboard_and_other_paths_are_404(self):
        for method, path in (("GET", "/"), ("GET", "/app/login"), ("GET", "/app/accounts/1/dashboard"),
                             ("GET", "/super_admin"), ("POST", "/platform/api/v1/users"),
                             ("POST", "/auth/password"), ("GET", "/api/v1/../../super_admin"),
                             ("POST", "/api"), ("GET", "/apix"), ("GET", "/rails/active_storage/x"),
                             ("GET", "/widget"), ("GET", "/oauth2/sign_in")):
            self.assertEqual(self.call(method, path, SESSION)[0], 404, path)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_a_closed_client_leaves_no_traceback(self):
        try:
            raise ConnectionResetError(104, "Connection reset by peer")
        except ConnectionResetError:
            with unittest.mock.patch("sys.stderr") as err:
                self.proxy.handle_error(None, ("127.0.0.1", 1))
        self.assertFalse(err.write.called)

    def test_cable_without_upgrade_is_refused(self):
        self.assertEqual(self.call("GET", "/cable")[0], 400)
        self.assertEqual(FakeChatwoot.seen, [])


if __name__ == "__main__":
    unittest.main()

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
# a conversation list of some hundred kilobytes, with non-ASCII text
BIG = json.dumps({"data": {"meta": {"all_count": 1788}, "payload": [
    {"id": i, "messages": [{"content": "Grüße, wie geht es? " * 20}]} for i in range(400)]}}).encode()


class FakeChatwoot(http.server.BaseHTTPRequestHandler):
    """Echoes what it received as JSON; GET /cable answers a WebSocket handshake and echoes."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def _echo(self):
        if self.path == "/cable?refuse":
            # Action Cable refusing an upgrade: 404, and the connection stays open
            FakeChatwoot.seen.append({"method": self.command, "path": self.path, "headers": {}})
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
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
        if self.path.startswith("/api/v1/accounts/1/big"):
            # a large list as Chatwoot sends it: with a length, or chunked (Rack streaming)
            FakeChatwoot.seen.append({"method": self.command, "path": self.path,
                                      "headers": {k.lower(): v for k, v in self.headers.items()}})
            out = BIG
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("ETag", 'W/"big"')
            if self.path.endswith("?chunked"):
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i in range(0, len(out), 7000):
                    part = out[i:i + 7000]
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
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

    def test_large_lists_arrive_whole_and_uncompressed(self):
        # the app's conversation list through the gate, as OkHttp asks for it: the gate asks
        # Chatwoot for no compression and no 304, and the bytes arrive as Chatwoot sent them
        for path in ("/api/v1/accounts/1/big", "/api/v1/accounts/1/big?chunked"):
            status, resp, data = self.call("GET", path, SESSION + [
                ("Accept", "application/json, text/plain, */*"), ("Accept-Encoding", "gzip"),
                ("If-None-Match", 'W/"big"'), ("User-Agent", "okhttp/4.12.0")])
            self.assertEqual(status, 200, path)
            self.assertEqual(data, BIG, path)
            self.assertEqual(json.loads(data)["data"]["meta"]["all_count"], 1788)
            self.assertIsNone(resp.getheader("Content-Encoding"))
            seen = FakeChatwoot.seen[-1]["headers"]
            self.assertNotIn("accept-encoding", seen)
            self.assertNotIn("if-none-match", seen)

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

    def raw(self, data):
        sock = socket.create_connection(("127.0.0.1", self.proxy.server_address[1]), timeout=10)
        sock.sendall(data)
        out = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                out += chunk
        except socket.timeout:
            pass
        sock.close()
        return out

    def test_sign_in_never_carries_a_password_in_query_or_header(self):
        body = json.dumps({"email": "ann@example.com", "sso_auth_token": TOKEN}).encode()
        status, _, _ = self.call("POST", "/auth/sign_in?password=guess", [("Content-Type", "application/json")], body)
        self.assertEqual(status, 403)
        self.assertEqual(FakeChatwoot.seen, [])
        status, _, data = self.call("POST", "/auth/sign_in", [
            ("Content-Type", "application/json; charset=utf-8"), ("password", "guess"), ("email", "boss@example.com"),
            ("mfa_token", "x"), ("otp_code", "123456")], body)
        self.assertEqual(status, 200)
        seen = json.loads(data)
        self.assertEqual(seen["path"], "/auth/sign_in")
        self.assertEqual(json.loads(seen["body"]), {"email": "ann@example.com", "sso_auth_token": TOKEN})
        for name in ("password", "email", "mfa_token", "otp_code"):
            self.assertNotIn(name, seen["headers"])
        self.assertEqual(seen["headers"]["content-type"], "application/json")

    def test_form_sign_in_with_a_semicolon_is_refused(self):
        self.assertEqual(self.sign_in("email=a%40b.c;password=x&sso_auth_token=" + TOKEN,
                                      "application/x-www-form-urlencoded")[0], 403)
        self.assertEqual(self.sign_in({"email": "ann@example.com\n", "sso_auth_token": TOKEN})[0], 403)
        self.assertEqual(self.sign_in({"email": "ann@example.com", "sso_auth_token": TOKEN + "\n"})[0], 403)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_ambiguous_body_length_is_refused(self):
        for extra in (b"Content-Length: 60\r\nContent-Length: 0\r\n",
                      b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n",
                      b"Transfer-Encoding: gzip\r\n", b"Content-Length: -1\r\n"):
            out = self.raw(b"POST /api/v1/notification_subscriptions HTTP/1.1\r\nHost: a\r\n"
                           b"access-token: at\r\nclient: cl\r\nuid: u\r\n" + extra + b"\r\n"
                           b"GET /super_admin HTTP/1.1\r\nHost: a\r\n\r\n")
            self.assertTrue(out.startswith(b"HTTP/1.1 400"), (extra, out[:40]))
            self.assertEqual(out.count(b"HTTP/1.1"), 1, extra)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_bad_chunk_size_is_refused(self):
        out = self.raw(b"POST /api/v1/x HTTP/1.1\r\nHost: a\r\naccess-token: at\r\nclient: cl\r\nuid: u\r\n"
                       b"Transfer-Encoding: chunked\r\n\r\n-1\r\nabc\r\n0\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:40])
        self.assertEqual(FakeChatwoot.seen, [])

    def test_chunked_body_arrives_with_its_length(self):
        out = self.raw(b"POST /api/v1/x HTTP/1.1\r\nHost: a\r\naccess-token: at\r\nclient: cl\r\nuid: u\r\n"
                       b"Connection: close\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 200"), out[:40])
        seen = FakeChatwoot.seen[-1]
        self.assertEqual((seen["body"], seen["headers"]["content-length"]), ("abcde", "5"))
        self.assertNotIn("transfer-encoding", seen["headers"])

    def test_unusual_request_targets_are_404(self):
        for t in ("//x/api/v1/profile", "/api/v1/%2e%2e/%2E%2E/x", "/api/v1/a%2fb", "/api/v1/./profile",
                  "/api/v1/a/../profile", "http://h/api", "/api/v1/a%5cb", "/api/v1//profile"):
            out = self.raw(("GET %s HTTP/1.1\r\nHost: a\r\naccess-token: at\r\nclient: cl\r\nuid: u\r\n"
                            "Connection: close\r\n\r\n" % t).encode())
            self.assertTrue(out.startswith(b"HTTP/1.1 404"), (t, out[:40]))
        self.assertEqual(FakeChatwoot.seen, [])

    def test_refused_upgrade_opens_no_pipe(self):
        key = base64.b64encode(b"sixteen byte key")
        out = self.raw(b"GET /cable?refuse HTTP/1.1\r\nHost: a\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       b"Sec-WebSocket-Key: " + key + b"\r\nSec-WebSocket-Version: 13\r\n\r\n"
                       b"GET /super_admin HTTP/1.1\r\nHost: a\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 404"), out[:40])
        self.assertIn(b"Connection: close", out)
        self.assertEqual([r["path"] for r in FakeChatwoot.seen], ["/cable?refuse"])

    def test_upgrade_needs_the_websocket_handshake(self):
        for extra in (b"Upgrade: websocket\r\nConnection: keep-alive\r\nSec-WebSocket-Key: a\r\nSec-WebSocket-Version: 13\r\n",
                      b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n",
                      b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: a\r\nSec-WebSocket-Version: 8\r\n"):
            out = self.raw(b"GET /cable HTTP/1.1\r\nHost: a\r\n" + extra + b"\r\n")
            self.assertTrue(out.startswith(b"HTTP/1.1 400"), (extra, out[:40]))
        self.assertEqual(FakeChatwoot.seen, [])

    def test_bodies_are_limited_before_they_are_read(self):
        # nothing of the announced body is sent: an answer proves it was not waited for
        out = self.raw(b"GET /api HTTP/1.1\r\nHost: a\r\nContent-Length: 2000000000\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:40])
        out = self.raw(b"POST /api/v1/x HTTP/1.1\r\nHost: a\r\naccess-token: at\r\nclient: cl\r\nuid: u\r\n"
                       b"Content-Length: 2000000000\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 413"), out[:40])
        out = self.raw(b"DELETE /api/v1/notification_subscriptions HTTP/1.1\r\nHost: a\r\naccess-token: at\r\n"
                       b"client: cl\r\nuid: u\r\nContent-Length: 100000\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 413"), out[:40])
        self.assertEqual(FakeChatwoot.seen, [])

    def test_a_body_with_a_length_streams_through(self):
        body = b"x" * (300 * 1024)
        status, _, data = self.call("POST", "/api/v1/accounts/1/conversations/1/messages", SESSION, body)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(data)["body"]), len(body))

    def test_live_connections_per_client_are_capped(self):
        key = base64.b64encode(b"sixteen byte key")
        with unittest.mock.patch.object(gate, "MAX_TUNNELS_PER_CLIENT", 0):
            out = self.raw(b"GET /cable HTTP/1.1\r\nHost: a\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           b"Sec-WebSocket-Key: " + key + b"\r\nSec-WebSocket-Version: 13\r\n"
                           b"X-Forwarded-For: 198.51.100.1, 203.0.113.7\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 429"), out[:40])
        self.assertEqual(FakeChatwoot.seen, [])
        self.assertEqual(self.proxy._tunnels, {})

    def test_cable_without_upgrade_is_refused(self):
        self.assertEqual(self.call("GET", "/cable")[0], 400)
        self.assertEqual(FakeChatwoot.seen, [])

    # --- the app's own SSO button (sso.mobileApp.ssoButton)

    def test_sso_button_is_404_when_off(self):
        with unittest.mock.patch.object(gate, "SSO_URL", ""):
            self.assertEqual(self.call("GET", "/app/login/sso?target=mobile")[0], 404)

    def test_sso_button_redirects_to_the_bridge(self):
        url = "https://cw.example.com/app/login/mobile?target=app"
        with unittest.mock.patch.object(gate, "SSO_URL", url):
            status, resp, _ = self.call("GET", "/app/login/sso?target=mobile")
            self.assertEqual(status, 302)
            self.assertEqual(resp.getheader("Location"), url)
            for path in ("/app/login/sso", "/app/login/sso?target=web", "/app/login/sso?target=mobile&x=1"):
                self.assertEqual(self.call("GET", path)[0], 404, path)
            self.assertEqual(self.call("POST", "/app/login/sso?target=mobile", body=b"")[0], 404)
        self.assertEqual(FakeChatwoot.seen, [])

    def test_upstream_host_header_replaces_the_clients(self):
        with unittest.mock.patch.object(gate, "UPSTREAM_HOST_HEADER", "cw.example.com"):
            status, _, data = self.call("GET", "/api/v1/profile", SESSION + [
                ("X-Forwarded-Host", "app.chatwoot.com.cw.apps.example.org")])
        self.assertEqual(status, 200)
        seen = json.loads(data)["headers"]
        self.assertEqual((seen["host"], seen["x-forwarded-host"]), ("cw.example.com", "cw.example.com"))


if __name__ == "__main__":
    unittest.main()

"""Tests of charts/chatwoot/files/token_map.py: a fake Chatwoot behind the real proxy.

python3 -m unittest ci/test_chatwoot_token_map.py
"""
import http.client
import http.server
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest

# the module lives in the chart: a __pycache__ there would be packaged with it
sys.dont_write_bytecode = True
SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "charts/chatwoot/files/token_map.py"
SPEC = importlib.util.spec_from_file_location("token_map", SCRIPT)
token_map = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(token_map)


class FakeChatwoot(http.server.BaseHTTPRequestHandler):
    """Echoes what it received as JSON."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def _echo(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record = {"method": self.command, "path": self.path, "body": body.decode(),
                  "headers": {k.lower(): v for k, v in self.headers.items()}}
        FakeChatwoot.seen.append(record)
        out = json.dumps(record).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = do_DELETE = _echo


def serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class TokenMapProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.map_file = os.path.join(cls.tmp, "tokens.json")
        cls.write_map({"bot.acme.c1": "cw-bot", "Other.NS.c1": "cw-other"})
        cls.upstream = serve(FakeChatwoot)
        token_map.UPSTREAM_HOST = "127.0.0.1"
        token_map.UPSTREAM_PORT = cls.upstream.server_address[1]
        handler = type("H", (token_map.Handler,), {"tokens": token_map.TokenMap(cls.map_file)})
        cls.proxy = serve(handler)

    @classmethod
    def tearDownClass(cls):
        cls.proxy.shutdown()
        cls.upstream.shutdown()

    @classmethod
    def write_map(cls, data):
        tmp = cls.map_file + ".new"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, cls.map_file)

    def call(self, method="GET", path="/api/v1/accounts/1/conversations", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data) if data else None

    def test_workload_gets_its_mapped_token_and_loses_its_own(self):
        status, seen = self.call(headers={"Authorization": "Bearer jwt", "X-Forwarded-Preferred-Username": "bot.acme.c1",
                                          "api_access_token": "client-sent"})
        self.assertEqual(status, 200)
        self.assertEqual(seen["headers"]["api_access_token"], "cw-bot")
        self.assertNotIn("authorization", seen["headers"])

    def test_client_match_ignores_case(self):
        status, seen = self.call(headers={"Authorization": "Bearer jwt", "X-Forwarded-Preferred-Username": "OTHER.ns.c1"})
        self.assertEqual((status, seen["headers"]["api_access_token"]), (200, "cw-other"))

    def test_unknown_client_is_refused(self):
        before = len(FakeChatwoot.seen)
        status, body = self.call(headers={"Authorization": "Bearer jwt", "X-Forwarded-Preferred-Username": "stranger.ns.c1",
                                          "api_access_token": "cw-bot"})
        self.assertEqual(status, 403)
        self.assertEqual(body, {"error": "no Chatwoot access for this identity"})
        self.assertEqual(len(FakeChatwoot.seen), before)

    def test_address_never_selects_a_token(self):
        status, _ = self.call(headers={"Authorization": "Bearer jwt", "X-Forwarded-Email": "bot.acme.c1"})
        self.assertEqual(status, 403)

    def test_workload_without_client_is_refused(self):
        status, _ = self.call(headers={"Authorization": "Basic eDp5"})
        self.assertEqual(status, 403)

    def test_browser_session_passes_without_access_token(self):
        status, seen = self.call(headers={"access-token": "devise", "api_access_token": "someone-else",
                                          "X-Forwarded-Email": "staff@example.com"})
        self.assertEqual(status, 200)
        self.assertNotIn("api_access_token", seen["headers"])
        self.assertEqual(seen["headers"]["access-token"], "devise")

    def test_body_and_method_pass(self):
        status, seen = self.call("POST", "/api/v1/accounts/1/contacts?x=1", body=b'{"name": "n"}',
                                 headers={"Authorization": "Bearer jwt", "X-Forwarded-Preferred-Username": "bot.acme.c1",
                                          "Content-Type": "application/json"})
        self.assertEqual((status, seen["method"], seen["path"], seen["body"]),
                         (200, "POST", "/api/v1/accounts/1/contacts?x=1", '{"name": "n"}'))

    def test_only_the_api(self):
        status, _ = self.call(path="/app/login")
        self.assertEqual(status, 404)

    def test_map_change_applies_without_restart(self):
        self.write_map({"bot.acme.c1": "cw-rotated"})
        time.sleep(0.01)
        os.utime(self.map_file, (time.time() + 5, time.time() + 5))
        try:
            _, seen = self.call(headers={"Authorization": "Bearer jwt", "X-Forwarded-Preferred-Username": "bot.acme.c1"})
            self.assertEqual(seen["headers"]["api_access_token"], "cw-rotated")
        finally:
            self.write_map({"bot.acme.c1": "cw-bot", "Other.NS.c1": "cw-other"})
            os.utime(self.map_file, (time.time() + 10, time.time() + 10))

    def test_broken_map_keeps_the_last_good_one(self):
        tokens = token_map.TokenMap(self.map_file)
        self.assertEqual(tokens.get("bot.acme.c1"), "cw-bot")
        with open(self.map_file, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        os.utime(self.map_file, (time.time() + 20, time.time() + 20))
        try:
            self.assertEqual(tokens.get("bot.acme.c1"), "cw-bot")
        finally:
            self.write_map({"bot.acme.c1": "cw-bot", "Other.NS.c1": "cw-other"})
            os.utime(self.map_file, (time.time() + 30, time.time() + 30))

    def test_missing_map_refuses_every_workload(self):
        tokens = token_map.TokenMap(os.path.join(self.tmp, "absent.json"))
        self.assertIsNone(tokens.get("bot.acme.c1"))


if __name__ == "__main__":
    unittest.main()

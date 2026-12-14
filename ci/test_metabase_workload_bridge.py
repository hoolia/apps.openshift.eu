"""Tests of charts/metabase/files/workload_bridge.py against a fake Metabase.

python3 -m unittest ci/test_metabase_workload_bridge.py
"""
import http.client
import http.server
import importlib.util
import json
import logging
import pathlib
import sys
import tempfile
import threading
import unittest

# the module lives in the chart: a __pycache__ there would be packaged with it
sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("workload_bridge", ROOT / "charts/metabase/files/workload_bridge.py")
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)

ADMIN_KEY = "mb_" + "k" * 40
CALLER = "system:serviceaccount:mkt:marketing-jobs"
EMAIL = "marketing-jobs-mkt@c1.openshift.eu"


class FakeMetabase(http.server.BaseHTTPRequestHandler):
    """The Metabase API as far as the bridge uses it."""

    state = None

    def log_message(self, *args):
        pass

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "metabase.SESSION=leak; path=/")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length)) if length else None

    def _handle(self):
        st = self.state
        body = self._body()
        path = self.path.split("?")[0]
        st["calls"].append((self.command, self.path, dict(self.headers), body))
        if path == "/api/session" and self.command == "POST":
            user = st["user"]
            if user and body == {"username": user["email"], "password": st.get("password")}:
                st["n"] += 1
                session = "session-%d" % st["n"]
                st["sessions"].add(session)
                return self._json(200, {"id": session})
            return self._json(401, {"errors": {"password": "did not match"}})
        if self.headers.get("x-api-key") == ADMIN_KEY:
            return self._admin(path, body)
        if self.headers.get("X-Metabase-Session") in st["sessions"]:
            return self._json(200, {"path": self.path, "body": body, "user": st["user"]["email"]})
        return self._json(401, "Unauthenticated")

    def _admin(self, path, body):
        st = self.state
        if path == "/api/permissions/group":
            return self._json(200, [{"id": 1, "name": "All Users"}, {"id": 2, "name": "Administrators"},
                                    {"id": 7, "name": "Marketing"}])
        if path == "/api/user" and self.command == "GET":
            return self._json(200, {"data": [st["user"]] if st["user"] else [], "total": 1 if st["user"] else 0})
        if path == "/api/user" and self.command == "POST":
            st["user"] = dict(body, id=42, is_active=True, is_superuser=False)
            return self._json(200, st["user"])
        if path == "/api/user/42/password" and self.command == "PUT":
            st["password"] = body["password"]
            return self._json(200, None)
        if path == "/api/permissions/membership" and self.command == "GET":
            return self._json(200, {"42": [{"group_id": g} for g in st["groups"]]})
        if path == "/api/permissions/membership" and self.command == "POST":
            st["groups"].append(body["group_id"])
            return self._json(200, [])
        return self._json(404, {})

    do_GET = do_POST = do_PUT = do_DELETE = _handle  # noqa: N815


class BridgeTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.state = {"calls": [], "user": None, "groups": [1], "sessions": set(), "n": 0}
        handler = type("H", (FakeMetabase,), {"state": self.state})
        self.metabase = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.metabase.serve_forever, daemon=True).start()
        self.dir = tempfile.TemporaryDirectory()
        d = pathlib.Path(self.dir.name)
        (d / "callers.json").write_text(json.dumps([
            {"namespace": "mkt", "serviceAccount": "marketing-jobs", "groups": ["Marketing"]},
            {"namespace": "mkt", "serviceAccount": "nogroup"},
        ]))
        (d / "key").write_text(ADMIN_KEY + "\n")
        self.cfg = bridge.Config({
            "METABASE_URL": "http://127.0.0.1:%d" % self.metabase.server_address[1],
            "EMAIL_DOMAIN": "C1.openshift.eu", "CALLERS_FILE": str(d / "callers.json"),
            "ADMIN_KEY_FILE": str(d / "key"), "LISTEN_PORT": "0"})
        self.httpd = bridge.server(self.cfg)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        for s in (self.httpd, self.metabase):
            s.shutdown()
            s.server_close()
        self.dir.cleanup()
        logging.disable(logging.NOTSET)

    def call(self, method="GET", path="/api/dashboard", user=CALLER, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        h = dict(headers or {})
        if user is not None:
            h["X-Remote-User"] = user
        data = json.dumps(body).encode() if body is not None else None
        if data:
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        out = (r.status, dict(r.getheaders()), r.read())
        conn.close()
        return out

    def test_creates_the_user_in_its_groups_and_forwards_with_its_session(self):
        status, headers, body = self.call("POST", "/api/card/3/query?x=1", body={"a": 1})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"path": "/api/card/3/query?x=1", "body": {"a": 1}, "user": EMAIL})
        self.assertEqual(self.state["user"]["email"], EMAIL)
        self.assertEqual((self.state["user"]["first_name"], self.state["user"]["last_name"]), ("marketing-jobs", "mkt"))
        self.assertEqual(self.state["groups"], [1, 7])
        self.assertNotIn("Set-Cookie", headers)

    def test_reuses_the_session(self):
        self.call()
        self.call()
        logins = [c for c in self.state["calls"] if c[1] == "/api/session"]
        self.assertEqual(len(logins), 1)

    def test_opens_a_new_session_once_when_it_expired(self):
        self.call()
        self.state["sessions"].clear()
        status, _, _ = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(len([c for c in self.state["calls"] if c[1] == "/api/session"]), 2)

    def test_caller_credentials_never_reach_metabase(self):
        self.call(headers={"Authorization": "Bearer sa-token", "Cookie": "a=b", "x-api-key": ADMIN_KEY,
                           "X-Metabase-Session": "forged", "X-Remote-Group": "system:masters"})
        forwarded = [c[2] for c in self.state["calls"] if c[1] == "/api/dashboard"]
        self.assertEqual(len(forwarded), 1)
        keys = {k.lower() for k in forwarded[0]}
        for k in ("authorization", "cookie", "x-api-key", "x-remote-user", "x-remote-group"):
            self.assertNotIn(k, keys)
        self.assertTrue(forwarded[0]["X-Metabase-Session"].startswith("session-"))

    def test_refuses_unknown_callers_and_missing_identity(self):
        self.assertEqual(self.call(user="system:serviceaccount:mkt:other")[0], 403)
        self.assertEqual(self.call(user=None)[0], 403)
        self.assertFalse(self.state["calls"])

    def test_refuses_two_identity_headers(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        conn.putrequest("GET", "/api/dashboard")
        conn.putheader("X-Remote-User", CALLER)
        conn.putheader("X-Remote-User", "system:serviceaccount:mkt:nogroup")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_session_endpoints_and_non_api_paths_are_closed(self):
        for path in ("/api/session", "/api/session/properties", "/auth/sso", "/", "/api/../x"):
            self.assertEqual(self.call(path=path)[0], 404, path)
        self.assertFalse(self.state["calls"])

    def test_deactivated_or_admin_users_are_refused(self):
        self.state["user"] = {"id": 42, "email": EMAIL, "is_active": False}
        self.assertEqual(self.call()[0], 403)
        self.state["user"] = {"id": 42, "email": EMAIL, "is_active": True, "is_superuser": True}
        self.assertEqual(self.call()[0], 403)
        self.assertFalse([c for c in self.state["calls"] if c[0] == "PUT"])

    def test_missing_group_or_admin_key_is_a_502(self):
        with open(self.cfg.key_file, "w") as f:
            f.write("")
        self.assertEqual(self.call()[0], 502)
        with open(self.cfg.key_file, "w") as f:
            f.write(ADMIN_KEY)
        cfg_callers = dict(self.cfg.callers)
        self.cfg.callers[CALLER] = ("mkt", "marketing-jobs", ("Nope",))
        self.assertEqual(self.call()[0], 502)
        self.cfg.callers.update(cfg_callers)
        self.assertEqual(self.call()[0], 200)

    def test_config_refuses_bad_names(self):
        d = pathlib.Path(self.dir.name)
        (d / "bad.json").write_text(json.dumps([{"namespace": "Mkt", "serviceAccount": "x"}]))
        with self.assertRaises(ValueError):
            bridge.Config({"EMAIL_DOMAIN": "c1.openshift.eu", "CALLERS_FILE": str(d / "bad.json"),
                           "ADMIN_KEY_FILE": "/nonexistent"})
        with self.assertRaises(ValueError):
            bridge.Config({"EMAIL_DOMAIN": "not a domain", "CALLERS_FILE": str(d / "callers.json"),
                           "ADMIN_KEY_FILE": "/nonexistent"})

    def test_healthz(self):
        self.assertEqual(self.call(path="/healthz", user=None)[0], 200)


if __name__ == "__main__":
    unittest.main()

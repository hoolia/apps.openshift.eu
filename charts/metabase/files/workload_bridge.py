#!/usr/bin/env python3
"""Workload bridge: a Kubernetes ServiceAccount becomes its own Metabase user.

Runs next to kube-rbac-proxy in the Metabase pod and listens on 127.0.0.1 only, so
nothing but that proxy can send it the X-Remote-User header it trusts. The proxy has
checked the caller's ServiceAccount token (TokenReview) and its right on Service
metabase-api (SubjectAccessReview) and names the caller as
system:serviceaccount:<namespace>:<name>.

The bridge admits only the ServiceAccounts in CALLERS_FILE. Each one is the Metabase user
<name>-<namespace>@<EMAIL_DOMAIN>, in the groups the file names. Metabase OSS has no
login by header: the bridge sets the user a random password that only its own memory
holds, opens a session with it and sends the request on with that session. The caller
holds no Metabase credential, and Metabase applies the user's own permissions.

Standard library only. Configuration from the environment:
  METABASE_URL     Metabase on loopback, e.g. http://127.0.0.1:3000
  EMAIL_DOMAIN     domain of the users' addresses, e.g. berry-ai.openshift.eu
  CALLERS_FILE     JSON list of {"namespace", "serviceAccount", "groups": [names]}
  ADMIN_KEY_FILE   file with a Metabase API key of the Administrators group
  LISTEN_PORT      default 8082
"""
import http.client
import http.server
import json
import logging
import os
import re
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("workload-bridge")
LOOPBACK = {"127.0.0.1", "::1"}
# Kubernetes names: DNS labels for namespaces, DNS subdomains for ServiceAccounts
NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "content-length", "host"}
# never sent on to Metabase: the caller's own credentials and the proxy's identity headers
DROP = HOP | {"authorization", "cookie", "x-api-key", "x-metabase-session", "x-remote-user",
              "x-remote-group", "x-forwarded-for"}
# the session endpoints would end or replace the bridge's own session
BLOCKED = ("/api/session", "/auth/")
TIMEOUT = 30
QUERY_TIMEOUT = 300


class Denied(Exception):
    """The caller may not use Metabase; the reason is logged, never shown."""


class Upstream(Exception):
    """Metabase did not answer as expected; the detail is logged, never shown."""


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.metabase_url = env.get("METABASE_URL", "http://127.0.0.1:3000").rstrip("/")
        self.email_domain = env["EMAIL_DOMAIN"].strip().lower()
        if not re.match(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$", self.email_domain):
            raise ValueError("EMAIL_DOMAIN is not a domain")
        with open(env["CALLERS_FILE"], encoding="utf-8") as handle:
            callers = json.load(handle) or []
        self.callers = {}
        for c in callers:
            ns, sa = c["namespace"], c["serviceAccount"]
            if not NAME.match(ns) or not NAME.match(sa):
                raise ValueError("caller %s/%s is not a Kubernetes name" % (ns, sa))
            self.callers["system:serviceaccount:%s:%s" % (ns, sa)] = (ns, sa, tuple(c.get("groups") or ()))
        self.key_file = env["ADMIN_KEY_FILE"]
        self.port = int(env.get("LISTEN_PORT", "8082"))

    def admin_key(self):
        # read on every call, so a rotated Secret needs no restart
        try:
            with open(self.key_file, encoding="utf-8") as handle:
                key = handle.read().strip()
        except OSError:
            key = ""
        if not key:
            raise Upstream("admin key file is missing or empty")
        return key


def identity(headers, client_ip, cfg):
    """(email, namespace, name, groups) of an admitted caller; raises Denied otherwise."""
    if client_ip not in LOOPBACK:
        raise Denied("request not from the local kube-rbac-proxy")
    users = headers.get_all("X-Remote-User") or []
    if len(users) != 1:
        raise Denied("%d X-Remote-User headers" % len(users))
    caller = cfg.callers.get(users[0].strip())
    if caller is None:
        raise Denied("%s is not a caller" % users[0].strip()[:120])
    ns, sa, groups = caller
    return "%s-%s@%s" % (sa, ns, cfg.email_domain), ns, sa, groups


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def admin(cfg, method, path, body=None):
    """One Metabase API call as the bridge's admin key; returns the decoded JSON body."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(cfg.metabase_url + path, data=data, method=method, headers={
        "x-api-key": cfg.admin_key(), "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with _OPENER.open(request, timeout=TIMEOUT) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        raise Upstream("%s %s: HTTP %s" % (method, urllib.parse.urlsplit(path).path, e.code)) from None
    except (OSError, ValueError) as e:
        raise Upstream("%s %s: %s" % (method, urllib.parse.urlsplit(path).path, type(e).__name__)) from None


def _password():
    # held in memory only; the next start sets a new one
    return secrets.token_urlsafe(32) + "aA1!"


def find_user(cfg, email):
    found = admin(cfg, "GET", "/api/user?status=all&query=" + urllib.parse.quote(email)) or {}
    rows = found.get("data", found) if isinstance(found, dict) else found
    for user in rows or []:
        if isinstance(user, dict) and str(user.get("email", "")).lower() == email:
            return user
    return None


def ensure_user(cfg, email, ns, sa, groups):
    """The user's id: created when missing, in its groups. A deactivated user is refused."""
    by_name = {g.get("name"): g.get("id") for g in admin(cfg, "GET", "/api/permissions/group") or []}
    missing = [g for g in groups if g not in by_name]
    if missing:
        raise Upstream("Metabase groups missing: %s" % ", ".join(missing))
    user = find_user(cfg, email)
    if user is None:
        user = admin(cfg, "POST", "/api/user", {"first_name": sa, "last_name": ns, "email": email})
        LOG.info("created Metabase user %s", email)
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise Upstream("user response without id")
    if user.get("is_active") is False:
        raise Denied("%s is deactivated in Metabase" % email)
    if user.get("is_superuser"):
        raise Denied("%s is a Metabase administrator" % email)
    memberships = admin(cfg, "GET", "/api/permissions/membership") or {}
    have = {m.get("group_id") for m in memberships.get(str(user["id"]), [])}
    for name in groups:
        if by_name[name] not in have:
            admin(cfg, "POST", "/api/permissions/membership", {"group_id": by_name[name], "user_id": user["id"]})
            LOG.info("added %s to Metabase group %s", email, name)
    return user["id"]


def open_session(cfg, email, password):
    body = json.dumps({"username": email, "password": password}).encode()
    request = urllib.request.Request(cfg.metabase_url + "/api/session", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=TIMEOUT) as response:
            session = (json.loads(response.read() or b"null") or {}).get("id")
    except urllib.error.HTTPError as e:
        raise Upstream("POST /api/session: HTTP %s" % e.code) from None
    except (OSError, ValueError, AttributeError) as e:
        raise Upstream("POST /api/session: %s" % type(e).__name__) from None
    if not isinstance(session, str) or not session:
        raise Upstream("session response without id")
    return session


class Sessions:
    """One Metabase session per caller, opened on first use and again when it expires."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.sessions = {}

    def get(self, email, ns, sa, groups, stale=None):
        with self.lock:
            current = self.sessions.get(email)
            if current and current != stale:
                return current
            user_id = ensure_user(self.cfg, email, ns, sa, groups)
            password = _password()
            admin(self.cfg, "PUT", "/api/user/%d/password" % user_id, {"password": password})
            session = open_session(self.cfg, email, password)
            self.sessions[email] = session
            LOG.info("opened a Metabase session for %s", email)
            return session


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "workload-bridge"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    cfg = None
    sessions = None

    def log_message(self, fmt, *args):
        # the query may hold parameters of a question: log the path only
        LOG.info("%s %s %s", self.command, urllib.parse.urlsplit(self.path).path, args[1] if len(args) > 1 else "")

    def log_request(self, code="-", size="-"):
        self.log_message("%s", "", str(code))

    def _plain(self, status, text):
        body = (text + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/healthz" and self.command == "GET" and self.client_address[0] in LOOPBACK:
            return self._plain(200, "ok")
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        if not path.startswith("/api/") or ".." in path or path.startswith(BLOCKED):
            return self._plain(404, "Not found")
        try:
            email, ns, sa, groups = identity(self.headers, self.client_address[0], self.cfg)
        except Denied as e:
            LOG.warning("call refused: %s", e)
            return self._plain(403, "Access denied.")
        try:
            session = self.sessions.get(email, ns, sa, groups)
            status, headers, data = self._forward(session, body)
            if status == 401:
                # the session expired or was ended: open a new one once
                session = self.sessions.get(email, ns, sa, groups, stale=session)
                status, headers, data = self._forward(session, body)
        except Denied as e:
            LOG.warning("call refused: %s", e)
            return self._plain(403, "Access denied.")
        except (Upstream, OSError) as e:
            LOG.error("call of %s failed: %s", email, e)
            return self._plain(502, "Metabase is not reachable or not set up for workloads.")
        self.send_response(status)
        for key, value in headers:
            if key.lower() not in HOP and key.lower() != "set-cookie":
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        return None

    def _forward(self, session, body):
        target = urllib.parse.urlsplit(self.cfg.metabase_url)
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=QUERY_TIMEOUT)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP}
        headers["X-Metabase-Session"] = session
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            conn.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle  # noqa: N815


def server(cfg):
    handler = type("BoundHandler", (Handler,), {"cfg": cfg, "sessions": Sessions(cfg)})
    return http.server.ThreadingHTTPServer(("127.0.0.1", cfg.port), handler)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    httpd = server(Config())
    LOG.info("listening on 127.0.0.1:%d", httpd.server_address[1])
    httpd.serve_forever()


if __name__ == "__main__":
    main()

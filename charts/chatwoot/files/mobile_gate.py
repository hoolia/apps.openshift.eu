"""The Chatwoot mobile apps' way in, next to the single sign-on gate.

The apps cannot pass oauth2-proxy: they check the installation with GET /api, sign in on
/auth/sign_in and then send Chatwoot's own session headers (access-token, client, uid).
This proxy has its own host and Route and passes those requests alone, straight to
Chatwoot, which checks the session itself:

- GET /api: the version check that names the installation valid;
- POST /auth/sign_in with exactly an email and a one-time sso_auth_token, the token the
  login bridge hands to the app after a single sign-on login. A password, an MFA code or
  any other field is refused: password login stays closed;
- /api/v1/ and /api/v2/, GET /auth/validate_token and DELETE /auth/sign_out with all
  three session headers; without them 401;
- GET /cable as a WebSocket, the live updates, which Chatwoot authenticates per
  subscription.

Everything else, the dashboard included, is 404. Authorization, api_access_token,
cookies and user headers a client sent never reach Chatwoot: an API token works on the
gate's host only, behind single sign-on.

Standard library only. Configuration from the environment:
  UPSTREAM_HOST, UPSTREAM_PORT  Chatwoot web, default chatwoot-web:3000
  LISTEN_HOST, LISTEN_PORT      default 0.0.0.0:8085
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import select
import socket
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "chatwoot-web")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "3000"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8085"))
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "120"))
CHUNK = 64 * 1024
# a sign-in body is an email and a token; anything larger is not one
MAX_SIGN_IN = 4096
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
       "trailer", "transfer-encoding", "upgrade"}
# never forwarded: another credential than the Chatwoot session, and identity headers
DROP = {"authorization", "api_access_token", "api-access-token", "cookie",
        "x-forwarded-email", "x-forwarded-user", "x-forwarded-groups",
        "x-forwarded-preferred-username", "x-forwarded-access-token", "x-auth-request-email",
        "x-auth-request-user", "x-auth-request-groups", "x-auth-request-preferred-username"}
SESSION = ("access-token", "client", "uid")
SESSION_PATH = re.compile(r"^/api/v[12]/[^?#]*$")
TOKEN = re.compile(r"^[0-9a-f]{64}$")


def session(headers) -> bool:
    """All three Chatwoot session headers, each once and not empty."""
    for name in SESSION:
        values = headers.get_all(name) or []
        if len(values) != 1 or not values[0].strip():
            return False
    return True


def sign_in_fields(content_type: str, body: bytes) -> dict | None:
    """The fields of a sign-in body, or None when it is not a JSON or form object."""
    kind = content_type.split(";", 1)[0].strip().lower()
    try:
        if kind == "application/json":
            data = json.loads(body.decode("utf-8"))
            return data if isinstance(data, dict) else None
        if kind == "application/x-www-form-urlencoded":
            pairs = urllib.parse.parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
            keys = [k for k, _ in pairs]
            return dict(pairs) if len(keys) == len(set(keys)) else None
    except (UnicodeDecodeError, ValueError):
        return None
    return None


def token_sign_in(fields: dict | None) -> bool:
    """Exactly an email and a one-time login token: no password, no MFA, nothing else."""
    if not fields or set(fields) != {"email", "sso_auth_token"}:
        return False
    email, token = fields["email"], fields["sso_auth_token"]
    return (isinstance(email, str) and 3 <= len(email) <= 254 and "@" in email
            and isinstance(token, str) and bool(TOKEN.match(token)))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "chatwoot-mobile-gate"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002 - stdlib signature
        # the query may hold tokens: the path only
        if len(args) >= 2:
            logging.info("%s %s %s", self.command, urllib.parse.urlsplit(self.path).path, args[1])

    def _answer(self, status: int, message: str) -> None:
        body = json.dumps({"error": message}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if "\\" in self.path or "/../" in path or path.endswith("/.."):
            return self._answer(404, "not found")
        method = self.command
        if path == "/healthz" and method == "GET":
            return self._answer(200, "ok")
        if path == "/api" and method in ("GET", "HEAD"):
            return self._forward()
        if path == "/auth/sign_in" and method == "POST":
            return self._sign_in()
        if path == "/cable" and method == "GET":
            if self.headers.get("Upgrade", "").lower() != "websocket":
                return self._answer(400, "websocket only")
            return self._tunnel()
        if ((path == "/auth/validate_token" and method == "GET")
                or (path == "/auth/sign_out" and method == "DELETE")
                or SESSION_PATH.match(path)):
            if not session(self.headers):
                return self._answer(401, "sign in first")
            return self._forward()
        return self._answer(404, "not found")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _route

    def _headers(self) -> dict[str, str]:
        return {k: v for k, v in self.headers.items() if k.lower() not in HOP | DROP}

    def _sign_in(self) -> None:
        if self.headers.get("Transfer-Encoding"):
            return self._answer(411, "length required")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return self._answer(400, "bad length")
        if length <= 0 or length > MAX_SIGN_IN:
            return self._answer(403, "sign in with single sign-on")
        body = self.rfile.read(length)
        if not token_sign_in(sign_in_fields(self.headers.get("Content-Type", ""), body)):
            logging.info("sign-in refused: not a single sign-on token")
            return self._answer(403, "sign in with single sign-on")
        return self._forward(body)

    def _forward(self, body: bytes | None = None) -> None:
        headers = self._headers()
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=TIMEOUT)
        try:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                if body is not None and name.lower() == "content-length":
                    continue
                conn.putheader(name, value)
            chunked = False
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            else:
                length = self.headers.get("Content-Length")
                chunked = length is None and self.headers.get("Transfer-Encoding", "").lower() == "chunked"
                if chunked:
                    conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            if body is not None:
                conn.send(body)
            elif chunked:
                self._relay_chunked(conn)
            elif self.headers.get("Content-Length"):
                remaining = int(self.headers["Content-Length"])
                while remaining > 0:
                    data = self.rfile.read(min(CHUNK, remaining))
                    if not data:
                        break
                    conn.send(data)
                    remaining -= len(data)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for name, value in resp.getheaders():
                # the app keeps no cookie of this host
                if name.lower() not in HOP and name.lower() != "set-cookie":
                    self.send_header(name, value)
            if resp.getheader("Content-Length") is None:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command != "HEAD":
                while True:
                    data = resp.read(CHUNK)
                    if not data:
                        break
                    self.wfile.write(data)
        except (OSError, ValueError, http.client.HTTPException) as err:
            logging.error("upstream failed: %s", type(err).__name__)
            try:
                self._answer(502, "upstream failure")
            except OSError:
                pass
        finally:
            conn.close()

    def _relay_chunked(self, conn: http.client.HTTPConnection) -> None:
        while True:
            size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
            if size == 0:
                self.rfile.readline()
                conn.send(b"0\r\n\r\n")
                return
            data = self.rfile.read(size)
            self.rfile.readline()
            conn.send(b"%x\r\n%s\r\n" % (len(data), data))

    def _tunnel(self) -> None:
        """A WebSocket to Chatwoot's Action Cable: the handshake, then bytes both ways."""
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in DROP and k.lower() not in ("content-length", "transfer-encoding")}
        try:
            upstream = socket.create_connection((UPSTREAM_HOST, UPSTREAM_PORT), timeout=TIMEOUT)
        except OSError as err:
            logging.error("upstream failed: %s", type(err).__name__)
            return self._answer(502, "upstream failure")
        try:
            head = "GET %s HTTP/1.1\r\n" % self.path
            head += "".join("%s: %s\r\n" % (k, v) for k, v in headers.items()) + "\r\n"
            upstream.sendall(head.encode("latin-1"))
            self.close_connection = True
            client = self.connection
            # bytes the client sent after its headers may sit in rfile's buffer already;
            # non-blocking, a peek returns them without waiting for more
            client.setblocking(False)
            try:
                pending = self.rfile.peek(CHUNK)
                if pending:
                    upstream.sendall(self.rfile.read1(len(pending)))
            finally:
                client.setblocking(True)
            client.settimeout(None)
            upstream.settimeout(None)
            sockets = [client, upstream]
            while True:
                readable, _, broken = select.select(sockets, [], sockets, 300)
                if broken or not readable:
                    return None
                for src in readable:
                    data = src.recv(CHUNK)
                    if not data:
                        return None
                    (upstream if src is client else client).sendall(data)
        except OSError:
            return None
        finally:
            upstream.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # noqa: ANN001 - stdlib signature
        # the router closes idle keep-alive connections: no traceback for a closed client
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    server = Server((LISTEN_HOST, LISTEN_PORT), Handler)
    logging.info("mobile gate on %s:%d", LISTEN_HOST, LISTEN_PORT)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

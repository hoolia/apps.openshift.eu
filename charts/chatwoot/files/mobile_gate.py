"""The Chatwoot mobile apps' way in, next to the single sign-on gate.

The apps cannot pass oauth2-proxy: they check the installation with GET /api, sign in on
/auth/sign_in and then send Chatwoot's own session headers (access-token, client, uid).
This proxy has its own host and Route and passes those requests alone, straight to
Chatwoot, which checks the session itself:

- GET /api: the version check that names the installation valid;
- POST /auth/sign_in with exactly an email and a one-time sso_auth_token, the token the
  login bridge hands to the app after a single sign-on login. The proxy sends Chatwoot a
  body it builds itself, on the bare path, without the client's headers: a password, an
  MFA code or any other field never arrives, in the body, the query or a header. Password
  login stays closed;
- /api/v1/ and /api/v2/ with all three session headers, GET /auth/validate_token and
  DELETE /auth/sign_out likewise; without them 401;
- GET /cable as a WebSocket, the live updates, which Chatwoot authenticates per
  subscription. Bytes pass both ways only after Chatwoot switched protocols.

With SSO_URL set, GET /app/login/sso?target=mobile, the app's own "Login via SSO" button,
is a redirect to SSO_URL: the login bridge behind single sign-on, which sends the app its
one-time token. The app shows that button only for a host name that contains
app.chatwoot.com. With UPSTREAM_HOST_HEADER set, Chatwoot sees that host name instead of
the client's.

Everything else, the dashboard included, is 404. Only listed headers reach Chatwoot:
never Authorization, api_access_token, cookies or user headers. A request target that is
not one plain path (encoded dots or slashes, double slashes, dot segments, absolute form)
and a body with an ambiguous length are refused.

Standard library only. Configuration from the environment:
  UPSTREAM_HOST, UPSTREAM_PORT  Chatwoot web, default chatwoot-web:3000
  LISTEN_HOST, LISTEN_PORT      default 0.0.0.0:8085
  MAX_CONNECTIONS               open client connections at most, default 1000
  MAX_TUNNELS_PER_CLIENT        open live-update connections of one client address
                                (the router's last X-Forwarded-For hop), default 20
  SSO_URL                       https URL of the bridge's app login; empty: no SSO button
  UPSTREAM_HOST_HEADER          Host and X-Forwarded-Host sent to Chatwoot; empty: the client's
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
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "chatwoot-web")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "3000"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8085"))
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", "1000"))
MAX_TUNNELS_PER_CLIENT = int(os.environ.get("MAX_TUNNELS_PER_CLIENT", "20"))
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "120"))
SSO_URL = os.environ.get("SSO_URL", "").strip()
UPSTREAM_HOST_HEADER = os.environ.get("UPSTREAM_HOST_HEADER", "").strip()
CLIENT_TIMEOUT = 60
# an idle live-update connection is closed after this; the app reconnects
TUNNEL_IDLE = 600
CHUNK = 64 * 1024
# a sign-in body is an email and a token; anything larger is not one
MAX_SIGN_IN = 4096
# a body with a length streams through, up to Chatwoot's attachment limit and some room
MAX_BODY = 48 * 1024 * 1024
# a chunked body is collected in memory before it is sent: smaller
MAX_CHUNKED = 16 * 1024 * 1024
# a DELETE carries at most a small JSON body (the push device to remove)
MAX_DELETE = 64 * 1024
# the only client headers Chatwoot gets
PASS = {"host", "user-agent", "accept", "accept-language", "content-type",
        "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-forwarded-port",
        "forwarded", "x-request-id"}
SESSION = ("access-token", "client", "uid")
WEBSOCKET = {"origin", "sec-websocket-key", "sec-websocket-version", "sec-websocket-protocol",
             "sec-websocket-extensions"}
# response headers that belong to this hop, and the cookies the app does not keep
RESPONSE_DROP = {"connection", "keep-alive", "proxy-authenticate", "trailer", "transfer-encoding",
                 "upgrade", "content-length", "set-cookie"}
SESSION_PATH = re.compile(r"/api/v[12]/[A-Za-z0-9._~!$&'()*+,;=:@/%-]*")
TOKEN = re.compile(r"[0-9a-f]{64}")
EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                   r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
ENCODED = re.compile(r"%(2e|2f|5c|00)", re.IGNORECASE)
HEX = re.compile(rb"[0-9a-fA-F]{1,8}")


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def target(raw: str) -> tuple[str, str]:
    """(path, query) of a plain origin-form request target; Refused otherwise."""
    if not raw.startswith("/") or raw.startswith("//") or "#" in raw or "\\" in raw:
        raise Refused(404, "not found")
    path, _, query = raw.partition("?")
    if "//" in path or ENCODED.search(path):
        raise Refused(404, "not found")
    if any(seg in (".", "..") for seg in path.split("/")):
        raise Refused(404, "not found")
    return path, query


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
        text = body.decode("utf-8")
        if kind == "application/json":
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        if kind == "application/x-www-form-urlencoded":
            if ";" in text:
                return None
            pairs = urllib.parse.parse_qsl(text, keep_blank_values=True, strict_parsing=True)
            keys = [k for k, _ in pairs]
            return dict(pairs) if len(keys) == len(set(keys)) else None
    except (UnicodeDecodeError, ValueError):
        return None
    return None


def token_sign_in(fields: dict | None) -> dict | None:
    """Exactly an email and a one-time login token: the body to send, else None."""
    if not fields or set(fields) != {"email", "sso_auth_token"}:
        return None
    email, token = fields["email"], fields["sso_auth_token"]
    if not (isinstance(email, str) and len(email) <= 254 and EMAIL.fullmatch(email)):
        return None
    if not (isinstance(token, str) and TOKEN.fullmatch(token)):
        return None
    return {"email": email, "sso_auth_token": token}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "chatwoot-mobile-gate"
    sys_version = ""
    timeout = CLIENT_TIMEOUT

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002 - stdlib signature
        # the query may hold tokens: the path only
        if len(args) >= 2:
            logging.info("%s %s %s", self.command, urllib.parse.urlsplit(self.path).path, args[1])

    def _answer(self, status: int, message: str, close: bool = False) -> None:
        body = json.dumps({"error": message}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> None:
        try:
            path, query = target(self.path)
            self._length_rules()
            method = self.command
            if path == "/healthz" and method == "GET" and not query:
                return self._answer(200, "ok")
            if path == "/api" and method in ("GET", "HEAD"):
                return self._forward(path, query)
            if path == "/app/login/sso" and method == "GET" and SSO_URL and query == "target=mobile":
                return self._redirect(SSO_URL)
            if path == "/auth/sign_in" and method == "POST":
                return self._sign_in(query)
            if path == "/cable" and method == "GET":
                return self._tunnel(path, query)
            if (path, method) in (("/auth/validate_token", "GET"), ("/auth/sign_out", "DELETE")):
                if query:
                    raise Refused(404, "not found")
                return self._session(path, query)
            if SESSION_PATH.fullmatch(path):
                return self._session(path, query)
            raise Refused(404, "not found")
        except Refused as e:
            # a refused body may still be on the wire: never read the next request from it
            return self._answer(e.status, str(e), close=True)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _route

    def _length_rules(self) -> None:
        lengths = self.headers.get_all("Content-Length") or []
        codings = self.headers.get_all("Transfer-Encoding") or []
        if len(lengths) > 1 or (lengths and codings) or len(codings) > 1:
            raise Refused(400, "ambiguous body length")
        if codings and codings[0].strip().lower() != "chunked":
            raise Refused(400, "unsupported transfer coding")
        if lengths and not lengths[0].strip().isdigit():
            raise Refused(400, "bad length")

    def _redirect(self, location: str) -> None:
        if self.headers.get("Content-Length", "0").strip() not in ("", "0") or self.headers.get("Transfer-Encoding"):
            raise Refused(400, "no body")
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

    def _headers(self, extra: tuple[str, ...] = ()) -> list[tuple[str, str]]:
        allowed = PASS | set(extra)
        headers = [(k, v) for k, v in self.headers.items() if k.lower() in allowed]
        if UPSTREAM_HOST_HEADER:
            headers = [(k, v) for k, v in headers if k.lower() not in ("host", "x-forwarded-host")]
            headers += [("Host", UPSTREAM_HOST_HEADER), ("X-Forwarded-Host", UPSTREAM_HOST_HEADER)]
        return headers

    def _body(self) -> tuple[bytes | None, int]:
        """(chunked body, 0) or (None, length to stream); checked before anything is read."""
        length = self.headers.get("Content-Length")
        chunked = bool(self.headers.get("Transfer-Encoding"))
        size = int(length) if length is not None else 0
        if self.command in ("GET", "HEAD"):
            if size or chunked:
                raise Refused(400, "no body on %s" % self.command)
            return b"", 0
        limit = MAX_DELETE if self.command == "DELETE" else MAX_BODY
        if size > limit:
            raise Refused(413, "body too large")
        if chunked:
            return self._read_chunked(min(limit, MAX_CHUNKED)), 0
        return None, size

    def _read_chunked(self, limit: int) -> bytes:
        data = bytearray()
        while True:
            line = self.rfile.readline(1024).split(b";", 1)[0].strip()
            if not HEX.fullmatch(line):
                raise Refused(400, "bad chunk")
            size = int(line, 16)
            if size == 0:
                # trailers, up to the empty line
                while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                    pass
                return bytes(data)
            if len(data) + size > limit:
                raise Refused(413, "body too large")
            data += self.rfile.read(size)
            if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise Refused(400, "bad chunk")

    def _sign_in(self, query: str) -> None:
        if query:
            raise Refused(403, "sign in with single sign-on")
        if self.headers.get("Transfer-Encoding"):
            raise Refused(411, "length required")
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_SIGN_IN:
            raise Refused(403, "sign in with single sign-on")
        body = token_sign_in(sign_in_fields(self.headers.get("Content-Type", ""), self.rfile.read(length)))
        if body is None:
            logging.info("sign-in refused: not a single sign-on token")
            raise Refused(403, "sign in with single sign-on")
        headers = [(k, v) for k, v in self._headers() if k.lower() != "content-type"]
        headers.append(("Content-Type", "application/json"))
        return self._send("/auth/sign_in", "", headers, json.dumps(body).encode())

    def _session(self, path: str, query: str) -> None:
        if not session(self.headers):
            raise Refused(401, "sign in first")
        return self._send(path, query, self._headers(SESSION), *self._body())

    def _forward(self, path: str, query: str) -> None:
        return self._send(path, query, self._headers(), *self._body())

    def _send(self, path: str, query: str, headers: list[tuple[str, str]], body: bytes | None,
              stream: int = 0) -> None:
        """One request to Chatwoot: body in memory, or stream bytes read from the client."""
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=TIMEOUT)
        started = False
        try:
            conn.putrequest(self.command, path + ("?" + query if query else ""),
                            skip_host=True, skip_accept_encoding=True)
            for name, value in headers:
                conn.putheader(name, value)
            size = stream if body is None else len(body)
            if size or self.command in ("POST", "PUT", "PATCH"):
                conn.putheader("Content-Length", str(size))
            conn.endheaders(body or None)
            remaining = stream if body is None else 0
            while remaining > 0:
                data = self.rfile.read(min(CHUNK, remaining))
                if not data:
                    raise ConnectionError("client body ended early")
                conn.send(data)
                remaining -= len(data)
            resp = conn.getresponse()
            started = True
            self.send_response(resp.status, resp.reason)
            for name, value in resp.getheaders():
                if name.lower() not in RESPONSE_DROP:
                    self.send_header(name, value)
            length = resp.getheader("Content-Length")
            if length is not None and length.isdigit():
                self.send_header("Content-Length", length)
            else:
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
            self.close_connection = True
            if not started:
                try:
                    self._answer(502, "upstream failure", close=True)
                except OSError:
                    pass
        finally:
            conn.close()

    def _tunnel(self, path: str, query: str) -> None:
        """A WebSocket to Chatwoot's Action Cable: bytes pass only after Chatwoot switched."""
        connection = {t.strip().lower() for t in (self.headers.get("Connection") or "").split(",")}
        if (self.headers.get("Upgrade", "").strip().lower() != "websocket" or "upgrade" not in connection
                or not self.headers.get("Sec-WebSocket-Key")
                or self.headers.get("Sec-WebSocket-Version", "").strip() != "13"):
            raise Refused(400, "websocket only")
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            raise Refused(400, "websocket only")
        # the router appends the client's address as the last hop
        client_key = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[-1].strip()
        if not self.server.tunnel_open(client_key):
            raise Refused(429, "too many live connections")
        try:
            return self._pipe(path, query)
        finally:
            self.server.tunnel_closed(client_key)

    def _pipe(self, path: str, query: str) -> None:
        try:
            upstream = socket.create_connection((UPSTREAM_HOST, UPSTREAM_PORT), timeout=TIMEOUT)
        except OSError as err:
            logging.error("upstream failed: %s", type(err).__name__)
            return self._answer(502, "upstream failure", close=True)
        self.close_connection = True
        try:
            lines = ["GET %s HTTP/1.1" % (path + ("?" + query if query else ""))]
            lines += ["%s: %s" % (k, v) for k, v in self._headers(tuple(WEBSOCKET))]
            lines += ["Connection: Upgrade", "Upgrade: websocket", "", ""]
            upstream.sendall("\r\n".join(lines).encode("latin-1"))
            head = b""
            while b"\r\n\r\n" not in head:
                data = upstream.recv(4096)
                if not data or len(head) > 16384:
                    return None
                head += data
            head, rest = head.split(b"\r\n\r\n", 1)
            status = head.split(b"\r\n", 1)[0]
            fields = {k.strip().lower(): v.strip().lower() for k, _, v in
                      (line.decode("latin-1").partition(":") for line in head.split(b"\r\n")[1:])}
            if not status.startswith(b"HTTP/1.1 101") or fields.get("upgrade") != "websocket":
                # refused: answer once and close both ends, no pipe to Chatwoot
                self.wfile.write(status + b"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                return None
            self.wfile.write(head + b"\r\n\r\n" + rest)
            self.wfile.flush()
            client = self.connection
            client.setblocking(False)
            try:
                # bytes the client sent after its headers sit in rfile's buffer
                early = self.rfile.peek(CHUNK)
                if early:
                    upstream.sendall(self.rfile.read1(len(early)))
            except (BlockingIOError, TypeError):
                pass
            finally:
                client.setblocking(True)
            client.settimeout(None)
            upstream.settimeout(None)
            sockets = [client, upstream]
            while True:
                readable, _, broken = select.select(sockets, [], sockets, TUNNEL_IDLE)
                if broken or not readable:
                    return None
                for src in readable:
                    data = src.recv(CHUNK)
                    if not data:
                        return None
                    dst = upstream if src is client else client
                    dst.settimeout(CLIENT_TIMEOUT)
                    dst.sendall(data)
                    dst.settimeout(None)
        except OSError:
            return None
        finally:
            upstream.close()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._tunnels: dict[str, int] = {}
        self._tunnel_lock = threading.Lock()

    def tunnel_open(self, key: str) -> bool:
        with self._tunnel_lock:
            if self._tunnels.get(key, 0) >= MAX_TUNNELS_PER_CLIENT:
                return False
            self._tunnels[key] = self._tunnels.get(key, 0) + 1
            return True

    def tunnel_closed(self, key: str) -> None:
        with self._tunnel_lock:
            left = self._tunnels.get(key, 1) - 1
            if left > 0:
                self._tunnels[key] = left
            else:
                self._tunnels.pop(key, None)

    def process_request(self, request, client_address) -> None:  # noqa: ANN001
        if not self._slots.acquire(blocking=False):
            logging.warning("connection refused: %d open", MAX_CONNECTIONS)
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:  # noqa: ANN001
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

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

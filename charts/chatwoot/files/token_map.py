"""Chatwoot API access for workloads admitted by their single sign-on token.

oauth2-proxy verifies the caller's token (--skip-jwt-bearer-tokens) and sends /api/ here,
on 127.0.0.1 in the gate pod, with the token's preferred_username (a workload's Keycloak
clientId, unique per client) in X-Forwarded-Preferred-Username. A request that carries
Authorization is a workload: its clientId must have a Chatwoot access token in the token
map, which this proxy sets as api_access_token after removing Authorization.
Any api_access_token the client sent is removed first, so a workload holds only its
single sign-on identity. A request without Authorization is a staff member's browser
session and passes unchanged, minus api_access_token.

The token map is a JSON object {"<clientId>": "<api_access_token>"} in TOKEN_MAP_FILE,
read again when the file changes, so a rotated Secret applies without a restart.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "chatwoot-web")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "3000"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8084"))
TOKEN_MAP_FILE = os.environ.get("TOKEN_MAP_FILE", "/etc/chatwoot-token-map/tokens.json")
TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "330"))
CHUNK = 64 * 1024
# never forwarded: hop-by-hop headers, and the caller's own credentials
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
       "trailer", "transfer-encoding", "upgrade"}
DROP = {"authorization", "api_access_token", "api-access-token"}


class TokenMap:
    """The clientId to token map, reloaded when the file's mtime or size changes."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._stamp: tuple[float, int] | None = None
        self._tokens: dict[str, str] = {}
        self._lock = threading.Lock()

    def get(self, client_id: str) -> str | None:
        with self._lock:
            self._reload()
            return self._tokens.get(client_id.strip().lower())

    def _reload(self) -> None:
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            self._stamp, self._tokens = None, {}
            return
        stamp = (st.st_mtime, st.st_size)
        if stamp == self._stamp:
            return
        try:
            with open(self._path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as err:
            # keep the last good map: a broken file never opens or closes access
            logging.error("token map unreadable: %s", type(err).__name__)
            return
        if not isinstance(raw, dict):
            logging.error("token map is not a JSON object")
            return
        self._tokens = {str(k).strip().lower(): str(v).strip() for k, v in raw.items()
                        if isinstance(v, str) and v.strip()}
        self._stamp = stamp
        logging.info("token map loaded: %d clients", len(self._tokens))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "chatwoot-token-map"
    sys_version = ""
    tokens: TokenMap

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002 - stdlib signature
        logging.info("%s", fmt % args)

    def _refuse(self, status: int, message: str) -> None:
        body = json.dumps({"error": message}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self) -> None:
        if self.path == "/healthz":
            self._refuse(200, "ok")
            return
        if not self.path.startswith("/api/"):
            self._refuse(404, "not found")
            return
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP | DROP}
        if self.headers.get("Authorization"):
            client_id = (self.headers.get("X-Forwarded-Preferred-Username") or "").strip().lower()
            token = self.tokens.get(client_id) if client_id else None
            if not token:
                logging.info("refused: no Chatwoot token for the caller's client")
                self._refuse(403, "no Chatwoot access for this identity")
                return
            headers["api_access_token"] = token
        length = self.headers.get("Content-Length")
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=TIMEOUT)
        try:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                conn.putheader(name, value)
            chunked = length is None and self.headers.get("Transfer-Encoding", "").lower() == "chunked"
            if chunked:
                conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            if length:
                remaining = int(length)
                while remaining > 0:
                    data = self.rfile.read(min(CHUNK, remaining))
                    if not data:
                        break
                    conn.send(data)
                    remaining -= len(data)
            elif chunked:
                self._relay_chunked(conn)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for name, value in resp.getheaders():
                if name.lower() not in HOP:
                    self.send_header(name, value)
            body_length = resp.getheader("Content-Length")
            if body_length is None:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            while True:
                data = resp.read(CHUNK)
                if not data:
                    break
                self.wfile.write(data)
        except (OSError, http.client.HTTPException) as err:
            logging.error("upstream failed: %s", type(err).__name__)
            try:
                self._refuse(502, "upstream failure")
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

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _proxy


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(levelname)s %(message)s", stream=sys.stderr)
    Handler.tokens = TokenMap(TOKEN_MAP_FILE)
    Handler.tokens.get("")
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    server.daemon_threads = True
    logging.info("token map proxy on %s:%d", LISTEN_HOST, LISTEN_PORT)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

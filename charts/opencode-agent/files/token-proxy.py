#!/usr/bin/env python3
"""Forward every request to the gateway with this pod's ServiceAccount token.

OpenCode talks to 127.0.0.1:PORT for models (/v1) and A2A calls (/a2a/...).
The proxy reads the projected ServiceAccount token on every request, so the
kubelet's renewal is picked up without a restart, and replaces any incoming
Authorization header with it. Response bodies are relayed as they arrive so
model streams (SSE) stay live.

With AGENT_TOKEN_URL set, requests under AGENT_TOKEN_PATHS (default /mcp)
carry the agent's own agent token instead: a client_credentials grant
authenticated with a second projected ServiceAccount token whose audience
is the realm (federated client authentication), kept until shortly before
it expires. With AGENT_TOKEN_VIA_URL set as well, that first grant goes to the
tenant's own realm, and its token is the client assertion at AGENT_TOKEN_URL:
the agent's identity lives in the tenant realm, which the shared realm federates.

With MCP_UPSTREAM set, requests under /mcp go to that gateway instead of UPSTREAM,
with the projected token of MCP_TOKEN_FILE (audience: that gateway, required with it, so
a token for UPSTREAM never reaches another host); the agent token, when set, still takes
its place. An agent whose
models come from its own gateway thus reaches the platform's MCP servers like any other.

With TARGETS_FILE set as well, a request to /_target/<id>[/<path>] goes to the URL that
the file (a JSON object, id to URL, written by the agent's MCP sync) names for <id>, with
the agent token. The proxy reads the file again when it changes and forwards to no other
address: an unknown id gets 403. A target is https with the system trust store, or plain
http to a Service of the cluster.

A model call (/v1/...) the gateway refuses with 429 or 402 for a limit that does not clear
within minutes (a budget, or a token or request limit that resets every LIMIT_FAIL_FAST_SECONDS
or longer, such as a daily one) is answered with "x-should-retry: false": the client fails
the call at once instead of retrying. For LIMIT_HOLD_SECONDS after that, or the gateway's
Retry-After when longer, model calls are refused here with the gateway's answer and never
reach it. Any other 429 passes unchanged, Retry-After included: the client backs off.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import math
import re
import logging
import os
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_TOKEN_FILE = "/var/run/secrets/api-token/token"
DEFAULT_ASSERTION_FILE = "/var/run/secrets/agent-token/token"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# renew this many seconds before the agent token expires
RENEW_MARGIN = 15
UPSTREAM_TIMEOUT = 600
CHUNK_SIZE = 8192
MODEL_PREFIX = "/v1/"
LIMIT_STATUSES = frozenset({402, 429})
# an error answer is small; more is not read
LIMIT_BODY_MAX = 65536
HOP_BY_HOP = frozenset({
    "connection", "transfer-encoding", "keep-alive", "te", "trailer", "upgrade",
    "proxy-authenticate", "proxy-authorization", "proxy-connection",
})


class ConfigError(Exception):
    """Startup configuration is unusable."""


class TokenError(Exception):
    """The projected token file is missing, unreadable or empty."""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logging.warning("ignoring unparsable %s=%r, using %d", name, raw, default)
        return default


@dataclass(frozen=True)
class Settings:
    token_file: str
    upstream: str
    port: int
    agent_token_url: str = ""
    agent_token_assertion_file: str = DEFAULT_ASSERTION_FILE
    agent_token_paths: tuple[str, ...] = ("/mcp",)
    agent_token_via_url: str = ""
    targets_file: str = ""
    mcp_upstream: str = ""
    mcp_token_file: str = ""
    limit_fail_fast: int = 3600
    limit_hold: int = 300

    def validate(self) -> None:
        missing = [
            name
            for name, value in (("TOKEN_FILE", self.token_file), ("UPSTREAM", self.upstream))
            if not value
        ]
        if self.mcp_upstream and not self.mcp_token_file:
            missing.append("MCP_TOKEN_FILE (required with MCP_UPSTREAM)")
        if missing:
            raise ConfigError(f"{', '.join(missing)} unset")

    @staticmethod
    def from_env() -> Settings:
        paths = tuple(p.strip() for p in os.environ.get("AGENT_TOKEN_PATHS", "/mcp").split(",") if p.strip())
        return Settings(
            token_file=os.environ.get("TOKEN_FILE", DEFAULT_TOKEN_FILE).strip(),
            upstream=os.environ.get("UPSTREAM", "").strip().rstrip("/"),
            port=_env_int("PORT", 8099),
            agent_token_url=os.environ.get("AGENT_TOKEN_URL", "").strip(),
            agent_token_assertion_file=os.environ.get("AGENT_TOKEN_ASSERTION_FILE", DEFAULT_ASSERTION_FILE).strip(),
            agent_token_paths=paths,
            agent_token_via_url=os.environ.get("AGENT_TOKEN_VIA_URL", "").strip(),
            targets_file=os.environ.get("TARGETS_FILE", "").strip(),
            mcp_upstream=os.environ.get("MCP_UPSTREAM", "").strip().rstrip("/"),
            mcp_token_file=os.environ.get("MCP_TOKEN_FILE", "").strip(),
            limit_fail_fast=_env_int("LIMIT_FAIL_FAST_SECONDS", 3600),
            limit_hold=_env_int("LIMIT_HOLD_SECONDS", 300),
        )


def _connect(url: urllib.parse.SplitResult, timeout: float) -> http.client.HTTPConnection:
    port = url.port
    if url.scheme == "https":
        return http.client.HTTPSConnection(url.hostname, port, timeout=timeout)
    return http.client.HTTPConnection(url.hostname, port, timeout=timeout)


class TokenSource:
    """The projected ServiceAccount token, read from disk at each call."""

    def __init__(self, settings: Settings) -> None:
        self._path = settings.token_file

    def token(self) -> str:
        try:
            with open(self._path, encoding="utf-8") as handle:
                token = handle.read().strip()
        except (OSError, ValueError) as err:
            raise TokenError(f"token file unreadable: {type(err).__name__}") from err
        if not token:
            raise TokenError("token file is empty")
        return token


class AgentTokenSource:
    """The agent's agent token, from a federated client_credentials grant, cached."""

    def __init__(self, url: str, assertion: TokenSource | AgentTokenSource) -> None:
        self._url = url
        self._assertion = assertion
        self._lock = threading.Lock()
        self._token = ""
        self._expires = 0.0

    def token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            form = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "client_assertion_type": ASSERTION_TYPE,
                "client_assertion": self._assertion.token(),
            }).encode()
            request = urllib.request.Request(self._url, data=form, method="POST",
                                             headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with urllib.request.urlopen(request, timeout=30) as resp:
                    answer = json.loads(resp.read())
            except (OSError, ValueError) as err:
                raise TokenError(f"agent token request failed: {type(err).__name__}") from err
            token = answer.get("access_token") if isinstance(answer, dict) else None
            if not isinstance(token, str) or not token or any(c in token for c in "\r\n"):
                raise TokenError("token endpoint answered without a usable access token")
            lifetime = answer.get("expires_in")
            lifetime = lifetime if isinstance(lifetime, (int, float)) else 60
            self._token = token
            self._expires = time.monotonic() + max(lifetime - RENEW_MARGIN, 0)
            return token


def agent_token_source(settings: Settings) -> AgentTokenSource:
    """The agent token, through the tenant realm first when AGENT_TOKEN_VIA_URL is set."""
    assertion: TokenSource | AgentTokenSource = TokenSource(Settings(settings.agent_token_assertion_file, "", 0))
    if settings.agent_token_via_url:
        assertion = AgentTokenSource(settings.agent_token_via_url, assertion)
    return AgentTokenSource(settings.agent_token_url, assertion)


# Bifrost names the reset of a rate limit as "resets every 1d"; Go durations ("24h0m0s") parse too
DURATION_UNITS = {"ns": 1e-9, "us": 1e-6, "\u00b5s": 1e-6, "ms": 1e-3, "s": 1, "m": 60, "h": 3600,
                  "d": 86400, "w": 604800, "M": 2592000, "y": 31536000, "Y": 31536000}
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|\u00b5s|ms|s|m|h|d|w|M|y|Y)")
RESETS = re.compile(r"(?:token|request) limit exceeded[^)]*?resets every ([0-9A-Za-z.\u00b5]+)", re.I)
# Bifrost's budget refusal; a free-text "quota exceeded" is left out, providers also use it
# for per-minute limits
BUDGET = re.compile(r"budget (?:exceeded|exhausted)", re.I)
# error codes and types that name a spent budget or quota (OpenAI: insufficient_quota)
BUDGET_CODES = frozenset({"insufficient_quota", "budget_exceeded"})
DAILY = re.compile(r"\b(?:daily|per day)\b[^.]*\blimit\b|\blimit\b[^.]*\b(?:daily|per day)\b", re.I)


def duration_seconds(text: str) -> float | None:
    """Seconds of a duration such as 1d, 30m or 24h0m0s; None when it is not one."""
    if not text or "".join(m.group(0) for m in DURATION_PART.finditer(text)) != text:
        return None
    return sum(float(n) * DURATION_UNITS[u] for n, u in DURATION_PART.findall(text))


def retry_after_seconds(value: str | None) -> int | None:
    try:
        seconds = int((value or "").strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def limit_message(body: bytes) -> str:
    """The gateway's own words for a refusal, short and on one line."""
    text = body.decode("utf-8", "replace")
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    if isinstance(answer, dict):
        err = answer.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            text = err["message"]
        elif isinstance(err, str):
            text = err
        elif isinstance(answer.get("message"), str):
            text = answer["message"]
    return " ".join(text.split())[:300]


def error_codes(body: bytes) -> set[str]:
    """The code and type of an OpenAI-style error body, lower case."""
    try:
        err = json.loads(body.decode("utf-8", "replace")).get("error")
    except (ValueError, AttributeError):
        return set()
    if not isinstance(err, dict):
        return set()
    return {v.lower() for v in (err.get("code"), err.get("type")) if isinstance(v, str)}


def hard_limit(status: int, retry_after: int | None, body: bytes, fail_fast: int) -> str | None:
    """Why a refused model call will not succeed within minutes, or None for a short limit."""
    message = limit_message(body)
    if status == 402 or BUDGET.search(message) or DAILY.search(message) or error_codes(body) & BUDGET_CODES:
        return message or f"HTTP {status}"
    for reset in RESETS.findall(message):
        seconds = duration_seconds(reset)
        if seconds is not None and seconds >= fail_fast:
            return message
    if retry_after is not None and retry_after >= fail_fast:
        return message or f"HTTP {status}, retry after {retry_after}s"
    return None


class GatewayLimit:
    """A hard gateway limit, held for a while so that model calls stop reaching the gateway."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0
        self._status = 429
        self._body = b""

    def hit(self, status: int, body: bytes, hold: int) -> None:
        with self._lock:
            self._until = time.monotonic() + hold
            self._status = status
            self._body = body

    def refusal(self) -> tuple[int, bytes, int] | None:
        """(status, body, seconds left) while the limit is held."""
        with self._lock:
            left = self._until - time.monotonic()
            if left <= 0:
                return None
            return self._status, self._body, math.ceil(left)


MCP_PATH = "/mcp"
TARGET_PREFIX = "/_target/"
TARGET_ID = re.compile(r"^[a-z0-9.-]{1,253}$")


def target_allowed(url: str) -> bool:
    """https anywhere, or plain http to a Service of the cluster."""
    u = urllib.parse.urlsplit(url)
    if not u.hostname:
        return False
    if u.scheme == "https":
        return True
    return u.scheme == "http" and (u.hostname.endswith(".svc") or u.hostname.endswith(".svc.cluster.local"))


class Targets:
    """The targets file, id to URL, read again when its modification time changes."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._mtime = -1.0
        self._targets: dict[str, str] = {}

    def get(self, target: str) -> str | None:
        with self._lock:
            try:
                mtime = os.stat(self._path).st_mtime
            except OSError:
                return None
            if mtime != self._mtime:
                try:
                    with open(self._path, encoding="utf-8") as handle:
                        loaded = json.load(handle)
                except (OSError, ValueError):
                    loaded = {}
                self._targets = {k: v for k, v in loaded.items()
                                 if isinstance(k, str) and isinstance(v, str)} if isinstance(loaded, dict) else {}
                self._mtime = mtime
            return self._targets.get(target)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "token-proxy"
    sys_version = ""
    settings: Settings
    tokens: TokenSource
    agent_token: AgentTokenSource | None
    targets: Targets | None
    mcp_tokens: TokenSource | None = None
    limit: GatewayLimit

    def _mcp_path(self) -> bool:
        path = self.path.split("?", 1)[0]
        return bool(self.settings.mcp_upstream) and (path == MCP_PATH or path.startswith(MCP_PATH + "/"))

    def _source(self) -> TokenSource | AgentTokenSource:
        path = self.path.split("?", 1)[0]
        if self.agent_token and any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.settings.agent_token_paths):
            return self.agent_token
        return self.tokens

    def log_message(self, fmt: str, *args: Any) -> None:
        logging.info("%s", fmt % args)

    def _send(self, status: int, payload: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str) -> None:
        self._send(status, json.dumps({"error": message}).encode())

    def _read_body(self) -> bytes:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            body = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return body
                body += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _forward(self) -> None:
        if self.path == "/healthz":
            try:
                self.tokens.token()
            except TokenError as err:
                self._error(503, str(err))
                return
            self._send(200, b"ok", "text/plain")
            return
        body = self._read_body()
        upstream = urllib.parse.urlsplit(self.settings.upstream)
        path = self.path
        source: TokenSource | AgentTokenSource = self._source()
        if self._mcp_path():
            # the MCP gateway: its own token, unless the agent token applies
            upstream = urllib.parse.urlsplit(self.settings.mcp_upstream)
            if source is self.tokens:
                source = self.mcp_tokens
        if self.path.startswith(TARGET_PREFIX):
            # a registered target: only with the agent token, only to its own URL
            rest = self.path[len(TARGET_PREFIX):]
            target, _, tail = rest.partition("/")
            target, _, query = target.partition("?")
            url = self.targets.get(target) if (self.targets and self.agent_token and TARGET_ID.match(target)) else None
            if not url or not target_allowed(url):
                self._error(403, "unknown target")
                return
            upstream = urllib.parse.urlsplit(url)
            path = "/" + tail if tail else ""
            if query:
                path += "?" + query
            source = self.agent_token
        model_call = upstream.netloc == urllib.parse.urlsplit(self.settings.upstream).netloc and \
            not self._mcp_path() and not self.path.startswith(TARGET_PREFIX) and \
            self.path.startswith(MODEL_PREFIX)
        held = self.limit.refusal() if model_call else None
        if held:
            status, payload, left = held
            logging.warning("model call refused here: gateway limit held for %ds more", left)
            self._limit_answer(status, [("Content-Type", "application/json"), ("Retry-After", str(left))], payload)
            return
        try:
            token = source.token()
        except TokenError as err:
            logging.error("%s", err)
            self._error(502, str(err))
            return
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in HOP_BY_HOP | {"host", "authorization", "content-length"}
        }
        headers["Host"] = upstream.netloc
        headers["Authorization"] = f"Bearer {token}"
        if body or self.command in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))
        conn = _connect(upstream, UPSTREAM_TIMEOUT)
        try:
            target_path = (upstream.path.rstrip("/") + path) or "/"
            if upstream.query and "?" not in path:
                target_path += "?" + upstream.query
            conn.request(self.command, target_path, body=body or None, headers=headers)
            sock = conn.sock
            resp = conn.getresponse()
            if model_call and resp.status in LIMIT_STATUSES:
                self._refused(resp)
                return
            if resp.getheader("Content-Type", "").startswith("text/event-stream"):
                # an MCP or model stream may stay silent for long: keepalive, no read timeout
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock.settimeout(None)
            self._relay(resp)
        except (OSError, ValueError, http.client.HTTPException) as err:
            logging.error("upstream request failed: %s %s %s", type(err).__name__, self.command, self.path.split("?", 1)[0])
            if not self.wfile.closed and not getattr(self, "_started", False):
                self._error(502, "upstream unreachable")
            self.close_connection = True
        finally:
            conn.close()

    def _refused(self, resp: http.client.HTTPResponse) -> None:
        """A model call the gateway refused: fail fast on a hard limit, else pass it on."""
        body = resp.read(LIMIT_BODY_MAX)
        retry_after = retry_after_seconds(resp.getheader("Retry-After"))
        reason = hard_limit(resp.status, retry_after, body, self.settings.limit_fail_fast)
        headers = [(n, v) for n, v in resp.getheaders()
                   if n.lower() not in HOP_BY_HOP | {"content-length", "x-should-retry"}]
        if reason:
            hold = max(self.settings.limit_hold, retry_after or 0)
            self.limit.hit(resp.status, body, hold)
            logging.warning("gateway limit reached, model calls fail at once for %ds: %s", hold, reason)
            self._limit_answer(resp.status, headers, body)
            return
        logging.warning("gateway refused a model call with %d; the client backs off (Retry-After %s)",
                        resp.status, "none" if retry_after is None else retry_after)
        self._started = True
        self.send_response(resp.status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _limit_answer(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        """The refusal with x-should-retry: false, which OpenCode and the OpenAI SDKs obey."""
        self._started = True
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("x-should-retry", "false")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _relay(self, resp: http.client.HTTPResponse) -> None:
        self._started = True
        self.send_response(resp.status)
        has_length = False
        declared = 0
        for name, value in resp.getheaders():
            lowered = name.lower()
            if lowered in HOP_BY_HOP:
                continue
            if lowered == "content-length":
                has_length = True
                declared = int(value) if value.isdigit() else 0
            self.send_header(name, value)
        # 1xx, 204, 304 and HEAD responses have no body: no chunked framing (RFC 9112 6.3)
        bodyless = self.command == "HEAD" or resp.status < 200 or resp.status in (204, 304)
        chunked = not has_length and not bodyless and self.request_version == "HTTP/1.1"
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif not has_length and not bodyless:
            self.close_connection = True
        self.end_headers()
        if bodyless:
            return
        relayed = 0
        while True:
            data = resp.read1(CHUNK_SIZE)
            if not data:
                break
            relayed += len(data)
            if chunked:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            else:
                self.wfile.write(data)
            self.wfile.flush()
        # read1 returns b"" on a truncated Content-Length body without raising.
        if has_length and self.command != "HEAD" and relayed < declared:
            self.close_connection = True
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def handle_one_request(self) -> None:
        self._started = False
        super().handle_one_request()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _forward


def build_server(settings: Settings, port: int | None = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {
        "settings": settings,
        "tokens": TokenSource(settings),
        "agent_token": agent_token_source(settings) if settings.agent_token_url else None,
        "targets": Targets(settings.targets_file) if settings.targets_file else None,
        "mcp_tokens": TokenSource(dataclasses.replace(settings, token_file=settings.mcp_token_file))
        if settings.mcp_upstream else None,
        "limit": GatewayLimit(),
    })
    server = ThreadingHTTPServer(("127.0.0.1", settings.port if port is None else port), handler)
    server.daemon_threads = True
    return server


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    settings = Settings.from_env()
    try:
        settings.validate()
    except ConfigError as err:
        logging.error("%s", err)
        return 2
    server = build_server(settings)
    logging.info("token-proxy listening on 127.0.0.1:%d, upstream %s, mcp %s", settings.port, settings.upstream,
                 settings.mcp_upstream or settings.upstream)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

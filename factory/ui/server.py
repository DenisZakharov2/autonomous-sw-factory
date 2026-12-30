"""Read-only HTTP server for the dashboard: `ThreadingHTTPServer`, GET only.

One local operator, one page, no dependencies.  The server never accepts a
write, never reads `FACTORY_APPROVAL_KEY` and never leaves 127.0.0.1 unless the
operator asks for it with `--host`.  Static assets come from a closed
allowlist, and a request whose `Host` header is neither loopback nor the
bound host is refused, so a rebound DNS name cannot read the dashboard.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import socket
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .. import __version__
from ..errors import FactoryError
from . import data, export
from .data import (
    ARTIFACT_NAMES,
    TIMESERIES_BUCKETS,
    TIMESERIES_METRICS,
    RunNotFound,
    compare_artifact_data,
    compare_artifact_revision,
    compare_revision,
    compare_runs,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8420

# /events/stream: how often the journal file is polled for appends, and how
# often a `: ping` comment is sent so a dead client surfaces as a write error
# instead of a thread that lives forever.
SSE_POLL_INTERVAL_S = 0.25
SSE_HEARTBEAT_INTERVAL_S = 15.0
# A client that stops reading must not pin a handler thread forever; the
# heartbeat writes every 15 s, so a stalled socket times out within 30 s.
SSE_SOCKET_TIMEOUT_S = 30.0

# Each SSE connection keeps a handler thread and a file descriptor for as
# long as the tab is open; without a cap a client could exhaust both.
SSE_MAX_CONNECTIONS = 16

# Plain HTTP requests get a bounded socket read timeout and a global
# connection cap, so a stalled or flooding client cannot pin threads/FDs.
REQUEST_TIMEOUT_S = 30.0
MAX_CONNECTIONS = 64

# A CSV export is bounded so a huge `limit` cannot trigger an OverflowError
# in slice indexing or build an unbounded response.
EXPORT_LIMIT_MAX = 1_000_000

# CSP template with nonce placeholder. The nonce is generated per-request.
CSP_TEMPLATE = (
    "default-src 'none'; "
    "script-src 'nonce-{nonce}'; "
    "style-src 'self'; "
    "img-src data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


# Static assets are a closed set: /static/ serves exactly these two files
# (`app.js`, `styles.css`), while `index.html` is served at `/`.  The filename
# comes from the URL, so anything outside the allowlist -- traversal segments,
# encoded dots, absolute paths, plain source filenames -- is a 404, never a
# file read.
STATIC_FILES = frozenset({"app.js", "styles.css"})
STATIC_CONTENT_TYPES = {
    "app.js": "application/javascript",
    "styles.css": "text/css",
}

# Host-header guard against DNS rebinding: only loopback names (plus the
# concrete host the server was bound to) may address the dashboard.  A
# wildcard bind adds nothing -- the operator who exposes the port still
# reaches it through a loopback name or an explicit --host.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})  # noqa: S104 -- compared, never bound


def page_bytes() -> bytes:
    return (resources.files("factory.ui") / "static" / "index.html").read_bytes()


def _static_dir() -> Path:
    return Path(str(resources.files("factory.ui") / "static"))


def _static_path(filename: str) -> Path | None:
    """Resolved path of an allowlisted static file, or None.

    The allowlist is the primary guard; the resolve/containment check is
    defense in depth so that even an allowlisted name that is a symlink
    cannot escape the static directory.
    """
    if filename not in STATIC_FILES:
        return None
    static_dir = _static_dir().resolve()
    resolved = (static_dir / filename).resolve()
    if not resolved.is_relative_to(static_dir) or not resolved.is_file():
        return None
    return resolved


def _normalize_hostname(hostname: str) -> str:
    normalized = hostname.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    return normalized.removesuffix(".")


def _valid_port(text: str) -> bool:
    return bool(text) and text.isascii() and text.isdigit() and 1 <= int(text) <= 65535


def _hostname_from_host_header(host_header: str) -> str | None:
    """The hostname of a Host header value, or None when it is malformed."""
    raw = host_header.strip()
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return None
        rest = raw[end + 1 :]
        if rest and (not rest.startswith(":") or not _valid_port(rest[1:])):
            return None
        return _normalize_hostname(raw[1:end]) or None
    if raw.count(":") == 1:
        host, port = raw.split(":", 1)
        if not _valid_port(port):
            return None
        raw = host
    # Zero colons: a plain hostname.  Two or more: an unbracketed IPv6
    # literal, which carries no port to strip.
    return _normalize_hostname(raw) or None


def _allowed_host(host_header: str | None, bound_host: str | None) -> bool:
    """Whether a Host header may address this dashboard.

    Every HTTP/1.1 request and every browser request carries a Host header;
    a missing one is refused fail-closed rather than treated as local.
    """
    if host_header is None or not host_header.strip():
        return False
    hostname = _hostname_from_host_header(host_header)
    if hostname is None:
        return False
    allowed = set(LOOPBACK_HOSTS)
    if bound_host is not None:
        bound = _normalize_hostname(bound_host)
        if bound not in WILDCARD_HOSTS:
            allowed.add(bound)
    return hostname in allowed


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "factory-ui"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(REQUEST_TIMEOUT_S)

    # -- plumbing ---------------------------------------------------------
    @property
    def runs_dir(self) -> str | None:
        return getattr(self.server, "runs_dir", None)

    @property
    def bound_host(self) -> str | None:
        bound = getattr(self.server, "bound_host", None)
        if bound is None:
            address = getattr(self.server, "server_address", None)
            bound = address[0] if address else None
        return bound

    def _host_allowed(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and _allowed_host(hosts[0], self.bound_host)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """A local dashboard polled every 2 s does not need an access log."""

    def _send(
        self,
        status: HTTPStatus,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
        etag: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not headers or "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if status is HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "GET")
        if etag:
            self.send_header("ETag", f'"{etag}"')
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload: dict[str, Any], etag: str | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, body, etag=etag)

    def _not_modified(self, etag: str) -> bool:
        offered = self.headers.get("If-None-Match", "")
        if not offered:
            return False
        tags = []
        for item in offered.split(","):
            tag = item.strip()
            if tag.startswith("W/"):
                tag = tag[2:].strip()
            tags.append(tag.strip('"'))
        return "*" in tags or etag in tags

    # -- routes -----------------------------------------------------------
    def do_GET(self) -> None: # noqa: C901,N802
        # DNS-rebinding guard first: it covers every route below, the SSE
        # stream included, before any run data is read.
        if not self._host_allowed():
            return self._json(HTTPStatus.FORBIDDEN, {"error": "host not allowed"})
        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query)
        if path in ("/", "/index.html"):
            return self._page()
        if path == "/health":
            return self._health()
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])
        if path == "/api/runs":
            return self._runs()
        if path == "/api/portfolio":
            return self._portfolio()
        if path == "/api/export/runs.csv":
            return self._export_runs()
        if path == "/api/compare":
            return self._compare(query)
        if path == "/api/compare/timeseries":
            return self._compare_timeseries(query)
        if path == "/api/compare/artifact":
            return self._compare_artifact(query)
        segments = [segment for segment in path.split("/") if segment]
        if len(segments) >= 3 and segments[0] == "api" and segments[1] == "runs":
            run_id = segments[2]
            if len(segments) == 3:
                return self._run(run_id, query)
            if len(segments) == 4 and segments[3] == "chain":
                return self._chain(run_id, query)
            if len(segments) == 4 and segments[3] == "timeseries":
                return self._timeseries(run_id, query)
            if len(segments) == 4 and segments[3] == "export.xlsx":
                return self._export_xlsx(run_id)
            if len(segments) == 5 and segments[3] == "export":
                return self._export_csv(run_id, segments[4], query)
            if len(segments) == 5 and segments[3] == "events" and segments[4] == "stream":
                return self._events_stream(run_id, query)
            if len(segments) == 5 and segments[3] == "events":
                return self._event(run_id, segments[4])
        self._json(HTTPStatus.NOT_FOUND, {"error": "not found", "path": path})
        return None

    def _write_refused(self) -> None:
        if not self._host_allowed():
            return self._json(HTTPStatus.FORBIDDEN, {"error": "host not allowed"})
        self._json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {"error": "the dashboard is read-only; use the factory CLI to change a run"},
        )
        return None

    do_POST = do_PUT = do_DELETE = do_PATCH = _write_refused

    # -- handlers ---------------------------------------------------------
    def _health(self) -> None:
        """Liveness probe: process up, package importable — no run data touched."""
        self._json(HTTPStatus.OK, {"status": "ok", "version": __version__})

    def _page(self) -> None:
        try:
            body = page_bytes()
        except (OSError, ModuleNotFoundError):  # a broken install, not a run
            self._send(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                b"dashboard page is missing from the package",
                content_type="text/plain; charset=utf-8",
            )
            return
        nonce = secrets.token_urlsafe(16)
        body = body.replace(b"{{NONCE}}", nonce.encode("ascii"))
        body = body.replace(b"{{VERSION}}", __version__.encode("ascii"))
        csp = CSP_TEMPLATE.format(nonce=nonce)
        self._send(
            HTTPStatus.OK,
            body,
            content_type="text/html; charset=utf-8",
            headers={"Content-Security-Policy": csp},
        )

    def _serve_static(self, filename: str) -> None:
        """Serve one allowlisted static file with content ETag; everything else is a 404."""
        try:
            path = _static_path(filename)
            content = path.read_bytes() if path is not None else None
        except (OSError, ModuleNotFoundError):
            content = None
        if content is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "static file not found"})
            return
        etag = hashlib.sha256(content).hexdigest()[:16]
        if self._not_modified(etag):
            self._not_modified_response(etag, "no-cache")
            return
        self._send(
            HTTPStatus.OK,
            content,
            content_type=f"{STATIC_CONTENT_TYPES[filename]}; charset=utf-8",
            etag=etag,
            headers={"Cache-Control": "no-cache"},
        )

    def _runs(self) -> None:
        try:
            payload = data.list_runs(self.runs_dir)
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "failed to load runs"}
            )
        etag = payload["revision"]
        if self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _portfolio(self) -> None:
        try:
            payload = data.portfolio_summary(self.runs_dir)
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "failed to load runs"}
            )
        etag = payload["revision"]
        if self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _run(self, run_id: str, query: dict[str, list[str]]) -> None:
        # Validate journal filter params first; unknown values -> 400.
        try:
            filters, limit = data.parse_journal_filters(run_id, self.runs_dir, query)
        except data.FilterError as exc:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": str(exc), "allowed": exc.allowed},
            )
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            # A broken state.json must surface as 500, not as a filter error.
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        # An unchanged run costs one small read and three stats, not a payload.
        try:
            etag = data.revision(run_id, self.runs_dir, filters=filters, limit=limit)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        try:
            payload = data.run_payload(run_id, self.runs_dir, filters=filters, limit=limit)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        etag = payload["revision"]
        if self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _event(self, run_id: str, seq_str: str) -> None:
        try:
            seq = int(seq_str)
            if seq < 1:
                raise ValueError
        except ValueError:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"seq must be a positive integer, got {seq_str!r}"},
            )
        try:
            event = data.event_by_seq(run_id, seq, self.runs_dir)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        if event is None:
            return self._json(
                HTTPStatus.NOT_FOUND,
                {"error": f"event seq {seq} not found", "run_id": run_id, "seq": seq},
            )
        self._json(HTTPStatus.OK, event)
        return None

    def _events_stream(self, run_id: str, query: dict[str, list[str]]) -> None:  # noqa: C901
        """SSE stream of journal appends for one run (read-only, stdlib only).

        Resume contract: the query ``from_seq`` or the ``Last-Event-ID``
        header selects the first event as ``seq > value``; absent means "only
        events appended after this connection" (the UI already holds the tail
        from the payload, so replaying it would duplicate rows).  ``from_seq=0``
        replays the whole journal.  Frames carry ``id: <seq>`` when the event
        has an integer ``seq`` so the browser reconnect resumes by itself.
        """
        try:
            run_path = data.run_path(run_id, self.runs_dir)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        journal = run_path / "blackbox.jsonl"
        if journal.is_symlink():
            return self._json(
                HTTPStatus.CONFLICT,
                {"error": "journal must not be a symlink", "run_id": run_id},
            )
        raw_from = (self.headers.get("Last-Event-ID") or "").strip()
        if not raw_from:
            raw_from = (query.get("from_seq") or [""])[0].strip()
        from_seq = 0
        if raw_from:
            try:
                from_seq = int(raw_from)
                if from_seq < 0:
                    raise ValueError
            except ValueError:
                return self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"from_seq must be a non-negative integer, got {raw_from!r}"},
                )
        # Without an explicit resume point the stream starts at the current
        # end of the journal: live appends only.
        if not raw_from:
            from_seq = self._journal_max_seq(run_path)

        server = self.server
        assert isinstance(server, DashboardServer)
        with server.sse_lock:
            if server.sse_active >= SSE_MAX_CONNECTIONS:
                return self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "too many event streams open; close another dashboard tab"},
                )
            server.sse_active += 1
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

            journal = run_path / "blackbox.jsonl"
            if journal.is_symlink():
                return None
            offset = 0
            if not raw_from and journal.exists():
                # Live tail only: never replay what the page already has.
                offset = journal.stat().st_size
            stopping = getattr(server, "stopping", None)
            with contextlib.suppress(OSError):
                self.connection.settimeout(SSE_SOCKET_TIMEOUT_S)
            last_beat = time.monotonic()
            try:
                while stopping is None or not stopping.is_set():
                    events, offset = data.read_events_from(journal, offset)
                    for event in events:
                        seq = event.get("seq")
                        if isinstance(seq, int) and seq <= from_seq:
                            continue
                        self._sse_frame(event)
                        last_beat = time.monotonic()
                    now = time.monotonic()
                    if now - last_beat >= SSE_HEARTBEAT_INTERVAL_S:
                        self.wfile.write(f": ping {int(time.time())}\n\n".encode())
                        self.wfile.flush()
                        last_beat = now
                    if stopping is not None:
                        stopping.wait(SSE_POLL_INTERVAL_S)
                    else:
                        time.sleep(SSE_POLL_INTERVAL_S)
            except OSError:
                return None  # the client went away; nothing to log on a local console
            except FactoryError:
                # The stream is already open, so the error can only ride as an
                # SSE comment; the client's next poll reports it as JSON too.
                with contextlib.suppress(OSError):
                    self._sse_comment("error: internal error")
        finally:
            with server.sse_lock:
                server.sse_active -= 1

    def _sse_frame(self, event: dict[str, Any]) -> None:
        seq = event.get("seq")
        lines = []
        if isinstance(seq, int):
            lines.append(f"id: {seq}")
        lines.append("data: " + json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        self.wfile.write(("\n".join(lines) + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def _sse_comment(self, text: str) -> None:
        for line in text.splitlines() or [""]:
            self.wfile.write(f": {line}\n".encode())
        self.wfile.write(b"\n")
        self.wfile.flush()

    @staticmethod
    def _journal_max_seq(run_path: Path) -> int:
        journal = run_path / "blackbox.jsonl"
        max_seq = 0
        for event in data.tail_events(journal, limit=50):
            seq = event.get("seq")
            if isinstance(seq, int):
                max_seq = max(max_seq, seq)
        return max_seq

    def _compare(self, query: dict[str, list[str]]) -> None:
        run_a = (query.get("a") or [""])[0].strip()
        run_b = (query.get("b") or [""])[0].strip()
        if not run_a or not run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "both 'a' and 'b' query parameters are required"},
            )
        if run_a == run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "run ids must differ"},
            )
        try:
            etag = compare_revision(run_a, run_b, self.runs_dir)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        try:
            payload = compare_runs(run_a, run_b, self.runs_dir)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        try:
            etag = compare_revision(run_a, run_b, self.runs_dir)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _compare_timeseries(self, query: dict[str, list[str]]) -> None:  # noqa: C901
        run_a = (query.get("a") or [""])[0].strip()
        run_b = (query.get("b") or [""])[0].strip()
        if not run_a or not run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "both 'a' and 'b' query parameters are required"},
            )
        if run_a == run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "run ids must differ"},
            )
        parsed = self._parse_timeseries_query(query)
        if parsed is None:
            return None
        metrics, bucket = parsed
        try:
            data.run_path(run_a, self.runs_dir)
            data.run_path(run_b, self.runs_dir)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        try:
            etag = data.compare_timeseries_revision(run_a, run_b, self.runs_dir, metrics, bucket)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        try:
            payload = data.compare_timeseries_data(run_a, run_b, self.runs_dir, metrics, bucket)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        try:
            etag = data.compare_timeseries_revision(run_a, run_b, self.runs_dir, metrics, bucket)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _compare_artifact(self, query: dict[str, list[str]]) -> None:  # noqa: C901
        run_a = (query.get("a") or [""])[0].strip()
        run_b = (query.get("b") or [""])[0].strip()
        name = (query.get("name") or ["spec"])[0].strip()
        if not run_a or not run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "both 'a' and 'b' query parameters are required"},
            )
        if run_a == run_b:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "run ids must differ"},
            )
        if name not in ARTIFACT_NAMES:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"unknown artifact name: {name!r}", "allowed": list(ARTIFACT_NAMES)},
            )
        try:
            etag = compare_artifact_revision(run_a, run_b, self.runs_dir, name)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        try:
            payload = compare_artifact_data(run_a, run_b, self.runs_dir, name)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        try:
            etag = compare_artifact_revision(run_a, run_b, self.runs_dir, name)
        except RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    def _chain(self, run_id: str, query: dict[str, list[str]]) -> None:
        refresh = (query.get("refresh") or [""])[0] not in ("", "0", "false")
        try:
            report = data.chain_report(run_id, self.runs_dir, refresh=refresh)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        self._json(HTTPStatus.OK, report)
        return None

    def _parse_timeseries_query(self, query: dict[str, list[str]]) -> tuple[list[str], str] | None:
        """Validated ``(metrics, bucket)``; ``None`` after the 400 was written."""
        raw_metrics = (query.get("metrics") or [""])[0].strip()
        if not raw_metrics:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": "metrics parameter is required", "allowed": list(TIMESERIES_METRICS)},
            )
            return None
        metrics = [m.strip() for m in raw_metrics.split(",") if m.strip()]
        invalid_metrics = [m for m in metrics if m not in TIMESERIES_METRICS]
        if invalid_metrics:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"unknown metric(s): {', '.join(invalid_metrics)}", "allowed": list(TIMESERIES_METRICS)},
            )
            return None
        bucket = (query.get("bucket") or ["stage"])[0].strip()
        if bucket not in TIMESERIES_BUCKETS:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"unknown bucket: {bucket!r}", "allowed": list(TIMESERIES_BUCKETS)},
            )
            return None
        return metrics, bucket

    def _timeseries(self, run_id: str, query: dict[str, list[str]]) -> None:
        parsed = self._parse_timeseries_query(query)
        if parsed is None:
            return None
        metrics, bucket = parsed

        # Validate run exists
        try:
            data.run_path(run_id, self.runs_dir)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})

        # ETag based on journal stamp + bucket + requested metrics
        try:
            etag = data.timeseries_revision(run_id, self.runs_dir, bucket, metrics)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)

        try:
            payload = data.timeseries_data(run_id, self.runs_dir, metrics, bucket)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id})

        try:
            etag = data.timeseries_revision(run_id, self.runs_dir, bucket, metrics)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        if etag and self._not_modified(etag):
            return self._not_modified_response(etag)
        self._json(HTTPStatus.OK, payload, etag=etag)
        return None

    # -- exports ----------------------------------------------------------
    def _download(
        self,
        body: bytes,
        filename: str,
        content_type: str = "text/csv; charset=utf-8",
    ) -> None:
        try:
            disposition = export.content_disposition(filename)
        except ValueError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "invalid download filename"}
            )
        self._send(
            HTTPStatus.OK,
            body,
            content_type=content_type,
            headers={"Content-Disposition": disposition},
        )
        return None

    def _export_runs(self) -> None:
        try:
            fields, rows = export.runs_table(self.runs_dir)
        except FactoryError:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"})
        self._download(export.csv_bytes(fields, rows), export.csv_filename("runs"))
        return None

    def _export_csv(self, run_id: str, name: str, query: dict[str, list[str]]) -> None:  # noqa: C901
        dataset = name[: -len(".csv")] if name.endswith(".csv") else name
        if dataset not in export.DATASETS:
            return self._json(
                HTTPStatus.NOT_FOUND, {"error": "unknown export dataset", "dataset": dataset}
            )
        try:
            run_path = data.run_path(run_id, self.runs_dir)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        by = (query.get("by") or ["stage"])[0]
        if dataset == "usage" and by not in export.GROUPINGS:
            return self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"unknown usage grouping: {by!r} (stage, role or task)", "by": by},
            )
        filters = {}
        limit = None
        if dataset == "journal":
            # Validate filter params (same rules as the payload endpoint).
            try:
                filters = data.read_journal_filters(run_id, self.runs_dir, query)
            except data.FilterError as exc:
                return self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc), "allowed": exc.allowed},
                )
            except data.RunNotFound as exc:
                return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
            except FactoryError:
                return self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
                )
            raw = (query.get("limit") or [""])[0].strip()
            if raw:
                if not (raw.isascii() and raw.isdigit()):
                    return self._json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"limit must be a positive integer, got {raw!r}", "limit": raw},
                    )
                try:
                    limit = int(raw)
                except ValueError:
                    return self._json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"limit must be a positive integer, got {raw!r}", "limit": raw},
                    )
                if limit < 1:
                    return self._json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"limit must be a positive integer, got {raw!r}", "limit": raw},
                    )
                if limit > EXPORT_LIMIT_MAX:
                    return self._json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "error": f"limit must be between 1 and {EXPORT_LIMIT_MAX}",
                            "limit": raw,
                        },
                    )
            elif filters:
                # The export must match the screen: when filters are active the
                # payload limit applies.
                limit = data.JOURNAL_LIMIT_DEFAULT
        try:
            if dataset == "journal":
                fields, rows = export.journal_table(run_path, limit, filters=filters)
            else:
                payload = data.run_payload(run_id, self.runs_dir)
                if dataset == "stages":
                    fields, rows = export.stages_table(payload)
                elif dataset == "tasks":
                    fields, rows = export.tasks_table(payload)
                elif dataset == "usage":
                    fields, rows = export.usage_table(payload, by)
                else:
                    fields, rows = export.trace_table(payload)
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        self._download(export.csv_bytes(fields, rows), export.csv_filename(dataset, run_id))
        return None

    def _export_xlsx(self, run_id: str) -> None:
        try:
            run_path = data.run_path(run_id, self.runs_dir)
            payload = data.run_payload(run_id, self.runs_dir)
            sheets = {
                "Прогон": (export.RUN_FIELDS, [export.run_row(payload)]),
                "Стадии": export.stages_table(payload),
                "Задачи": export.tasks_table(payload),
                "Журнал": export.journal_table(run_path),
                "Расход": export.usage_table(payload, "stage"),
                "Трассировка": export.trace_table(payload),
            }
            body = export.xlsx_bytes(sheets)
        except export.ExportUnavailable as exc:
            return self._json(
                HTTPStatus.NOT_IMPLEMENTED, {"error": str(exc), "extra": "xlsx"}
            )
        except data.RunNotFound as exc:
            return self._json(HTTPStatus.NOT_FOUND, {"error": str(exc), "run_id": run_id})
        except FactoryError:
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error", "run_id": run_id}
            )
        except (OSError, ValueError):
            return self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "export failed", "run_id": run_id}
            )
        self._download(
            body,
            export.xlsx_filename(run_id),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        return None

    def _not_modified_response(self, etag: str, cache_control: str = "no-store") -> None:
        self.send_response(HTTPStatus.NOT_MODIFIED)
        self.send_header("ETag", f'"{etag}"')
        self.send_header("Cache-Control", cache_control)
        self.end_headers()


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    runs_dir: str | None = None
    bound_host: str | None = None
    MAX_CONNECTIONS = MAX_CONNECTIONS

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sse_lock = threading.Lock()
        self.sse_active = 0
        self.stopping = threading.Event()
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # Excess connections are closed instead of spawning another thread.
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_WR)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()


def make_server(
    runs_dir: str | Path | None = None, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT
) -> DashboardServer:
    httpd = DashboardServer((host, port), DashboardHandler)
    httpd.runs_dir = str(Path(runs_dir).expanduser().resolve()) if runs_dir else None
    # The Host guard allows this name in addition to the loopback names;
    # serve() reaches it through here, so one assignment covers both.
    httpd.bound_host = host
    return httpd


def serve(
    runs_dir: str | Path | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
) -> int:
    httpd = make_server(runs_dir, host, port)
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"factory ui: {url}  (read-only; do not expose this port to the network)")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nfactory ui: stopped")
    finally:
        httpd.stopping.set()
        httpd.server_close()
    return 0

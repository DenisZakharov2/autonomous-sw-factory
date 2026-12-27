"""Observability (task 3.4): spans with OpenTelemetry-compatible attributes.

A span is a record, not a dependency: no otel package is imported. Finished
spans go to the recorder's in-memory list and, when a path is configured, are
appended as JSON Lines — one object per span, same shape as
`runtime/usage.jsonl`. Attribute keys are flat dotted names (`factory.stage`,
`run.id`, ...) and values are scalars, mirroring OTEL span attributes so an
exporter can map them without a translation layer. `None` attribute values
are dropped, never serialised as invented measurements.

Observability is opt-in: without `FACTORY_SPANS_PATH` (or an explicit
recorder) every helper here is a no-op and a live run records nothing.
Spans are host-side telemetry beside the run; they are not journal events
and never enter `blackbox.jsonl`.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import FactoryError
from .journal import _locked, utc_now
from .paths import write_bytes_nofollow

SPANS_ENV = "FACTORY_SPANS_PATH"


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def _clean_attributes(attributes: dict[str, Any] | None) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        if value is None:
            continue
        cleaned[str(key)] = value if isinstance(value, (str, int, float, bool)) else str(value)
    return cleaned


@dataclass(slots=True)
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    start_time: str
    end_time: str
    duration_ms: float
    status: str
    attributes: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "attributes": self.attributes,
        }


class SpanHandle:
    """One in-flight span; finishing it records exactly once."""

    def __init__(
        self,
        recorder: SpanRecorder | None,
        name: str,
        attributes: dict[str, Any] | None,
        *,
        trace_id: str | None,
        parent_span_id: str | None,
    ) -> None:
        self.recorder = recorder
        self.name = name
        self.trace_id = trace_id or new_trace_id()
        self.span_id = new_span_id()
        self.parent_span_id = parent_span_id
        self._attributes = _clean_attributes(attributes)
        self._started_monotonic = time.monotonic()
        self._started_at = utc_now()
        self._finished = False

    def set_attribute(self, key: str, value: Any) -> None:
        self._attributes.update(_clean_attributes({key: value}))

    def finish(self, status: str = "ok", attributes: dict[str, Any] | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        if self.recorder is None:
            return
        self._attributes.update(_clean_attributes(attributes))
        ended_at = utc_now()
        self.recorder.record(
            Span(
                name=self.name,
                trace_id=self.trace_id,
                span_id=self.span_id,
                parent_span_id=self.parent_span_id,
                start_time=self._started_at,
                end_time=ended_at,
                duration_ms=round((time.monotonic() - self._started_monotonic) * 1000.0, 3),
                status=status,
                attributes=dict(self._attributes),
            )
        )


class SpanRecorder:
    """Collects finished spans in memory and optionally appends them to a file."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path else None
        if self.path is not None and self.path.is_symlink():
            raise FactoryError(f"spans path is a symlink: {self.path}")
        self.spans: list[Span] = []
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> SpanRecorder | None:
        """Recorder for `FACTORY_SPANS_PATH`, or `None` when observability is off."""
        value = os.environ.get(SPANS_ENV)
        return cls(value) if value else None

    def start_span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
    ) -> SpanHandle:
        return SpanHandle(self, name, attributes, trace_id=trace_id, parent_span_id=parent_span_id)

    def record(self, span: Span) -> None:
        with self._lock:
            self.spans.append(span)
            if self.path is None:
                return
            if self.path.is_symlink():
                raise FactoryError(f"refusing to append spans through a symlink: {self.path}")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(span.as_dict(), ensure_ascii=False, sort_keys=True) + "\n"
            with _locked(self.path.with_name(self.path.name + ".lock")):
                write_bytes_nofollow(self.path, line.encode("utf-8"), append=True)


def start_span(
    recorder: SpanRecorder | None,
    name: str,
    attributes: dict[str, Any] | None = None,
    *,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
) -> SpanHandle:
    """Start a span, or a no-op handle when observability is off."""
    if recorder is None:
        return SpanHandle(None, name, attributes, trace_id=None, parent_span_id=None)
    return recorder.start_span(name, attributes, trace_id=trace_id, parent_span_id=parent_span_id)


@contextmanager
def record_span(
    recorder: SpanRecorder | None,
    name: str,
    attributes: dict[str, Any] | None = None,
    *,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
) -> Iterator[SpanHandle]:
    """Context manager: the span closes as `error` when the body raises."""
    handle = start_span(recorder, name, attributes, trace_id=trace_id, parent_span_id=parent_span_id)
    try:
        yield handle
    except BaseException:
        handle.finish("error")
        raise
    handle.finish("ok")

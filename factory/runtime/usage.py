"""Per-step usage accounting and mode budget enforcement.

The journal carries no token or price fields, so usage lives beside the run in
`runtime/usage.jsonl`.  Unknown numbers stay `null`: a runtime that cannot read
tokens from its agent must not invent them, and the budget check then skips the
dimension it cannot measure.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import FactoryError
from ..journal import _locked, utc_now
from ..logging import get_logger
from ..paths import write_bytes_nofollow

log = get_logger("factory.runtime.usage")

USAGE_NUMERIC_FIELDS = (
    "seconds",
    "tokens_total",
    "tokens_in",
    "tokens_out",
    "cache_read",
    "api_calls",
    "usd",
)


def _non_negative_number(value: Any) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value if value >= 0 else None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _validate_record(record: dict[str, Any]) -> None:
    for field in USAGE_NUMERIC_FIELDS:
        value = record.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if (isinstance(value, float) and not math.isfinite(value)) or value < 0:
            raise FactoryError(
                f"usage {field} must be a finite non-negative number, got {value!r}"
            )


@dataclass(frozen=True)
class UsageTotals:
    steps: int
    seconds: float
    tokens: int | None
    usd: float | None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cache_read: int | None = None

    @property
    def billable_tokens(self) -> int | None:
        """Input and output only, without cache reads.

        `total_tokens` from a CLI counts a cached prefix again on every API
        call, so it is the conservative number the budget uses.  `billable`
        is the provider-invoice number and is reported separately; replacing
        one with the other silently would make the budget look bigger.
        """
        if self.tokens_in is None or self.tokens_out is None:
            return None
        return self.tokens_in + self.tokens_out

    def as_dict(self) -> dict[str, Any]:
        return {
            "steps": self.steps,
            "seconds": round(self.seconds, 3),
            "minutes": round(self.seconds / 60.0, 4),
            "tokens": self.tokens,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cache_read": self.cache_read,
            "tokens_billable": self.billable_tokens,
            "usd": self.usd,
        }


class UsageLedger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        _validate_record(record)
        entry = {"timestamp_utc": utc_now(), **record}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            line = (
                json.dumps(entry, ensure_ascii=False, sort_keys=True, allow_nan=False)
                + "\n"
            )
        except ValueError as exc:
            raise FactoryError(f"usage record is not valid JSON: {exc}") from exc
        # Параллельные задачи пишут в один файл: блокировка не даст перекрыть
        # записи, а write_bytes_nofollow держит O_NOFOLLOW на самом файле.
        with _locked(self.path.with_name(self.path.name + ".lock")):
            write_bytes_nofollow(self.path, line.encode("utf-8"), append=True)
        return entry

    def records(self) -> list[dict[str, Any]]:
        if self.path.is_symlink():
            raise FactoryError(f"usage ledger must not be a symlink: {self.path}")
        if not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for raw_line in self.path.read_bytes().splitlines():
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError:
                log.warning("usage line skipped: invalid UTF-8: %r", raw_line[:200])
                continue
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                log.warning("usage line skipped: damaged JSON: %r", line[:200])
                continue
            if not isinstance(row, dict):
                log.warning("usage line skipped: not a JSON object: %r", line[:200])
                continue
            rows.append(row)
        return rows

    def next_step(self) -> int:
        """A number that is unique for the whole run, not for one loop call.

        `factory run` is invoked again after every human gate; a per-call
        counter used to restart at 1, so the ledger could not say which step
        of the run a 74k-token call belonged to.
        """
        return len(self.records()) + 1

    def totals(self) -> UsageTotals:
        rows = self.records()
        seconds = 0.0
        total_tokens = 0
        known_tokens = False
        usd = 0.0
        known_usd = False
        tokens_in = 0
        known_in = False
        tokens_out = 0
        known_out = False
        cache_read = 0
        known_cache = False
        for row in rows:
            seconds_value = _non_negative_number(row.get("seconds"))
            if seconds_value is not None:
                seconds += float(seconds_value)
            tokens_value = _non_negative_number(row.get("tokens_total"))
            if tokens_value is not None:
                total_tokens += int(tokens_value)
                known_tokens = True
            usd_value = _non_negative_number(row.get("usd"))
            if usd_value is not None:
                usd += float(usd_value)
                known_usd = True
            for name, target in (
                ("tokens_in", "in"),
                ("tokens_out", "out"),
                ("cache_read", "cache"),
            ):
                value = _non_negative_number(row.get(name))
                if value is None:
                    continue
                number = int(value)
                if target == "in":
                    tokens_in += number
                    known_in = True
                elif target == "out":
                    tokens_out += number
                    known_out = True
                else:
                    cache_read += number
                    known_cache = True
        return UsageTotals(
            steps=len(rows),
            seconds=seconds,
            tokens=total_tokens if known_tokens else None,
            usd=usd if known_usd else None,
            tokens_in=tokens_in if known_in else None,
            tokens_out=tokens_out if known_out else None,
            cache_read=cache_read if known_cache else None,
        )

    def budget_violation(
        self, budget: dict[str, Any] | None, enforce: dict[str, Any] | None = None
    ) -> str | None:
        if not budget:
            return None
        enforce = enforce or {}
        totals = self.totals()
        minutes_limit = budget.get("minutes")
        if enforce.get("minutes", True) and minutes_limit is not None:
            used = totals.seconds / 60.0
            if used > float(minutes_limit):
                return (
                    f"minute budget exceeded: {used:.2f} min > {float(minutes_limit):.2f} min"
                )
        token_limit = budget.get("tokens")
        if enforce.get("tokens", True) and token_limit is not None and totals.tokens is not None:  # noqa: SIM102
            if totals.tokens > int(token_limit):
                return f"token budget exceeded: {totals.tokens} > {int(token_limit)}"
        usd_limit = budget.get("usd")
        if enforce.get("usd", True) and usd_limit is not None and totals.usd is not None:  # noqa: SIM102
            if totals.usd > float(usd_limit):
                return f"usd budget exceeded: {totals.usd:.2f} > {float(usd_limit):.2f}"
        return None

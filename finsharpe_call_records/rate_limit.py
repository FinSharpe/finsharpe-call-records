"""Per-grant call limits, checked on every tool call.

A Grant-Holder (one OAuth connection: Claude, ChatGPT, a CRM) gets two limits
per ``grant_id``:

* **per minute:** at most ``per_minute`` calls in any rolling 60 seconds;
* **per day:** at most ``per_day`` calls per calendar day in India time
  (Asia/Kolkata, UTC+05:30), resetting at midnight IST.

The Service Identity (Orchestrator, Bigul, WealthTick) is never limited, and
neither is a call with no verified token or no ``grant_id``.

**Counters are in process memory, per FastMCP server instance.** This follows
finsharpe-agents ADR-0007: each MCP runs a single Railway replica, so a local
counter is the whole truth for that server. It also means limits are per MCP
server in v1: tradekit, filings and opstra each count separately, and so do the
quant portfolio and backtest servers. tradekit carries almost all traffic, so it
is where the limits bite. Counters reset on deploy. Scaling any MCP to two
replicas silently doubles its effective limits.

A call that is refused does not count against either limit, in either mode.
That keeps shadow mode honest: it flags exactly the calls enforcement would
have refused, not every call after the first breach.

This module is pure: no FastMCP, no I/O. The middleware asks it for a
:class:`Decision` and acts on it.
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Iterable

from finsharpe_call_records.principal import Principal
from finsharpe_call_records.record import PrincipalType

logger = logging.getLogger("finsharpe.call_records.rate_limit")

ENFORCED_ENV = "MCP_RATE_LIMIT_ENFORCED"
PER_MINUTE_ENV = "MCP_RATE_LIMIT_PER_MINUTE"
PER_DAY_ENV = "MCP_RATE_LIMIT_PER_DAY"
EXEMPT_GRANTS_ENV = "MCP_RATE_LIMIT_EXEMPT_GRANTS"

DEFAULT_PER_MINUTE = 120
DEFAULT_PER_DAY = 2000

#: India has no daylight saving, so a fixed offset is exact. ``zoneinfo`` would
#: need tzdata, which Windows and some slim images do not ship.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

WINDOW_SECONDS = 60.0

#: How often (in seconds of the injected clock) idle grants are swept out.
SWEEP_INTERVAL_SECONDS = 300.0


class Limit(str, Enum):
    """Which limit a call breached. Also the value of the record's
    ``rate_limit`` field."""

    PER_MINUTE = "per_minute"
    PER_DAY = "per_day"


@dataclass(frozen=True, slots=True)
class Decision:
    """The limiter's answer for one call.

    ``breached`` is set whenever the call is over a limit, in both modes.
    ``refused`` is true only when that breach is enforced.
    """

    breached: Limit | None = None
    refused: bool = False
    retry_after_seconds: float = 0.0
    resets_at: datetime | None = None
    limit_value: int = 0

    def message(self) -> str:
        """Plain text for the caller. Read by a model, then often by a person."""
        if self.breached is Limit.PER_MINUTE:
            wait = max(1, math.ceil(self.retry_after_seconds))
            unit = "second" if wait == 1 else "seconds"
            return (
                f"Rate limit reached: this connection is limited to "
                f"{self.limit_value:,} tool calls per minute. "
                f"Try again in {wait} {unit}."
            )
        if self.breached is Limit.PER_DAY:
            return (
                f"Daily limit reached: this connection is limited to "
                f"{self.limit_value:,} tool calls per day. The limit resets at "
                f"midnight India time (00:00 IST), in {_human_duration(self.retry_after_seconds)}."
            )
        return ""


ALLOWED = Decision()


@dataclass(slots=True)
class _GrantState:
    recent: deque[float]
    day: str
    day_count: int


class RateLimiter:
    """In-memory per-grant limiter. Not thread-safe; FastMCP middleware runs on
    the event loop, and :meth:`check` never awaits."""

    def __init__(
        self,
        *,
        per_minute: int = DEFAULT_PER_MINUTE,
        per_day: int = DEFAULT_PER_DAY,
        enforced: bool = True,
        exempt_grants: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.per_minute = per_minute
        self.per_day = per_day
        self.enforced = enforced
        self.exempt_grants = frozenset(g for g in exempt_grants if g)
        self._clock = clock
        self._grants: dict[str, _GrantState] = {}
        self._last_sweep = clock()

    @classmethod
    def from_env(cls) -> "RateLimiter":
        limiter = cls(
            per_minute=_int_env(PER_MINUTE_ENV, DEFAULT_PER_MINUTE),
            per_day=_int_env(PER_DAY_ENV, DEFAULT_PER_DAY),
            enforced=_bool_env(ENFORCED_ENV, True),
            exempt_grants=_list_env(EXEMPT_GRANTS_ENV),
        )
        logger.info(
            "Per-grant rate limits: %d/min, %d/day (IST), %s, %d exempt grant(s)",
            limiter.per_minute,
            limiter.per_day,
            "enforced" if limiter.enforced else "shadow mode (log only)",
            len(limiter.exempt_grants),
        )
        return limiter

    @property
    def tracked_grants(self) -> int:
        return len(self._grants)

    def check(self, principal: Principal) -> Decision:
        """Decide one call, and count it if it is admitted."""
        if principal.principal_type is not PrincipalType.GRANT_HOLDER:
            return ALLOWED
        grant_id = principal.grant_id
        if not grant_id or grant_id in self.exempt_grants:
            return ALLOWED

        now = self._clock()
        self._maybe_sweep(now)
        today = _ist_day(now)

        state = self._grants.get(grant_id)
        if state is None:
            state = _GrantState(recent=deque(), day=today, day_count=0)
            self._grants[grant_id] = state
        if state.day != today:
            state.day = today
            state.day_count = 0
        _prune(state.recent, now)

        decision = ALLOWED
        if self.per_day > 0 and state.day_count >= self.per_day:
            decision = Decision(
                breached=Limit.PER_DAY,
                refused=self.enforced,
                retry_after_seconds=_seconds_to_ist_midnight(now),
                resets_at=_next_ist_midnight(now),
                limit_value=self.per_day,
            )
        elif self.per_minute > 0 and len(state.recent) >= self.per_minute:
            retry = state.recent[0] + WINDOW_SECONDS - now
            decision = Decision(
                breached=Limit.PER_MINUTE,
                refused=self.enforced,
                retry_after_seconds=retry,
                resets_at=datetime.fromtimestamp(now + retry, IST),
                limit_value=self.per_minute,
            )

        if decision.breached is not None:
            logger.warning(
                "Grant %s over %s limit (%d)%s",
                grant_id,
                decision.breached.value,
                decision.limit_value,
                "; refused" if decision.refused else "; shadow mode, call allowed",
            )
            return decision

        state.recent.append(now)
        state.day_count += 1
        return ALLOWED

    def _maybe_sweep(self, now: float) -> None:
        """Drop grants that can no longer affect a decision.

        A grant is kept while its 60s window holds calls, or while it has a
        count for today: an idle grant that was active today must keep its
        daily count until midnight IST. So memory is bounded by grants active
        today.
        """
        if now - self._last_sweep < SWEEP_INTERVAL_SECONDS:
            return
        self._last_sweep = now
        today = _ist_day(now)
        for grant_id in list(self._grants):
            state = self._grants[grant_id]
            _prune(state.recent, now)
            if not state.recent and state.day != today:
                del self._grants[grant_id]


def _prune(recent: deque[float], now: float) -> None:
    cutoff = now - WINDOW_SECONDS
    while recent and recent[0] <= cutoff:
        recent.popleft()


def _ist_day(now: float) -> str:
    return datetime.fromtimestamp(now, IST).date().isoformat()


def _next_ist_midnight(now: float) -> datetime:
    local = datetime.fromtimestamp(now, IST)
    return datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), IST)


def _seconds_to_ist_midnight(now: float) -> float:
    return _next_ist_midnight(now).timestamp() - now


def _human_duration(seconds: float) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    logger.warning("%s=%r is not a boolean; using %s", name, raw, default)
    return default


def _list_env(name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]

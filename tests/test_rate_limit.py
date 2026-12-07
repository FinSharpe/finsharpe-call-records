"""Per-grant call limits: 120 per rolling minute, 2,000 per IST calendar day.

The limiter is tested directly with a fake clock, then once end to end through
an in-memory FastMCP client to pin down what a refused call looks like to the
caller and to the sink.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastmcp import Client, FastMCP

from finsharpe_call_records import (
    Limit,
    Outcome,
    Principal,
    PrincipalType,
    RateLimiter,
    find_call_record_middleware,
    install_call_records,
)
from finsharpe_call_records.rate_limit import IST

from .conftest import FakeSink, drain

IST_TZ = timezone(timedelta(hours=5, minutes=30))


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start.timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def grant(grant_id: str = "grant_abc") -> Principal:
    return Principal(
        principal_id="user_1",
        principal_type=PrincipalType.GRANT_HOLDER,
        grant_id=grant_id,
    )


SERVICE = Principal(
    principal_id="orchestrator-service",
    principal_type=PrincipalType.SERVICE_IDENTITY,
    grant_id="service",
)


@pytest.fixture
def clock() -> FakeClock:
    # 10:00 IST on an ordinary day.
    return FakeClock(datetime(2026, 12, 7, 10, 0, tzinfo=IST_TZ))


def limiter(clock: FakeClock, **kwargs) -> RateLimiter:
    kwargs.setdefault("per_minute", 120)
    kwargs.setdefault("per_day", 2000)
    return RateLimiter(clock=clock, **kwargs)


# -- burst window ----------------------------------------------------------


def test_120_calls_in_a_minute_are_allowed_and_the_121st_is_refused(clock):
    rl = limiter(clock)
    for _ in range(120):
        assert rl.check(grant()).breached is None
        clock.advance(0.1)

    decision = rl.check(grant())
    assert decision.breached is Limit.PER_MINUTE
    assert decision.refused


def test_the_window_rolls_rather_than_resetting_on_the_minute(clock):
    rl = limiter(clock, per_minute=3)
    rl.check(grant())  # t=0
    clock.advance(20)
    rl.check(grant())  # t=20
    rl.check(grant())  # t=20
    clock.advance(30)  # t=50: all three still inside the window
    refused = rl.check(grant())
    assert refused.refused
    assert refused.retry_after_seconds == pytest.approx(10)

    clock.advance(10.001)  # t=60: the first call has left the window
    assert rl.check(grant()).breached is None
    assert rl.check(grant()).refused  # the two from t=20 are still in it


def test_refused_calls_do_not_count_against_the_limit(clock):
    rl = limiter(clock, per_minute=2)
    rl.check(grant())
    rl.check(grant())
    for _ in range(50):
        assert rl.check(grant()).refused
    clock.advance(60.001)
    assert rl.check(grant()).breached is None


def test_grants_are_counted_separately(clock):
    rl = limiter(clock, per_minute=1)
    assert rl.check(grant("a")).breached is None
    assert rl.check(grant("b")).breached is None
    assert rl.check(grant("a")).refused


def test_per_minute_message_says_which_limit_and_when(clock):
    rl = limiter(clock, per_minute=1)
    rl.check(grant())
    clock.advance(37.2)
    message = rl.check(grant()).message()
    assert message == (
        "Rate limit reached: this connection is limited to 1 tool calls per "
        "minute. Try again in 23 seconds."
    )


# -- IST day ---------------------------------------------------------------


def test_daily_limit_refuses_the_2001st_call(clock):
    rl = limiter(clock)
    for _ in range(2000):
        assert rl.check(grant()).breached is None
        clock.advance(1)  # 2000 s: never more than 60 in a window
    decision = rl.check(grant())
    assert decision.breached is Limit.PER_DAY
    assert decision.refused
    assert decision.resets_at == datetime(2026, 12, 8, 0, 0, tzinfo=IST_TZ)


def test_daily_count_resets_at_ist_midnight_not_utc_midnight():
    # 23:59 IST on 7 Dec is 18:29 UTC; UTC midnight is 05:30 IST on 8 Dec.
    clock = FakeClock(datetime(2026, 12, 7, 23, 59, tzinfo=IST_TZ))
    rl = limiter(clock, per_day=2)
    rl.check(grant())
    rl.check(grant())
    assert rl.check(grant()).breached is Limit.PER_DAY

    clock.advance(59)  # 23:59:59 IST, still 7 Dec
    assert rl.check(grant()).breached is Limit.PER_DAY

    clock.advance(1)  # 00:00:00 IST, 8 Dec
    assert rl.check(grant()).breached is None


def test_daily_message_names_the_limit_and_the_ist_reset():
    clock = FakeClock(datetime(2026, 12, 7, 18, 45, tzinfo=IST_TZ))
    rl = limiter(clock, per_day=1)
    rl.check(grant())
    assert rl.check(grant()).message() == (
        "Daily limit reached: this connection is limited to 1 tool calls per "
        "day. The limit resets at midnight India time (00:00 IST), in 5 h 15 min."
    )


def test_daily_limit_wins_over_per_minute_when_both_apply(clock):
    rl = limiter(clock, per_minute=2, per_day=2)
    rl.check(grant())
    rl.check(grant())
    assert rl.check(grant()).breached is Limit.PER_DAY


# -- who is limited ----------------------------------------------------------


def test_service_identity_is_never_limited(clock):
    rl = limiter(clock, per_minute=1, per_day=1)
    for _ in range(10):
        assert rl.check(SERVICE).breached is None
    assert rl.tracked_grants == 0


def test_no_grant_id_is_not_limited(clock):
    rl = limiter(clock, per_minute=1)
    for _ in range(10):
        assert rl.check(Principal()).breached is None


def test_exempt_grants_are_not_limited(clock):
    rl = limiter(clock, per_minute=1, exempt_grants=["grant_crm"])
    for _ in range(10):
        assert rl.check(grant("grant_crm")).breached is None
    rl.check(grant("other"))
    assert rl.check(grant("other")).refused


# -- shadow mode -------------------------------------------------------------


def test_shadow_mode_flags_the_breach_but_does_not_refuse(clock):
    rl = limiter(clock, per_minute=2, enforced=False)
    rl.check(grant())
    rl.check(grant())
    decision = rl.check(grant())
    assert decision.breached is Limit.PER_MINUTE
    assert not decision.refused


def test_shadow_mode_flags_exactly_what_enforcement_would_refuse(clock):
    """Over-limit calls do not consume budget in either mode."""
    shadow = limiter(clock, per_minute=2, enforced=False)
    enforced = limiter(clock, per_minute=2)
    pattern = []
    for step in range(12):
        pattern.append(
            (shadow.check(grant()).breached, enforced.check(grant()).breached)
        )
        clock.advance(15)
    assert all(s == e for s, e in pattern)
    assert any(s is not None for s, _ in pattern)


# -- memory ------------------------------------------------------------------


def test_idle_grants_from_a_previous_day_are_evicted(clock):
    rl = limiter(clock)
    for i in range(100):
        rl.check(grant(f"g{i}"))
    assert rl.tracked_grants == 100

    clock.advance(24 * 3600)  # next IST day, all windows empty
    rl.check(grant("today"))
    assert rl.tracked_grants == 1


def test_a_grant_idle_today_keeps_its_daily_count(clock):
    rl = limiter(clock, per_day=2)
    rl.check(grant())
    rl.check(grant())
    clock.advance(3600)  # idle an hour, sweep runs, same IST day
    rl.check(grant("other"))
    assert rl.check(grant()).breached is Limit.PER_DAY


# -- env config --------------------------------------------------------------


def test_from_env_defaults(monkeypatch):
    for name in (
        "MCP_RATE_LIMIT_ENFORCED",
        "MCP_RATE_LIMIT_PER_MINUTE",
        "MCP_RATE_LIMIT_PER_DAY",
        "MCP_RATE_LIMIT_EXEMPT_GRANTS",
    ):
        monkeypatch.delenv(name, raising=False)
    rl = RateLimiter.from_env()
    assert (rl.per_minute, rl.per_day, rl.enforced, rl.exempt_grants) == (
        120,
        2000,
        True,
        frozenset(),
    )


def test_from_env_reads_overrides(monkeypatch):
    monkeypatch.setenv("MCP_RATE_LIMIT_ENFORCED", "false")
    monkeypatch.setenv("MCP_RATE_LIMIT_PER_MINUTE", "30")
    monkeypatch.setenv("MCP_RATE_LIMIT_PER_DAY", "500")
    monkeypatch.setenv("MCP_RATE_LIMIT_EXEMPT_GRANTS", " g1, g2 ,,")
    rl = RateLimiter.from_env()
    assert (rl.per_minute, rl.per_day, rl.enforced, rl.exempt_grants) == (
        30,
        500,
        False,
        frozenset({"g1", "g2"}),
    )


# -- end to end through FastMCP ---------------------------------------------

CRM_CLAIMS = {
    "sub": "user_0007",
    "principal_type": "grant_holder",
    "grant_id": "grant_crm",
    "client_id": "Claude",
    "jti": "jti_123",
}


def limited_server(sink: FakeSink, rl: RateLimiter) -> FastMCP:
    mcp = FastMCP("limited")

    @mcp.tool
    def echo(symbol: str) -> str:
        """Echo a symbol back."""
        return symbol

    install_call_records(mcp, provider="limited", sink=sink, rate_limiter=rl)
    return mcp


async def test_refused_call_is_a_tool_error_with_plain_text_and_a_record(
    sink, clock, as_principal
):
    as_principal(CRM_CLAIMS)
    mcp = limited_server(sink, limiter(clock, per_minute=1))

    async with Client(mcp) as client:
        ok = await client.call_tool("echo", {"symbol": "INFY"})
        refused = await client.call_tool(
            "echo", {"symbol": "INFY"}, raise_on_error=False
        )
    await drain(sink, expected=2)

    assert not ok.is_error
    # An MCP tool error, not a protocol error and not an HTTP 401/403.
    assert refused.is_error
    assert refused.content[0].text == (
        "Rate limit reached: this connection is limited to 1 tool calls per "
        "minute. Try again in 60 seconds."
    )

    assert [r.outcome for r in sink.records] == [Outcome.SUCCESS, Outcome.RATE_LIMITED]
    rate_limited = sink.records[1]
    assert rate_limited.rate_limit == "per_minute"
    assert rate_limited.grant_id == "grant_crm"
    assert rate_limited.tool_name == "echo"
    assert rate_limited.model_dump(mode="json")["outcome"] == "rate_limited"


async def test_shadow_mode_runs_the_call_and_records_the_would_be_refusal(
    sink, clock, as_principal
):
    as_principal(CRM_CLAIMS)
    mcp = limited_server(sink, limiter(clock, per_minute=1, enforced=False))

    async with Client(mcp) as client:
        await client.call_tool("echo", {"symbol": "INFY"})
        second = await client.call_tool("echo", {"symbol": "TCS"})
    await drain(sink, expected=2)

    assert second.data == "TCS"
    assert [r.outcome for r in sink.records] == [Outcome.SUCCESS, Outcome.SUCCESS]
    assert [r.rate_limit for r in sink.records] == [None, "per_minute"]


async def test_service_identity_is_never_refused_end_to_end(sink, clock, as_principal):
    as_principal({**CRM_CLAIMS, "principal_type": "service_identity"})
    mcp = limited_server(sink, limiter(clock, per_minute=1, per_day=1))

    async with Client(mcp) as client:
        for _ in range(5):
            result = await client.call_tool("echo", {"symbol": "INFY"})
            assert not result.is_error


def test_install_call_records_applies_limits_from_env_by_default(monkeypatch, sink):
    monkeypatch.setenv("MCP_RATE_LIMIT_PER_MINUTE", "7")
    mcp = FastMCP("defaults")
    install_call_records(mcp, provider="defaults", sink=sink)
    middleware = find_call_record_middleware(mcp)
    assert middleware is not None
    assert middleware.rate_limiter is not None
    assert middleware.rate_limiter.per_minute == 7

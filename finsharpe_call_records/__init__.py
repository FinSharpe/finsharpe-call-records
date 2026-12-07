"""Call Record emission and per-grant call limits for FinSharpe MCP providers.

Emission, plus the one request-path check every provider shares: per-grant call
limits. Sampling, Usage Signature computation, Allowance checking and retention
all live elsewhere, on purpose: they change often and per-provider, and every
one of them added here would turn a provider upgrade into a coordinated release
across all of them.
"""

from finsharpe_call_records.install import (
    find_call_record_middleware,
    install_call_records,
    sink_from_env,
)
from finsharpe_call_records.middleware import CallRecordMiddleware, RateLimitedError
from finsharpe_call_records.rate_limit import Decision, Limit, RateLimiter
from finsharpe_call_records.principal import (
    PRINCIPAL_TYPE_CLAIM,
    Principal,
    principal_from_claims,
)
from finsharpe_call_records.record import (
    CALL_RECORD_FORMAT_VERSION,
    CallRecord,
    Outcome,
    PrincipalType,
)
from finsharpe_call_records.sink import (
    API_KEY_HEADER,
    CallRecordSink,
    HttpCallRecordSink,
    NullSink,
)

__all__ = [
    "API_KEY_HEADER",
    "CALL_RECORD_FORMAT_VERSION",
    "PRINCIPAL_TYPE_CLAIM",
    "CallRecord",
    "CallRecordMiddleware",
    "CallRecordSink",
    "Decision",
    "HttpCallRecordSink",
    "Limit",
    "NullSink",
    "Outcome",
    "Principal",
    "PrincipalType",
    "RateLimitedError",
    "RateLimiter",
    "find_call_record_middleware",
    "install_call_records",
    "principal_from_claims",
    "sink_from_env",
]

__version__ = "0.2.0"

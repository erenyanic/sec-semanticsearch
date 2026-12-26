"""
The rate limits: per address before sign-in, per account after it (D4, D25).

A program's token is limited like an account (D45).

Each route's row in the policy table (``policy.py``) names the limit it
counts against; a limit of 0 is off. The counts are in PostgreSQL
(``database/rate_counters.py``), so nothing here survives in memory and
every API process shares them. Failed sign-ins have limits of their own
(``identity/attempts.py``).

An address can be forged until nginx is the only trusted proxy (AD#33), so
the per-address limit is no real protection before step 7.
"""

import asyncio

from starlette.requests import HTTPConnection
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from sec_semantic_search.api.errors import database_unavailable, error_response
from sec_semantic_search.api.policy import Bucket, policy_for
from sec_semantic_search.api.session import client_address, run_check
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DatabaseError, DatabaseUnavailableError, get_logger
from sec_semantic_search.database.rate_counters import (
    Limit,
    LimitReachedError,
    RateCounters,
    digest,
)
from sec_semantic_search.identity import Account, MachineToken

logger = get_logger(__name__)

#: How often each process looks for old windows to delete.
CLEANUP_SECONDS = 60.0


def _per_minute(bucket: Bucket) -> int:
    api = get_settings().api
    return {
        "search": api.rate_limit_search,
        "ingest": api.rate_limit_ingest,
        "delete": api.rate_limit_delete,
        "general": api.rate_limit_general,
    }[bucket]


class RateLimitMiddleware:
    """Refuse a request over its limit.

    Two of them are installed: one before the session lookup counts the
    routes used without a session by address, one after it counts the others
    by account or token. A request to the others without either is not counted:
    the route refuses it.
    """

    def __init__(self, app: ASGIApp, *, signed_in: bool) -> None:
        self.app = app
        self._signed_in = signed_in

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = await self._refusal(scope) if scope["type"] == "http" else None
        await (refusal or self.app)(scope, receive, send)

    async def _refusal(self, scope: Scope) -> Response | None:
        row = policy_for(scope)
        if row.bucket is None or (row.role != "anonymous") is not self._signed_in:
            return None
        most = _per_minute(row.bucket)
        if most <= 0:
            return None
        if self._signed_in:
            account: Account | None = scope["state"]["account"]
            token: MachineToken | None = scope["state"]["machine_token"]
            if account is not None:
                subject = who = f"account={account.id}"
            elif token is not None:
                subject = who = f"token={token.id}"
            else:
                return None
        else:
            address = client_address(HTTPConnection(scope))
            subject, who = digest(address), f"client={address}"
        counters: RateCounters = scope["app"].state.rate_counters
        try:
            await run_check(counters.count, (Limit(row.bucket, most), subject))
        except DatabaseUnavailableError as exc:
            return database_unavailable(exc)
        except LimitReachedError as exc:
            logger.warning("Rate limit exceeded: %s, %s (limit: %d/min)", row.bucket, who, most)
            return error_response(
                429,
                "rate_limited",
                f"Rate limit exceeded ({row.bucket}). Try again in {exc.retry_after}s.",
                hint=f"Maximum {most} {row.bucket} requests per minute.",
                headers={"Retry-After": str(exc.retry_after)},
            )
        return None


async def delete_old_counters(counters: RateCounters) -> None:
    """Delete old windows once a minute, for as long as the API runs.

    Every process does this; an advisory lock lets one of them at a time.
    """
    while True:
        await asyncio.sleep(CLEANUP_SECONDS)
        try:
            await run_check(counters.delete_old)
        except DatabaseError as exc:  # an outage included: the next round retries
            logger.warning("Old rate counters were not deleted: %s", exc.details)

"""
scout_quota.py
The FastAPI side of SCOUT's free-tier allowance (accounts/quota.py): a
dependency on every route that asks SCOUT a question, and the route the
console reads its "7 of 10 left" meter from.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import HTTPException, Request

from accounts import quota
from accounts.store import Account
from api.routes_accounts import account_from_request
from auction.rooms import registry


def _refuse_bidder(account: Account | None) -> None:
    """
    No SCOUT for an account bidding in a running auction, from any page or device.

    By seat, not by account role: the auctioneer running the room keeps SCOUT,
    and so does a delegate who is not in an auction.
    """
    if account is not None and registry.held_by(account.id) is not None:
        raise HTTPException(
            status_code=403,
            detail="SCOUT is closed to delegates while their auction is running. It is back when the auction ends.",
        )


async def no_scout_while_bidding(request: Request) -> None:
    """The same rule, for a route that has its own allowance (AUCTEAM's report)."""
    _refuse_bidder(await asyncio.to_thread(account_from_request, request))


def _key(request: Request, account: Account | None) -> str | None:
    address = request.client.host if request.client else "unknown"
    return quota.key_for(account, address)


async def use_scout_allowance(request: Request) -> None:
    """Spend one SCOUT request, or refuse with 429 and when it frees up."""
    account = await asyncio.to_thread(account_from_request, request)
    _refuse_bidder(account)
    key = _key(request, account)
    result = await asyncio.to_thread(quota.take, key)
    if not result["allowed"]:
        wait = max(0, int((result["resets_at"] or time.time()) - time.time()))
        hours, minutes = divmod((wait + 59) // 60, 60)
        when = f"{hours}h {minutes}m" if hours else f"{minutes}m"
        raise HTTPException(
            status_code=429,
            detail=f"You have used all {result['limit']} SCOUT requests for now. "
            f"More in {when}. Delegate and Auctioneer accounts have no limit.",
            headers={"Retry-After": str(wait)},
        )


async def scout_allowance(request: Request) -> dict[str, Any]:
    key = _key(request, await asyncio.to_thread(account_from_request, request))
    return await asyncio.to_thread(quota.status, key)

"""
routes_payment_history.py — Payment History: one matter's bills with the
payments/credits applied to each, filterable by date range and invoice,
with a Copy for email button. Read-only. See payment_history.py.

Admin-only (require_auth) like the rest of Billing & Expenses, and uses
the shared .env token since nothing here writes to Clio.
"""

import time
from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

import matter_matching
import payment_history
from web.auth import require_auth

router = APIRouter(prefix="/payment-history", tags=["payment-history"])

# The matter picker covers closed matters too (clients ask about old bills),
# which is a several-page fetch, so it's cached briefly across page loads.
_MATTERS_TTL = 600
_matters_cache: tuple[float, list[dict]] | None = None


def _all_matters() -> list[dict]:
    global _matters_cache
    if _matters_cache and time.time() - _matters_cache[0] < _MATTERS_TTL:
        return _matters_cache[1]
    session = payment_history.build_session()
    raw = matter_matching.fetch_open_matters(session, fields="id,display_number", status="open,pending,closed")
    matters = sorted(
        ({"id": int(m["id"]), "name": m["display_number"]} for m in raw if m.get("display_number")),
        key=lambda m: m["name"],
    )
    _matters_cache = (time.time(), matters)
    return matters


def _clean_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat() if value else ""
    except ValueError:
        return ""


@router.get("", response_class=HTMLResponse)
async def payment_history_home(
    request: Request,
    matter_id: int | None = None,
    start: str = "",
    end: str = "",
    bill: list[int] = Query(default=[]),
    picked: str = "",
    user: dict = Depends(require_auth),
):
    from web.app import render

    start, end = _clean_date(start), _clean_date(end)
    error = None
    all_matters: list[dict] = []
    matter = None
    history = None
    try:
        all_matters = await run_in_threadpool(_all_matters)
        if matter_id:
            matter = next((m for m in all_matters if m["id"] == matter_id), None)
            if matter is None:
                error = "That matter wasn't found."
            else:
                session = payment_history.build_session()
                bills = await run_in_threadpool(payment_history.fetch_matter_history, session, matter_id)
                # `picked` marks that the invoice checkboxes were submitted;
                # without it (first load, or a link from Collections) every
                # invoice is included.
                bill_ids = set(bill) if picked else None
                history = payment_history.filter_history(bills, start, end, bill_ids)
    except RuntimeError as e:
        error = str(e)

    return render(
        request, "payment_history.html", error=error, all_matters=all_matters, matter=matter,
        history=history, start=start, end=end,
        selected_bill_ids=(set(bill) if picked else None),
        start_display=payment_history.format_date(start), end_display=payment_history.format_date(end),
        today_display=payment_history.format_date(date.today().isoformat()),
    )

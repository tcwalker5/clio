"""
routes_utilization.py — Utilization dashboard page + firm-closure editor.

/utilization: thermometer for one staff member (or the whole firm) over a
chosen period, plus a table of every measured staff member. Filters are
plain GET params so a view can be bookmarked. Runs live on every view, like
the other billing monitors. All the math is in utilization_monitor.py —
see its module docstring for the target/pace definitions.

/utilization/holidays: the court-holiday list for a year with a "firm open"
checkbox per day (saved instantly on change), plus add/remove for
firm-only closures. Edits only touch the local dashboard DB, never Clio.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse

import utilization_monitor
from web.auth import require_auth

router = APIRouter(prefix="/utilization", tags=["utilization"])


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@router.get("", response_class=HTMLResponse)
async def utilization_home(
    request: Request,
    period: str = "month",
    user: str = "firm",
    start: str = "",
    end: str = "",
    nonbillable: str = "1",
    refresh: str = "",
    _: None = Depends(require_auth),
):
    from web.app import render

    if period not in utilization_monitor.PERIODS:
        period = "month"
    include_non_billable = nonbillable != "0"
    filters = {"period": period, "user": user, "start": start, "end": end, "nonbillable": include_non_billable}

    try:
        report = await run_in_threadpool(
            utilization_monitor.run_pipeline, period, _parse_date(start), _parse_date(end), include_non_billable,
            None, refresh == "1",
        )
    except (RuntimeError, ValueError) as e:
        return render(request, "utilization.html", error=str(e), report=None, filters=filters,
                      periods=utilization_monitor.PERIODS)

    selected = next((u for u in report.staff if str(u.user_id) == user), report.firm)
    return render(
        request, "utilization.html", error=None, report=report, selected=selected, filters=filters,
        periods=utilization_monitor.PERIODS, hours_per_day=utilization_monitor.TARGET_HOURS_PER_DAY,
    )


@router.get("/holidays", response_class=HTMLResponse)
async def holidays_page(request: Request, year: int | None = None, error: str = "", _: None = Depends(require_auth)):
    from web.app import render

    year = year or date.today().year
    rows = await run_in_threadpool(utilization_monitor.load_holidays, [year])
    for r in rows:
        r["weekday"] = date.fromisoformat(r["day"]).strftime("%a")
    return render(request, "utilization_holidays.html", year=year, rows=rows, error=error)


@router.post("/holidays/open")
async def holidays_set_open(
    day: str = Form(...), firm_open: str = Form("0"), year: int = Form(...), _: None = Depends(require_auth),
):
    await run_in_threadpool(utilization_monitor.set_firm_open, day, firm_open == "1")
    return RedirectResponse(url=f"/utilization/holidays?year={year}", status_code=303)


@router.post("/holidays/add")
async def holidays_add(day: str = Form(...), name: str = Form(""), _: None = Depends(require_auth)):
    parsed = _parse_date(day)
    if parsed is None:
        return RedirectResponse(url="/utilization/holidays?error=Pick+a+date.", status_code=303)
    try:
        await run_in_threadpool(utilization_monitor.add_firm_closure, parsed, name)
    except ValueError as e:
        from urllib.parse import quote
        return RedirectResponse(url=f"/utilization/holidays?year={parsed.year}&error={quote(str(e))}", status_code=303)
    return RedirectResponse(url=f"/utilization/holidays?year={parsed.year}", status_code=303)


@router.post("/holidays/remove")
async def holidays_remove(day: str = Form(...), year: int = Form(...), _: None = Depends(require_auth)):
    await run_in_threadpool(utilization_monitor.remove_firm_closure, day)
    return RedirectResponse(url=f"/utilization/holidays?year={year}", status_code=303)

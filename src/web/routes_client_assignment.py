"""
routes_client_assignment.py — Client Assignment view: open matters missing
Responsible Attorney, Originating Attorney, and/or Responsible Staff, with
an inline dropdown (fixed attorney/paralegal roster) to assign each one.

See client_assignment.py's module docstring for the underlying Clio API
gotchas — notably that a field can be SET through the API but never cleared
back to blank (Clio's own spec: "null is not valid for this field").
"""

import logging
import math
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import client_assignment
import soa_now_audit
from web.auth import clio_session, require_login

router = APIRouter(prefix="/assignments", tags=["assignments"])

# First three categorical slots of this project's validated default palette
# (see the dataviz skill's references/palette.md) — passes the CVD/contrast
# checks for a 1-3 series chart. "Unassigned" isn't a person, so it gets the
# palette's muted/gap gray instead of continuing the categorical sequence —
# the same "badge the gap, don't blend it in" convention as the rest of
# this app (Collections' trust-request badges, etc.), not a 4th team member.
CATEGORICAL_COLORS = ["#2a78d6", "#eb6834", "#1baf7a"]
UNASSIGNED_COLOR = "#898781"
# "No paralegal needed" is a deliberate choice, not a gap or a person: a
# lighter neutral so it reads apart from both the team and "Unassigned".
NOT_NEEDED_COLOR = "#c9c6bc"


def build_pie_chart(counts: list[tuple[str, int]], size: int = 200) -> dict:
    """Server-rendered SVG pie geometry — no chart library, matching this
    app's plain FastAPI+Jinja2+vanilla-JS stack. Returns `slices` (one dict
    per non-zero count, with a ready-to-render `<path d=...>`) and `legend`
    (every count including zero, so a roster member with no matters yet
    still gets listed) — same color for a name in both."""
    total = sum(c for _, c in counts)
    cx = cy = size / 2
    r = size / 2 - 4

    legend = []
    slices = []
    angle = -90.0  # 12 o'clock, sweeping clockwise
    color_index = 0
    for name, count in counts:
        if name == "Unassigned":
            color = UNASSIGNED_COLOR
        elif name == client_assignment.NO_PARALEGAL_LABEL:
            color = NOT_NEEDED_COLOR
        else:
            color = CATEGORICAL_COLORS[color_index % len(CATEGORICAL_COLORS)]
            color_index += 1
        percent = round(count / total * 100) if total else 0
        legend.append({"name": name, "count": count, "percent": percent, "color": color})

        if count <= 0:
            continue
        fraction = count / total
        sweep = fraction * 360

        if count == total:
            # A full-circle single slice degenerates to a zero-length arc —
            # two semicircle arcs draw a complete circle instead.
            path = f"M {cx - r} {cy} A {r} {r} 0 1 1 {cx + r} {cy} A {r} {r} 0 1 1 {cx - r} {cy} Z"
        else:
            x1 = cx + r * math.cos(math.radians(angle))
            y1 = cy + r * math.sin(math.radians(angle))
            end_angle = angle + sweep
            x2 = cx + r * math.cos(math.radians(end_angle))
            y2 = cy + r * math.sin(math.radians(end_angle))
            large_arc = 1 if sweep > 180 else 0
            path = f"M {cx} {cy} L {x1:.2f} {y1:.2f} A {r} {r} 0 {large_arc} 1 {x2:.2f} {y2:.2f} Z"
            angle = end_angle

        slices.append({"name": name, "count": count, "percent": percent, "color": color, "path": path})

    return {"slices": slices, "legend": legend, "total": total}


def _load(user: dict, status: str = "open"):
    session = clio_session(user)
    attorneys, paralegals = client_assignment.get_assignable_users()
    matters = client_assignment.fetch_matters_for_assignment(session, status=status)
    return matters, attorneys, paralegals


def _clean_status(status: str) -> str:
    """Anything unrecognized falls back to the "open" default rather than
    erroring — same posture as Collections' matter_status filter."""
    return status if status in client_assignment.MATTER_STATUS_FILTERS else "open"


@router.get("", response_class=HTMLResponse)
async def assignments_home(request: Request, status: str = "open", user: dict = Depends(require_login)):
    from web.app import render

    status = _clean_status(status)
    try:
        matters, attorneys, paralegals = await run_in_threadpool(_load, user, status)
    except RuntimeError as e:
        return render(request, "client_assignment.html", error=str(e), matters=None, matter_status=status)

    missing_count = sum(1 for m in matters if m.missing_any)
    return render(
        request, "client_assignment.html", error=None,
        matters=matters, missing_count=missing_count,
        attorneys=attorneys, paralegals=paralegals,
        clio_base_url=client_assignment.BASE_URL,
        matter_status=status,
    )


@router.post("/set")
async def set_assignment(
    matter_id: int = Form(...), field: str = Form(...), user_id: str = Form(...),
    user: dict = Depends(require_login),
):
    if field not in client_assignment.ASSIGNMENT_FIELDS:
        return JSONResponse({"error": f"Unknown field: {field}"}, status_code=400)

    def _do() -> str:
        session = clio_session(user)

        # "No paralegal needed" (Responsible Staff only): selects the matter's
        # "No Paralegal needed" checkbox in Clio and leaves Responsible Staff
        # blank. Refused if a paralegal is already assigned, since the API
        # can't blank that field; it has to be removed in Clio first.
        if user_id == "none":
            if field != "responsible_staff":
                raise ValueError(f"That's not a valid choice for {client_assignment.FIELD_LABELS[field]}")
            state = client_assignment.fetch_staff_state(session, matter_id)
            if state["staff_name"]:
                raise ValueError(
                    f"{state['staff_name']} is assigned as Responsible Staff. Remove them from the matter "
                    "in Clio first, then choose \"No paralegal needed\" here."
                )
            if not state["no_paralegal_needed"]:
                client_assignment.set_no_paralegal_needed(session, matter_id, True, state["cfv_id"])
            return client_assignment.NO_PARALEGAL_LABEL

        try:
            uid = int(user_id)
        except ValueError:
            raise ValueError(f"That's not a valid choice for {client_assignment.FIELD_LABELS[field]}")
        attorneys, paralegals = client_assignment.get_assignable_users()
        roster = attorneys if client_assignment.FIELD_ROSTER[field] == "attorney" else paralegals
        if uid not in {u["id"] for u in roster}:
            raise ValueError(f"That's not a valid choice for {client_assignment.FIELD_LABELS[field]}")
        name = client_assignment.update_matter_field(session, matter_id, field, uid)
        # A real paralegal now assigned: unselect "No Paralegal needed" so
        # Clio doesn't say both.
        if field == "responsible_staff":
            state = client_assignment.fetch_staff_state(session, matter_id)
            if state["no_paralegal_needed"]:
                client_assignment.set_no_paralegal_needed(session, matter_id, False, state["cfv_id"])
        return name

    try:
        name = await run_in_threadpool(_do)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)

    return JSONResponse({"success": True, "name": name})


@router.get("/close_check")
async def assignments_close_check(matter_id: int, user: dict = Depends(require_login)):
    def _do() -> dict:
        session = clio_session(user)
        # Clio's own "NoW/SoA or dismissal filed" checkbox wins outright
        # (Ted, 2026-12-01): selected means staff already confirmed the
        # filing, so close without the document scan. Only when it's not
        # selected does the filename scan below run, unchanged.
        if soa_now_audit.is_soa_now_marked(session, matter_id):
            return {"can_close": True, "marked_in_clio": True, "filed": [], "unfiled": [],
                    "no_documents_in_clio": False}
        findings = client_assignment.find_soa_now_documents(session, matter_id)
        readiness = client_assignment.evaluate_close_readiness(findings)
        readiness["marked_in_clio"] = False
        # Only worth the extra call when nothing turned up at all — tells
        # apart "nothing filed" from "this matter's files were never
        # migrated into Clio," which point staff to different next steps.
        if not findings:
            readiness["no_documents_in_clio"] = not client_assignment.matter_has_any_documents(session, matter_id)
        else:
            readiness["no_documents_in_clio"] = False
        return readiness

    try:
        readiness = await run_in_threadpool(_do)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)

    return JSONResponse(readiness)


@router.post("/close")
async def assignments_close(
    matter_id: int = Form(...), override: bool = Form(False),
    user: dict = Depends(require_login),
):
    def _do() -> str:
        session = clio_session(user)
        if override:
            # Staff-initiated bypass ("Close Anyway") — the filename scan
            # can miss a real filing (different wording, scanned image with
            # no searchable name, filed under a different folder), so this
            # is deliberately available, not locked behind the check. Logged
            # at WARNING (not just INFO like an ordinary close) specifically
            # so it stands out in the log file as a gate that was skipped —
            # this project's "auditability" rule means every write is
            # inspectable, including the times a safety check was bypassed.
            logging.warning("Matter %s closed via override — SoA/NoW checkbox and document check were bypassed", matter_id)
        else:
            # Re-checked server-side, not just trusted from the client —
            # same "validate again on the server" posture as /assignments/set's
            # roster check, since close_check's result is only ever advisory
            # input to the browser until this point. Same order as
            # close_check: the Clio checkbox first, the scan only if unset.
            if soa_now_audit.is_soa_now_marked(session, matter_id):
                logging.info("Matter %s close: %r selected in Clio", matter_id, soa_now_audit.SOA_NOW_FIELD_NAME)
                return client_assignment.close_matter(session, matter_id)
            findings = client_assignment.find_soa_now_documents(session, matter_id)
            readiness = client_assignment.evaluate_close_readiness(findings)
            if not readiness["can_close"]:
                raise ValueError("'NoW/SoA or dismissal filed' isn't selected in Clio, and no filed Substitution of Attorney / Notice of Withdrawal was found — file it before closing this matter.")
        return client_assignment.close_matter(session, matter_id)

    try:
        status = await run_in_threadpool(_do)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=502)

    return JSONResponse({"success": True, "status": status})


@router.get("/caseload", response_class=HTMLResponse)
async def assignments_caseload(request: Request, user: dict = Depends(require_login)):
    from web.app import render

    try:
        matters, _, _ = await run_in_threadpool(_load, user)
    except RuntimeError as e:
        return render(request, "client_assignment_caseload.html", error=str(e), attorney_chart=None, paralegal_chart=None)

    attorney_counts, paralegal_counts = client_assignment.build_caseload(matters)
    return render(
        request, "client_assignment_caseload.html", error=None,
        attorney_chart=build_pie_chart(attorney_counts),
        paralegal_chart=build_pie_chart(paralegal_counts),
    )


@router.get("/report", response_class=HTMLResponse)
async def assignments_report(request: Request, view: str = "missing", status: str = "open", user: dict = Depends(require_login)):
    from web.app import render

    status = _clean_status(status)
    try:
        matters, _, _ = await run_in_threadpool(_load, user, status)
    except RuntimeError as e:
        return render(request, "client_assignment_report.html", error=str(e), matters=None, matter_status=status)

    if view == "missing":
        matters = [m for m in matters if m.missing_any]

    matters_sorted = sorted(matters, key=lambda m: m.display_number)

    # Written on every view so the download link always matches what's on
    # screen right now — keyed by `view` (missing/all) so switching views
    # doesn't require re-visiting the page before downloading the other one
    # (and by matter status, for the same reason).
    csv_path = Path("output") / f"client_assignment_report_{view}_{status}_{datetime.today().strftime('%Y-%m-%d')}.csv"
    await run_in_threadpool(client_assignment.write_report_csv, matters_sorted, csv_path)

    return render(
        request, "client_assignment_report.html", error=None,
        matters=matters_sorted, view=view, matter_status=status,
    )


@router.get("/report/download")
async def assignments_report_download(view: str = "missing", status: str = "open", user: dict = Depends(require_login)):
    status = _clean_status(status)
    path = Path("output") / f"client_assignment_report_{view}_{status}_{datetime.today().strftime('%Y-%m-%d')}.csv"
    if not path.exists():
        return HTMLResponse("No report generated yet — visit the report page first.", status_code=404)
    return FileResponse(path, filename=path.name, media_type="text/csv")

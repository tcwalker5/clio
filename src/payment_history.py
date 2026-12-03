"""
payment_history.py — Per-matter payment history for a client: every bill,
the payments and credits applied to each (amount, date, how it was paid),
and what's still due. Read-only; nothing is written to Clio.

Built 2026-12-02 (Ted) for clients asking for "a historical breakdown of
what has been paid." Dashboard page: /payment-history (routes_payment_history.py),
with a Copy for email button. Doc: reference/billing-monitors.md "Payment History".

Data (confirmed live 2026-12-02, not just from the spec):
- Bills: /bills.json?matter_id=..., kept only when state is "paid" or
  "awaiting_payment" and kind is "revenue_kind". Clio keeps deleted/void
  copies, sometimes reusing the same invoice number (e.g. 31434 existed as
  both deleted and paid on one matter), and trust_kind "bills" are retainer
  deposit/replenishment requests, not bills for work.
- Payments/credits: /allocations.json?matter_id=...&status=valid. One row
  per piece of a payment or credit memo applied to one bill, so a payment
  split across bills shows under each with its own amount.
- Method: source_bank_account type "Trust" means it was paid from the
  retainer. Otherwise Allocation.payment_type covers Clio Payments online
  payments ("card", "bank" = eCheck, "buy_now_pay_later";
  PAYMENT_METHOD_LABELS). A payment recorded by hand has no payment_type;
  its method is Payment.payment_source_type (check, cash, wire_transfer,
  ach, zelle, ...; SOURCE_TYPE_LABELS), read in one batched
  /payments.json?ids[]= call per matter. Parent type CreditMemo is a credit
  (courtesy credit, write-off), shown as a credit, not a payment.
- Credit card processing fees are a separate charge (Ted, 2026-12-02) that
  never appears in Clio billing: card deposits matched the amounts applied
  to bills exactly in a live check, so they're never counted here.

Usage:
  uv run src/payment_history.py --matter-id 123 [--start 2026-09-01] [--end 2026-11-30]
"""

import argparse
import csv
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

from clio_token import CLIO_AUTH

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_PATH)

BASE_URL = os.getenv("CLIO_BASE_URL", "https://app.clio.com").rstrip("/")
API = f"{BASE_URL}/api/v4"

BILL_STATES = {"paid", "awaiting_payment"}
BILL_FIELDS = "id,number,issued_at,due_at,total,balance,state,kind"
ALLOCATION_FIELDS = (
    "id,date,amount,payment_type,description,voided_at,"
    "bill{id},source_bank_account{type},parent"
)

# Client-facing wording for how a payment was made. Edit here.
RETAINER_LABEL = "Paid from retainer (trust)"
# Allocation.payment_type: only set for Clio Payments (online) payments.
PAYMENT_METHOD_LABELS = {
    "card": "Credit card",
    "bank": "eCheck",
    "buy_now_pay_later": "Pay over time",
}
# Payment.payment_source_type: the method staff pick when recording a
# payment by hand. Full enum per reference/openapi.json's Payment_base
# (2026-12-02). "other"/blank fall back to GENERIC_PAYMENT_LABEL rather than
# a guess. In live data since 2026-06-01 only check, other, wire_transfer
# and bank_account actually occurred.
SOURCE_TYPE_LABELS = {
    "check": "Check",
    "cash": "Cash",
    "wire_transfer": "Wire transfer",
    "ach": "ACH / bank transfer",
    "eft": "ACH / bank transfer",
    "bank_account": "ACH / bank transfer",
    "direct_payment": "ACH / bank transfer",
    "credit_card": "Credit card",
    "echeck": "eCheck",
    "zelle": "Zelle",
    "venmo": "Venmo",
    "paypal": "PayPal",
    "cash_app": "Cash App",
    "lawpay": "LawPay",
    "interac_etransfer": "Interac e-Transfer",
    "other": None,
    None: None,
}
GENERIC_PAYMENT_LABEL = "Payment"
CREDIT_LABEL = "Credit"


@dataclass
class Application:
    """One payment or credit applied to one bill."""
    date: str  # YYYY-MM-DD
    amount: float
    method: str  # client-facing label
    is_credit: bool
    description: str = ""

    @property
    def date_display(self) -> str:
        return format_date(self.date)


@dataclass
class BillHistory:
    bill_id: int
    number: str
    issued_at: str
    total: float
    clio_balance: float
    applications: list[Application] = field(default_factory=list)

    @property
    def issued_display(self) -> str:
        return format_date(self.issued_at)

    @property
    def paid(self) -> float:
        return round(sum(a.amount for a in self.applications if not a.is_credit), 2)

    @property
    def credited(self) -> float:
        return round(sum(a.amount for a in self.applications if a.is_credit), 2)

    @property
    def balance(self) -> float:
        return round(self.total - self.paid - self.credited, 2)

    @property
    def balance_mismatch(self) -> bool:
        """Our sum disagrees with Clio's own balance: something applied to
        this bill isn't coming through (fail loud, don't paper over it)."""
        return abs(self.balance - self.clio_balance) > 0.005


@dataclass
class History:
    bills: list[BillHistory]  # bills shown, after filters
    all_bills: list[BillHistory]  # every bill on the matter, for the picker

    @property
    def total_billed(self) -> float:
        return round(sum(b.total for b in self.bills), 2)

    @property
    def total_paid(self) -> float:
        return round(sum(b.paid for b in self.bills), 2)

    @property
    def total_credited(self) -> float:
        return round(sum(b.credited for b in self.bills), 2)

    @property
    def total_balance(self) -> float:
        return round(sum(b.balance for b in self.bills), 2)

    @property
    def paid_from_retainer(self) -> float:
        return round(sum(a.amount for b in self.bills for a in b.applications if a.method == RETAINER_LABEL), 2)

    @property
    def any_card(self) -> bool:
        return any(a.method == PAYMENT_METHOD_LABELS["card"] for b in self.bills for a in b.applications)


def format_date(iso: str) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso[:10])
    return f"{d.month}/{d.day}/{d.year}"


def build_session() -> requests.Session:
    session = requests.Session()
    session.auth = CLIO_AUTH
    return session


RETRY_DELAYS = [5, 15, 30, 60]  # seconds; Clio allows 50 requests/minute


def _get(session: requests.Session, url: str, params: dict | None = None) -> requests.Response:
    """GET with retry on 429, honoring Clio's Retry-After when it sends one."""
    for delay in [0, *RETRY_DELAYS]:
        if delay:
            time.sleep(delay)
        resp = session.get(url, params=params)
        if resp.status_code != 429:
            return resp
        retry_after = resp.headers.get("Retry-After", "")
        logging.warning("Rate limited on %s (Retry-After %s)", url, retry_after or "?")
        if retry_after.isdigit():
            time.sleep(int(retry_after))
    return resp


def _get_all(session: requests.Session, url: str, params: dict) -> list[dict]:
    """Follow meta.paging.next as a full URL (see reference/clio-api.md)."""
    out: list[dict] = []
    resp = _get(session, url, params)
    while True:
        if resp.status_code != 200:
            raise RuntimeError(f"Clio request failed: {url} {resp.status_code} {resp.text[:200]}")
        body = resp.json()
        out.extend(body.get("data", []))
        nxt = (body.get("meta") or {}).get("paging", {}).get("next")
        if not nxt:
            return out
        resp = _get(session, nxt)


def _needs_source_type(alloc: dict) -> bool:
    """A payment recorded by hand: not a credit, not from trust, and not a
    Clio Payments (online) payment."""
    return ((alloc.get("parent") or {}).get("type") == "Payment"
            and (alloc.get("source_bank_account") or {}).get("type") != "Trust"
            and not alloc.get("payment_type"))


def fetch_payment_source_types(session: requests.Session, payment_ids: list[int]) -> dict[int, str | None]:
    """payment id -> Payment.payment_source_type. /payments.json isn't in the
    spec's path list but works (confirmed live 2026-12-02). Filter by ids[]
    only: its matter_id param is silently ignored (returned every payment in
    the account), so never rely on it."""
    result: dict[int, str | None] = {}
    for i in range(0, len(payment_ids), 100):
        chunk = payment_ids[i:i + 100]
        for p in _get_all(session, f"{API}/payments.json",
                          {"ids[]": chunk, "limit": 200, "fields": "id,payment_source_type"}):
            result[int(p["id"])] = p.get("payment_source_type")
    return result


def method_label(alloc: dict, source_types: dict[int, str | None]) -> tuple[str, bool]:
    """(client-facing label, is_credit) for one allocation."""
    if (alloc.get("parent") or {}).get("type") == "CreditMemo":
        return CREDIT_LABEL, True
    if (alloc.get("source_bank_account") or {}).get("type") == "Trust":
        return RETAINER_LABEL, False
    ptype = alloc.get("payment_type")
    if ptype:
        if ptype not in PAYMENT_METHOD_LABELS:
            raise RuntimeError(f"Unmapped payment_type {ptype!r} on allocation {alloc.get('id')} — add it to PAYMENT_METHOD_LABELS")
        return PAYMENT_METHOD_LABELS[ptype], False
    stype = source_types.get(int(alloc["parent"]["id"]))
    if stype not in SOURCE_TYPE_LABELS:
        raise RuntimeError(f"Unmapped payment_source_type {stype!r} on allocation {alloc.get('id')} — add it to SOURCE_TYPE_LABELS")
    return SOURCE_TYPE_LABELS[stype] or GENERIC_PAYMENT_LABEL, False


def fetch_matter_history(session: requests.Session, matter_id: int) -> list[BillHistory]:
    """Every paid/unpaid revenue bill on the matter with its payments and
    credits, oldest bill first, payments oldest first."""
    raw_bills = _get_all(session, f"{API}/bills.json", {"matter_id": matter_id, "limit": 200, "fields": BILL_FIELDS})
    bills = {
        int(b["id"]): BillHistory(
            bill_id=int(b["id"]), number=b.get("number") or "", issued_at=b.get("issued_at") or "",
            total=float(b.get("total") or 0), clio_balance=float(b.get("balance") or 0),
        )
        for b in raw_bills
        if b.get("state") in BILL_STATES and b.get("kind") == "revenue_kind"
    }
    allocations = [
        a for a in _get_all(session, f"{API}/allocations.json",
                            {"matter_id": matter_id, "status": "valid", "limit": 200, "fields": ALLOCATION_FIELDS})
        if not a.get("voided_at")
        # applied to a trust request or a deleted/void bill
        and int((a.get("bill") or {}).get("id") or 0) in bills
    ]
    manual_ids = sorted({int(a["parent"]["id"]) for a in allocations if _needs_source_type(a)})
    source_types = fetch_payment_source_types(session, manual_ids) if manual_ids else {}
    for a in allocations:
        bill = bills[int(a["bill"]["id"])]
        label, is_credit = method_label(a, source_types)
        bill.applications.append(Application(
            date=a.get("date") or "", amount=float(a.get("amount") or 0), method=label,
            is_credit=is_credit, description=(a.get("description") or "").strip() if is_credit else "",
        ))
    result = sorted(bills.values(), key=lambda b: (b.issued_at, b.number))
    for b in result:
        b.applications.sort(key=lambda a: a.date)
        if b.balance_mismatch:
            logging.warning("Bill %s: computed balance %.2f != Clio balance %.2f", b.number, b.balance, b.clio_balance)
    return result


def filter_history(bills: list[BillHistory], start: str = "", end: str = "",
                   bill_ids: set[int] | None = None) -> History:
    """Date range: a bill is included if it was issued in the range, or got
    a payment/credit dated in it (so "what did I pay since September" also
    finds an older bill paid then). Every payment on an included bill is
    still shown, so each bill's balance adds up. `bill_ids` narrows to
    specific invoices; None means all."""
    def in_range(d: str) -> bool:
        return bool(d) and (not start or d >= start) and (not end or d <= end)

    shown = []
    for b in bills:
        if bill_ids is not None and b.bill_id not in bill_ids:
            continue
        if (start or end) and not (in_range(b.issued_at) or any(in_range(a.date) for a in b.applications)):
            continue
        shown.append(b)
    return History(bills=shown, all_bills=bills)


def write_csv(history: History, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Invoice", "Date", "Line", "Billed", "Paid/Credited", "Balance"])
        for b in history.bills:
            w.writerow([b.number, b.issued_display, "Invoice", f"{b.total:.2f}", "", ""])
            for a in b.applications:
                w.writerow([b.number, a.date_display, a.method + (f": {a.description}" if a.description else ""), "", f"{a.amount:.2f}", ""])
            w.writerow([b.number, "", "Remaining", "", "", f"{b.balance:.2f}"])
        w.writerow(["Total", "", "", f"{history.total_billed:.2f}", f"{history.total_paid + history.total_credited:.2f}", f"{history.total_balance:.2f}"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--matter-id", type=int, required=True)
    parser.add_argument("--start", default="", help="YYYY-MM-DD")
    parser.add_argument("--end", default="", help="YYYY-MM-DD")
    args = parser.parse_args()
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s",
        handlers=[logging.FileHandler(f"logs/payment_history_{datetime.today():%Y%m%d}.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)],
    )
    history = filter_history(fetch_matter_history(build_session(), args.matter_id), args.start, args.end)
    out = Path("output") / f"payment_history_{args.matter_id}_{datetime.today():%Y-%m-%d}.csv"
    write_csv(history, out)
    print(f"{len(history.bills)} bill(s): billed {history.total_billed:,.2f}, paid {history.total_paid:,.2f}, "
          f"credited {history.total_credited:,.2f}, balance {history.total_balance:,.2f} -> {out}")


if __name__ == "__main__":
    main()

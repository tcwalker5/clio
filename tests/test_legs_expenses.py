import legs_expenses as L
from legs_expenses import MatterData, ParsedInvoice


def test_statement_row_with_orig_dropped_by_ocr():
    # Real OCR, Oct 2026 statement page 2 — the last row lost "Orig." but kept its period.
    text = ("10/30/2026 INV 4L610226. Orig. Amount $125.00. 5.811.45\n"
            "10/30/2026 INV #1610347. . Amount $50.00. 5,861.45\n"
            "10/30/2026 INV #1609332. Orig. Amount $112.00. 112.00 1,003.50\n")
    assert L.parse_statement_page(text) == {"610226": 125.0, "610347": 50.0, "609332": 112.0}


def _inv(page, number, amount, client="ZZTESTCLIENT"):
    return ParsedInvoice(invoice_number=number, page_number=page, date="2026-10-30", client_raw=client,
                         note_text="", statement_amount=amount, is_firm_overhead=False)


MATTERS_RAW = [{"id": 11, "display_number": "ZZTESTCLIENT, ANN"}, {"id": 22, "display_number": "ZZOTHER, BOB"}]
MATTER_DATA = MatterData(matters_raw=MATTERS_RAW, matters={"ZZTESTCLIENT": 11, "ZZOTHER": 22},
                         opposing_party_by_last_name={})


def test_line_edits_change_amount_date_and_matter(tmp_path):
    invoices = [_inv(4, "600001", 100.0), _inv(5, "600002", 50.0)]
    statement = {"600001": 100.0, "600002": 50.0}
    edited = L.apply_manual_overrides(invoices, statement, {}, {4: 90.0}, {4: "2026-10-15"})
    r = L.build_result("t", edited, statement, MATTER_DATA, output_dir=tmp_path, page_matter_overrides={5: 22})
    by_page = {p["page"]: p["data"] for p in r.payloads}
    assert by_page[4]["price"] == 90.0 and by_page[4]["date"] == "2026-10-15" and by_page[4]["matter"]["id"] == 11
    assert by_page[5]["matter"]["id"] == 22 and by_page[5]["price"] == 50.0
    assert r.matter_names[22] == "ZZOTHER, BOB"


def test_changed_matter_resolves_an_unmatched_line(tmp_path):
    invoices = [_inv(4, "600001", 100.0, client="NOSUCHNAME")]
    r = L.build_result("t", invoices, {"600001": 100.0}, MATTER_DATA, output_dir=tmp_path,
                       page_matter_overrides={4: 22})
    assert not r.exceptions and r.payloads[0]["data"]["matter"]["id"] == 22


def test_skipped_line_is_not_posted_but_still_reconciles(tmp_path):
    invoices = [_inv(4, "600001", 100.0), _inv(5, "600002", 50.0)]
    statement = {"600001": 100.0, "600002": 50.0}
    r = L.build_result("t", invoices, statement, MATTER_DATA, output_dir=tmp_path, skipped_pages={5})
    assert [p["page"] for p in r.payloads] == [4]
    assert [p["page"] for p in r.skipped] == [5]
    assert r.reconciliation_ok

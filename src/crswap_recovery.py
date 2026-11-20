"""
crswap_recovery.py — Recover documents that Clio Drive left at 0 bytes.

Background (2026-11-19): saving a NEW file to Clio Drive (H:) from Chrome, Edge, new
Outlook, Teams, or anything else built on Chromium writes the real content to
"<name>.crswap" and then renames it over the target. Clio Drive fails that final
rename, so Clio ends up with a 0-byte "<name>" document plus one or more complete
"<name>.crswap" / "<name>.1.crswap" documents beside it in the same folder.

This script, per matter folder:
  1. Finds every *.crswap document in Clio (whole account, via the documents search).
  2. Finds the target document with the original name in the same parent folder.
  3. If the target's latest version is 0 bytes and the swap content is complete,
     uploads the swap's bytes as a NEW VERSION of the target (same name, folder and
     id — nothing is created alongside, nothing overwritten that has content), then
     downloads it back and confirms the content matches byte-for-byte.
     Clio refuses versions for some types (jpg/heic/m4a/eml: 422
     UnversionableDocumentError) — those are uploaded as a new document with the
     same name in the same folder, verified, and only then is the 0-byte original
     trashed (Clio's DELETE is a soft delete, restorable for 30 days).

Swap files are never deleted here — that's a separate step after a human has
checked the recovered documents.

Default is dry-run (reads only, including downloading the swap content to check it).
    uv run src/crswap_recovery.py              # dry run, writes output/crswap_recovery_<ts>.csv
    uv run src/crswap_recovery.py --live       # perform the uploads
    uv run src/crswap_recovery.py --live --only 123,456   # just these target document ids

Document contents are only held in memory between download and upload — never
written to disk, never logged.
"""

import argparse
import collections
import csv
import hashlib
import logging
import mimetypes
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()
from clio_token import BASE_URL, CLIO_AUTH  # noqa: E402

API = f"{BASE_URL}/api/v4"
ROOT = Path(__file__).resolve().parent.parent
SWAP_RE = re.compile(r"^(?P<base>.+?)(?:\.\d+)?\.crswap$", re.IGNORECASE)
DOC_FIELDS = (
    "id,name,deleted_at,parent{id,name},matter{id,display_number},"
    "latest_document_version{id,size,fully_uploaded,content_type}"
)

# Magic-byte checks for "is this swap content complete?" — explicit, editable.
# An extension not listed here only gets the "non-empty" check and is flagged for a look.
SIGNATURES = {
    "pdf": lambda b: b.startswith(b"%PDF") and b"%%EOF" in b[-2048:],
    "zip": lambda b: b.startswith(b"PK"),
    "docx": lambda b: b.startswith(b"PK"),
    "xlsx": lambda b: b.startswith(b"PK"),
    "doc": lambda b: b.startswith(bytes.fromhex("D0CF11E0A1B11AE1")),
    # End marker anywhere, not necessarily last: Samsung phones append a "SEFT"
    # metadata trailer after the image's FFD9 (seen on a real screenshot 2026-11-19).
    "jpg": lambda b: b.startswith(b"\xff\xd8") and b"\xff\xd9" in b,
    "jpeg": lambda b: b.startswith(b"\xff\xd8") and b"\xff\xd9" in b,
    "png": lambda b: b.startswith(b"\x89PNG"),
    "heic": lambda b: b[4:8] == b"ftyp",
    "m4a": lambda b: b[4:8] == b"ftyp",
    "mp4": lambda b: b[4:8] == b"ftyp",
}
EXTRA_TYPES = {"heic": "image/heic", "m4a": "audio/mp4", "eml": "message/rfc822"}


def get(session, url, **params):
    while True:
        r = session.get(url, params=params or None, timeout=120)
        if r.status_code == 429:
            wait = int(r.headers.get("Retry-After", 30)) + 1
            logging.info("429 rate limited, waiting %ss", wait)
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r


def list_all(session, url, **params):
    """Follow meta.paging.next as a full URL (see reference/clio-api.md)."""
    out, r = [], get(session, url, **params)
    while True:
        body = r.json()
        out += body["data"]
        nxt = (body.get("meta") or {}).get("paging", {}).get("next")
        if not nxt:
            return out
        r = get(session, nxt)


def size_of(doc):
    return (doc.get("latest_document_version") or {}).get("size")


def download(session, doc_id) -> bytes:
    return get(session, f"{API}/documents/{doc_id}/download.json").content


def content_type_for(name, declared):
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return declared or EXTRA_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


class Unversionable(Exception):
    """Clio refuses new versions for some file types (confirmed 2026-11-19: jpg, heic,
    m4a, eml all return 422 UnversionableDocumentError)."""


def upload(session, target, data: bytes, content_type: str, as_new_document=False) -> int:
    """Upload as a new version of target, or (as_new_document) as a fresh document with
    the same name in target's folder. Returns the document id that holds the content."""
    parent = ({"id": target["parent"]["id"], "type": "Folder"} if as_new_document
              else {"id": target["id"], "type": "Document"})
    payload = {"data": {
        "name": target["name"], "filename": target["name"],
        "parent": parent, "content_type": content_type,
    }}
    params = {"fields": "id,latest_document_version{id,uuid,put_url,version_number}"}
    logging.info("POST documents.json %s %s (%s, %s, %d bytes)",
                 "new document beside" if as_new_document else "new version of",
                 target["id"], target["name"], content_type, len(data))
    r = session.post(f"{API}/documents.json", json=payload, params=params, timeout=120)
    logging.info("Response %s %s", r.status_code, r.text[:300])
    if r.status_code == 422 and "UnversionableDocumentError" in r.text:
        raise Unversionable(r.text[:200])
    if r.status_code != 201:
        raise RuntimeError(f"create failed: {r.status_code} {r.text[:300]}")
    doc = r.json()["data"]
    if not as_new_document and doc["id"] != target["id"]:
        raise RuntimeError(f"Clio returned a different document id {doc['id']} — expected a version of {target['id']}")
    v = doc["latest_document_version"]
    # Same signed-header requirement as equalizer/clio_documents.py.
    put = requests.put(v["put_url"], data=data, timeout=600, headers={
        "Content-Type": content_type, "x-amz-server-side-encryption": "AES256"})
    doc_id = doc["id"]
    logging.info("PUT content for %s -> %s", doc_id, put.status_code)
    if put.status_code not in (200, 201, 204):
        raise RuntimeError(f"upload PUT failed: {put.status_code} {put.text[:300]}")
    p = session.patch(f"{API}/documents/{doc_id}.json",
                      json={"data": {"uuid": v["uuid"], "fully_uploaded": True}}, timeout=120)
    logging.info("PATCH fully_uploaded %s -> %s", doc_id, p.status_code)
    if p.status_code != 200:
        raise RuntimeError(f"mark fully_uploaded failed: {p.status_code} {p.text[:300]}")
    return doc_id


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--live", action="store_true", help="perform uploads (default is dry run)")
    ap.add_argument("--only", help="comma-separated target document ids to limit to")
    args = ap.parse_args()
    only = {int(x) for x in args.only.split(",")} if args.only else None

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    (ROOT / "logs").mkdir(exist_ok=True)
    (ROOT / "output").mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[
        logging.FileHandler(ROOT / "logs" / f"crswap_recovery_{ts}.log", encoding="utf-8"),
        logging.StreamHandler(sys.stderr)])
    logging.info("Mode: %s", "LIVE" if args.live else "DRY RUN")

    session = requests.Session()
    session.auth = CLIO_AUTH

    swaps = [d for d in list_all(session, f"{API}/documents.json", query="crswap", fields=DOC_FIELDS, limit=200)
             if SWAP_RE.match(d["name"]) and not d.get("deleted_at")]
    logging.info("Found %d .crswap documents", len(swaps))

    groups = collections.defaultdict(list)
    for d in swaps:
        groups[((d.get("parent") or {}).get("id"), SWAP_RE.match(d["name"])["base"])].append(d)

    folder_cache = {}
    rows = []
    for (parent_id, base), group in sorted(groups.items(), key=lambda kv: kv[0][1].lower()):
        matter = (group[0].get("matter") or {}).get("display_number", "")
        row = dict(matter=matter, document=base, folder=(group[0].get("parent") or {}).get("name", ""),
                   target_id="", target_size="", swap_ids=";".join(str(d["id"]) for d in group),
                   swap_sizes=";".join(str(size_of(d)) for d in group), status="", detail="")
        rows.append(row)

        if parent_id not in folder_cache:
            folder_cache[parent_id] = list_all(session, f"{API}/documents.json",
                                               parent_id=parent_id, fields=DOC_FIELDS, limit=200)
        targets = [d for d in folder_cache[parent_id] if d["name"] == base and not d.get("deleted_at")]
        if len(targets) != 1:
            row["status"] = "NO TARGET" if not targets else "MULTIPLE TARGETS"
            row["detail"] = ";".join(f"{t['id']}={size_of(t)}" for t in targets)
            continue
        target = targets[0]
        row["target_id"], row["target_size"] = target["id"], size_of(target)
        if only and target["id"] not in only:
            row["status"] = "SKIPPED (--only)"
            continue
        if size_of(target) != 0:
            row["status"] = "OK — target has content"
            continue

        candidates = [d for d in group if size_of(d)]
        if not candidates:
            row["status"] = "MANUAL — swap files empty too"
            continue
        blobs = {d["id"]: download(session, d["id"]) for d in candidates}
        hashes = {hashlib.sha256(b).hexdigest() for b in blobs.values()}
        if len(hashes) > 1:
            row["status"] = "MANUAL — swap copies differ"
            continue
        data = next(iter(blobs.values()))
        if any(len(b) != size_of(d) for d, b in zip(candidates, blobs.values())):
            row["status"] = "MANUAL — download size differs from Clio's recorded size"
            continue
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        check = SIGNATURES.get(ext)
        if check and not check(data):
            row["status"] = f"MANUAL — swap content doesn't look like a complete .{ext}"
            continue
        row["detail"] = f"{len(data)} bytes, sha256 {next(iter(hashes))[:12]}" + ("" if check else f", no format check for .{ext}")

        if not args.live:
            row["status"] = "WOULD RECOVER"
            continue
        try:
            ctype = content_type_for(base, (target.get("latest_document_version") or {}).get("content_type"))
            try:
                doc_id, replaced = upload(session, target, data, ctype), False
            except Unversionable:
                # New document with the same name beside the 0-byte one; the 0-byte one
                # is trashed (Clio soft delete, restorable 30 days) only after the new
                # copy's content is verified byte-for-byte.
                doc_id, replaced = upload(session, target, data, ctype, as_new_document=True), True
            got = download(session, doc_id)
            if hashlib.sha256(got).digest() != hashlib.sha256(data).digest():
                row["status"] = "ERROR — content after upload doesn't match"
                row["detail"] += f"; document {doc_id} holds {len(got)} bytes"
            elif replaced:
                d = session.delete(f"{API}/documents/{target['id']}.json", timeout=120)
                logging.info("DELETE (trash) 0-byte original %s -> %s", target["id"], d.status_code)
                row["status"] = ("RECOVERED AS NEW DOCUMENT" if d.status_code in (200, 204)
                                 else f"RECOVERED AS NEW DOCUMENT — couldn't trash 0-byte original ({d.status_code})")
                row["detail"] += f"; new document {doc_id}, 0-byte original {target['id']} trashed"
            else:
                row["status"] = "RECOVERED"
        except Exception as e:  # continue on failure, per project safety rules
            logging.exception("Recovery failed for %s", target["id"])
            row["status"] = f"ERROR — {e}"[:300]

    out = ROOT / "output" / f"crswap_recovery_{ts}{'' if args.live else '_dryrun'}.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys() if rows else ["status"])
        w.writeheader()
        w.writerows(rows)
    counts = collections.Counter(r["status"].split(" — ")[0] for r in rows)
    logging.info("Summary: %s", dict(counts))
    logging.info("Report: %s", out)


if __name__ == "__main__":
    main()

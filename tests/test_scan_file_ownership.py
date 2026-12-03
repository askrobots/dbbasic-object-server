"""A scan reads only the document intake stored for it, under its owner.

system_scan_processor runs as the system and reads a user's file bytes
straight from storage, then writes the text it read onto the scan row, so
it is the only gate between a scan and a file. The suspicion was a confused
deputy: write a scan row naming somebody else's file and owner, let the
hourly pass OCR it, read the text off your own row.

Measured before the fix: over the record API that row could not be made
(a create naming another owner is refused, and so is an update moving a
row to another owner), and a caller's own row naming another user's file
id failed to read, because bytes live under user_files/{owner}/. What did
work: action_scan_ingest preferred the body's owner_id to the caller's
identity, so any signed-in user (and with enforcement off, too) could file
a scan, and store its bytes, under anybody's account.

Now: the processor opens only scan-{id} under the scan's owner, the name
ingest gives the bytes it stores, and fails any other scan without opening
anything; file_id is read_only; ingest files the scan under the caller.
"""

from __future__ import annotations

import base64
import sys
import types

import pytest
from test_findings_access_control import _json, _text, make_site  # noqa: F401

import object_records
import object_user_files

SECRET = b"ALICE PRIVATE MEDICAL BILL TOTAL 999.00"


@pytest.fixture
def tesseract(monkeypatch):
    """pytesseract and PIL as the processor imports them: 'OCR' returns the
    bytes as text, so whatever file was opened shows up on the scan."""
    pil = types.ModuleType("PIL")
    image = types.ModuleType("PIL.Image")
    image.open = lambda handle: handle.read()
    pil.Image = image
    tess = types.ModuleType("pytesseract")
    tess.image_to_string = lambda img: img.decode("utf-8", "replace")
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", image)
    monkeypatch.setitem(sys.modules, "pytesseract", tess)


def _box(make_site, monkeypatch, mode):
    site = make_site("app-intake", "app-finance", "app-files")
    users = {name: site.user(name) for name in ("alice", "bob")}
    site.create("files", {"id": "f-alice", "filename": "medical.png",
                          "content_type": "image/png", "size": str(len(SECRET)),
                          "is_public": "false", "owner_id": "alice"})
    object_user_files.save_file("alice", "f-alice", SECRET, base_dir=site.data)
    if mode == "off":
        monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    return site, users


def _process(site):
    response = site.execute("system_scan_processor", {"engine": "tesseract"}, site.admin)
    assert response.status == 200, _text(response)
    return _json(response)


def _alice_files(site):
    return sorted(p.name for p in (site.data / "user_files" / "alice").iterdir())


# --- the record API ---------------------------------------------------------

@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_a_scan_cannot_be_created_under_another_owner(make_site, monkeypatch, mode):
    site, users = _box(make_site, monkeypatch, mode)
    response = site.call("/collections/scans/records", "POST",
                         {"id": "s-forged", "owner_id": "alice", "file_id": "f-alice",
                          "status": "pending"}, users["bob"])
    assert response.status in (401, 403), _text(response)
    assert not [row for row in site.rows("scans") if row["id"] == "s-forged"]


def test_a_scan_cannot_name_a_file_or_move_to_another_owner(make_site, monkeypatch):
    site, users = _box(make_site, monkeypatch, "enforced")
    bob = users["bob"]
    named = site.call("/collections/scans/records", "POST",
                      {"id": "s-named", "file_id": "f-alice", "status": "pending"}, bob)
    assert named.status in (400, 403), _text(named)

    own = site.call("/collections/scans/records", "POST",
                    {"id": "s-own", "status": "pending"}, bob)
    assert own.status == 201, _text(own)
    assert site.row("scans", "s-own")["owner_id"] == "bob"
    for change in ({"owner_id": "alice"}, {"file_id": "f-alice"},
                   {"owner_id": "alice", "file_id": "f-alice"}):
        response = site.call("/collections/scans/records/s-own", "PUT", change, bob)
        assert response.status in (400, 403), (change, _text(response))
    row = site.row("scans", "s-own")
    assert (row["owner_id"], row["file_id"]) == ("bob", "")


# --- the processor ----------------------------------------------------------

@pytest.mark.parametrize("owner", ["bob", "alice"])
def test_the_processor_reads_no_file_but_the_scans_own(make_site, monkeypatch, tesseract, owner):
    """A row written below the record API (an import, a restore, an
    on_behalf grant) naming another file is failed without being opened:
    another user's file under a forged owner, or a file id that is not
    this scan's, under the scan's own owner."""
    site, _users = _box(make_site, monkeypatch, "enforced")
    object_records.create_collection_record(
        "scans", {"id": "s-planted", "owner_id": owner, "file_id": "f-alice",
                  "status": "pending"}, base_dir=site.data, preserve_read_only=True)
    if owner == "bob":   # bytes of the same name in bob's folder: still not his scan's
        object_user_files.save_file("bob", "f-alice", SECRET, base_dir=site.data)

    result = _process(site)
    row = site.row("scans", "s-planted")
    assert row["status"] == "error"
    assert row["ocr_text"] == "" and row["extracted"] == ""
    for leaked in ("f-alice", "medical", "ALICE", "999"):
        assert leaked not in row["error"] and leaked not in str(result)
    assert "not read" in row["error"]
    assert _process(site)["considered"] == 0     # failed, not retried forever


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_a_signed_in_user_cannot_run_the_processor(make_site, monkeypatch, tesseract, mode):
    """A pass spends the owner's AI budget and touches every pending scan,
    so the processor asks for itself who may start one: with enforcement
    off it used to run for any signed-in user."""
    site, users = _box(make_site, monkeypatch, mode)
    object_records.create_collection_record(
        "scans", {"id": "s-waiting", "owner_id": "alice", "file_id": "scan-s-waiting",
                  "status": "pending"}, base_dir=site.data, preserve_read_only=True)
    object_user_files.save_file("alice", "scan-s-waiting", b"TOTAL 4.00", base_dir=site.data)
    response = site.execute("system_scan_processor", {"engine": "tesseract"}, users["bob"])
    assert response.status == 403, _text(response)
    row = site.row("scans", "s-waiting")
    assert (row["status"], row["attempts"], row["ocr_text"]) == ("pending", "0", "")
    assert _process(site)["extracted"] == 1      # an admin still may


# --- ingest -----------------------------------------------------------------

@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_ingest_refuses_to_file_a_scan_under_another_user(make_site, monkeypatch, mode):
    site, users = _box(make_site, monkeypatch, mode)
    before = _alice_files(site)
    response = site.execute(
        "action_scan_ingest",
        {"content_base64": base64.b64encode(b"planted").decode(), "owner_id": "alice"},
        users["bob"])
    assert response.status == 403, _text(response)
    assert site.rows("scans") == []
    assert _alice_files(site) == before


def test_an_admin_may_still_ingest_for_somebody(make_site, monkeypatch):
    site, _users = _box(make_site, monkeypatch, "enforced")
    response = site.execute("action_scan_ingest", {"text": "TOTAL 1.00", "owner_id": "alice"},
                            site.admin)
    assert response.status == 200, _text(response)
    assert site.row("scans", _json(response)["scan_id"])["owner_id"] == "alice"


# --- the honest path, end to end over HTTP ----------------------------------

@pytest.mark.parametrize("send_own_id", [False, True])
def test_an_owner_scans_their_own_receipt(make_site, monkeypatch, tesseract, send_own_id):
    site, users = _box(make_site, monkeypatch, "enforced")
    payload = {"content_base64": base64.b64encode(b"CAFE\nTOTAL 8.99\n").decode(),
               "filename": "receipt.png"}
    if send_own_id:
        payload["owner_id"] = "bob"
    response = site.execute("action_scan_ingest", payload, users["bob"])
    assert response.status == 200, _text(response)
    scan_id = _json(response)["scan_id"]
    row = site.row("scans", scan_id)
    assert (row["owner_id"], row["file_id"]) == ("bob", f"scan-{scan_id}")

    _process(site)
    read = site.call(f"/collections/scans/records/{scan_id}", headers=users["bob"])
    assert read.status == 200, _text(read)
    record = _json(read)["record"]
    assert record["status"] == "extracted" and record["error"] == ""
    assert "TOTAL 8.99" in record["ocr_text"] and record["ocr_engine"] == "tesseract"
    assert site.call(f"/collections/scans/records/{scan_id}",
                     headers=users["alice"]).status == 404

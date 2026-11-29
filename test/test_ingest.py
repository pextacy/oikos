"""Box/ingest robustness: removed files, cross-source duplicates, per-file error isolation, size limits."""

import json

import pytest

from oikos import box, config, ingest, store

BILL = ("Nimbus Fiber - Monthly Statement\nVendor: Nimbus Fiber\nAmount due: $64.99\n"
        "Due date: December 8, 2026\nBilled monthly.\n")
POLICY = ("Mutuelle Clairval - Contrat d'assurance habitation\nAssureur : Mutuelle Clairval Assurances\n"
          "Cotisation annuelle : 486,00 € par an\nLe contrat se renouvelle par tacite reconduction à chaque échéance.\n"
          "Échéance annuelle : 15 janvier 2027.\nVous pouvez résilier votre contrat avec un préavis de deux mois.\n")


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    d = tmp_path / "inbox"
    d.mkdir()
    monkeypatch.setattr(box, "primary_source", lambda: box.LocalSource(d))
    return d


def _doc(name):
    return store.one("SELECT * FROM documents WHERE name=? ORDER BY ingested_at LIMIT 1", (name,))


def _obligations(doc_id):
    return store.one("SELECT COUNT(*) n FROM obligations WHERE doc_id=?", (doc_id,))["n"]


def test_ingest_international_document(inbox):
    (inbox / "policy.txt").write_text(POLICY, encoding="utf-8")
    res = ingest.poll()
    assert res[0].ingested == ["policy.txt"] and not res[0].errors
    row = _doc("policy.txt")
    x = json.loads(row["extraction"])
    assert x["amount"] == {"value": 486.0, "currency": "EUR"} and x["language"] == "fr" and x["country"] == "FR"
    assert x["notice_period_days"] == 60 and x["dates"]["notice_deadline"] == "2026-11-16"


def test_deleted_file_is_marked_removed_and_restored(inbox):
    (inbox / "bill.txt").write_text(BILL)
    ingest.poll()
    row = _doc("bill.txt")
    assert row["status"] == "ingested" and _obligations(row["id"]) > 0
    ingest.docmeta.set_notes(row["id"], "keep me")
    (inbox / "bill.txt").unlink()
    res = ingest.poll()
    assert res[0].removed == ["bill.txt"]
    row = _doc("bill.txt")
    assert row["status"] == "removed" and _obligations(row["id"]) == 0
    assert store.one("SELECT COUNT(*) n FROM chunks WHERE doc_id=?", (row["id"],))["n"] == 0
    assert ingest.poll()[0].removed == []                       # not reported twice
    (inbox / "bill.txt").write_text(BILL)                       # moved back
    assert ingest.poll()[0].ingested == ["bill.txt"]
    row = _doc("bill.txt")
    assert row["status"] == "ingested" and row["notes"] == "keep me" and _obligations(row["id"]) > 0


def test_file_gone_between_list_and_download(inbox, monkeypatch):
    (inbox / "bill.txt").write_text(BILL)
    ingest.poll()
    (inbox / "bill.txt").write_text(BILL + "\nchanged")
    real_download = box.LocalSource.download

    def vanish(self, f):
        (self.dir / f.source_id).unlink()
        return real_download(self, f)

    monkeypatch.setattr(box.LocalSource, "download", vanish)
    res = ingest.poll()
    assert "bill.txt" in res[0].removed and not res[0].errors
    assert _doc("bill.txt")["status"] == "removed"


def test_same_bytes_across_sources_ingested_once(inbox):
    (inbox / "bill.txt").write_text(BILL)
    up = box.uploads_source().dir
    (up / "bill-copy.txt").write_text(BILL)
    res = ingest.poll()
    assert [r.ingested for r in res] == [["bill.txt"], []]
    assert res[1].duplicates == ["bill-copy.txt"]
    copy = _doc("bill-copy.txt")
    orig = _doc("bill.txt")
    assert copy["status"] == "duplicate" and copy["duplicate_of"] == orig["id"] and _obligations(copy["id"]) == 0
    again = ingest.poll()
    assert sum(len(r.ingested) + len(r.duplicates) for r in again) == 0
    # The original goes away: the copy takes over on the next poll.
    (inbox / "bill.txt").unlink()
    res = ingest.poll()
    assert res[0].removed == ["bill.txt"] and res[1].ingested == ["bill-copy.txt"]
    assert _doc("bill-copy.txt")["status"] == "ingested"


def test_force_poll_keeps_the_original(inbox):
    (inbox / "a.txt").write_text(BILL)
    ingest.poll()
    (inbox / "b.txt").write_text(BILL)
    ingest.poll(force=True)
    assert _doc("a.txt")["status"] == "ingested" and _doc("b.txt")["status"] == "duplicate"


def test_one_bad_file_does_not_stop_the_poll(inbox, monkeypatch):
    (inbox / "a_good.txt").write_text(BILL)
    (inbox / "b_bad.txt").write_text("boom")
    (inbox / "c_good.txt").write_text(POLICY, encoding="utf-8")
    real = box.to_text

    def flaky(name, data):
        if name == "b_bad.txt":
            raise RuntimeError("parser crashed")
        return real(name, data)

    monkeypatch.setattr(box, "to_text", flaky)
    res = ingest.poll()
    assert res[0].ingested == ["a_good.txt", "c_good.txt"]
    assert len(res[0].errors) == 1 and "parser crashed" in res[0].errors[0]
    assert _doc("b_bad.txt")["status"] == "error"
    # Transient errors are retried on the next poll.
    monkeypatch.setattr(box, "to_text", real)
    assert ingest.poll()[0].ingested == ["b_bad.txt"]


def test_error_while_recording_error_is_contained(inbox, monkeypatch):
    (inbox / "a.txt").write_text(BILL)
    (inbox / "b.txt").write_text(BILL + "x")
    monkeypatch.setattr(ingest, "ingest_bytes", lambda f, d: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(ingest, "_record_error", lambda f, e: (_ for _ in ()).throw(RuntimeError("db gone")))
    res = ingest.poll()
    assert len(res[0].errors) == 2


def test_too_large_file_is_skipped_until_it_changes(inbox, monkeypatch):
    cfg = json.loads(config.CONFIG_PATH.read_text())
    cfg["box"]["max_download_mb"] = 0.0001          # ~105 bytes
    config.CONFIG_PATH.write_text(json.dumps(cfg))
    config.load.cache_clear()
    (inbox / "big.txt").write_text(BILL * 5)
    res = ingest.poll()
    assert res[0].errors and "too large" in res[0].errors[0]
    calls = {"n": 0}
    real = box.LocalSource.download

    def counting(self, f):
        calls["n"] += 1
        return real(self, f)

    monkeypatch.setattr(box.LocalSource, "download", counting)
    res = ingest.poll()
    assert res[0].skipped == 1 and calls["n"] == 0 and not res[0].errors


def test_size_limits_defaults():
    assert box.max_download_bytes() == 64 * 1024 * 1024
    assert box.max_upload_bytes() == 50 * 1024 * 1024
    with pytest.raises(box.FileTooLarge):
        box._check_size("x.pdf", 51 * 1024 * 1024, box.max_upload_bytes(), "upload")


class _FakeStream:
    def __init__(self, status, chunks, headers=None):
        self.status_code, self._chunks, self.headers = status, chunks, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self):
        yield from self._chunks


class _FakeClient:
    def __init__(self, stream):
        self._stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def stream(self, method, path):
        return self._stream


def test_box_download_limits_and_gone(monkeypatch):
    src = box.BoxSource()
    f = box.RemoteFile("box", "1", "a.pdf", "", "v", size=None)
    monkeypatch.setattr(src, "_client", lambda: _FakeClient(_FakeStream(200, [b"ab", b"cd"])))
    assert src.download(f) == b"abcd"
    monkeypatch.setattr(src, "_client", lambda: _FakeClient(_FakeStream(404, [])))
    with pytest.raises(box.FileGone):
        src.download(f)
    monkeypatch.setattr(box, "max_download_bytes", lambda: 3)
    monkeypatch.setattr(src, "_client", lambda: _FakeClient(_FakeStream(200, [b"ab", b"cd"])))
    with pytest.raises(box.FileTooLarge):
        src.download(f)
    with pytest.raises(box.FileTooLarge):
        src.download(box.RemoteFile("box", "1", "a.pdf", "", "v", size=10))


def test_box_upload_refuses_oversized(monkeypatch):
    monkeypatch.setattr(box, "max_upload_bytes", lambda: 10)
    with pytest.raises(box.FileTooLarge):
        box.BoxSource().upload("big.pdf", b"x" * 11)


def test_list_failure_does_not_mark_everything_removed(inbox, monkeypatch):
    (inbox / "bill.txt").write_text(BILL)
    ingest.poll()

    def broken(self):
        raise RuntimeError("connector down")

    monkeypatch.setattr(box.LocalSource, "list", broken)
    res = ingest.poll()
    assert res[0].errors and _doc("bill.txt")["status"] == "ingested"

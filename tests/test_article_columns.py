from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO

from fastapi.testclient import TestClient
from pypdf import PdfWriter

from paper_library.api import apply_mendeley, create_app
from paper_library.library import Library
from paper_library.migration import build_preview
from paper_library.store import Store, new_id, operation, stable_id


WRITE = {"X-Paper-Library": "1"}
API = "/api/v1"


def test_article_flags_and_import_date_in_the_library_api(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": "New table paper", "/Author": "A. Example"})
    pdf = BytesIO()
    writer.write(pdf)
    with closing(store.db), TestClient(app) as client:
        legacy = new_id()
        store.commit([operation("article", legacy, "title", "Existing table paper")])
        legacy_url = f"{API}/articles/{legacy}"
        old = client.get(legacy_url).raise_for_status().json()
        assert (old["favorite"], old["read"], old["added_at"]) == (False, False, None)
        assert old["field_versions"]["favorite"] == old["field_versions"]["read"] == []

        favorite = client.patch(legacy_url, headers=WRITE, json={
            "favorite": True, "expected_versions": {"favorite": []},
        }).raise_for_status().json()
        read = client.patch(legacy_url, headers=WRITE, json={
            "read": True, "expected_versions": {"read": []},
        }).raise_for_status().json()
        assert read["favorite"] is True and read["read"] is True
        assert read["field_versions"]["favorite"] == favorite["field_versions"]["favorite"]
        stale = client.patch(legacy_url, headers=WRITE, json={
            "favorite": False, "expected_versions": {"favorite": []},
        })
        assert stale.status_code == 409
        assert stale.json()["detail"]["fields"]["favorite"]["value"] is True
        assert client.patch(legacy_url, headers=WRITE, json={"favorite": 1}).status_code == 400

        files = {"file": ("new.pdf", pdf.getvalue(), "application/pdf")}
        before = datetime.now(timezone.utc)
        article = client.post(f"{API}/imports", headers=WRITE, files=files).raise_for_status().json()["id"]
        after = datetime.now(timezone.utc)
        article_url = f"{API}/articles/{article}"
        added = client.get(article_url).raise_for_status().json()["added_at"]
        assert before <= datetime.fromisoformat(added) <= after
        assert client.patch(article_url, headers=WRITE, json={"added_at": None}).status_code == 400
        repeated = client.post(f"{API}/imports", headers=WRITE, files=files).raise_for_status().json()
        assert repeated["id"] == article and repeated["commit"] is None
        rows = {row["id"]: row for row in client.get(f"{API}/library").raise_for_status().json()["articles"]}
        assert rows[article]["added_at"] == added
        assert rows[legacy]["added_at"] is None
        assert rows[legacy]["favorite"] is True and rows[legacy]["read"] is True


def test_duplicate_import_addition_dates_converge_without_a_conflict(tmp_path):
    first, second = [Store(tmp_path / device) for device in ("first", "second")]
    article = stable_id("table-test", "same-document")
    library_id = new_id()
    with closing(first.db), closing(second.db):
        for store in (first, second):
            store.set_library_id(library_id)
        late = "2026-02-15T09:00:00-03:00"
        early = "2026-02-15T12:15:00+01:00"
        a = first.commit([operation("article", article, "title", "Independent import"),
                          operation("article", article, "added_at", late)])
        b = second.commit([operation("article", article, "title", "Independent import"),
                           operation("article", article, "added_at", early)])
        first.ingest(b)
        second.ingest(a)
        for store in (first, second):
            paper = store.entity("article", article)
            assert paper["added_at"] == "2026-02-15T11:15:00.000000Z"
            assert paper["conflicts"] == {}
            assert store.history[a["id"]]["ops"][-1]["value"] == late
            assert store.history[b["id"]]["ops"][-1]["value"] == early
    reopened = Store(tmp_path / "first")
    with closing(reopened.db):
        paper = reopened.entity("article", article)
        assert paper["added_at"] == "2026-02-15T11:15:00.000000Z"
        assert paper["conflicts"] == {}


def test_migration_retains_only_evidenced_legacy_addition_dates(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    library = Library(tmp_path / "device")
    store = library.store
    legacy = stable_id("mendeley-document", "previously-imported")
    with closing(store.db):
        store.commit([operation("article", legacy, "title", "Existing migration record"),
                      operation("article", legacy, "legacy_id", "previously-imported")])
        preview = build_preview({"documents": [
            {"id": "previously-imported", "title": "Existing migration record",
             "created": "2020-03-19T15:22:05+01:00"},
            {"id": "new-dated", "title": "New migration record", "created": "2019-10-12T10:01:00Z"},
            {"id": "undated", "title": "Migration record with no known addition date", "year": 2018,
             "created": "2018-01-03"},
        ]}, archive, None)
        apply_mendeley(library, preview, {})
        rows = {row["legacy_id"]: row for row in store.entities("article")}
        assert rows["previously-imported"]["added_at"] == "2020-03-19T14:22:05.000000Z"
        assert rows["new-dated"]["added_at"] == "2019-10-12T10:01:00.000000Z"
        assert rows["undated"]["added_at"] is None
        assert rows["undated"]["year"] == 2018
        written = [change["id"] for change in store.commits()]
        apply_mendeley(library, preview, {})
        assert [change["id"] for change in store.commits()] == written

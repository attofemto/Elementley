from contextlib import closing

from fastapi.testclient import TestClient

from paper_library import library as library_module
from paper_library.api import create_app
from verify_latex_collection import collection_bibliography


API = "/api/v1"
WRITE = {"X-Paper-Library": "1"}


def bibtex_request(client, mode, text, **fields):
    return client.post(f"{API}/imports/bibtex/{mode}", headers=WRITE,
                       files={"file": ("references.bib", text.encode("utf-8"), "application/x-bibtex")},
                       data=fields)


def test_bibtex_preview_preserves_keys_and_import_repeats_without_overwriting(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    entries = r"""
    @article{OriginalCase2024,
        title = {Power Modulation},
        author = {Müller, Ada and Rivera, Lucía},
        journal = {Journal of Testing},
        year = {2024},
        file = {archive/Power Modulation.pdf},
    }
    """
    with closing(store.db), TestClient(app) as client:
        collection = client.post(f"{API}/collections", headers=WRITE,
                                 json={"name": "Imported references"}).raise_for_status().json()["id"]
        fields = {"collection_id": collection}
        before = store.commits()
        preview = bibtex_request(client, "preview", entries, **fields).raise_for_status().json()
        reference, = preview["references"]
        assert reference["citation_key"] == "OriginalCase2024"
        assert reference["title"] == "Power Modulation"
        assert reference["authors"] == ["Müller, Ada", "Rivera, Lucía"]
        assert reference["year"] == 2024 and reference["status"] == "new"
        assert store.commits() == before
        assert bibtex_request(client, "apply", entries.replace("Modulation", "Calibration"), sha256=preview["sha256"],
                              **fields).status_code == 409
        assert store.commits() == before

        applied = bibtex_request(client, "apply", entries, sha256=preview["sha256"], **fields).raise_for_status().json()
        assert (applied["created"], applied["filed"], applied["existing"], applied["skipped"]) == (1, 1, 0, 0)
        assert len(store.commits()) == len(before) + 1
        rows = client.get(f"{API}/library", params={"collection": collection}).raise_for_status().json()["articles"]
        paper, = rows
        assert paper["citation_key"] == reference["citation_key"] and not paper["attachments"]
        assert paper["authors"] == reference["authors"] and paper["publication"] == "Journal of Testing"
        bibliography = collection_bibliography(app.state.library, collection).read_text(encoding="utf-8")
        assert "@article{OriginalCase2024," in bibliography

        edited = f"{API}/articles/{paper['id']}"
        client.patch(edited, headers=WRITE, json={"title": "Reviewed local title"}).raise_for_status()
        repeat = bibtex_request(client, "preview", entries, **fields).raise_for_status().json()
        assert repeat["references"][0]["status"] == "existing"
        before = store.commits()
        result = bibtex_request(client, "apply", entries, sha256=repeat["sha256"], **fields).raise_for_status().json()
        assert (result["created"], result["filed"], result["existing"]) == (0, 0, 1)
        assert client.get(edited).raise_for_status().json()["title"] == "Reviewed local title"
        assert store.commits() == before


def test_bibtex_reuses_verified_key_matches_and_flags_distinct_key_collisions(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    entries = """
    @book{ExistingKey, title={Earlier title}, author={Lin, Ada}, year={2026}, doi={10.1234/fixture}}
    @article{sharedKEY, title={Distinct imported article}, author={Jones, Kira}, year={2024}}
    """
    with closing(store.db), TestClient(app) as client:
        collection = client.post(f"{API}/collections", headers=WRITE,
                                 json={"name": "BibTeX fixture"}).raise_for_status().json()["id"]
        library = app.state.library
        existing = library.create_reference({"title": "Curated title", "citation_key": "ExistingKey", "doi": "10.1234/fixture"})
        collision = library.create_reference({"title": "Other source", "citation_key": "SharedKey"}, collection)
        fields = {"collection_id": collection}
        preview = bibtex_request(client, "preview", entries, **fields).raise_for_status().json()
        assert {row["citation_key"]: row["status"] for row in preview["references"]} == {
            "ExistingKey": "existing", "sharedKEY": "duplicate_key",
        }
        result = bibtex_request(client, "apply", entries, sha256=preview["sha256"], **fields).raise_for_status().json()
        assert (result["created"], result["filed"], result["existing"], result["skipped"]) == (1, 2, 1, 0)
        assert any("sharedKEY" in warning for warning in result["warnings"])
        assert library.article(existing)["title"] == "Curated title"
        rows = client.get(f"{API}/library", params={"collection": collection}).raise_for_status().json()["articles"]
        papers = {row["citation_key"]: row for row in rows}
        assert set(papers) == {"ExistingKey", "SharedKey", "sharedKEY"}
        assert papers["SharedKey"]["id"] == collision
        assert all(papers[key]["duplicate_citation_key"] == key for key in ("SharedKey", "sharedKEY"))

        imported = papers["sharedKEY"]
        library.set_trashed(imported["id"], True, imported["field_versions"]["trashed"])
        repeated = bibtex_request(client, "preview", entries, **fields).raise_for_status().json()
        assert next(row for row in repeated["references"] if row["citation_key"] == "sharedKEY")["status"] == "trashed"
        retry = bibtex_request(client, "apply", entries, sha256=repeated["sha256"], **fields).raise_for_status().json()
        assert retry["created"] == 0 and retry["skipped"] == 1
        assert library.article(imported["id"])["trashed"]


def test_bibtex_rejects_an_oversized_sync_record_before_writing(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    entries = "@article{Harness2026, title={Journal for test operation}, year={2026}}"
    with closing(store.db), TestClient(app) as client:
        preview = bibtex_request(client, "preview", entries).raise_for_status().json()
        before, library_id = store.commits(), store.library_id
        with monkeypatch.context() as patch:
            patch.setattr(library_module, "MAX_SYNC_RECORD_BYTES", 512)
            rejected = bibtex_request(client, "apply", entries, sha256=preview["sha256"])
            assert rejected.status_code == 400
            assert "too large to synchronize" in rejected.json()["detail"]
            assert store.commits() == before and store.library_id == library_id
        assert bibtex_request(client, "apply", entries, sha256=preview["sha256"]).raise_for_status().json()["created"] == 1

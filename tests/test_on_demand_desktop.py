"""Desktop sync and file requests with a real catalog and an in-memory WebDAV folder."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha1
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from paper_library import api
from paper_library.library import Library
from paper_library.migration import build_preview
from test_pdf_revisions import API, WRITE, annotate, pdf_note_text
from test_reader_find import pdf_fixture
from test_sync import _URL
from test_sync_on_demand import TrackingFolder, object_url


@contextmanager
def desktop(root):
    app = api.create_app(root, run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app, headers=WRITE) as client:
        yield client, library


@pytest.fixture
def synced(tmp_path, monkeypatch):
    folder = TrackingFolder()
    source = Library(tmp_path / "source")
    main, supplement = tmp_path / "sample.pdf", tmp_path / "sample.csv"
    main.write_bytes(pdf_fixture("Optical experiment with a searchable prism."))
    supplement.write_bytes(b"Column,Units\nIntensity,Counts\n")
    with closing(source.store.db):
        collection = source.set_collection(None, "Research", None)
        paper = source.import_pdf(main, main.name, collection["id"])
        article, doc = paper["id"], paper["attachment"]
        source.patch_article(article, {"title": "Quartz optics"})
        source.edit_annotation(doc, None, {"type": "note", "page": 0, "rect": [45, 70, 65, 94],
                                            "text": "Shared observation"}, source.attachment_state(doc)[3])
        source.add_supplement(article, supplement, supplement.name)
        folder.sync(source.store)
    folder.requests.clear()
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture")
    monkeypatch.setattr(api, "synchronize", lambda store, *_, **options: folder.sync(store, **options))
    monkeypatch.setattr(api, "fetch_attachment", lambda store, url, user, password, digest, **options:
                        folder.fetch(store, digest, **options))
    root = tmp_path / "laptop"
    with desktop(root) as (client, library):
        settings = f"{API}/settings"
        assert client.get(settings).json()["mirror_documents"] is True
        assert client.patch(settings, json={"mirror_documents": "false"}).status_code == 400
        client.patch(settings, json={"webdav_url": _URL, "webdav_username": "user",
                                     "mirror_documents": False}).raise_for_status()
        assert client.post(f"{API}/sync").raise_for_status().json()["status"] == "ok"
        assert not folder.object_reads()
        assert library.reconcile(defer_indexes=True) == []
        assert not library.warnings
    return root, folder, article, doc


def test_catalog_and_notes_without_download_then_open_and_edit_offline(synced, monkeypatch):
    root, folder, article, doc = synced
    url = f"{API}/attachments/{doc}"
    with desktop(root) as (client, library):
        assert client.get(f"{API}/settings").json()["mirror_documents"] is False
        listing = client.get(f"{API}/library", params={"title": "quartz"}).json()
        paper, = listing["articles"]
        assert paper["collection_ids"] == [listing["collections"][0]["id"]]
        assert "Quartz optics" in next((root / "BibTeX").glob("*.bib")).read_text(encoding="utf-8")
        main, supplement = paper["attachments"]
        assert not main["available_offline"] and not supplement["available_offline"]
        assert not client.get(f"{API}/articles/{article}/local-files").json()["files"]
        assert not client.get(f"{API}/library?query=prism").json()["articles"]
        before = client.get(f"{url}/annotations?include_embedded=true").raise_for_status().json()
        assert not before["available_offline"] and before["readonly"] and not before["embedded"]
        assert before["annotations"][0]["text"] == "Shared observation"
        assert not folder.object_reads()
        assert not list((root / "Papers").rglob("*"))
        assert pdf_note_text(client.get(url + "/pdf").raise_for_status().content) == ["Shared observation"]
        assert folder.object_reads() == [object_url(main["base"])]
        after = client.get(url + "/annotations").json()
        assert after["available_offline"] and not after["readonly"] and before["revision"] == after["revision"]
        assert client.get(f"{API}/status").json()["library_revision"] != listing["status"]["library_revision"]
        assert client.get(f"{API}/library?query=prism").json()["articles"][0]["snippets"]
        assert library.store.deferred_objects() == {supplement["base"]}
    folder.requests.clear()
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: None)
    with desktop(root) as (client, library):
        annotate(client, doc, "Offline observation")
        assert set(pdf_note_text(client.get(url + "/pdf").content)) == {"Shared observation", "Offline observation"}
        files = client.get(f"{API}/articles/{article}/local-files").json()["files"]
        assert list(files) == [doc] and Path(files[doc]["path"]).is_file()
        assert client.get(f"{API}/attachments/{supplement['id']}/download").status_code == 503
        assert not folder.requests


def test_supplement_download_is_independent_and_backfill_materializes_missing_pdf(synced):
    root, folder, article, doc = synced
    with desktop(root) as (client, library):
        main, supplement = client.get(f"{API}/articles/{article}").json()["attachments"]
        csv = f"{API}/attachments/{supplement['id']}"
        assert client.get(csv + "/pdf").status_code == 404
        assert client.get(f"{API}/attachments/{doc}/revisions/{supplement['base']}/pdf").status_code == 404
        assert not folder.object_reads()
        assert client.get(csv + "/download").content == folder.files[object_url(supplement["base"])]
        assert folder.object_reads() == [object_url(supplement["base"])]
        client.patch(f"{API}/settings", json={"mirror_documents": True}).raise_for_status()
        result = client.post(f"{API}/sync").raise_for_status().json()
        assert result["fetched"] == 1 and not result["downloaded"]
        assert folder.object_reads() == [object_url(supplement["base"]), object_url(main["base"])]
        client.patch(f"{API}/settings", json={"mirror_documents": False}).raise_for_status()
        client.post(f"{API}/sync").raise_for_status()
        assert not library.store.deferred_objects()
        assert len(client.get(f"{API}/articles/{article}/local-files").json()["files"]) == 2
        assert not library.warnings and len(folder.object_reads()) == 2


def test_simultaneous_requests_share_one_download_and_leave_catalog_responsive(synced, monkeypatch):
    root, folder, article, doc = synced
    started, release = Event(), Event()
    fetch = api.fetch_attachment

    def blocking(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(api, "fetch_attachment", blocking)
    with desktop(root) as (client, library), ThreadPoolExecutor(max_workers=2) as pool:
        url = f"{API}/attachments/{doc}/pdf"
        requests = [pool.submit(client.get, url) for _ in range(2)]
        try:
            assert started.wait(5)
            assert client.get(f"{API}/articles/{article}").json()["title"] == "Quartz optics"
        finally:
            release.set()
        for request in requests:
            assert pdf_note_text(request.result(timeout=5).raise_for_status().content) == ["Shared observation"]
        assert len(folder.object_reads()) == 1


def test_importing_identical_local_bytes_clears_cloud_marker_without_transfer(synced, tmp_path):
    root, folder, article, doc = synced
    with desktop(root) as (client, library):
        source = tmp_path / "sample.pdf"
        assert library.import_pdf(source, source.name)["id"] == article
        assert library.article(article)["attachments"][0]["available_offline"]
        assert client.get(f"{API}/library?query=prism").json()["articles"][0]["snippets"]
        assert client.get(f"{API}/attachments/{doc}/pdf").status_code == 200
        assert not folder.object_reads()


def test_completed_file_survives_interrupted_database_update(synced, monkeypatch):
    root, folder, article, doc = synced
    with desktop(root) as (_, library):
        digest = library.article(article)["attachments"][0]["base"]
        library.store.blob(digest).write_bytes(folder.files[object_url(digest)])
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: None)
    with desktop(root) as (client, library):
        assert client.get(f"{API}/attachments/{doc}/pdf").status_code == 200
        assert not library.store.is_deferred(digest)
        assert not folder.object_reads()


def test_merge_downloads_selected_files_only_and_is_retryable(synced):
    root, folder, article, doc = synced
    with desktop(root) as (client, library):
        primary = library.create_reference({"title": "Primary work"})
        url = f"{API}/articles/merge"
        body = {"primary": primary, "sources": [article]}
        preview = client.post(url + "/preview", json=body).raise_for_status().json()
        main, supplement = library.article(article)["attachments"]
        body.update(token=preview["token"], choices={supplement["id"]: "skip"})
        assert not folder.object_reads()
        assert client.post(url, json=body).raise_for_status().json()["attachments_added"] == 1
        assert client.post(url, json=body).raise_for_status().json()["already_merged"]
        assert folder.object_reads() == [object_url(main["base"])]
        assert library.store.deferred_objects() == {supplement["base"]}


def test_migration_with_matching_archive_restores_deferred_bytes_without_duplicate_paper(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    source = archive / "work.pdf"
    source.write_bytes(pdf_fixture("Calibrating a detector."))
    preview = build_preview({
        "documents": [{"id": "sample", "title": "Calibration"}],
        "files": [{"id": "attachment", "document_id": "sample", "file_name": source.name,
                   "filehash": sha1(source.read_bytes(), usedforsecurity=False).hexdigest()}],
    }, archive, lambda _: {"metadata": {}})
    folder = TrackingFolder()
    with desktop(tmp_path / "source") as (_, library):
        assert api.apply_mendeley(library, preview, {})["attachments"] == 1
        folder.sync(library.store)
    folder.requests.clear()
    with desktop(tmp_path / "laptop") as (_, library):
        library.save_settings({"mirror_documents": False})
        folder.sync(library.store)
        assert len(library.store.deferred_objects()) == 1
        result = api.apply_mendeley(library, preview, {})
        assert result["articles"] == result["attachments"] == 0 and not result["errors"]
        assert not library.store.deferred_objects() and not folder.object_reads()
        file, = library.store.entities("attachment")
        assert library.projected_path(file["id"]).read_bytes() == source.read_bytes()


def test_background_sync_and_inbox_upload_leave_unopened_files_online(synced):
    root, folder, article, doc = synced
    app = api.create_app(root, run_worker=True)
    library = app.state.library
    incoming = root / "Inbox" / "local.pdf"
    incoming.write_bytes(pdf_fixture("Detector response in the local experiment."))

    def wait_until(ready):
        deadline = monotonic() + 15
        while not ready():
            assert monotonic() < deadline, library.warnings
            sleep(.05)

    with closing(library.store.db), TestClient(app, headers=WRITE) as client:
        wait_until(lambda: library.last_sync is not None)
        wait_until(lambda: library.store.get_record("jobs", str(incoming)))
        job = library.store.get_record("jobs", str(incoming))
        assert job["state"] == "imported"
        assert client.post(f"{API}/sync").raise_for_status().json()["uploaded"] == 1
        assert folder.files[object_url(job["digest"])] == incoming.read_bytes()
        assert library.store.published(job["commit"])
        main, supplement = library.article(article)["attachments"]
        assert object_url(main["base"]) not in folder.object_reads()
        assert object_url(supplement["base"]) not in folder.object_reads()
        client.get(f"{API}/attachments/{doc}/pdf").raise_for_status()
        wait_until(lambda: library.store.index_profile(main["base"]))
        assert client.get(f"{API}/library?query=prism").json()["articles"][0]["id"] == article
        assert library.store.deferred_objects() == {supplement["base"]}

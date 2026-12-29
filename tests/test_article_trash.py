from contextlib import closing
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient

from paper_library import api
from paper_library.api import create_app
from test_pdf_revisions import pdf_note_text, replace_pdf
from test_reader_find import pdf_fixture
from test_sync import DavFolder
from verify_latex_collection import collection_bibliography


API = "/api/v1"
WRITE = {"X-Paper-Library": "1"}


def import_paper(client, text, *, collection=None):
    response = client.post(
        API + "/imports", headers=WRITE,
        files={"file": ("paper.pdf", pdf_fixture(text), "application/pdf")},
        data={"collection_id": collection} if collection else None,
    )
    return response.raise_for_status().json()


def read_article(client, article):
    return client.get(f"{API}/articles/{article}").raise_for_status().json()


def article_versions(row):
    return row["field_versions"]["trashed"]


def set_trash(client, article, trashed, versions):
    return client.put(f"{API}/articles/{article}/trash", headers=WRITE,
                      json={"trashed": trashed, "expected_versions": versions})


def list_papers(client, **filters):
    return client.get(API + "/library", params=filters).raise_for_status().json()["articles"]


def save_note(client, attachment, text):
    url = f"{API}/attachments/{attachment}/annotations"
    state = client.get(url).raise_for_status().json()
    data = {"type": "note", "page": 0, "rect": [45, 70, 65, 94], "text": text, "revision": state["revision"]}
    return client.post(url, headers=WRITE, json=data).raise_for_status().json()


def test_trash_excludes_paper_from_active_library_without_removing_its_files_or_collections(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app) as client:
        parent = client.post(API + "/collections", headers=WRITE, json={"name": "Optics"})
        parent = parent.raise_for_status().json()["id"]
        child = client.post(API + "/collections", headers=WRITE, json={"name": "Interferometry", "parent_id": parent})
        child = child.raise_for_status().json()["id"]
        imported = import_paper(client, "A birefringence calibration uses an interferometer.", collection=child)
        article, main = imported["id"], imported["attachment"]
        article_url = f"{API}/articles/{article}"
        control = import_paper(client, "A separate control measures an interferometer in air.")["id"]
        for key, title, review in ((article, "Optical measurements", True), (control, "Control measurements", False)):
            client.patch(f"{API}/articles/{key}", headers=WRITE, json={
                "title": title, "review": review, "citation_key": "CalibrationFixture",
            }).raise_for_status()

        supplement_bytes = b"sample,temperature\na,120\n"
        supplement = client.post(article_url + "/supplements", headers=WRITE, files={
            "file": ("measurements.csv", supplement_bytes, "text/csv"),
        }).raise_for_status().json()["id"]
        annotations_url = f"{API}/attachments/{main}/annotations"
        original_annotations = save_note(client, main, "Keep the calibration note")
        original_article = read_article(client, article)
        attachments = {row["id"]: row for row in original_article["attachments"]}
        assert original_article["trashed"] is False and original_article["collection_ids"] == [child]
        assert set(attachments) == {main, supplement}
        paths = {attachment: library.projected_path(attachment) for attachment in attachments}
        contents = {attachment: path.read_bytes() for attachment, path in paths.items()}
        assert pdf_note_text(contents[main]) == ["Keep the calibration note"]
        assert contents[supplement] == supplement_bytes
        for attachment, row in attachments.items():
            assert sha256(library.store.blob(row["base"]).read_bytes()).hexdigest() == row["base"]
        exports = {collection_bibliography(library, collection) for collection in (parent, child)}
        original_bibtex = {path: path.read_bytes() for path in exports}
        assert all(b"CalibrationFixture," in data for data in original_bibtex.values())
        assert {row["id"] for row in list_papers(client, review=True)} == {article, control}
        assert [row["id"] for row in list_papers(client, query="birefringence")] == [article]

        trashed = set_trash(client, article, True, article_versions(original_article)).raise_for_status().json()
        assert trashed["trashed"] is True and trashed["collection_ids"] == [child]
        assert {row["id"]: row["base"] for row in trashed["attachments"]} == {
            key: row["base"] for key, row in attachments.items()
        }
        assert [row["id"] for row in list_papers(client)] == [control]
        assert [row["id"] for row in list_papers(client, query="interferometer")] == [control]
        assert not list_papers(client, query="birefringence") and not list_papers(client, review=True)
        assert not list_papers(client, collection=parent) and not list_papers(client, collection=child)
        [trash_result] = list_papers(client, trash=True, collection=parent, query="birefringence")
        assert trash_result["id"] == article
        assert any(snippet["attachment_id"] == main and "birefringence" in snippet["text"]
                   for snippet in trash_result["snippets"])
        status = client.get(API + "/status").raise_for_status().json()
        assert status["review_count"] == 0 and not status["duplicate_citation_keys"]
        assert status["trash_readonly_ids"] == [article]
        assert all(b"CalibrationFixture," not in path.read_bytes() for path in exports)

        for attachment, path in paths.items():
            assert library.projected_path(attachment) == path and path.read_bytes() == contents[attachment]
            download = client.get(f"{API}/attachments/{attachment}/download").raise_for_status()
            assert download.content == contents[attachment]
        read_notes = client.get(annotations_url).raise_for_status().json()
        assert read_notes["readonly"] and read_notes["annotations"] == original_annotations["annotations"]
        assert client.get(f"{API}/attachments/{main}/pdf").raise_for_status().content == contents[main]
        assert client.patch(article_url, headers=WRITE, json={"title": "Stale editor"}).status_code == 409
        membership = client.put(f"{API}/collections/{child}/members/{article}", headers=WRITE, json={"present": False})
        assert membership.status_code == 409
        extra_file = client.post(article_url + "/supplements", headers=WRITE, files={"file": ("stray.txt", b"extra")})
        assert extra_file.status_code == 409
        replacement = replace_pdf(client, main, attachments[main]["base"], pdf_fixture("A different PDF body."))
        assert replacement.status_code == 409
        note_id = original_annotations["id"]
        deletion = client.delete(f"{annotations_url}/{note_id}", headers=WRITE, params={"revision": read_notes["revision"]})
        assert deletion.status_code == 409

        restored = set_trash(client, article, False, article_versions(trashed)).raise_for_status().json()
        assert restored["id"] == article and restored["trashed"] is False
        assert restored["attachments"] == original_article["attachments"] and restored["collection_ids"] == [child]
        assert not list_papers(client, trash=True)
        assert [row["id"] for row in list_papers(client, collection=child)] == [article]
        assert [row["id"] for row in list_papers(client, collection=parent, query="birefringence")] == [article]
        assert {path: path.read_bytes() for path in exports} == original_bibtex
        assert all(path.read_bytes() == contents[attachment] for attachment, path in paths.items())
        assert not client.get(annotations_url).raise_for_status().json()["readonly"]


def test_trash_mutation_is_idempotent_and_reports_stale_lifecycle(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    store = app.state.library.store
    with closing(store.db), TestClient(app) as client:
        article = import_paper(client, "This fixture verifies paper lifecycle inputs.")["id"]
        url = f"{API}/articles/{article}"
        original = article_versions(read_article(client, article))
        assert client.put(url + "/trash", headers=WRITE, json={"trashed": True}).status_code == 400
        assert set_trash(client, article, True, ["bad"]).status_code == 400
        assert set_trash(client, article, True, ["f" * 64, "a" * 64]).status_code == 400
        assert set_trash(client, article, True, ["f" * 64] * 2).status_code == 400
        assert set_trash(client, article, 1, original).status_code == 400
        assert client.patch(url, headers=WRITE, json={"trashed": True}).status_code == 400

        trashed = set_trash(client, article, True, original).raise_for_status().json()
        changes = store.commits()
        assert changes[-1]["ops"] == [{"entity": "article", "key": article, "field": "trashed", "value": True}]
        duplicate = set_trash(client, article, True, original).raise_for_status().json()
        assert article_versions(duplicate) == article_versions(trashed) and store.commits() == changes
        stale_restore = set_trash(client, article, False, original)
        assert stale_restore.status_code == 409
        assert stale_restore.json()["detail"]["fields"]["trashed"] == {
            "value": True, "versions": article_versions(trashed), "conflicted": False,
        }
        assert store.commits() == changes

        restored = set_trash(client, article, False, article_versions(trashed)).raise_for_status().json()
        stale_trash = set_trash(client, article, True, article_versions(trashed))
        assert stale_trash.status_code == 409
        assert stale_trash.json()["detail"]["fields"]["trashed"] == {
            "value": False, "versions": article_versions(restored), "conflicted": False,
        }
        repeated = set_trash(client, article, False, original).raise_for_status().json()
        assert article_versions(repeated) == article_versions(restored)
        assert len(store.commits()) == len(changes) + 1


@pytest.mark.parametrize(("trash_first", "resolve_to_trash"), [(True, False), (False, True)])
def test_trash_conflicts_with_an_offline_pdf_note(tmp_path, monkeypatch, trash_first, resolve_to_trash):
    cloud = DavFolder()
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: cloud.sync(store, **options))
    left = create_app(tmp_path / "left", run_worker=False)
    right = create_app(tmp_path / "right", run_worker=False)
    with (
        closing(left.state.library.store.db), closing(right.state.library.store.db),
        TestClient(left) as a, TestClient(right) as b,
    ):
        for client in (a, b):
            client.patch(API + "/settings", headers=WRITE, json={
                "webdav_url": "https://dav.example.test/dav/library", "webdav_username": "fixture",
            }).raise_for_status()
        imported = import_paper(a, "This shared fixture carries an offline annotation.")
        article, main = imported["id"], imported["attachment"]
        a.post(API + "/sync", headers=WRITE).raise_for_status()
        b.post(API + "/sync", headers=WRITE).raise_for_status()

        baseline = article_versions(read_article(a, article))
        set_trash(a, article, True, baseline).raise_for_status()
        added = save_note(b, main, "Preserve the offline note")
        order = (a, b) if trash_first else (b, a)
        for client in (*order, *order):
            client.post(API + "/sync", headers=WRITE).raise_for_status()

        conflicts = [read_article(client, article) for client in (a, b)]
        assert all(row["trashed"] is False for row in conflicts)
        variants = conflicts[0]["conflicts"]["trashed"]
        assert variants == conflicts[1]["conflicts"]["trashed"]
        assert {variant["value"] for variant in variants} == {True, False}
        versions = sorted(variant["commit"] for variant in variants)
        attachment_url = f"{API}/attachments/{main}"
        note_text = ["Preserve the offline note"]
        for client in (a, b):
            assert [row["id"] for row in list_papers(client)] == [article]
            assert not list_papers(client, trash=True)
            status = client.get(API + "/status").raise_for_status().json()
            assert status["trash_readonly_ids"] == [article]
            [trash_conflict] = [row for row in status["conflicts"]
                                if (row["entity"], row["key"], row["field"]) == ("article", article, "trashed")]
            assert trash_conflict["variants"] == variants and trash_conflict["title"] == conflicts[0]["title"]
            assert client.get(attachment_url + "/annotations").raise_for_status().json()["readonly"]
            assert pdf_note_text(client.get(attachment_url + "/pdf").raise_for_status().content) == note_text
            conflict = set_trash(client, article, resolve_to_trash, versions)
            assert conflict.status_code == 409 and conflict.json()["detail"]["fields"]["trashed"]["conflicted"] is True

        a.post(API + "/conflicts/resolve", headers=WRITE, json={
            "entity": "article", "key": article, "field": "trashed", "value": resolve_to_trash, "versions": versions,
        }).raise_for_status()
        a.post(API + "/sync", headers=WRITE).raise_for_status()
        b.post(API + "/sync", headers=WRITE).raise_for_status()
        for client in (a, b):
            row = read_article(client, article)
            assert row["trashed"] is resolve_to_trash and "trashed" not in row["conflicts"]
            assert [item["id"] for item in list_papers(client, trash=resolve_to_trash)] == [article]
            note_state = client.get(attachment_url + "/annotations").raise_for_status().json()
            assert note_state["readonly"] is resolve_to_trash
            assert [note["id"] for note in note_state["annotations"]] == [added["id"]]
            assert pdf_note_text(client.get(attachment_url + "/pdf").raise_for_status().content) == note_text

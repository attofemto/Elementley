import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from paper_library import api
from paper_library.api import apply_mendeley, create_app
from paper_library.library import Library, publish_new
from paper_library.migration import build_preview
from paper_library.pdfs import digest_file, inspect_pdf, text_index_profile
from paper_library.store import new_id, operation, stable_id
from test_sync import DavFolder
from verify_latex_collection import collection_bibliography


WRITE = {"X-Paper-Library": "1"}
API = "/api/v1"


def fixture_pdf(title="Thermal Fringe Calibration", *, note="Existing PDF note"):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": title, "/Author": "Lin, Ada", "/DOI": "10.1234/fixture"})
    writer.add_annotation(0, Text(rect=(8, 24, 30, 52), text=note))
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_import_collect_annotate_search_and_export(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    with TestClient(app) as client:
        outer = client.post(API + "/collections", headers=WRITE, json={"name": "Optics"})
        assert outer.status_code == 200, outer.text
        collection = client.post(API + "/collections", headers=WRITE,
                                 json={"name": "Calibration", "parent_id": outer.json()["id"]}).json()["id"]
        upload = client.post(API + "/imports", headers=WRITE,
                             files={"file": ("sample.pdf", fixture_pdf(), "application/pdf")},
                             data={"collection_id": collection})
        assert upload.status_code == 200, upload.text
        article = upload.json()["id"]
        pdf_id = upload.json()["attachment"]
        same = client.post(API + "/imports", headers=WRITE,
                           files={"file": ("renamed.pdf", fixture_pdf(), "application/pdf")})
        assert same.json()["id"] == article
        searched = client.get(API + "/library", params={"author": "Lin", "doi": "10.1234/fixture", "collection": collection})
        assert [row["id"] for row in searched.json()["articles"]] == [article]
        annotation_path = API + f"/attachments/{pdf_id}/annotations"
        revision = client.get(annotation_path).json()["revision"]
        saved = client.post(annotation_path, headers=WRITE, json={
            "type": "highlight", "quads": [20, 80, 120, 80, 20, 60, 120, 60],
            "page": 0, "text": "Calibration range", "revision": revision,
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["annotations"][0]["pdf_ref"].endswith("R")
        local_pdfs = list((tmp_path / "device" / "Papers").rglob("*.pdf"))
        assert len(local_pdfs) == 1
        embedded = next(ref.get_object() for ref in PdfReader(str(local_pdfs[0])).pages[0]["/Annots"]
                        if ref.get_object()["/Subtype"] == "/Highlight")
        assert embedded["/Subtype"] == "/Highlight"
        assert embedded["/Contents"] == "Calibration range"
        inspector = client.get(annotation_path, params={"include_embedded": True}).json()
        assert [note["text"] for note in inspector["embedded"]] == ["Existing PDF note"]
        assert [note["text"] for note in inspector["annotations"]] == ["Calibration range"]
        assert client.get(API + f"/attachments/{pdf_id}/pdf").content == local_pdfs[0].read_bytes()
        path = collection_bibliography(app.state.library, collection)
        first = path.read_text(encoding="utf-8")
        key = client.get(API + f"/articles/{article}").json()["citation_key"]
        assert key in first and "Thermal Fringe Calibration" in first
        assert client.patch(API + f"/articles/{article}", headers=WRITE,
                            json={"title": "Fringe Calibration", "authors": ["Lin, Ada"]}).status_code == 200
        assert [op["field"] for op in app.state.library.store.commits()[-1]["ops"]] == ["title"]
        assert "Thermal Fringe Calibration" not in path.read_text(encoding="utf-8")
        assert key in path.read_text(encoding="utf-8")
        moves = client.post(API + "/organize/preview", headers=WRITE).json()["moves"]
        assert client.post(API + "/organize/apply", headers=WRITE, json={"moves": moves}).json() == {"moved": 1}
        assert len(list((tmp_path / "device" / "Papers").rglob("*.pdf"))) == 1
        assert not local_pdfs[0].exists()


def test_author_filter_requires_all_name_terms_on_one_paper(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        records = (
            ("Coauthored study", ["Franco, Ana", "Chen, Kai"]),
            ("Chen methods reviewed by Franco", ["Franco, Ana"]),
            ("Single-author study", ["Chen, Kai"]),
        )
        coauthored, franco, chen = [
            client.post(API + "/articles", headers=WRITE, json={"metadata": {"title": title, "authors": authors}})
            .raise_for_status().json()["id"]
            for title, authors in records
        ]

        def results(**params):
            rows = client.get(API + "/library", params=params).raise_for_status().json()["articles"]
            return {row["id"] for row in rows}

        assert results(author="franco") == {coauthored, franco}
        assert results(author="chen") == {coauthored, chen}
        assert results(author="franco chen") == {coauthored}
        assert results(author=" CHEN  franco ") == {coauthored}
        assert results(author="ana franco") == {coauthored, franco}
        assert results(author="franco chen", facet_author="Franco, Ana") == {coauthored}
        assert results(query="franco chen") == {coauthored, franco}


def test_detach_restore_and_reimport_preserve_file_annotations_and_paper(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    with closing(library.store.db), TestClient(app) as client:
        collection = client.post(API + "/collections", headers=WRITE,
                                 json={"name": "Calibration"}).raise_for_status().json()["id"]
        upload = {"file": ("sample.pdf", fixture_pdf(), "application/pdf")}
        imported = client.post(API + "/imports", headers=WRITE, files=upload,
                               data={"collection_id": collection}).raise_for_status().json()
        article = f"{API}/articles/{imported['id']}"
        attachment = f"{API}/attachments/{imported['attachment']}"
        detach_url = attachment + "/detached"
        title = "Manually corrected title"
        original = client.patch(article, headers=WRITE, json={"title": title}).raise_for_status().json()
        original_versions = original["attachments"][0]["base_versions"]
        supplements = {"file": ("table.csv", b"sample,value\n0,10\n", "text/csv")}
        supplement = client.post(article + "/supplements", headers=WRITE,
                                 files=supplements).raise_for_status().json()
        marks = attachment + "/annotations"
        annotation = client.post(marks, headers=WRITE, json={
            "type": "note", "page": 0, "rect": [35, 40, 50, 60], "text": "Calibration note",
            "revision": client.get(marks).raise_for_status().json()["revision"],
        }).raise_for_status().json()
        current = client.get(article).raise_for_status().json()
        main = next(row for row in current["attachments"] if row["role"] == "main")
        managed = library.materialize(main["id"])
        physical_pdf = managed.read_bytes()
        stale = client.put(detach_url, headers=WRITE, json={"detached": True, "expected_versions": original_versions})
        assert stale.status_code == 409
        detach_request = {"detached": True, "expected_versions": main["base_versions"]}
        detached = client.put(detach_url, headers=WRITE, json=detach_request).raise_for_status().json()
        assert [row["id"] for row in detached["attachments"]] == [supplement["id"]]
        detached_main, = detached["detached_attachments"]
        assert detached_main["restore_bases"] == [main["base"]]
        assert managed.read_bytes() == physical_pdf
        assert client.get(attachment + "/pdf").status_code == client.get(marks).status_code == 404
        assert client.get(API + f"/attachments/{supplement['id']}/download").raise_for_status().content == supplements["file"][1]
        in_library, = client.get(API + "/library", params={"collection": collection}).raise_for_status().json()["articles"]
        assert in_library["detached_attachments"] == [detached_main]
        count = len(library.store.commits())
        assert client.put(detach_url, headers=WRITE, json=detach_request).status_code == 200
        assert len(library.store.commits()) == count
        restore = {"detached": False, "expected_versions": detached_main["base_versions"], "restore_base": main["base"]}
        assert client.put(detach_url, headers=WRITE, json={**restore, "restore_base": "0" * 64}).status_code == 400
        restored = client.put(detach_url, headers=WRITE, json=restore).raise_for_status().json()
        assert restored["detached_attachments"] == []
        assert client.get(attachment + "/pdf").raise_for_status().content == physical_pdf
        assert client.get(marks).raise_for_status().json()["annotations"][0]["id"] == annotation["id"]
        assert client.put(detach_url, headers=WRITE, json=detach_request).status_code == 409

        main = next(row for row in restored["attachments"] if row["role"] == "main")
        client.put(detach_url, headers=WRITE,
                   json={"detached": True, "expected_versions": main["base_versions"]}).raise_for_status()
        reimported = client.post(API + "/imports", headers=WRITE, files=upload).raise_for_status().json()
        assert reimported["id"] == imported["id"] and reimported["attachment"] == main["id"]
        edited = client.get(article).raise_for_status().json()
        assert edited["title"] == title and edited["collection_ids"] == [collection]
        assert edited["citation_key"] == original["citation_key"]
        assert client.get(attachment + "/pdf").raise_for_status().content == physical_pdf

        supplement_url = f"{API}/attachments/{supplement['id']}/detached"
        client.put(supplement_url, headers=WRITE,
                   json={"detached": True, "expected_versions": supplement["base_versions"]}).raise_for_status()
        reattached = client.post(article + "/supplements", headers=WRITE, files=supplements).raise_for_status().json()
        assert reattached["id"] == supplement["id"]

        main = next(row for row in edited["attachments"] if row["role"] == "main")
        client.put(detach_url, headers=WRITE,
                   json={"detached": True, "expected_versions": main["base_versions"]}).raise_for_status()
        replacement = {"file": ("another.pdf", fixture_pdf("Replacement fixture"), "application/pdf")}
        attached = client.post(article + "/main-pdf", headers=WRITE, files=replacement).raise_for_status().json()
        assert attached["id"] == main["id"]
        assert client.get(attachment + "/pdf").raise_for_status().content == replacement["file"][1]
        assert client.get(marks).raise_for_status().json()["annotations"] == []

        appendix = client.post(article + "/supplements", headers=WRITE, files={
            "file": ("appendix.pdf", fixture_pdf("Initial appendix"), "application/pdf"),
        }).raise_for_status().json()
        appendix_url = f"{API}/attachments/{appendix['id']}"
        corrected_appendix = {"file": ("appendix.pdf", fixture_pdf("Corrected appendix"), "application/pdf")}
        client.post(appendix_url + "/replace", headers=WRITE, files=corrected_appendix,
                    data={"expected_base": appendix["base"]}).raise_for_status()
        current = client.get(article).raise_for_status().json()
        appendix = next(row for row in current["attachments"] if row["id"] == appendix["id"])
        client.put(appendix_url + "/detached", headers=WRITE,
                   json={"detached": True, "expected_versions": appendix["base_versions"]}).raise_for_status()
        restored_appendix = client.post(article + "/supplements", headers=WRITE,
                                        files=corrected_appendix).raise_for_status().json()
        assert restored_appendix["id"] == appendix["id"]


def test_manual_reference_and_first_main_pdf_preserve_metadata(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(API + "/collections", headers=WRITE, json={"name": "Manual references"})
        collection_id = collection.raise_for_status().json()["id"]
        metadata = {"title": "Manual reference", "authors": ["Rivera, Ada"], "year": 2024,
                    "type": "book", "doi": "https://doi.org/10.1234/Manual"}
        invalid = client.post(API + "/articles", headers=WRITE, json={"metadata": {"title": " "}})
        assert invalid.status_code == 400
        article = client.post(API + "/articles", headers=WRITE,
                              json={"metadata": metadata, "collection_id": collection_id}).raise_for_status().json()
        article_id = article["id"]
        assert article["added_at"] and article["citation_key"]
        assert article["doi"] == "10.1234/manual" and article["attachments"] == []
        assert article["collection_ids"] == [collection_id]
        assert client.get(API + f"/articles/{article_id}/citation").raise_for_status().json()["text"]
        export = collection_bibliography(app.state.library, collection_id)
        assert f"@book{{{article['citation_key']}," in export.read_text(encoding="utf-8")
        recent = client.get(API + "/library", params={"view": "recently-added"}).json()["articles"]
        assert [row["id"] for row in recent] == [article_id]

        route = f"{API}/articles/{article_id}/main-pdf"
        invalid = client.post(route, headers=WRITE, files={"file": ("unreadable.pdf", b"no PDF", "application/pdf")})
        assert invalid.status_code in {400, 422}
        assert client.get(f"{API}/articles/{article_id}").json()["attachments"] == []
        source = fixture_pdf("Other title inside the attachment")
        files = {"file": ("archive.pdf", source, "application/pdf")}
        first = client.post(route, headers=WRITE, files=files).raise_for_status().json()["id"]
        assert client.post(route, headers=WRITE, files=files).raise_for_status().json()["id"] == first
        collision = client.post(route, headers=WRITE,
                                files={"file": ("different.pdf", fixture_pdf("Different"), "application/pdf")})
        assert collision.status_code == 409
        reloaded = client.get(f"{API}/articles/{article_id}").raise_for_status().json()
        attachment, = reloaded["attachments"]
        assert attachment["id"] == first and attachment["role"] == "main"
        for field in ("added_at", "title", "authors", "citation_key", "doi", "collection_ids"):
            assert reloaded[field] == article[field]
        assert client.get(f"{API}/attachments/{first}/pdf").raise_for_status().content == source

        duplicate = client.post(API + "/articles", headers=WRITE, json={"metadata": metadata})
        duplicate_id = duplicate.raise_for_status().json()["id"]
        assert duplicate_id != article_id
        other_route = f"{API}/articles/{duplicate_id}/main-pdf"
        discarded = client.put(f"{API}/articles/{duplicate_id}/trash", headers=WRITE,
                               json={"trashed": True, "expected_versions": duplicate.json()["field_versions"]["trashed"]})
        assert discarded.status_code == 200
        assert client.post(other_route, headers=WRITE, files=files).status_code == 409
        restored = client.put(f"{API}/articles/{duplicate_id}/trash", headers=WRITE,
                              json={"trashed": False, "expected_versions": discarded.json()["field_versions"]["trashed"]})
        assert restored.status_code == 200
        supplement = {"file": ("supplement.pdf", fixture_pdf("Supplement only"), "application/pdf")}
        client.post(f"{API}/articles/{duplicate_id}/supplements", headers=WRITE, files=supplement).raise_for_status()
        repeat = client.post(other_route, headers=WRITE, files=supplement)
        assert repeat.status_code == 409
        assert "already attached as a supplementary file" in repeat.json()["detail"]["message"]
        supplemental_file, = client.get(f"{API}/articles/{duplicate_id}").json()["attachments"]
        assert supplemental_file["role"] == "supplement"
        other_file = client.post(other_route, headers=WRITE, files=files).raise_for_status().json()["id"]
        assert other_file != first
        assert len(app.state.library.store.entities("article")) == 2


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_offline_first_main_pdfs_share_one_conflicted_attachment_slot(tmp_path, order):
    apps = [create_app(tmp_path / str(device), run_worker=False) for device in range(2)]
    first, second = [app.state.library for app in apps]
    with closing(first.store.db), closing(second.store.db), TestClient(apps[0]) as client:
        key = first.create_reference({"title": "Manual reference with competing PDFs"})
        remote = DavFolder()
        remote.sync(first.store)
        remote.sync(second.store)
        originals = [fixture_pdf(title) for title in ("First proposed PDF", "Second proposed PDF")]
        sources = [tmp_path / f"candidate-{i}.pdf" for i in range(2)]
        for source, original in zip(sources, originals):
            source.write_bytes(original)
        identities = [library.attach_main_pdf(key, source, "archive.pdf")
                      for library, source in zip((first, second), sources)]
        assert identities[0] == identities[1]
        attachment = identities[0]
        devices = [first, second]
        for device in (*order, order[0]):
            remote.sync(devices[device].store)
        route = f"{API}/articles/{key}/main-pdf"
        for library in devices:
            row, = library.store.entities("attachment")
            assert row["id"] == attachment
            variants = row["conflicts"]["base"]
            assert {library.attachment_revision_path(attachment, item["value"]).read_bytes()
                    for item in variants} == set(originals)
            paper = library.article(key)
            assert paper["main_pdf_conflicted"] and paper["attachments"] == []
        files = {"file": ("archive.pdf", originals[0], "application/pdf")}
        assert client.post(route, headers=WRITE, files=files).status_code == 409
        chosen = first.store.entity("attachment", attachment)["conflicts"]["base"]
        resolution = client.post(API + "/conflicts/resolve", headers=WRITE, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": chosen[0]["value"],
            "versions": [candidate["commit"] for candidate in chosen],
        })
        assert resolution.status_code == 200, resolution.text
        selected = client.get(f"{API}/attachments/{attachment}/pdf").raise_for_status().content
        assert selected in originals
        remote.sync(first.store)
        remote.sync(second.store)
        second.reconcile()
        other = second.article(key)
        assert not other["main_pdf_conflicted"]
        resolved, = other["attachments"]
        assert resolved["id"] == attachment and resolved["role"] == "main"
        assert second.materialize(attachment).read_bytes() == selected


def test_watcher_stabilizes_files_and_keeps_source(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    ticks = iter([1, 4, 7])
    monkeypatch.setattr("paper_library.library.time.monotonic", lambda: next(ticks))
    path = tmp_path / "device" / "Inbox" / "watched.pdf"
    path.write_bytes(fixture_pdf())
    library.watch()
    assert library.store.entities("article") == []
    library.watch()
    assert len(library.store.entities("article")) == 1
    library.watch()
    assert path.is_file()
    assert len(library.store.entities("article")) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing semantics")
def test_watcher_waits_for_windows_writer_to_close_even_when_bytes_are_stable(tmp_path, monkeypatch):
    library = Library(tmp_path / "device")
    ticks = iter([1, 4, 7])
    monkeypatch.setattr("paper_library.library.time.monotonic", lambda: next(ticks))
    source = tmp_path / "device" / "Inbox" / "Writer open.pdf"
    content = fixture_pdf("Windows open-copy fixture")
    with closing(library.store.db):
        with source.open("wb") as writer:
            writer.write(content)
            writer.flush()
            library.watch()
            library.watch()
            assert not library.store.entities("article")
            assert not library.store.records("jobs")
        library.watch()
        [job] = library.store.records("jobs").values()
        assert job["state"] == "imported"
        assert source.read_bytes() == library.projected_path(job["attachment"]).read_bytes() == content


def test_watcher_preserves_every_pdf_when_the_template_and_first_suffix_are_occupied(tmp_path, monkeypatch):
    library = Library(tmp_path / "device")
    now = 0
    monkeypatch.setattr("paper_library.library.time", SimpleNamespace(monotonic=lambda: now))

    def poll():
        nonlocal now
        now += 3
        library.watch()

    title = "Quartz interferometer calibration"
    inbox, managed = library.store.root / "Inbox", library.store.root / "Papers"
    first, second = inbox / "first.pdf", inbox / "second.pdf"
    first.write_bytes(fixture_pdf(title, note="First measurements"))
    second.write_bytes(fixture_pdf(title, note="Second measurements"))
    digests = {source: digest_file(source) for source in (first, second)}
    assert digests[first] != digests[second]
    cabinet = managed / "Cabinet"
    cabinet.mkdir()
    first_id = stable_id("inbox-pdf", digests[first])
    second_id = stable_id("inbox-pdf", digests[second])
    blocked = {
        cabinet / f"{title}.pdf": fixture_pdf("External natural filename"),
        cabinet / f"{title} [{second_id[:12]}].pdf": fixture_pdf("External first suffix"),
    }
    for path, content in blocked.items():
        path.write_bytes(content)
    claimed_during_import = cabinet / f"{title} [{first_id[:12]}].pdf"
    late_content = fixture_pdf("External PDF published during import")

    def claim_first_destination(stage, destination):
        if destination == claimed_during_import:
            with destination.open("xb") as stream:
                stream.write(late_content)
        publish_new(stage, destination)

    with closing(library.store.db):
        library.save_settings({"template": "Cabinet/{title}.pdf"})
        poll()
        assert not library.store.entities("article")
        with monkeypatch.context() as race:
            race.setattr("paper_library.library.publish_new", claim_first_destination)
            poll()
        blocked[claimed_during_import] = late_content
        jobs = library.store.records("jobs")
        imported = {source: jobs[str(source)] for source in digests}
        assert all(job["state"] == "imported" for job in imported.values()), imported
        assert len({job["id"] for job in imported.values()}) == 2
        copies = {source: library.projected_path(job["attachment"]) for source, job in imported.items()}
        assert len(set(copies.values())) == 2
        assert all(copy.parent == cabinet and copy not in blocked for copy in copies.values())
        original_changes = library.store.commits()

        retries = {source.with_name(f"retry-{source.name}"): source for source in digests}
        for retry, source in retries.items():
            retry.write_bytes(source.read_bytes())
        poll()
        poll()
        poll()
        library.reconcile()
        jobs = library.store.records("jobs")
        for retry, source in retries.items():
            assert jobs[str(retry)]["state"] == "imported" and jobs[str(retry)]["commit"] is None
            assert jobs[str(retry)]["id"] == imported[source]["id"]
            assert jobs[str(retry)]["attachment"] == imported[source]["attachment"]
            assert digest_file(retry) == digests[source]
        assert library.store.commits() == original_changes
        assert {source: digest_file(source) for source in digests} == digests
        assert {source: digest_file(copy) for source, copy in copies.items()} == digests
        assert all(path.read_bytes() == content for path, content in blocked.items())
        assert set(cabinet.glob("*.pdf")) == set(copies.values()) | set(blocked)


def test_organizer_replans_an_occupied_suffix_before_moving_either_pdf(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    title = "Quartz interferometer calibration"
    contents = [fixture_pdf(title, note=f"Measurement {number}") for number in (1, 2)]
    sources = [tmp_path / f"measurement-{number}.pdf" for number in (1, 2)]
    for source, content in zip(sources, contents, strict=True):
        source.write_bytes(content)
    checksums = {source: digest_file(source) for source in sources}
    managed = library.store.root / "Papers"
    target_folder = managed / "Cabinet"
    target_folder.mkdir()
    original_blocker = target_folder / f"{title}.pdf"
    external = fixture_pdf("External managed-folder PDF")
    original_blocker.write_bytes(external)

    with closing(library.store.db), TestClient(app) as client:
        attachment_digests = {}
        for source in sources:
            response = client.post(API + "/imports", headers=WRITE,
                                   files={"file": (source.name, source.read_bytes(), "application/pdf")})
            attachment = response.raise_for_status().json()["attachment"]
            attachment_digests[attachment] = checksums[source]
        originals = {attachment: library.projected_path(attachment) for attachment in attachment_digests}
        assert len(set(originals.values())) == 2
        client.patch(API + "/settings", headers=WRITE, json={"template": "Cabinet/{title}.pdf"}).raise_for_status()
        preview = client.post(API + "/organize/preview", headers=WRITE).raise_for_status().json()
        assert len(preview["moves"]) == 2
        # Claim the last target so a stale plan would otherwise move an earlier file first.
        late_blocker = managed / preview["moves"][-1]["to"]
        assert not late_blocker.exists()
        late_content = fixture_pdf("External PDF added after preview")
        late_blocker.write_bytes(late_content)

        rejected = client.post(API + "/organize/apply", headers=WRITE, json=preview)
        assert rejected.status_code == 400
        assert {attachment: library.projected_path(attachment) for attachment in originals} == originals
        assert {attachment: digest_file(path) for attachment, path in originals.items()} == attachment_digests
        assert original_blocker.read_bytes() == external and late_blocker.read_bytes() == late_content

        refreshed = client.post(API + "/organize/preview", headers=WRITE).raise_for_status().json()
        assert len(refreshed["moves"]) == 2
        targets = {managed / move["to"] for move in refreshed["moves"]}
        assert len(targets) == 2 and not any(path.exists() for path in targets)
        assert client.post(API + "/organize/apply", headers=WRITE, json=refreshed).raise_for_status().json() == {"moved": 2}
        moved = {attachment: library.projected_path(attachment) for attachment in originals}
        assert set(moved.values()) == targets
        assert not any(path.exists() for path in originals.values())
        assert {attachment: digest_file(path) for attachment, path in moved.items()} == attachment_digests
        assert client.post(API + "/organize/preview", headers=WRITE).raise_for_status().json() == {"moves": []}
        assert client.post(API + "/organize/apply", headers=WRITE, json=refreshed).status_code == 400
        assert original_blocker.read_bytes() == external and late_blocker.read_bytes() == late_content
        assert {source: digest_file(source) for source in sources} == checksums


def test_organizer_publish_contention_keeps_original_projection_readable(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    managed = library.store.root / "Papers"
    content = fixture_pdf("Quartz interferometer calibration")
    external = fixture_pdf("External PDF published during the move")
    with closing(library.store.db), TestClient(app, raise_server_exceptions=False) as client:
        imported = client.post(API + "/imports", headers=WRITE,
                               files={"file": ("calibration.pdf", content, "application/pdf")})
        attachment = imported.raise_for_status().json()["attachment"]
        document = f"{API}/attachments/{attachment}/pdf"
        original = library.projected_path(attachment)
        client.patch(API + "/settings", headers=WRITE, json={"template": "Cabinet/{title}.pdf"}).raise_for_status()
        before = client.post(API + "/organize/preview", headers=WRITE).raise_for_status().json()
        [move] = before["moves"]
        contested = managed / move["to"]

        def claim_destination(stage, destination):
            if destination == contested:
                with destination.open("xb") as stream:
                    stream.write(external)
            publish_new(stage, destination)

        with monkeypatch.context() as race:
            race.setattr("paper_library.library.publish_new", claim_destination)
            rejected = client.post(API + "/organize/apply", headers=WRITE, json=before)
        assert rejected.status_code == 400
        assert original.read_bytes() == content and contested.read_bytes() == external
        assert library.projected_path(attachment) == original
        assert client.get(document).raise_for_status().content == content

        refreshed = client.post(API + "/organize/preview", headers=WRITE).raise_for_status().json()
        [new_move] = refreshed["moves"]
        assert new_move["from"] == move["from"] and new_move["to"] != move["to"]
        applied = client.post(API + "/organize/apply", headers=WRITE, json=refreshed).raise_for_status().json()
        assert applied == {"moved": 1}
        assert library.projected_path(attachment) == managed / new_move["to"]
        assert client.get(document).raise_for_status().content == content
        assert not original.exists() and contested.read_bytes() == external


@pytest.mark.parametrize("externally_changed", [False, True])
def test_organizer_recovers_a_published_move_after_process_interruption(tmp_path, monkeypatch, externally_changed):
    class InterruptedPublication(BaseException):
        pass

    root = tmp_path / "device"
    source = tmp_path / "source.pdf"
    content = fixture_pdf("Quartz interferometer calibration")
    source.write_bytes(content)
    third_party = fixture_pdf("External edit to the old managed path")
    library = Library(root)
    with closing(library.store.db):
        imported = library.import_pdf(source, source.name)
        attachment = imported["attachment"]
        original = library.projected_path(attachment)
        library.save_settings({"template": "Cabinet/{title}.pdf"})
        [move] = library.organize_moves()
        destination = root / "Papers" / move["to"]

        def publish_then_interrupt(stage, target):
            publish_new(stage, target)
            if target == destination:
                raise InterruptedPublication

        with monkeypatch.context() as interrupted:
            interrupted.setattr("paper_library.library.publish_new", publish_then_interrupt)
            with pytest.raises(InterruptedPublication):
                library.materialize(attachment, move["to"])
        assert original.read_bytes() == destination.read_bytes() == content
        if externally_changed:
            original.write_bytes(third_party)

    reopened = Library(root)
    with closing(reopened.store.db):
        assert reopened.projected_path(attachment) == destination
        assert source.read_bytes() == destination.read_bytes() == content
        assert reopened.organize_moves() == []
        if externally_changed:
            assert original.read_bytes() == third_party
        else:
            assert not original.exists()


def test_watcher_recycles_only_after_remote_and_local_copies_are_verified(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    dav = DavFolder()
    recycled = []
    now = 0
    monkeypatch.setattr("paper_library.library.time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr("send2trash.send2trash", recycled.append)
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: dav.sync(store, **options))

    def poll():
        nonlocal now
        now += 3
        library.watch()

    source = tmp_path / "device" / "Inbox" / "watched.pdf"
    content = fixture_pdf()
    source.write_bytes(content)

    def assert_retained():
        poll()
        assert not recycled and source.read_bytes() == content
        assert library.store.records("jobs")[str(source)]["state"] == "imported"

    with closing(library.store.db), TestClient(app) as client:
        client.patch(API + "/settings", headers=WRITE, json={
            "recycle_inbox": True, "webdav_url": "https://dav.example.test/dav/library", "webdav_username": "fixture",
        }).raise_for_status()
        poll()
        poll()
        job = library.store.records("jobs")[str(source)]
        assert job["state"] == "imported" and job["commit"]
        assert_retained()

        dav.fail_commit_move = True
        assert client.post(API + "/sync", headers=WRITE).status_code == 502
        remote_file = f"/dav/library/objects/{job['digest']}.pdf"
        assert dav.files[remote_file] == content
        assert_retained()
        dav.files[remote_file] = b"damaged remote copy"
        assert client.post(API + "/sync", headers=WRITE).status_code == 502
        assert not library.store.published(job["commit"])
        assert_retained()

        dav.files[remote_file] = content
        synced = client.post(API + "/sync", headers=WRITE).raise_for_status().json()
        assert synced["published"] == [job["commit"]]
        assert library.store.published(job["commit"])
        base = library.store.blob(job["digest"])
        managed = library.projected_path(job["attachment"])
        for copy in (base, managed):
            copy.write_bytes(b"damaged local copy")
            assert_retained()
            assert copy.read_bytes() == b"damaged local copy"
            copy.write_bytes(content)

        poll()
        assert recycled == [str(source)]
        assert library.store.records("jobs")[str(source)]["state"] == "recycled"
        assert base.read_bytes() == managed.read_bytes() == content
        # Leave the source in place to exercise the persisted job state on another poll.
        poll()
        duplicate = source.with_name("same-paper.pdf")
        duplicate.write_bytes(content)
        poll()
        poll()
        poll()
        assert library.store.records("jobs")[str(duplicate)]["commit"] is None
        assert recycled == [str(source)] and duplicate.read_bytes() == content


def test_settings_and_writes_are_local(tmp_path):
    with TestClient(create_app(tmp_path / "device", run_worker=False)) as client:
        assert client.post(API + "/collections", json={"name": "Invalid"}).status_code == 403
        assert client.post(API + "/collections", headers={**WRITE, "Origin": "https://example.com"},
                           json={"name": "Invalid"}).status_code == 403
        assert client.patch(API + "/settings", headers=WRITE, json={"template": "../{title}.pdf"}).status_code == 400
        assert client.get(API + "/settings").json()["webdav_password_set"] is False


def test_default_pdf_view_settings_are_validated_and_saved(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    initial = {"pdf_default_layout": "single", "pdf_default_zoom_mode": "fixed", "pdf_default_zoom_percent": "100"}
    with closing(app.state.library.store.db), TestClient(app) as client:
        path = API + "/settings"
        settings = client.get(path).raise_for_status().json()
        assert {key: settings[key] for key in initial} == initial
        defaults = {"pdf_default_layout": "two-page", "pdf_default_zoom_mode": "fit-page", "pdf_default_zoom_percent": "125"}
        client.patch(path, headers=WRITE, json=defaults).raise_for_status()
        for field, value in (
            ("pdf_default_layout", "carousel"), ("pdf_default_zoom_mode", "auto"),
            ("pdf_default_zoom_percent", "49"), ("pdf_default_zoom_percent", "251"),
            ("pdf_default_zoom_percent", "125.5"),
        ):
            assert client.patch(path, headers=WRITE, json={field: value}).status_code == 400
        stored = client.get(path).raise_for_status().json()
        assert {key: stored[key] for key in initial} == defaults


def test_settings_accept_password_protected_share_links_without_a_username(tmp_path, monkeypatch):
    secrets = {}
    monkeypatch.setattr(api.keyring, "get_password", lambda service, account: secrets.get((service, account)))
    monkeypatch.setattr(api.keyring, "set_password", lambda service, account, password: secrets.update({(service, account): password}))
    with TestClient(create_app(tmp_path / "device", run_worker=False)) as client:
        url = "https://dav.example.test/cloud/index.php/s/shareToken"
        result = client.patch(API + "/settings", headers=WRITE, json={
            "webdav_url": url, "webdav_username": "", "webdav_password": "share-password",
        })
        assert result.status_code == 200
        assert result.json()["webdav_username"] == "anonymous"
        assert result.json()["webdav_url"] == url
        assert result.json()["webdav_password_set"] is True
        assert "webdav_password" not in result.json()
        assert client.get(API + "/settings").json()["webdav_password_set"] is True


def test_metadata_draft_checks_only_edited_fields_after_sync(tmp_path):
    app = create_app(tmp_path / "workstation", run_worker=False)
    workstation = app.state.library
    laptop = Library(tmp_path / "laptop")
    cloud = DavFolder()
    source = tmp_path / "paper.pdf"
    source.write_bytes(fixture_pdf())
    article = workstation.import_pdf(source, source.name)["id"]
    path = f"{API}/articles/{article}"
    cloud.sync(workstation.store)
    cloud.sync(laptop.store)

    with TestClient(app) as client:
        original = client.get(path).json()["field_versions"]
        laptop.patch_article(article, {"title": "Laptop title"})
        cloud.sync(laptop.store)
        cloud.sync(workstation.store)

        rejected = client.patch(path, headers=WRITE, json={
            "title": "Workstation draft", "year": 2026,
            "expected_versions": {"title": original["title"], "year": original.get("year", [])},
        })
        assert rejected.status_code == 409
        fields = rejected.json()["detail"]["fields"]
        assert list(fields) == ["title"]
        assert fields["title"]["value"] == "Laptop title" and not fields["title"]["conflicted"]
        saved = client.get(path).json()
        assert saved["title"] == "Laptop title" and saved.get("year") != 2026

        independent = client.patch(path, headers=WRITE, json={
            "year": 2026, "expected_versions": {"year": original.get("year", [])},
        })
        assert independent.status_code == 200 and independent.json()["title"] == "Laptop title"
        chosen = client.patch(path, headers=WRITE, json={
            "title": "Workstation draft", "expected_versions": {"title": fields["title"]["versions"]},
        })
        assert chosen.status_code == 200 and chosen.json()["title"] == "Workstation draft"
        retried = client.patch(path, headers=WRITE, json={
            "title": "Workstation draft", "expected_versions": {"title": fields["title"]["versions"]},
        })
        assert retried.status_code == 200
        assert retried.json()["field_versions"]["title"] == chosen.json()["field_versions"]["title"]

        cloud.sync(workstation.store)
        cloud.sync(laptop.store)
        assert laptop.article(article)["title"] == "Workstation draft"
        assert laptop.article(article)["year"] == 2026

        workstation.patch_article(article, {"title": "Workstation offline"})
        laptop.patch_article(article, {"title": "Laptop offline"})
        cloud.sync(workstation.store)
        cloud.sync(laptop.store)
        cloud.sync(workstation.store)
        conflicted = client.get(path).json()
        rejected = client.patch(path, headers=WRITE, json={
            "title": "A third value", "expected_versions": {"title": conflicted["field_versions"]["title"]},
        })
        assert rejected.status_code == 409 and rejected.json()["detail"]["fields"]["title"]["conflicted"]
        assert {entry["value"] for entry in client.get(path).json()["conflicts"]["title"]} == {
            "Workstation offline", "Laptop offline",
        }


def test_parent_collection_includes_descendants_once_in_view_and_bibtex(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    keys = ["DirectPaper", "LeafPaper", "SharedPaper", "OutsidePaper"]
    papers = {key: new_id() for key in keys}
    library.store.commit([op for key, article in papers.items() for op in (
        operation("article", article, "title", key), operation("article", article, "citation_key", key),
    )])

    with TestClient(app) as client:
        def collection(name, parent=None):
            result = client.post(API + "/collections", headers=WRITE, json={"name": name, "parent_id": parent})
            assert result.status_code == 200
            return result.json()["id"]

        def items(key, **params):
            response = client.get(API + "/library", params={"collection": key, **params})
            assert response.status_code == 200
            return response.json()["articles"]

        def export(key):
            projection = library.store.records("projections")[f"bib:{key}"]
            return (tmp_path / "device" / "BibTeX" / projection["relative"]).read_text(encoding="utf-8")

        parent = collection("Parent")
        child = collection("Child", parent)
        grandchild = collection("Grandchild", child)
        sibling = collection("Sibling", parent)
        outside = collection("Outside")
        for key, name in [(parent, "DirectPaper"), (grandchild, "LeafPaper"), (grandchild, "SharedPaper"),
                          (sibling, "SharedPaper"), (outside, "OutsidePaper")]:
            response = client.put(f"{API}/collections/{key}/members/{papers[name]}", headers=WRITE, json={"present": True})
            assert response.status_code == 200

        assert [paper["title"] for paper in items(parent)] == ["DirectPaper", "LeafPaper", "SharedPaper"]
        assert [paper["title"] for paper in items(child)] == ["LeafPaper", "SharedPaper"]
        assert [paper["title"] for paper in items(parent, title="Leaf")] == ["LeafPaper"]
        assert items(parent, title="Outside") == []
        assert items(parent, title="Leaf")[0]["collection_ids"] == [grandchild]
        assert export(parent).count("{SharedPaper,") == 1
        assert "{LeafPaper," in export(parent) and "{OutsidePaper," not in export(parent)
        assert "{DirectPaper," not in export(child)

        moved = client.patch(f"{API}/collections/{child}", headers=WRITE, json={"parent_id": outside})
        assert moved.status_code == 200
        assert [paper["title"] for paper in items(parent)] == ["DirectPaper", "SharedPaper"]
        assert [paper["title"] for paper in items(outside)] == ["LeafPaper", "OutsidePaper", "SharedPaper"]
        assert "{LeafPaper," not in export(parent) and "{LeafPaper," in export(outside)


def test_duplicate_citation_keys_enter_review_across_collections(tmp_path):
    with TestClient(create_app(tmp_path / "device", run_worker=False)) as client:
        def import_paper(title):
            collection = client.post(API + "/collections", headers=WRITE, json={"name": title}).json()["id"]
            response = client.post(API + "/imports", headers=WRITE, data={"collection_id": collection},
                                   files={"file": (f"{title}.pdf", fixture_pdf(title), "application/pdf")})
            return response.raise_for_status().json()["id"], collection

        def edit(paper, **fields):
            path = f"{API}/articles/{paper}"
            versions = client.get(path).raise_for_status().json()["field_versions"]
            expected = {field: versions.get(field, []) for field in fields}
            response = client.patch(path, headers=WRITE, json={**fields, "expected_versions": expected})
            return response.raise_for_status().json()

        def review_items(**filters):
            response = client.get(API + "/library", params={"review": True, **filters}).raise_for_status().json()
            return response["articles"], response["status"]["review_count"]

        first, left = import_paper("Fringe measurements")
        second, right = import_paper("Interferometer review")
        shared = edit(second, review=False)["citation_key"]
        edit(first, review=False, citation_key=shared)
        items, count = review_items()
        assert count == 2
        assert {item["id"] for item in items} == {first, second}
        assert all(item["citation_key"] == item["duplicate_citation_key"] == shared and not item["review"] for item in items)
        for paper, collection in [(first, left), (second, right)]:
            scoped, count = review_items(collection=collection)
            assert [item["id"] for item in scoped] == [paper]
            assert count == 2
            assert client.get(f"{API}/articles/{paper}").json()["duplicate_citation_key"] == shared

        case_variant = shared.swapcase()
        assert edit(first, citation_key=case_variant)["duplicate_citation_key"] == case_variant
        items, count = review_items()
        assert count == 2 and {item["duplicate_citation_key"] for item in items} == {case_variant, shared}
        output = collection_bibliography(client.app.state.library, left)
        preserved = output.read_bytes()
        assert preserved.count(f"{{{case_variant},".encode()) == 1
        client.put(f"{API}/collections/{left}/members/{second}", headers=WRITE,
                   json={"present": True}).raise_for_status()
        assert output.read_bytes() == preserved
        assert any("duplicate or invalid citation keys" in warning for warning in client.get(API + "/status").json()["warnings"])

        edit(second, review=True)
        edit(first, citation_key="FringeUnique")
        items, count = review_items()
        assert count == 1 and [item["id"] for item in items] == [second]
        assert items[0]["review"] and items[0]["duplicate_citation_key"] is None
        assert items[0]["citation_key"] == shared
        status = client.get(API + "/status").raise_for_status().json()
        assert status["duplicate_citation_keys"] == {}
        assert not any("duplicate or invalid citation keys" in warning for warning in status["warnings"])
        restored = output.read_text(encoding="utf-8")
        assert restored.count(f"{{{shared},") == 1 and restored.count("{FringeUnique,") == 1


def test_migration_reuses_same_pdf_under_a_different_attachment_id(tmp_path):
    library = create_app(tmp_path / "device", run_worker=False).state.library
    archive = tmp_path / "archive"
    archive.mkdir()
    pdf = archive / "paper.pdf"
    pdf.write_bytes(fixture_pdf())
    candidate = {"path": str(pdf), "sha1": digest_file(pdf, "sha1"),
                 "sha256": digest_file(pdf), "size": pdf.stat().st_size}
    document = {"mendeley_id": "paper-id", "metadata": {"title": "Paper"}, "collection_ids": [], "attachments": []}
    preview = {"archive_root": str(archive), "articles": [document], "collections": []}
    for file_id in ["local-archive-id", "mendeley-file-id"]:
        document["attachments"] = [dict(candidate, mendeley_file_id=file_id, match="exact", annotations=[])]
        assert apply_mendeley(library, preview, {})["errors"] == []
    assert len(library.store.entities("attachment")) == 1
    assert len(list((tmp_path / "device" / "Papers").rglob("*.pdf"))) == 1
    attachment, = library.store.entities("attachment", include_versions=True)
    library.set_attachment_detached(attachment["id"], True, attachment["field_versions"]["base"], None)
    for file_id in ["local-archive-id", "mendeley-file-id"]:
        document["attachments"] = [dict(candidate, mendeley_file_id=file_id, match="exact", annotations=[])]
        result = apply_mendeley(library, preview, {})
        assert result["attachments"] == 0 and not result["errors"]
        assert any("stayed detached" in warning for warning in result["warnings"])
    still_detached, = library.store.entities("attachment")
    assert still_detached["id"] == attachment["id"] and still_detached["base"] is None


def test_reconcile_refreshes_a_stale_text_index(tmp_path, monkeypatch):
    library = create_app(tmp_path / "device", run_worker=False).state.library
    source = tmp_path / "paper.pdf"
    source.write_bytes(fixture_pdf())
    digest = library.store_file(source)
    imported = library.import_pdf(source, source.name)
    library.store.index(digest, ["obsolete terms"], "eng")
    monkeypatch.setattr("paper_library.library.inspect_pdf", lambda *args: {
        "pages": ["Interferometer calibration"], "readonly": False, "warnings": [],
    })
    library.reconcile()
    assert library.store.indexed(digest, text_index_profile("eng"))
    assert library.store.snippets("interferometer")[digest][0]["page"] == 0
    assert library.store.snippets("obsolete") == {}
    assert digest_file(library.projected_path(imported["attachment"])) == digest


def test_stable_reconcile_uses_keyed_projection_reads_and_hashes_both_copies(tmp_path, monkeypatch):
    root = tmp_path / "device"
    source = Library(root)
    with closing(source.store.db):
        imported = []
        profile = text_index_profile("eng")
        for title in ("Delay measurement", "Pulse calibration"):
            path = tmp_path / f"{title}.pdf"
            path.write_bytes(fixture_pdf(title))
            attachment = source.import_pdf(path, path.name)["attachment"]
            record, _, _, revision, _ = source.attachment_state(attachment)
            source.edit_annotation(attachment, None, {
                "type": "note", "page": 0, "rect": [15, 75, 35, 95], "text": title,
            }, revision)
            source.store.index(record["base"], ["Synthetic evidence"], profile)
            imported.append((attachment, record["base"], source.projected_path(attachment)))
        projections = source.store.records("projections")

    reopened = Library(root)
    with closing(reopened.store.db):
        scans, old_records, old_entities = [], reopened.store.records, reopened.store.entities

        def records(table):
            scans.append(table)
            return old_records(table)

        def entities(kind, **kwargs):
            scans.append(kind)
            return old_entities(kind, **kwargs)

        def unexpected_parse(*_):
            pytest.fail("A verified unchanged projection did not need to parse the original PDF")

        monkeypatch.setattr(reopened.store, "records", records)
        monkeypatch.setattr(reopened.store, "entities", entities)
        monkeypatch.setattr("paper_library.library.PdfReader", unexpected_parse)
        assert reopened.reconcile(defer_indexes=True) == []
        assert scans.count("annotation") == 1 and scans.count("projections") == 1
        assert old_records("projections") == projections
        for attachment, base, path in imported:
            assert reopened.verified_files[reopened.store.blob(base)][1] == base
            assert reopened.verified_files[path][1] == projections[f"pdf:{attachment}"]["digest"]


def test_reconcile_yields_to_pdf_and_annotation_reads_between_attachments(tmp_path, monkeypatch):
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        ids = []
        profile = text_index_profile("eng")
        for title in ("Worker projection", "Open in reader"):
            path = tmp_path / f"{title}.pdf"
            path.write_bytes(fixture_pdf(title))
            attachment = library.import_pdf(path, path.name)["attachment"]
            library.store.index(library.attachment_state(attachment)[0]["base"], ["Fixture text"], profile)
            ids.append(attachment)
        entered, released = Event(), Event()

        def pause_between_files(_):
            if not entered.is_set():
                entered.set()
                assert released.wait(5)

        monkeypatch.setattr("paper_library.library.sleep", pause_between_files)
        with ThreadPoolExecutor(max_workers=2) as pool:
            worker = pool.submit(library.reconcile, defer_indexes=True)
            try:
                assert entered.wait(5)

                def open_pdf():
                    with library.lock:
                        return library.projected_path(ids[1]), library.attachment_state(ids[1])

                path, state = pool.submit(open_pdf).result(timeout=3)
                assert path.is_file() and state[0]["id"] == ids[1] and not worker.done()
            finally:
                released.set()
            assert worker.result(timeout=5) == []


def test_reconcile_keeps_a_repair_queued_again_during_the_projection_pass(tmp_path, monkeypatch):
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        source = tmp_path / "repaired.pdf"
        source.write_bytes(fixture_pdf("Repair generation fixture"))
        attachment = library.import_pdf(source, source.name)["attachment"]
        digest = library.attachment_state(attachment)[0]["base"]
        library.queue_object_repair(digest)
        requeued = False

        def queue_new_repair(_):
            nonlocal requeued
            if not requeued:
                requeued = True
                library.queue_object_repair(digest)

        monkeypatch.setattr("paper_library.library.sleep", queue_new_repair)
        assert library.reconcile(defer_indexes=True) == []
        assert requeued and library.pending_object_repairs() == {digest}
        assert library.reconcile(defer_indexes=True) == []
        assert library.pending_object_repairs() == set()


def test_same_profile_partial_ocr_stays_cached_and_searchable_after_restart(tmp_path, monkeypatch):
    root = tmp_path / "device"
    source = tmp_path / "partial.pdf"
    source.write_bytes(fixture_pdf())

    monkeypatch.setattr("paper_library.library.text_index_profile", lambda language: f"test-ocr={language}")
    monkeypatch.setattr("paper_library.library.inspect_pdf", lambda *_: {
        "metadata": {"title": "Partial OCR fixture"},
        "pages": ["Retained calibration text"],
        "readonly": False,
        "warnings": ["OCR was incomplete"],
    })

    original = Library(root)
    with closing(original.store.db):
        original.import_pdf(source, source.name)
        digest = digest_file(source)

        def unexpected_retry(*_):
            pytest.fail("A current-profile partial index should not start OCR again")

        monkeypatch.setattr("paper_library.library.inspect_pdf", unexpected_retry)
        assert original.reconcile(defer_indexes=True) == []
        original.reconcile()

    reopened = Library(root)
    with closing(reopened.store.db):
        assert reopened.reconcile(defer_indexes=True) == []
        reopened.reconcile()
        assert reopened.store.indexed(digest, "test-ocr=eng:partial")
        assert reopened.store.snippets("calibration")[digest][0]["page"] == 0


@pytest.mark.parametrize(
    "during_ocr", ["another reconcile", "settings change", "newer reindex", "different stale index", "object change"],
)
def test_cached_partial_ocr_retries_release_lock_and_guard_index(tmp_path, monkeypatch, during_ocr):
    library = Library(tmp_path / "device")
    source = tmp_path / "paper.pdf"
    source.write_bytes(fixture_pdf())
    digest = library.store_file(source)
    monkeypatch.setattr("paper_library.library.text_index_profile", lambda language: f"test-ocr={language}")
    monkeypatch.setattr("paper_library.library.inspect_pdf", lambda *args: {
        "metadata": {"title": "OCR Fixture"}, "pages": [], "readonly": False, "warnings": [],
    })
    library.import_pdf(source, source.name)
    previous_profile = "test-ocr=older:partial"
    current_profile = "test-ocr=eng:partial"
    different_profile = "test-ocr=intermediate:partial"
    library.store.index(digest, ["cached optical terms", ""], previous_profile)

    started = Event()
    finish = Event()
    attempts = []

    def inspect_once(path, language):
        attempts.append(language)
        assert path == library.store.blob(digest)
        if len(attempts) == 1:
            started.set()
            assert finish.wait(10)
            return {"pages": ["", "recovered second page"], "readonly": False, "warnings": ["Retry is partial"]}
        assert during_ocr == "newer reindex"
        return {"pages": ["Newer replacement OCR output", "Newer second page"],
                "readonly": False, "warnings": ["Newer OCR is partial"]}

    monkeypatch.setattr("paper_library.library.inspect_pdf", inspect_once)

    def write_during_ocr():
        with library.lock:
            library.save_settings({"auto_mark_read": True})
            if during_ocr == "settings change":
                library.save_settings({"ocr_languages": "deu"})
            if during_ocr == "newer reindex":
                library.index_pdf(digest)
            if during_ocr == "different stale index":
                library.store.index(digest, ["Different optical text"], different_profile)
            if during_ocr == "object change":
                library.store.blob(digest).write_bytes(b"corrupt cached object")
        if during_ocr == "another reconcile":
            library.reconcile()

    with ThreadPoolExecutor(max_workers=2) as executor:
        retry = executor.submit(library.reconcile)
        try:
            assert started.wait(5)
            executor.submit(write_during_ocr).result(timeout=5)
        finally:
            finish.set()
        retry.result(timeout=5)

    assert library.settings()["auto_mark_read"] is True
    if during_ocr == "another reconcile":
        assert library.store.indexed(digest, current_profile)
        assert library.store.page_text(digest) == [(0, "cached optical terms"), (1, "recovered second page")]
        assert library.reconcile(defer_indexes=True) == []
        library.reconcile()
        assert attempts == ["eng"]
    elif during_ocr in {"settings change", "object change"}:
        assert library.store.indexed(digest, previous_profile)
        assert library.store.page_text(digest) == [(0, "cached optical terms"), (1, "")]
        assert attempts == ["eng"]
        if during_ocr == "object change":
            assert "integrity check" in " ".join(library.warnings.values())
    elif during_ocr == "different stale index":
        assert library.store.indexed(digest, different_profile)
        assert library.store.page_text(digest) == [(0, "Different optical text")]
        assert attempts == ["eng"]
    else:
        assert library.store.indexed(digest, current_profile)
        assert library.store.page_text(digest) == [(0, "Newer replacement OCR output"), (1, "Newer second page")]
        assert attempts == ["eng", "eng"]


def test_worker_projects_and_syncs_while_prioritizing_fresh_ocr(tmp_path, monkeypatch):
    app = create_app(tmp_path / "device")
    library = app.state.library
    partial_source = tmp_path / "Partial.pdf"
    fresh_source = tmp_path / "Fresh.pdf"
    partial_source.write_bytes(fixture_pdf("Partial fixture"))
    fresh_source.write_bytes(fixture_pdf("Fresh fixture"))
    partial, fresh = (library.store_file(path) for path in (partial_source, fresh_source))
    for digest, source, attachment in [(partial, partial_source, "1" * 32), (fresh, fresh_source, "f" * 32)]:
        article = new_id()
        library.store.commit([
            operation("article", article, "title", source.stem),
            operation("attachment", attachment, "article", article),
            operation("attachment", attachment, "name", source.name),
            operation("attachment", attachment, "base", digest),
        ])
    monkeypatch.setattr("paper_library.library.text_index_profile", lambda language: f"test-ocr={language}")
    library.store.index(partial, ["old partial text"], "test-ocr=older:partial")
    library.store.set_settings({"webdav_url": "https://sync.invalid/library", "webdav_username": "fixture"})
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")

    fresh_started = Event()
    finish_fresh = Event()
    previous_partial_started = Event()
    exchanged = Event()
    calls = []

    def inspect(path, language):
        assert language == "eng"
        calls.append(path.stem)
        if path.stem == fresh:
            fresh_started.set()
            assert finish_fresh.wait(10)
        elif path.stem == partial:
            previous_partial_started.set()
        return {"pages": ["indexed fixture text"], "readonly": False, "warnings": []}

    def exchange(*args, **kwargs):
        assert fresh_started.wait(5)
        exchanged.set()
        return {"status": "ok", "downloaded": 1, "repaired": 0, "published": []}

    monkeypatch.setattr("paper_library.library.inspect_pdf", inspect)
    monkeypatch.setattr(api, "synchronize", exchange)

    with TestClient(app):
        try:
            assert fresh_started.wait(5)
            assert calls == [fresh]
            assert exchanged.wait(5)
            assert library.projected_path("f" * 32).is_file()
            assert library.lock.acquire(timeout=5)
            try:
                library.save_settings({"auto_mark_read": True})
            finally:
                library.lock.release()
            assert library.sync_lock.acquire(timeout=5)
            library.sync_lock.release()
            assert library.sync_state == "ok"
            assert not library.store.indexed(fresh, "test-ocr=eng")
        finally:
            finish_fresh.set()
        assert previous_partial_started.wait(5)

    assert calls == [fresh, partial]
    assert library.store.indexed(fresh, "test-ocr=eng")
    assert library.store.indexed(partial, "test-ocr=eng")
    assert library.settings()["auto_mark_read"] is True


def test_unreadable_pdf_does_not_stop_import_or_migration(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    broken = archive / "broken.pdf"
    broken.write_bytes(b"%PDF-1.6\ninvalid cross-reference data\n")
    (archive / "paper.pdf").write_bytes(fixture_pdf())
    snapshot = {"documents": [{"id": "article-a", "title": "Article",
                               "identifiers": {"doi": "10.1234/fixture"}}]}
    preview = build_preview(snapshot, archive, inspect_pdf)
    assert any("broken.pdf" in warning for warning in preview["warnings"])
    assert preview["articles"][0]["attachments"][0]["match"] == "doi"
    with TestClient(create_app(tmp_path / "device", run_worker=False)) as client:
        rejected = client.post(API + "/imports", headers=WRITE,
                               files={"file": ("broken.pdf", broken.read_bytes(), "application/pdf")})
        assert rejected.status_code == 422
        accepted = client.post(API + "/imports", headers=WRITE,
                               files={"file": ("paper.pdf", fixture_pdf(), "application/pdf")})
        assert accepted.status_code == 200


@pytest.mark.parametrize("doi", ["10.1234/phase-drift", "10.1002/fixture<123::abc>3.0.co;2-z"])
def test_pdf_metadata_uses_title_typography_and_labeled_doi(tmp_path, doi):
    writer = PdfWriter()
    page = writer.add_blank_page(450, 600)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    body = DecodedStreamObject()
    body.set_data(
        b"BT /F1 9 Tf 50 565 Td (Volume 17, 2025 Issue 3) Tj ET\n"
        b"BT /F1 18 Tf 50 520 Td (Measuring phase drift) Tj 0 -21 Td (with an optical cavity) Tj ET\n"
        b"BT /F1 9 Tf 335 510 Td (Another column of text) Tj ET\n"
        b"BT /F1 10 Tf 50 465 Td (Abstract - a laser calibration method) Tj ET\n"
        + f"BT /F1 8 Tf 50 55 Td (DOI: {doi}) Tj ET".encode("ascii")
    )
    page[NameObject("/Contents")] = writer._add_object(body)
    writer.add_metadata({"/Title": "untitled"})
    path = tmp_path / "paper.pdf"
    writer.write(path)
    metadata = inspect_pdf(path, page_limit=1)["metadata"]
    assert metadata["title"] == "Measuring phase drift with an optical cavity"
    assert metadata["doi"] == doi
    assert metadata["review"] is True

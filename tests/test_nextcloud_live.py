"""Opt-in integration tests against a local, disposable Nextcloud instance.

Set ELEMENTLEY_NEXTCLOUD_TEST_URL to its authenticated WebDAV user root and
provide ELEMENTLEY_NEXTCLOUD_TEST_USER and ELEMENTLEY_NEXTCLOUD_TEST_PASSWORD.
Each test creates and removes its own uniquely named remote folder.
The Settings test requires Windows and HTTPS. A disposable CA can be supplied
through SSL_CERT_FILE for this process.
"""

import ctypes
import hashlib
import os
from contextlib import ExitStack, closing
from pathlib import Path
from secrets import compare_digest
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
import keyring
import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdfium2 import raw

from paper_library.api import create_app
from paper_library.library import Library
from paper_library.sync import SyncError, _Dav, synchronize
from verify_latex_collection import collection_bibliography


@pytest.fixture
def nextcloud():
    root = os.environ.get("ELEMENTLEY_NEXTCLOUD_TEST_URL")
    username = os.environ.get("ELEMENTLEY_NEXTCLOUD_TEST_USER")
    password = os.environ.get("ELEMENTLEY_NEXTCLOUD_TEST_PASSWORD")
    if not (root and username and password):
        pytest.skip("Disposable Nextcloud credentials are not configured")
    url = urlsplit(root)
    if (
        url.scheme not in {"http", "https"} or url.hostname not in {"localhost", "127.0.0.1", "::1"}
        or url.username or url.password or url.query or url.fragment
        or "/remote.php/dav/files/" not in url.path
    ):
        pytest.fail("Use a loopback Nextcloud WebDAV user root for the live tests")
    name = quote(f"Elementley live test {uuid4().hex}")
    folder = f"{root.rstrip('/')}/{name}"
    with httpx.Client(auth=(username, password), timeout=30, follow_redirects=False) as client:
        created = client.request("MKCOL", folder)
        assert created.status_code == 201, f"Could not create disposable folder (HTTP {created.status_code})"
        try:
            yield folder, username, password
        finally:
            deleted = client.delete(folder)
            assert deleted.status_code in {204, 404}, "The disposable Nextcloud folder could not be removed"


def source_pdf(path, *, title="Synthetic waveplate calibration"):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": title, "/Author": "A. Fixture"})
    writer.write(path)


def exchange(library, target, **kwargs):
    result = synchronize(library.store, *target, **kwargs)
    library.store.mark_published(result["published"])
    if result["downloaded"]:
        library.reconcile()
    return result


def add_highlight(library, attachment, label, y):
    revision = library.attachment_state(attachment)[3]
    return library.edit_annotation(attachment, None, {
        "page": 0, "type": "highlight", "quads": [20, y, 100, y, 20, y - 10, 100, y - 10], "text": label,
    }, revision)


def assert_physical_annotations(path, *, highlights=(), notes=()):
    annotations = []
    with pdfium.PdfDocument(path) as document:
        page = document[0]
        for index in range(raw.FPDFPage_GetAnnotCount(page.raw)):
            annotation = raw.FPDFPage_GetAnnot(page.raw, index)
            try:
                length = raw.FPDFAnnot_GetStringValue(annotation, b"Contents", None, 0)
                characters = (ctypes.c_ushort * (length // 2))()
                raw.FPDFAnnot_GetStringValue(annotation, b"Contents", characters, length)
                label = bytes(characters).decode("utf-16-le").rstrip("\0")
                annotations.append((raw.FPDFAnnot_GetSubtype(annotation), label))
            finally:
                raw.FPDFPage_CloseAnnot(annotation)
    expected = [(raw.FPDF_ANNOT_HIGHLIGHT, text) for text in highlights]
    expected.extend((raw.FPDF_ANNOT_TEXT, text) for text in notes)
    assert sorted(annotations) == sorted(expected)


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
def test_nextcloud_offline_edits_merge_and_fresh_device_reopens(nextcloud, tmp_path, order, monkeypatch):
    source = tmp_path / "source.pdf"
    source_pdf(source)
    with ExitStack() as stack:
        devices = [Library(tmp_path / name) for name in ("workstation", "laptop", "fresh")]
        for library in devices:
            stack.callback(library.store.db.close)
        a, b, fresh = devices
        collection = a.set_collection(None, "Lab", None)["id"]
        workstation_view = a.set_collection(None, "Workstation papers", collection)["id"]
        laptop_view = a.set_collection(None, "Laptop papers", collection)["id"]
        imported = a.import_pdf(source, source.name, collection)
        article, attachment = imported["id"], imported["attachment"]
        assert exchange(a, nextcloud)["uploaded"] > 0
        assert exchange(b, nextcloud)["downloaded"] > 0

        # Both libraries edit local copies before any new WebDAV exchange.
        a.patch_article(article, {"title": "Workstation title", "publication": "Fixture journal"})
        b.patch_article(article, {"title": "Laptop title", "year": 2006})
        a.member(workstation_view, article, True)
        b.member(laptop_view, article, True)
        add_highlight(a, attachment, "Workstation highlight", 80)
        add_highlight(b, attachment, "Laptop highlight", 120)
        assert_physical_annotations(a.projected_path(attachment), highlights={"Workstation highlight"})
        assert_physical_annotations(b.projected_path(attachment), highlights={"Laptop highlight"})

        for index in order:
            assert exchange(devices[index], nextcloud)["status"] == "ok"

        expected = {"Workstation highlight", "Laptop highlight"}
        for library in (a, b):
            paper = library.article(article)
            assert paper["title"] == "Synthetic waveplate calibration"
            assert paper["year"] == 2006
            assert paper["publication"] == "Fixture journal"
            assert {entry["value"] for entry in paper["conflicts"]["title"]} == {"Workstation title", "Laptop title"}
            assert article in library.memberships()[workstation_view]
            assert article in library.memberships()[laptop_view]
            assert_physical_annotations(library.projected_path(attachment), highlights=expected)

        a.patch_article(article, {"title": "Resolved waveplate calibration"})
        assert exchange(a, nextcloud)["uploaded"] == 1
        for library in (b, fresh):
            assert exchange(library, nextcloud)["downloaded"] > 0
        for library in devices:
            paper = library.article(article)
            assert paper["title"] == "Resolved waveplate calibration"
            assert not paper["conflicts"]
            for membership in (collection, workstation_view, laptop_view):
                assert article in library.memberships()[membership]
            assert_physical_annotations(library.projected_path(attachment), highlights=expected)
            exports = list((library.store.root / "BibTeX").glob("*.bib"))
            assert len(exports) == 3
            assert all("Resolved waveplate calibration" in export.read_text(encoding="utf-8") for export in exports)
            assert exchange(library, nextcloud)["downloaded"] == 0

        def disconnected(transport, request):
            raise httpx.ConnectError("The fresh device is offline", request=request)

        note = "Fresh device note written offline"
        with monkeypatch.context() as offline:
            offline.setattr(httpx.HTTPTransport, "handle_request", disconnected)
            with pytest.raises(SyncError, match="Could not finish the Nextcloud exchange"):
                exchange(fresh, nextcloud)
            pdf_path = fresh.projected_path(attachment)
            assert_physical_annotations(pdf_path, highlights=expected)
            revision = fresh.attachment_state(attachment)[3]
            fresh.edit_annotation(attachment, None, {
                "page": 0, "type": "note", "rect": [45, 170, 65, 194], "text": note,
            }, revision)
            assert_physical_annotations(pdf_path, highlights=expected, notes={note})
            with pytest.raises(SyncError, match="Could not finish the Nextcloud exchange"):
                exchange(fresh, nextcloud)

        assert exchange(fresh, nextcloud)["uploaded"] == 1
        for library in (a, b):
            assert exchange(library, nextcloud)["downloaded"] == 1
            assert_physical_annotations(library.projected_path(attachment), highlights=expected, notes={note})
            assert exchange(library, nextcloud)["downloaded"] == 0


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
@pytest.mark.parametrize("keep_edit", [True, False])
def test_nextcloud_keeps_annotation_edit_and_delete_until_resolved(nextcloud, tmp_path, order, keep_edit):
    source = tmp_path / "source.pdf"
    source_pdf(source)
    headers = {"X-Paper-Library": "1"}
    agreed, edited = "Agreed note", "Edited offline note"
    note = {"page": 0, "type": "note", "rect": [40, 100, 60, 124]}

    with ExitStack() as stack:
        apps = [create_app(tmp_path / name, run_worker=False) for name in ("editor", "deleter", "new-device")]
        devices = [app.state.library for app in apps]
        for library in devices:
            stack.callback(library.store.db.close)
        a, b, fresh = [stack.enter_context(TestClient(app)) for app in apps]
        imported = a.post("/api/v1/imports", headers=headers,
                          files={"file": (source.name, source.read_bytes(), "application/pdf")})
        attachment = imported.raise_for_status().json()["attachment"]
        notes_url = f"/api/v1/attachments/{attachment}/annotations"
        version = a.get(notes_url).raise_for_status().json()["revision"]
        added = a.post(notes_url, headers=headers, json=dict(note, text=agreed, revision=version))
        annotation = added.raise_for_status().json()["id"]
        version = added.json()["revision"]
        annotation_url = f"{notes_url}/{annotation}"
        assert exchange(devices[0], nextcloud)["uploaded"] == 2
        assert exchange(devices[1], nextcloud)["downloaded"] == 2

        a.patch(annotation_url, headers=headers, json=dict(note, text=edited, revision=version)).raise_for_status()
        b.delete(annotation_url, headers=headers, params={"revision": version}).raise_for_status()
        assert_physical_annotations(devices[0].projected_path(attachment), notes=[edited])
        assert_physical_annotations(devices[1].projected_path(attachment))
        for index in order:
            assert exchange(devices[index], nextcloud)["status"] == "ok"

        for client, library in zip((a, b), devices):
            status = client.get("/api/v1/status").raise_for_status().json()
            conflict, = [item for item in status["conflicts"] if item["entity"] == "annotation"]
            assert conflict["key"] == annotation and conflict["field"] == "data"
            variants = conflict["variants"]
            changed, = [variant["value"] for variant in variants if variant["value"] is not None]
            assert changed["text"] == edited
            assert sum(variant["value"] is None for variant in variants) == 1
            state = client.get(notes_url).raise_for_status().json()
            shown, = state["annotations"]
            assert shown["text"] == agreed
            assert shown["conflicts"]["data"] == variants
            assert_physical_annotations(library.projected_path(attachment), notes=[agreed])

            revision = state["revision"]
            attempt = client.patch(annotation_url, headers=headers, json=dict(note, text="Accidental overwrite", revision=revision))
            assert attempt.status_code == 400 and "conflict" in attempt.json()["detail"].lower()
            attempt = client.delete(annotation_url, headers=headers, params={"revision": revision})
            assert attempt.status_code == 400 and "conflict" in attempt.json()["detail"].lower()
            assert client.get(notes_url).raise_for_status().json() == state
            assert_physical_annotations(library.projected_path(attachment), notes=[agreed])

        resolved = a.post("/api/v1/conflicts/resolve", headers=headers, json={
            "entity": "annotation", "key": annotation, "field": "data",
            "value": changed if keep_edit else None, "versions": [variant["commit"] for variant in variants],
        })
        assert not resolved.raise_for_status().json()["conflicts"]
        assert exchange(devices[0], nextcloud)["uploaded"] == 1
        assert exchange(devices[1], nextcloud)["downloaded"] == 1
        assert exchange(devices[2], nextcloud)["downloaded"] == 5
        expected = [edited] if keep_edit else []
        for client, library in zip((a, b, fresh), devices):
            assert not client.get("/api/v1/status").raise_for_status().json()["conflicts"]
            assert_physical_annotations(library.projected_path(attachment), notes=expected)
            assert [row["text"] for row in client.get(notes_url).raise_for_status().json()["annotations"]] == expected
            repeat = exchange(library, nextcloud)
            assert repeat["downloaded"] == repeat["uploaded"] == 0


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
def test_nextcloud_preserves_competing_pdf_revisions(nextcloud, tmp_path, order):
    original = tmp_path / "original.pdf"
    revised = [tmp_path / "revision-a.pdf", tmp_path / "revision-b.pdf"]
    source_pdf(original)
    for path in revised:
        source_pdf(path, title=path.stem)

    headers = {"X-Paper-Library": "1"}
    with ExitStack() as stack:
        apps = [create_app(tmp_path / name, run_worker=False) for name in ("device-a", "device-b", "fresh")]
        devices = [app.state.library for app in apps]
        for library in devices:
            stack.callback(library.store.db.close)
        clients = [stack.enter_context(TestClient(app)) for app in apps]
        imported = clients[0].post("/api/v1/imports", headers=headers,
                                    files={"file": (original.name, original.read_bytes(), "application/pdf")})
        attachment = imported.raise_for_status().json()["attachment"]
        document = f"/api/v1/attachments/{attachment}"
        base = devices[0].attachment_state(attachment)[0]["base"]
        add_highlight(devices[0], attachment, "Agreed highlight", 100)
        assert exchange(devices[0], nextcloud)["uploaded"] == 2
        assert exchange(devices[1], nextcloud)["downloaded"] == 2

        alternates = {}
        for index, path in enumerate(revised):
            content = path.read_bytes()
            response = clients[index].post(f"{document}/replace", headers=headers,
                                           data={"expected_base": base},
                                           files={"file": (path.name, content, "application/pdf")})
            digest = response.raise_for_status().json()["base"]
            label = f"Highlight on {path.stem}"
            add_highlight(devices[index], attachment, label, 110)
            assert_physical_annotations(devices[index].projected_path(attachment), highlights=[label])
            alternates[digest] = (content, label)
        assert len(alternates) == 2

        for index in order:
            assert exchange(devices[index], nextcloud)["status"] == "ok"
        for client, library in zip(clients[:2], devices[:2]):
            status = client.get("/api/v1/status").raise_for_status().json()
            conflict, = [item for item in status["conflicts"] if item["entity"] == "attachment"
                         and item["key"] == attachment and item["field"] == "base"]
            assert {variant["value"] for variant in conflict["variants"]} == set(alternates)
            assert client.get(f"{document}/annotations").raise_for_status().json()["readonly"]
            assert_physical_annotations(library.projected_path(attachment), highlights=["Agreed highlight"])
            for digest, (content, _) in alternates.items():
                assert client.get(f"{document}/revisions/{digest}/pdf").raise_for_status().content == content

        chosen = list(alternates)[order[0]]
        resolved = clients[0].post("/api/v1/conflicts/resolve", headers=headers, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": chosen,
            "versions": [variant["commit"] for variant in conflict["variants"]],
        })
        assert not resolved.raise_for_status().json()["conflicts"]
        assert exchange(devices[0], nextcloud)["uploaded"] == 1
        assert exchange(devices[1], nextcloud)["downloaded"] == 1
        assert exchange(devices[2], nextcloud)["downloaded"] == 7
        for client, library in zip(clients, devices):
            annotation = client.get(f"{document}/annotations").raise_for_status().json()
            assert not annotation["readonly"]
            assert_physical_annotations(library.projected_path(attachment), highlights=[alternates[chosen][1]])
            for digest, (content, label) in alternates.items():
                assert client.get(f"{document}/revisions/{digest}/pdf").raise_for_status().content == content
                assert [note["text"] for note in library.annotations(attachment, digest)] == [label]
            repeat = exchange(library, nextcloud)
            assert repeat["downloaded"] == repeat["uploaded"] == 0


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
def test_nextcloud_preserves_original_with_a_concurrent_pdf_annotation(nextcloud, tmp_path, order):
    original = tmp_path / "original.pdf"
    replacement = tmp_path / "replacement.pdf"
    source_pdf(original)
    source_pdf(replacement, title="Replacement pages")
    base = hashlib.sha256(original.read_bytes()).hexdigest()
    alternate = hashlib.sha256(replacement.read_bytes()).hexdigest()
    label = "Highlight added offline to the original"
    headers = {"X-Paper-Library": "1"}

    with ExitStack() as stack:
        app = create_app(tmp_path / "replacer", run_worker=False)
        a = app.state.library
        b, fresh = (Library(tmp_path / name) for name in ("annotator", "fresh"))
        devices = (a, b, fresh)
        for library in devices:
            stack.callback(library.store.db.close)
        client = stack.enter_context(TestClient(app))
        attachment = a.import_pdf(original, original.name)["attachment"]
        assert exchange(a, nextcloud)["uploaded"] == 1
        assert exchange(b, nextcloud)["downloaded"] == 1

        assert a.replace_attachment(attachment, replacement, base)["base"] == alternate
        add_highlight(b, attachment, label, 110)
        for index in order:
            assert exchange(devices[index], nextcloud)["status"] == "ok"

        for editor in (a, b):
            paper, _, _, _, readonly = editor.attachment_state(attachment)
            assert paper["base"] == base and readonly
            assert {variant["value"] for variant in paper["conflicts"]["base"]} == {base, alternate}
            assert_physical_annotations(editor.projected_path(attachment), highlights=[label])
        conflict = a.store.entity("attachment", attachment)["conflicts"]["base"]
        chosen = base if order[0] == 0 else alternate
        resolved = client.post("/api/v1/conflicts/resolve", headers=headers, json={
            "entity": "attachment", "key": attachment, "field": "base", "value": chosen,
            "versions": [variant["commit"] for variant in conflict],
        }).raise_for_status().json()
        assert not resolved["conflicts"]
        assert exchange(a, nextcloud)["uploaded"] == 1
        assert exchange(b, nextcloud)["downloaded"] == 1
        assert exchange(fresh, nextcloud)["downloaded"] == 4
        for editor in devices:
            assert editor.attachment_state(attachment)[0]["base"] == chosen
            assert [note["text"] for note in editor.annotations(attachment, base)] == [label]
            assert editor.store.blob(alternate).read_bytes() == replacement.read_bytes()
            assert_physical_annotations(editor.projected_path(attachment), highlights=[label] if chosen == base else [])
            repeated = exchange(editor, nextcloud)
            assert repeated["uploaded"] == repeated["downloaded"] == 0


class InterruptCommitMove(httpx.BaseTransport):
    """Inject one client-side interruption while all other requests go to Nextcloud."""

    def __init__(self, *, after_publish):
        self.transport = httpx.HTTPTransport()
        self.after_publish = after_publish
        self.interrupted = False

    def handle_request(self, request):
        should_interrupt = (
            not self.interrupted and request.method == "MOVE" and "/commits/" in request.headers["Destination"]
        )
        if not should_interrupt:
            return self.transport.handle_request(request)
        self.interrupted = True
        if self.after_publish:
            response = self.transport.handle_request(request)
            try:
                assert response.status_code == 201
            finally:
                response.close()
        raise httpx.ReadTimeout("Injected interruption", request=request)

    def close(self):
        self.transport.close()


def test_nextcloud_move_never_overwrites_and_publish_can_recover(nextcloud, tmp_path):
    url, username, password = nextcloud
    source = tmp_path / "source.pdf"
    source_pdf(source)
    with ExitStack() as stack:
        a = Library(tmp_path / "sender")
        b = Library(tmp_path / "receiver")
        for library in (a, b):
            stack.callback(library.store.db.close)
        imported = a.import_pdf(source, source.name)
        before = InterruptCommitMove(after_publish=False)
        with pytest.raises(SyncError):
            exchange(a, nextcloud, transport=before)
        assert before.interrupted
        assert exchange(b, nextcloud)["downloaded"] == 0
        assert a.article(imported["id"])["title"] == "Synthetic waveplate calibration"

        after = InterruptCommitMove(after_publish=True)
        result = exchange(a, nextcloud, transport=after)
        assert after.interrupted
        assert result["published"] == [imported["commit"]]
        assert exchange(a, nextcloud, verify_commits=[imported["commit"]])["published"] == [imported["commit"]]
        assert exchange(b, nextcloud)["downloaded"] == 1
        assert b.projected_path(imported["attachment"]).read_bytes() == source.read_bytes()

        with httpx.Client(auth=(username, password), timeout=30, follow_redirects=False) as client:
            dav = _Dav(client, url)
            target = "staging/no-overwrite.json"
            assert dav.publish_json(target, b'{"value":"original"}')
            assert not dav.publish_json(target, b'{"value":"replacement"}')
            assert dav.bytes(target) == b'{"value":"original"}'


@pytest.mark.skipif(os.name != "nt", reason="Uses Windows Credential Manager")
def test_nextcloud_settings_uses_windows_keyring_over_https(nextcloud, tmp_path):
    from keyring.backends.Windows import WinVaultKeyring

    url, username, password = nextcloud
    if urlsplit(url).scheme != "https":
        pytest.skip("Configure a trusted HTTPS Nextcloud test URL")
    assert isinstance(keyring.get_keyring(), WinVaultKeyring), "Windows Credential Manager was not selected"

    source = tmp_path / "source.pdf"
    source_pdf(source)
    app = create_app(tmp_path / "device", run_worker=False)
    library = app.state.library
    service = f"Elementley {library.store.root}"
    account = f"{username}@{url}"
    headers = {"X-Paper-Library": "1"}
    with ExitStack() as stack:
        stack.callback(library.store.db.close)
        assert keyring.get_password(service, account) is None

        def remove_test_password():
            saved = keyring.get_password(service, account)
            if saved is not None:
                owned = compare_digest(saved, password)
                assert owned, "The disposable credential was unexpectedly replaced"
                keyring.delete_password(service, account)
            assert keyring.get_password(service, account) is None

        stack.callback(remove_test_password)
        client = stack.enter_context(TestClient(app))
        response = client.patch("/api/v1/settings", headers=headers, json={
            "webdav_url": url, "webdav_username": username, "webdav_password": password,
        })
        assert response.status_code == 200
        assert response.json()["webdav_password_set"]
        assert "webdav_password" not in response.json()
        assert library.store.setting("webdav_password") is None
        saved = keyring.get_password(service, account)
        stored_correctly = saved is not None and compare_digest(saved, password)
        assert stored_correctly

        uploaded = client.post("/api/v1/imports", headers=headers,
                               files={"file": (source.name, source.read_bytes(), "application/pdf")})
        assert uploaded.status_code == 200
        result = client.post("/api/v1/sync", headers=headers)
        assert result.status_code == 200
        assert result.json()["uploaded"] == 1
        assert client.get("/api/v1/status").json()["sync_state"] == "ok"

        receiver = Library(tmp_path / "receiver")
        stack.callback(receiver.store.db.close)
        assert exchange(receiver, nextcloud)["downloaded"] == 1
        assert receiver.projected_path(uploaded.json()["attachment"]).read_bytes() == source.read_bytes()


def test_nextcloud_repairs_a_known_pdf_while_reconnecting(nextcloud, tmp_path, monkeypatch):
    original = tmp_path / "source.pdf"
    source_pdf(original)
    receiver = tmp_path / "receiver"
    sender = Library(tmp_path / "sender")
    with closing(sender.store.db):
        imported = sender.import_pdf(original, original.name)
        attachment = imported["attachment"]
        add_highlight(sender, attachment, "Previously synced highlight", 100)
        assert exchange(sender, nextcloud)["uploaded"] == 2

    library = Library(receiver)
    with closing(library.store.db):
        assert exchange(library, nextcloud)["downloaded"] == 2
        library.patch_article(imported["id"], {"publication": "Edited offline"})
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        blob = library.store.blob(digest)
        source_pdf(blob, title="Wrong local bytes after restart")

    app = create_app(receiver, run_worker=False)
    restored = app.state.library
    url, username, password = nextcloud
    restored.store.set_settings({"webdav_url": url, "webdav_username": username})
    expected_account = f"{username}@{url}"
    monkeypatch.setattr(keyring, "get_password", lambda service, account: password if account == expected_account else None)
    headers = {"X-Paper-Library": "1"}
    with closing(restored.store.db), TestClient(app) as client:
        result = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert result["status"] == "ok" and result["downloaded"] == 0
        assert result["repaired"] == result["uploaded"] == 1
        assert blob.read_bytes() == original.read_bytes()
        assert_physical_annotations(restored.projected_path(attachment), highlights={"Previously synced highlight"})
        assert not restored.pending_object_repairs()
        assert restored.article(imported["id"])["publication"] == "Edited offline"
        repeated = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert repeated["repaired"] == repeated["downloaded"] == repeated["uploaded"] == 0


def test_nextcloud_restores_missing_remote_pdf_before_a_fresh_join(nextcloud, tmp_path):
    source = tmp_path / "source.pdf"
    source_pdf(source)
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    url, username, password = nextcloud
    detached = f"{url}/objects/{digest}.pdf"

    with ExitStack() as stack:
        editor = Library(tmp_path / "editor")
        fresh = Library(tmp_path / "fresh")
        for library in (editor, fresh):
            stack.callback(library.store.db.close)
        client = stack.enter_context(httpx.Client(auth=(username, password), timeout=30, follow_redirects=False))
        paper = editor.import_pdf(source, source.name)
        attachment = paper["attachment"]
        add_highlight(editor, attachment, "Previously synced highlight", 100)
        assert exchange(editor, nextcloud)["uploaded"] == 2
        assert client.get(detached).raise_for_status().content == original
        assert client.delete(detached).status_code == 204
        assert client.get(detached).status_code == 404

        editor.patch_article(paper["id"], {"publication": "Edited offline"})
        repaired = exchange(editor, nextcloud)
        assert repaired["status"] == "ok" and repaired["uploaded"] == 1 and repaired["repaired"] == 0
        assert client.get(detached).raise_for_status().content == original
        assert exchange(fresh, nextcloud)["downloaded"] == 3
        assert fresh.article(paper["id"])["publication"] == "Edited offline"
        assert fresh.store.blob(digest).read_bytes() == original
        assert_physical_annotations(fresh.projected_path(attachment), highlights={"Previously synced highlight"})
        assert exchange(editor, nextcloud)["uploaded"] == exchange(fresh, nextcloud)["downloaded"] == 0


def test_nextcloud_syncs_main_pdf_and_supplementary_files(nextcloud, tmp_path):
    source = tmp_path / "main.pdf"
    source_pdf(source)
    appendix = tmp_path / "appendix.pdf"
    writer = PdfWriter()
    writer.add_blank_page(280, 390)
    writer.add_metadata({"/Title": "Synthetic supplementary notes"})
    writer.write(appendix)
    data_name = "measurements.dat"
    data = b"\x00\xffwaveplate\x00\r\n\x80"
    headers = {"X-Paper-Library": "1"}

    with ExitStack() as stack:
        devices = [create_app(tmp_path / name, run_worker=False) for name in ("sender", "receiver")]
        sender, receiver = [app.state.library for app in devices]
        for library in (sender, receiver):
            stack.callback(library.store.db.close)
        sender_http, receiver_http = [stack.enter_context(TestClient(app)) for app in devices]
        imported = sender_http.post(
            "/api/v1/imports", headers=headers,
            files={"file": (source.name, source.read_bytes(), "application/pdf")},
        )
        assert imported.status_code == 200
        article_id, main_id = imported.json()["id"], imported.json()["attachment"]
        article_url = f"/api/v1/articles/{article_id}"
        for name, body, mime in [
            (appendix.name, appendix.read_bytes(), "application/pdf"),
            (data_name, data, "application/octet-stream"),
        ]:
            added = sender_http.post(f"{article_url}/supplements", headers=headers, files={"file": (name, body, mime)})
            assert added.is_success, added.text

        attachments = sender_http.get(article_url).json()["attachments"]
        appendix_id = next(item["id"] for item in attachments if item["name"] == appendix.name)
        add_highlight(sender, appendix_id, "Appendix highlight", 80)
        assert exchange(sender, nextcloud)["status"] == "ok"
        assert exchange(receiver, nextcloud)["downloaded"] > 0

        article = receiver_http.get(article_url).json()
        assert len(article["attachments"]) == 3
        main, *supplements = article["attachments"]
        assert main["id"] == main_id and main["role"] == "main" and main["is_pdf"]
        by_name = {item["name"]: item for item in supplements}
        assert {name: (item["role"], item["is_pdf"]) for name, item in by_name.items()} == {
            appendix.name: ("supplement", True), data_name: ("supplement", False),
        }
        assert receiver_http.get(f"/api/v1/attachments/{main_id}/pdf").content == source.read_bytes()
        assert receiver.store.blob(by_name[appendix.name]["base"]).read_bytes() == appendix.read_bytes()
        assert_physical_annotations(receiver.projected_path(appendix_id), highlights={"Appendix highlight"})
        raw_url = f"/api/v1/attachments/{by_name[data_name]['id']}"
        downloaded = receiver_http.get(f"{raw_url}/download")
        assert downloaded.status_code == 200
        assert downloaded.headers["content-disposition"].startswith("attachment;")
        assert downloaded.headers["content-type"] == "application/octet-stream"
        assert downloaded.content == data
        assert receiver_http.get(f"{raw_url}/pdf").is_client_error
        assert exchange(receiver, nextcloud)["downloaded"] == 0


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
def test_nextcloud_restores_removed_branch_and_detached_pdf_with_offline_edits(nextcloud, tmp_path, order, monkeypatch):
    source = tmp_path / "synthetic-paper.pdf"
    source_pdf(source, title="Portable calibration fixture")
    original = source.read_bytes()
    base = hashlib.sha256(original).hexdigest()
    headers = {"X-Paper-Library": "1"}
    initial_mark, competing_mark, restored_mark = "Initial mark", "Concurrent mark", "Fresh offline mark"

    def version(library, kind, key, field):
        return library.store.entity(kind, key, include_versions=True)["field_versions"][field]

    def network_disabled(_transport, _request):
        raise AssertionError("Offline restore or annotation attempted an HTTP connection")

    with ExitStack() as stack:
        apps = [create_app(tmp_path / name, run_worker=False) for name in ("remove", "edit", "fresh")]
        devices = [app.state.library for app in apps]
        for library in devices:
            stack.callback(library.store.db.close)
        clients = [stack.enter_context(TestClient(app)) for app in apps]
        first, second, fresh = devices
        a, b, joined = clients
        assert len({library.store.actor for library in devices}) == 3

        outer = first.set_collection(None, "Fixture library", None)["id"]
        branch = first.set_collection(None, "Fixture branch", outer)["id"]
        child = first.set_collection(None, "Fixture child", branch)["id"]
        paper = first.import_pdf(source, source.name, child)
        article, attachment = paper["id"], paper["attachment"]
        article_url = f"/api/v1/articles/{article}"
        attachment_url = f"/api/v1/attachments/{attachment}"
        collection_url = f"/api/v1/collections/{branch}/removed"
        add_highlight(first, attachment, initial_mark, 80)
        assert exchange(first, nextcloud)["uploaded"] == exchange(second, nextcloud)["downloaded"] == 5

        a.put(collection_url, headers=headers, json={
            "removed": True, "expected_versions": version(first, "collection", branch, "removed"),
        }).raise_for_status()
        collection_removed = first.store.commits()[-1]["id"]
        detached = a.put(f"{attachment_url}/detached", headers=headers, json={
            "detached": True, "expected_versions": version(first, "attachment", attachment, "base"),
        }).raise_for_status().json()
        attachment_detached = first.store.commits()[-1]["id"]
        assert not detached["attachments"] and a.get(f"{attachment_url}/pdf").status_code == 404

        child_name = "Child renamed offline"
        b.patch(f"/api/v1/collections/{child}", headers=headers, json={"name": child_name}).raise_for_status()
        collection_edited = second.store.commits()[-1]["id"]
        add_highlight(second, attachment, competing_mark, 120)
        attachment_edited = second.store.commits()[-1]["id"]
        b.patch(article_url, headers=headers, json={"publication": "Updated fixture journal"}).raise_for_status()

        for index in order:
            assert exchange(devices[index], nextcloud)["status"] == "ok"

        expected = {
            ("collection", branch, "removed"): {collection_removed: True, collection_edited: False},
            ("attachment", attachment, "base"): {attachment_detached: None, attachment_edited: base},
        }
        frozen_exports = {}
        for client, library in zip(clients[:2], devices[:2]):
            result = client.get("/api/v1/library", params={"collection": outer}).raise_for_status().json()
            conflicts = {(row["entity"], row["key"], row["field"]): row for row in result["status"]["conflicts"]}
            assert {key: {item["commit"]: item["value"] for item in row["variants"]}
                    for key, row in conflicts.items()} == expected
            files = conflicts[("attachment", attachment, "base")]
            assert files["agreed_value"] == base and files["is_pdf"]
            tree = {row["id"]: row for row in result["collections"]}
            assert not tree[branch]["removed"] and tree[branch]["locked"] and tree[child]["locked"]
            assert tree[child]["parent_id"] == branch and tree[child]["name"] == child_name
            reference, = result["articles"]
            assert reference["id"] == article and reference["collection_ids"] == [child]
            assert reference["publication"] == "Updated fixture journal"
            assert client.get(f"{attachment_url}/annotations").raise_for_status().json()["readonly"]
            projection = library.store.records("projections")[f"pdf:{attachment}"]
            physical_pdf = Path(library.settings()["managed"]) / projection["relative"]
            assert_physical_annotations(physical_pdf, highlights=[initial_mark, competing_mark])
            for key in (branch, child):
                path = collection_bibliography(library, key)
                frozen_exports[path] = path.read_bytes()

        for (entity, key, field), value in [(("collection", branch, "removed"), True),
                                            (("attachment", attachment, "base"), None)]:
            a.post("/api/v1/conflicts/resolve", headers=headers, json={
                "entity": entity, "key": key, "field": field, "value": value,
                "versions": sorted(expected[(entity, key, field)]),
            }).raise_for_status()
        assert exchange(first, nextcloud)["uploaded"] == exchange(second, nextcloud)["downloaded"] == 2
        assert not fresh.store.commits() and fresh.store.library_id is None and not fresh.store.blob(base).exists()
        history = {commit["id"]: commit for commit in first.store.commits()}
        assert exchange(fresh, nextcloud)["downloaded"] == len(history)
        assert {commit["id"]: commit for commit in fresh.store.commits()} == history
        assert {digest for commit in history.values() for digest in fresh.store.object_refs(commit)} == {base}
        assert all(path.read_bytes() == contents for path, contents in frozen_exports.items())
        fresh_exports = Path(fresh.settings()["bibtex"])
        assert all(not (fresh_exports / path.name).exists() for path in frozen_exports)
        assert all(not fresh.store.get_record("projections", f"bib:{key}") for key in (branch, child))

        for client, library in zip(clients, devices):
            result = client.get("/api/v1/library", params={"view": "unsorted"}).raise_for_status().json()
            assert {row["id"] for row in result["collections"]} == {outer}
            assert result["status"]["collection_removals"] == [branch] and not result["status"]["conflicts"]
            reference, = result["articles"]
            archived, = reference["detached_attachments"]
            assert reference["id"] == article and not reference["attachments"] and not reference["collection_ids"]
            assert archived["id"] == attachment and archived["restore_bases"] == [base]
            assert client.get(f"{attachment_url}/pdf").status_code == 404
            assert library.store.blob(base).read_bytes() == original
            assert b"Updated fixture journal" not in collection_bibliography(library, outer).read_bytes()

        with monkeypatch.context() as offline:
            offline.setattr(httpx.HTTPTransport, "handle_request", network_disabled)
            trash = joined.get("/api/v1/library", params={"trash": True}).raise_for_status().json()
            removed, = trash["removed_collections"]
            assert removed["id"] == branch and removed["can_restore"] and not trash["articles"]
            joined.put(collection_url, headers=headers, json={
                "removed": False, "expected_versions": removed["field_versions"]["removed"],
            }).raise_for_status()
            joined.put(f"{attachment_url}/detached", headers=headers, json={
                "detached": False, "restore_base": base,
                "expected_versions": version(fresh, "attachment", attachment, "base"),
            }).raise_for_status()
            assert_physical_annotations(fresh.projected_path(attachment), highlights=[initial_mark, competing_mark])
            add_highlight(fresh, attachment, restored_mark, 160)
            assert_physical_annotations(fresh.projected_path(attachment), highlights=[initial_mark, competing_mark, restored_mark])

        assert exchange(fresh, nextcloud)["uploaded"] == 3
        for library in (first, second):
            assert exchange(library, nextcloud)["downloaded"] == 3
        history = {commit["id"]: commit for commit in fresh.store.commits()}
        for client, library in zip(clients, devices):
            assert library.store.library_id == fresh.store.library_id
            assert {commit["id"]: commit for commit in library.store.commits()} == history
            result = client.get("/api/v1/library", params={"collection": outer}).raise_for_status().json()
            tree = {row["id"]: row for row in result["collections"]}
            assert tree[branch]["parent_id"] == outer and tree[child]["parent_id"] == branch
            assert tree[child]["name"] == child_name and not result["status"]["conflicts"]
            reference, = result["articles"]
            restored, = reference["attachments"]
            assert reference["id"] == article and reference["collection_ids"] == [child]
            assert restored["id"] == attachment and restored["base"] == base
            assert not reference["detached_attachments"] and not restored["readonly"]
            assert_physical_annotations(library.projected_path(attachment), highlights=[initial_mark, competing_mark, restored_mark])
            for key in (outer, branch, child):
                export = collection_bibliography(library, key).read_bytes()
                assert export == collection_bibliography(fresh, key).read_bytes() and b"Updated fixture journal" in export
            retry = exchange(library, nextcloud)
            assert retry["uploaded"] == retry["downloaded"] == 0

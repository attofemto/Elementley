import base64
import hashlib
import json
import os
import posixpath
import tempfile
import unittest
from contextlib import ExitStack, closing
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter

from paper_library import api
from paper_library.pdfs import text_index_profile
from paper_library.store import Store, new_id, operation
from paper_library.sync import SyncError, synchronize, webdav_connection


_URL = "https://dav.example.test/dav/library"
_LIBRARY = "73" * 16


def test_public_share_uses_the_dav_endpoint_and_share_authentication(tmp_path):
    cloud = DavFolder()
    root = "/cloud/public.php/dav/files/shareToken"
    cloud.folders.add(root)
    expected_auth = "Basic " + base64.b64encode(b"anonymous:share-password").decode("ascii")

    def request(method):
        assert method.url.path == root or method.url.path.startswith(root + "/")
        assert method.headers["Authorization"] == expected_auth
        assert method.headers["X-Requested-With"] == "XMLHttpRequest"
        return cloud.request(method)

    url = "https://dav.example.test/cloud/index.php/s/shareToken"
    store = Store(tmp_path / "share-client")
    try:
        result = synchronize(store, url, "", "share-password", transport=httpx.MockTransport(request))
        assert result["status"] == "ok"
        assert root + "/library.json" in cloud.files
    finally:
        store.db.close()

    short_url = "https://dav.example.test/s/shareToken/"
    assert webdav_connection(short_url, "") == ("https://dav.example.test/public.php/dav/files/shareToken", "anonymous")
    private = "https://dav.example.test/remote.php/dav/files/user/s/library"
    assert webdav_connection(private, "user") == (private, "user")


class DavFolder:
    def __init__(self):
        self.folders = {"/", "/dav"}
        self.files = {}
        self.lose_commit_response = False
        self.fail_commit_move = False

    def request(self, request):
        path = request.url.path.rstrip("/") or "/"
        if request.method == "PROPFIND":
            if path not in self.folders and path not in self.files:
                return httpx.Response(404)
            entries = [path]
            if request.headers["Depth"] == "1":
                entries.extend(sorted(
                    entry for entry in self.folders | self.files.keys()
                    if entry != path and posixpath.dirname(entry) == path
                ))
            rows = []
            for entry in entries:
                marker = "<d:collection/>" if entry in self.folders else ""
                rows.append(
                    f"<d:response><d:href>{escape(entry)}</d:href><d:propstat>"
                    f"<d:prop><d:resourcetype>{marker}</d:resourcetype></d:prop>"
                    "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                )
            return httpx.Response(207, text='<d:multistatus xmlns:d="DAV:">' + "".join(rows) + "</d:multistatus>")
        if request.method == "MKCOL":
            if path in self.folders or path in self.files:
                return httpx.Response(405)
            if posixpath.dirname(path) not in self.folders:
                return httpx.Response(409)
            self.folders.add(path)
            return httpx.Response(201)
        if request.method == "GET":
            return httpx.Response(200, content=self.files[path]) if path in self.files else httpx.Response(404)
        if request.method == "PUT":
            content = request.read()
            if int(request.headers["Content-Length"]) != len(content):
                return httpx.Response(400)
            self.files[path] = content
            return httpx.Response(201)
        if request.method == "DELETE":
            return httpx.Response(204 if self.files.pop(path, None) is not None else 404)
        if request.method == "MOVE":
            target = httpx.URL(request.headers["Destination"]).path
            if request.headers["Overwrite"] != "F":
                return httpx.Response(400)
            if target in self.files:
                return httpx.Response(412)
            if self.fail_commit_move and "/commits/" in target:
                self.fail_commit_move = False
                raise httpx.ReadTimeout("interrupted before commit publication", request=request)
            if path not in self.files:
                return httpx.Response(404)
            self.files[target] = self.files.pop(path)
            if self.lose_commit_response and "/commits/" in target:
                self.lose_commit_response = False
                raise httpx.ReadTimeout("interrupted after commit publication", request=request)
            return httpx.Response(201)
        return httpx.Response(405)

    def sync(self, store, **options):
        return synchronize(store, _URL, "user", "app-password", transport=httpx.MockTransport(self.request), **options)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_reconnect_repairs_a_known_pdf_and_rebuilds_its_projection(tmp_path, monkeypatch, damage):
    cloud = DavFolder()
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: cloud.sync(store, **options))
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    headers = {"X-Paper-Library": "1"}
    original = tmp_path / "source.pdf"
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": "Verified source PDF"})
    writer.write(original)
    expected_bytes = original.read_bytes()
    digest = hashlib.sha256(expected_bytes).hexdigest()
    remote = f"/dav/library/objects/{digest}.pdf"
    receiver_root = tmp_path / "receiver"

    sender = api.create_app(tmp_path / "sender", run_worker=False).state.library
    receiver = api.create_app(receiver_root, run_worker=False).state.library
    with closing(sender.store.db), closing(receiver.store.db):
        imported = sender.import_pdf(original, original.name)
        attachment, paper = imported["attachment"], imported["id"]
        note = "Previously verified note"
        sender.edit_annotation(attachment, None, {"page": 0, "type": "note", "rect": [35, 100, 55, 125], "text": note},
                               sender.attachment_state(attachment)[3])
        assert cloud.sync(sender.store)["uploaded"] == 2
        assert cloud.sync(receiver.store)["downloaded"] == 2
        receiver.reconcile()
        projection = receiver.projected_path(attachment)
        expected_projection = projection.read_bytes()
        expected_pages = receiver.store.page_text(digest)
        receiver.store.set_settings({"webdav_url": _URL, "webdav_username": "user"})
        receiver.patch_article(paper, {"title": "Saved offline"})
        base = receiver.store.blob(digest)

    wrong = BytesIO()
    writer.add_metadata({"/Title": "Different but readable"})
    writer.write(wrong)
    wrong_bytes = wrong.getvalue()
    if damage == "missing":
        base.unlink()
    else:
        base.write_bytes(wrong_bytes)

    app = api.create_app(receiver_root, run_worker=False)
    receiver = app.state.library
    endpoint = f"/api/v1/attachments/{attachment}/pdf"
    with closing(receiver.store.db), TestClient(app) as client:
        assert client.get(endpoint).status_code == 400
        assert projection.read_bytes() == expected_projection

        cloud.files[remote] = wrong_bytes
        failed = client.post("/api/v1/sync", headers=headers)
        assert failed.status_code == 502 and "SHA-256" in failed.json()["detail"]
        assert projection.read_bytes() == expected_projection
        assert receiver.article(paper)["title"] == "Saved offline"
        assert not list(base.parent.glob("*.part"))
        if damage == "missing":
            assert not base.exists()
            projection.unlink()
        else:
            assert base.read_bytes() == wrong_bytes
            # Simulate the incorrect managed output and index left by a previous version.
            projection.write_bytes(wrong_bytes)
            record = receiver.store.records("projections")[f"pdf:{attachment}"]
            receiver.store.record("projections", f"pdf:{attachment}",
                                  dict(record, digest=hashlib.sha256(wrong_bytes).hexdigest()))
            profile = text_index_profile(receiver.store.setting("ocr_languages", "eng"))
            receiver.store.index(digest, ["wrong extracted text"], profile)

        cloud.files[remote] = expected_bytes
        repaired = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert repaired["status"] == "ok" and repaired["repaired"] == repaired["uploaded"] == 1
        assert repaired["downloaded"] == 0
        assert base.read_bytes() == expected_bytes
        assert receiver.store.page_text(digest) == expected_pages
        assert receiver.article(paper)["title"] == "Saved offline"
        rebuilt = PdfReader(BytesIO(client.get(endpoint).raise_for_status().content))
        assert rebuilt.metadata.title == "Verified source PDF"
        embedded, = rebuilt.pages[0]["/Annots"]
        assert embedded.get_object()["/Contents"] == note

        original_open = Path.open
        object_reads = []

        def watch_open(path, *args, **kwargs):
            if path == base:
                object_reads.append(path)
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", watch_open)
        repeat = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert repeat["downloaded"] == repeat["uploaded"] == repeat["repaired"] == 0
        assert not object_reads, "A healthy object was hashed again despite its unchanged file signature"

    peer = api.create_app(tmp_path / "sender", run_worker=False).state.library
    with closing(peer.store.db):
        assert cloud.sync(peer.store)["downloaded"] == 1
        assert peer.article(paper)["title"] == "Saved offline"


@pytest.mark.parametrize("phase", ["base-replacement", "reconcile", "projection-replacement", "external-edit"])
def test_repair_resumes_after_an_interruption_or_protected_projection(tmp_path, monkeypatch, phase):
    cloud = DavFolder()
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: cloud.sync(store, **options))
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    headers = {"X-Paper-Library": "1"}
    source = tmp_path / "source.pdf"
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": "Original source"})
    writer.write(source)
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    alternate = BytesIO()
    writer.add_metadata({"/Title": "Another version"})
    writer.write(alternate)
    changed = alternate.getvalue()

    root = tmp_path / "receiver"
    sender = api.create_app(tmp_path / "sender", run_worker=False).state.library
    receiver = api.create_app(root, run_worker=False).state.library
    with closing(sender.store.db), closing(receiver.store.db):
        imported = sender.import_pdf(source, source.name)
        attachment = imported["attachment"]
        assert cloud.sync(sender.store)["uploaded"] == 1
        assert cloud.sync(receiver.store)["downloaded"] == 1
        projection = receiver.projected_path(attachment)
        projection.write_bytes(changed)
        if phase != "external-edit":
            key = f"pdf:{attachment}"
            record = receiver.store.records("projections")[key]
            receiver.store.record("projections", key, dict(record, digest=hashlib.sha256(changed).hexdigest()))
        base = receiver.store.blob(digest)
        base.write_bytes(changed)
        receiver.store.set_settings({"webdav_url": _URL, "webdav_username": "user"})

    app = api.create_app(root, run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client, monkeypatch.context() as fault:
        replace = os.replace

        def interrupted_replace(source, destination):
            if (phase == "base-replacement" and Path(destination) == base
                    or phase == "projection-replacement" and Path(destination) == projection):
                raise OSError("Simulated temporary file lock")
            return replace(source, destination)

        def interrupted_reconcile():
            raise OSError("Simulated interruption before rebuilding the projection")

        fault.setattr(os, "replace", interrupted_replace)
        if phase == "reconcile":
            fault.setattr(app.state.library, "reconcile", interrupted_reconcile)
        failed = client.post("/api/v1/sync", headers=headers)
        assert failed.status_code == 502
        assert app.state.library.pending_object_repairs() == {digest}
        assert base.read_bytes() == (changed if phase == "base-replacement" else original)
        assert projection.read_bytes() == changed
        assert not list(base.parent.glob("*.part"))

    restarted = api.create_app(root, run_worker=False)
    with closing(restarted.state.library.store.db), TestClient(restarted) as client:
        assert restarted.state.library.pending_object_repairs() == {digest}
        if phase == "external-edit":
            # The user moves their preserved copy out of the managed path before retrying.
            preserved = tmp_path / "external-edit.pdf"
            projection.rename(preserved)
            assert preserved.read_bytes() == changed
        fixed = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert fixed["status"] == "ok" and fixed["downloaded"] == fixed["uploaded"] == 0
        assert fixed["repaired"] == (1 if phase == "base-replacement" else 0)
        assert not restarted.state.library.pending_object_repairs()
        assert base.read_bytes() == projection.read_bytes() == original


def test_incoming_change_repairs_a_blob_referenced_by_an_unpublished_local_change(tmp_path, monkeypatch):
    cloud = DavFolder()
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: cloud.sync(store, **options))
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    headers = {"X-Paper-Library": "1"}
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": "Original local PDF"})
    source = tmp_path / "source.pdf"
    writer.write(source)
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    writer.add_metadata({"/Title": "Another PDF"})
    other = tmp_path / "other.pdf"
    writer.write(other)

    app = api.create_app(tmp_path / "receiver", run_worker=False)
    receiver = app.state.library
    sender = api.create_app(tmp_path / "sender", run_worker=False).state.library
    with closing(sender.store.db), closing(receiver.store.db), TestClient(app) as client:
        # Both devices know the library identity before either imports this attachment.
        assert cloud.sync(receiver.store)["uploaded"] == 0
        assert cloud.sync(sender.store)["uploaded"] == 0
        receiver.store.set_settings({"webdav_url": _URL, "webdav_username": "user"})
        attachment = receiver.import_pdf(source, source.name)["attachment"]
        projection = receiver.projected_path(attachment)
        base = receiver.store.blob(digest)
        base.write_bytes(other.read_bytes())
        projection.write_bytes(other.read_bytes())
        key = f"pdf:{attachment}"
        record = receiver.store.records("projections")[key]
        receiver.store.record("projections", key, dict(record, digest=hashlib.sha256(other.read_bytes()).hexdigest()))

        sender.import_pdf(source, source.name)
        new_attachment = sender.import_pdf(other, other.name)["attachment"]
        assert cloud.sync(sender.store)["uploaded"] == 2
        queued = []
        queue = receiver.queue_object_repair

        def watch_repair(repaired):
            queued.append(repaired)
            queue(repaired)

        monkeypatch.setattr(receiver, "queue_object_repair", watch_repair)
        result = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert result["downloaded"] == 2 and result["uploaded"] == result["repaired"] == 1
        assert queued == [digest] and not receiver.pending_object_repairs()
        assert base.read_bytes() == projection.read_bytes() == original
        assert receiver.projected_path(new_attachment).read_bytes() == other.read_bytes()


@pytest.mark.parametrize("remote_copy", ["verified", "missing", "invalid"])
def test_upload_retry_repairs_the_local_object_before_publishing(tmp_path, monkeypatch, remote_copy):
    cloud = DavFolder()
    monkeypatch.setattr(api, "synchronize", lambda store, *_credentials, **options: cloud.sync(store, **options))
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "fixture-password")
    headers = {"X-Paper-Library": "1"}
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": "Unpublished local source"})
    source = tmp_path / "source.pdf"
    writer.write(source)
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    remote = f"/dav/library/objects/{digest}.pdf"
    changed = BytesIO()
    writer.add_metadata({"/Title": "Different local PDF"})
    writer.write(changed)
    damaged = changed.getvalue()

    app = api.create_app(tmp_path / "sender", run_worker=False)
    sender = app.state.library
    with closing(sender.store.db), TestClient(app) as client:
        imported = sender.import_pdf(source, source.name)
        sender.store.set_settings({"webdav_url": _URL, "webdav_username": "user"})
        cloud.fail_commit_move = True
        assert client.post("/api/v1/sync", headers=headers).status_code == 502
        assert cloud.files[remote] == original
        assert not any("/commits/" in path for path in cloud.files)

        base = sender.store.blob(digest)
        projection = sender.projected_path(imported["attachment"])
        base.write_bytes(damaged)
        if remote_copy != "verified":
            if remote_copy == "missing":
                del cloud.files[remote]
            else:
                cloud.files[remote] = damaged
            refused = client.post("/api/v1/sync", headers=headers)
            expected_error = "SHA-256" if remote_copy == "missing" else "changed since publication"
            assert refused.status_code == 502 and expected_error in refused.json()["detail"]
            assert not sender.store.published(imported["commit"])
            assert not any("/commits/" in path for path in cloud.files)
            assert base.read_bytes() == damaged and projection.read_bytes() == original
            assert not sender.pending_object_repairs()
            cloud.files[remote] = original

        result = client.post("/api/v1/sync", headers=headers).raise_for_status().json()
        assert result["status"] == "ok" and result["uploaded"] == result["repaired"] == 1
        assert result["downloaded"] == 0 and sender.store.published(imported["commit"])
        assert base.read_bytes() == projection.read_bytes() == original
        assert not sender.pending_object_repairs()
        assert len([path for path in cloud.files if "/commits/" in path]) == 1


class LocalJournal:
    """Minimal journal double so the tests isolate transport and retry behavior."""

    def __init__(self, path, actor, library=None):
        self.root = path
        self.actor = actor
        self.library_id = library
        self.records = {}

    def set_library_id(self, library):
        self.library_id = library

    def blob(self, digest):
        return self.root / "objects" / f"{digest}.pdf"

    @staticmethod
    def object_refs(change):
        return {op["value"] for op in change["ops"] if op["entity"] == "attachment" and op["field"] == "base"}

    def commits(self):
        return list(self.records.values())

    def ingest(self, change):
        if change["id"] in self.records:
            return False
        if any(parent not in self.records for parent in change["parents"]):
            raise ValueError("Missing parents")
        if any(not self.blob(digest).is_file() for digest in self.object_refs(change)):
            raise ValueError("Missing object")
        self.records[change["id"]] = change
        return True

    def add(self, field, value, *, entity="article", parents=()):
        record = {
            "library": self.library_id, "actor": self.actor,
            "seq": 1 + sum(commit["actor"] == self.actor for commit in self.records.values()),
            "parents": list(parents),
            "ops": [{"entity": entity, "key": "document", "field": field, "value": value}],
        }
        data = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        record["id"] = hashlib.sha256(data).hexdigest()
        self.ingest(record)
        return record["id"]

    def import_pdf(self, content):
        digest = hashlib.sha256(content).hexdigest()
        path = self.blob(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return digest, self.add("base", digest, entity="attachment")


class SyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.dav = DavFolder()
        self.a = LocalJournal(self.path / "a", "10" * 16, _LIBRARY)
        self.b = LocalJournal(self.path / "b", "20" * 16)

    def test_full_join_and_concurrent_changes(self):
        digest, base = self.a.import_pdf(b"a PDF fixture")
        self.assertEqual(self.dav.sync(self.a)["published"], [base])
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 1)
        self.assertEqual(self.b.library_id, _LIBRARY)
        self.assertEqual(self.b.blob(digest).read_bytes(), b"a PDF fixture")
        a = self.a.add("title", "évidence A", parents=[base])
        b = self.b.add("year", "2006", parents=[base])
        self.dav.sync(self.b)
        self.assertEqual(self.dav.sync(self.a)["published"], [a])
        self.dav.sync(self.b)
        self.assertEqual(set(self.a.records), {a, b, base})
        self.assertEqual(self.a.records, self.b.records)
        c = LocalJournal(self.path / "c", "30" * 16)
        self.assertEqual(self.dav.sync(c)["downloaded"], 3)
        self.assertEqual(c.records, self.a.records)
        self.assertEqual(self.dav.sync(c)["downloaded"], 0)

    def test_interrupted_commit_publication_is_retryable(self):
        digest, base = self.a.import_pdf(b"source bytes")
        self.dav.fail_commit_move = True
        with self.assertRaises(SyncError):
            self.dav.sync(self.a)
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 0)
        self.assertIn(base, self.a.records)
        self.dav.lose_commit_response = True
        self.assertEqual(self.dav.sync(self.a)["published"], [base])
        self.assertEqual(self.dav.sync(self.a, verify_commits=[base])["published"], [base])
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 1)
        self.assertEqual(self.b.blob(digest).read_bytes(), b"source bytes")

    def test_corrupted_asset_blocks_dependent_change(self):
        digest, base = self.a.import_pdf(b"original bytes")
        self.dav.sync(self.a)
        path = f"/dav/library/objects/{digest}.pdf"
        self.dav.files[path] = b"corrupted bytes"
        with self.assertRaisesRegex(SyncError, "SHA-256"):
            self.dav.sync(self.b)
        self.assertFalse(self.b.records)
        self.assertFalse(self.b.blob(digest).exists())
        with self.assertRaisesRegex(SyncError, "changed"):
            self.dav.sync(self.a, verify_commits=[base])

    def test_existing_device_restores_missing_remote_pdf_without_a_new_change(self):
        original = b"verified PDF bytes"
        digest, base = self.a.import_pdf(original)
        self.dav.sync(self.a)
        path = f"/dav/library/objects/{digest}.pdf"
        self.dav.files.pop(path)

        self.a.blob(digest).write_bytes(b"incorrect local bytes")
        with self.assertRaises(SyncError):
            self.dav.sync(self.a)
        self.assertNotIn(path, self.dav.files)
        self.assertFalse(any("/staging/" in item for item in self.dav.files))

        self.a.blob(digest).write_bytes(original)
        recovered = self.dav.sync(self.a)
        self.assertEqual(recovered["status"], "ok")
        self.assertEqual(recovered["uploaded"], 0)
        self.assertEqual(recovered["repaired"], 0)
        self.assertEqual(self.dav.files[path], original)
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 1)
        self.assertEqual(self.b.records, self.a.records)
        self.assertEqual(self.b.blob(digest).read_bytes(), original)
        self.assertEqual(len([item for item in self.dav.files if "/commits/" in item]), 1)
        self.assertEqual(self.dav.sync(self.a)["uploaded"], 0)
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 0)
        self.assertEqual(set(self.a.records), {base})

    def test_later_change_waits_for_missing_parent(self):
        base = self.a.add("title", "one")
        child = self.a.add("title", "two", parents=[base])
        self.dav.sync(self.a)
        path = next(path for path in self.dav.files if path.endswith(f"-{base}.json"))
        raw = self.dav.files.pop(path)
        waiting = self.dav.sync(self.b)
        self.assertEqual(waiting["status"], "waiting_for_dependencies")
        self.assertEqual(waiting["waiting"], 1)
        self.assertFalse(self.b.records)
        self.dav.files[path] = raw
        self.assertEqual(self.dav.sync(self.b)["downloaded"], 2)
        self.assertEqual(set(self.b.records), {base, child})

    def test_sqlite_devices_converge_and_resolve_in_either_sync_order(self):
        for exchange_order in ((0, 1, 0), (1, 0, 1)):
            with self.subTest(exchange_order=exchange_order):
                dav = DavFolder()
                root = self.path / str(exchange_order[0])
                devices = [Store(root / label) for label in ("a", "b", "c")]
                for device in devices:
                    self.addCleanup(device.db.close)
                a, b, fresh = devices
                article, attachment = new_id(), new_id()
                source_bytes = b"immutable test source"
                digest = hashlib.sha256(source_bytes).hexdigest()
                a.blob(digest).write_bytes(source_bytes)
                a.commit([
                    operation("article", article, "title", "Baseline title"),
                    operation("article", article, "publication", "Fixture Journal"),
                    operation("attachment", attachment, "article", article),
                    operation("attachment", attachment, "base", digest),
                ])
                dav.sync(a)
                dav.sync(b)
                notes = []
                for device, title in ((a, "Edited on A"), (b, "Edited on B")):
                    note = new_id()
                    notes.append(note)
                    edited = [
                        operation("article", article, "title", title),
                        operation("annotation", note, "data", {
                            "attachment": attachment, "base": digest, "text": title,
                        }),
                    ]
                    if device is b:
                        edited.append(operation("article", article, "year", 2006))
                        edited.append(operation("article", article, "publication_short", "Fix. J."))
                    device.commit(edited)
                for index in exchange_order:
                    dav.sync(devices[index])
                self.assertEqual(a.entity("article", article), b.entity("article", article))
                self.assertEqual(a.entity("article", article)["title"], "Baseline title")
                self.assertEqual(a.entity("article", article)["year"], 2006)
                self.assertEqual(len(a.entity("article", article)["conflicts"]["title"]), 2)
                for device in (a, b):
                    self.assertEqual({note["id"] for note in device.entities("annotation")}, set(notes))
                a.commit([operation("article", article, "title", "Resolved title")])
                for device in (a, b, fresh):
                    dav.sync(device)
                    self.assertEqual(device.entity("article", article)["title"], "Resolved title")
                    self.assertEqual(device.entity("article", article)["publication"], "Fixture Journal")
                    self.assertEqual(device.entity("article", article)["publication_short"], "Fix. J.")
                    self.assertFalse(device.entity("article", article)["conflicts"])
                    self.assertEqual(device.blob(digest).read_bytes(), source_bytes)


@pytest.mark.parametrize("trash_first", [True, False])
@pytest.mark.parametrize("edit", ["metadata", "attachment", "membership", "annotation-add", "annotation", "annotation-delete"])
def test_trash_conflicts_with_offline_paper_activity(tmp_path, trash_first, edit):
    cloud = DavFolder()
    article, attachment, collection, note = (new_id() for _ in range(4))
    member = f"{collection}:{article}"
    source = b"Original PDF"
    new_source = b"Replacement PDF"
    digest, new_digest = (hashlib.sha256(data).hexdigest() for data in (source, new_source))
    original_note = {"attachment": attachment, "base": digest, "text": "Original note"}
    changes = {
        "metadata": operation("article", article, "title", "Edited paper"),
        "attachment": operation("attachment", attachment, "base", new_digest),
        "membership": operation("membership", member, "present", False),
        "annotation-add": operation("annotation", new_id(), "data", dict(original_note, text="Added note")),
        "annotation": operation("annotation", note, "data", dict(original_note, text="Edited note")),
        "annotation-delete": operation("annotation", note, "data", None),
    }
    change = changes[edit]
    fresh_root = tmp_path / "fresh"
    with ExitStack() as cleanup:
        devices = [Store(root) for root in (tmp_path / "first", tmp_path / "second", fresh_root)]
        for device in devices:
            cleanup.callback(device.db.close)
        first, second, fresh = devices
        first.blob(digest).write_bytes(source)
        seed = first.commit([
            operation("article", article, "title", "Original paper"),
            operation("attachment", attachment, "article", article),
            operation("attachment", attachment, "base", digest),
            operation("collection", collection, "name", "Reading"),
            operation("membership", member, "present", True),
            operation("annotation", note, "data", original_note),
        ])
        cloud.sync(first)
        cloud.sync(second)
        trashed = first.commit([operation("article", article, "trashed", True)])
        if edit == "attachment":
            second.blob(new_digest).write_bytes(new_source)
        edited = second.commit([change])
        assert edited["ops"] == [change]
        assert first.entity("article", article)["trashed"] is True
        assert second.entity("article", article)["trashed"] is False

        a, b = (first, second) if trash_first else (second, first)
        for device in (a, b, a, fresh):
            cloud.sync(device)
        expected = first.entity("article", article, include_versions=True)
        assert expected["trashed"] is False
        versions = sorted([trashed["id"], edited["id"]])
        assert expected["field_versions"]["trashed"] == versions
        assert {item["commit"]: item["value"] for item in expected["conflicts"]["trashed"]} == {
            trashed["id"]: True, edited["id"]: False,
        }
        for device in devices:
            assert device.entity("article", article, include_versions=True) == expected
            assert device.history[seed["id"]] == seed
            assert device.history[edited["id"]]["ops"] == [change]
            assert device.entity(change["entity"], change["key"])[change["field"]] == change["value"]
            assert device.blob(digest).read_bytes() == source

        # A later edit from a journal that has already seen the conflict must not resolve it.
        fresh.commit([operation("article", article, "abstract", "Read both versions")])
        assert fresh.entity("article", article, include_versions=True)["field_versions"]["trashed"] == versions
        cloud.sync(fresh)
        cloud.sync(first)
        decision = first.commit([operation("article", article, "trashed", trash_first)])
        for device in (first, second, fresh):
            cloud.sync(device)
        for device in devices:
            record = device.entity("article", article, include_versions=True)
            assert record["trashed"] is trash_first
            assert record["conflicts"] == {}
            assert record["field_versions"]["trashed"] == [decision["id"]]
            assert record["abstract"] == "Read both versions"
            assert device.entity(change["entity"], change["key"])[change["field"]] == change["value"]
    reopened = Store(fresh_root)
    with closing(reopened.db):
        assert reopened.entity("article", article, include_versions=True) == record
        assert reopened.entity("attachment", attachment)["article"] == article
        assert reopened.blob(digest).read_bytes() == source
        if edit == "attachment":
            assert reopened.blob(new_digest).read_bytes() == new_source


@pytest.mark.parametrize("detach_first", [True, False])
@pytest.mark.parametrize("edit", ["replacement", "note-add", "note-edit", "note-delete"])
def test_detach_keeps_agreed_file_during_offline_conflict(tmp_path, detach_first, edit):
    cloud = DavFolder()
    article, attachment, sibling, note = (new_id() for _ in range(4))
    source, replacement, supplement = b"Original PDF", b"Replacement PDF", b"Other attachment"
    digest, new_digest, sibling_digest = (hashlib.sha256(data).hexdigest() for data in (source, replacement, supplement))
    original_note = {"attachment": attachment, "base": digest, "text": "Original note"}
    changes = {
        "replacement": operation("attachment", attachment, "base", new_digest),
        "note-add": operation("annotation", new_id(), "data", dict(original_note, text="Added note")),
        "note-edit": operation("annotation", note, "data", dict(original_note, text="Edited note")),
        "note-delete": operation("annotation", note, "data", None),
    }
    fresh_root = tmp_path / "fresh"
    with ExitStack() as cleanup:
        devices = [Store(root) for root in (tmp_path / "detach", tmp_path / "edit", fresh_root)]
        for device in devices:
            cleanup.callback(device.db.close)
        first, second, fresh = devices
        first.blob(digest).write_bytes(source)
        first.blob(sibling_digest).write_bytes(supplement)
        first.commit([
            operation("article", article, "title", "Original paper"),
            operation("attachment", attachment, "article", article),
            operation("attachment", attachment, "base", digest),
            operation("attachment", sibling, "article", article),
            operation("attachment", sibling, "base", sibling_digest),
            operation("annotation", note, "data", original_note),
        ])
        cloud.sync(first)
        cloud.sync(second)

        detach = operation("attachment", attachment, "base", None)
        detached = first.commit([detach])
        assert first.object_refs(detached) == set()
        assert first.attachment_restore_bases(attachment) == [digest]
        if edit == "replacement":
            second.blob(new_digest).write_bytes(replacement)
        edit_op = changes[edit]
        edited = second.commit([
            edit_op,
            operation("article", article, "abstract", "Independent library edit"),
            operation("attachment", sibling, "name", "Updated supplement"),
        ])

        a, b = (first, second) if detach_first else (second, first)
        for device in (a, b, a, fresh):
            assert cloud.sync(device)["status"] == "ok"
        competing = new_digest if edit == "replacement" else digest
        expected = first.entity("attachment", attachment, include_versions=True)
        assert expected["base"] == digest
        assert expected["field_versions"]["base"] == sorted([detached["id"], edited["id"]])
        assert {variant["commit"]: variant["value"] for variant in expected["conflicts"]["base"]} == {
            detached["id"]: None, edited["id"]: competing,
        }
        for device in devices:
            assert device.entity("attachment", attachment, include_versions=True) == expected
            assert expected in device.entities("attachment", include_versions=True)
            assert device.attachment_restore_bases(attachment) == []
            assert device.entity("article", article)["abstract"] == "Independent library edit"
            assert device.entity("attachment", sibling)["name"] == "Updated supplement"
            assert device.blob(digest).read_bytes() == source
            assert device.history[detached["id"]]["ops"] == [detach]
            if edit != "replacement":
                assert device.entity("annotation", edit_op["key"])["data"] == edit_op["value"]

        decision = first.commit([detach])
        restore_bases = sorted({digest, competing})
        for device in devices:
            assert cloud.sync(device)["status"] == "ok"
            resolved = device.entity("attachment", attachment, include_versions=True)
            assert resolved["base"] is None and not resolved["conflicts"]
            assert resolved["field_versions"]["base"] == [decision["id"]]
            assert device.attachment_restore_bases(attachment) == restore_bases
            assert device.blob(digest).read_bytes() == source
        assert cloud.sync(fresh)["downloaded"] == 0

    reopened = Store(fresh_root)
    with closing(reopened.db):
        assert reopened.attachment_restore_bases(attachment) == restore_bases
        reopened.commit([operation("attachment", attachment, "base", competing)])
        assert reopened.entity("attachment", attachment)["base"] == competing
        assert reopened.attachment_restore_bases(attachment) == []


def test_detach_requires_an_existing_linked_file_and_merges_matching_detaches(tmp_path):
    cloud = DavFolder()
    article, attachment = new_id(), new_id()
    source = b"Attachment to detach"
    digest = hashlib.sha256(source).hexdigest()
    earlier = b"An older attachment revision"
    earlier_digest = hashlib.sha256(earlier).hexdigest()
    with ExitStack() as cleanup:
        devices = [Store(tmp_path / name) for name in ("first", "second", "fresh")]
        for device in devices:
            cleanup.callback(device.db.close)
        first, second, fresh = devices
        first.commit([operation("article", article, "title", "Paper without a file")])
        detach = operation("attachment", attachment, "base", None)
        with pytest.raises(ValueError, match="requires an existing attached file"):
            first.commit([detach])
        assert first.entity("attachment", attachment) is None
        first.blob(earlier_digest).write_bytes(earlier)
        first.commit([
            operation("attachment", attachment, "article", article),
            operation("attachment", attachment, "base", earlier_digest),
        ])
        first.blob(digest).write_bytes(source)
        first.commit([operation("attachment", attachment, "base", digest)])
        cloud.sync(first)
        cloud.sync(second)
        changes = [device.commit([detach])["id"] for device in (first, second)]
        for device in (second, first, second, fresh):
            cloud.sync(device)
        for device in devices:
            entity = device.entity("attachment", attachment, include_versions=True)
            assert entity["base"] is None and not entity["conflicts"]
            assert entity["field_versions"]["base"] == sorted(changes)
            assert device.attachment_restore_bases(attachment) == [digest]
            assert device.blob(earlier_digest).read_bytes() == earlier


def test_trash_leaves_independent_articles_and_unlinked_activity_alone(tmp_path):
    cloud = DavFolder()
    first, second = [Store(tmp_path / name) for name in ("first", "second")]
    with closing(first.db), closing(second.db):
        article, other, missing, attachment = (new_id() for _ in range(4))
        with pytest.raises(ValueError, match="requires an existing article"):
            first.commit([operation("article", missing, "trashed", True)])
        first.commit([
            operation("article", article, "title", "Article to trash"),
            operation("article", other, "title", "Independent article"),
            operation("attachment", attachment, "article", missing),
        ])
        first.commit([operation("article", article, "year", 2026)])
        cloud.sync(first)
        cloud.sync(second)
        decision = first.commit([operation("article", article, "trashed", True)])
        second.commit([
            operation("attachment", attachment, "name", "Unlinked attachment"),
            operation("article", other, "title", "Independent offline edit"),
        ])
        for device in (second, first, second):
            cloud.sync(device)
        for device in (first, second):
            record = device.entity("article", article, include_versions=True)
            assert record["trashed"] is True
            assert record["field_versions"]["trashed"] == [decision["id"]]
            assert record["conflicts"] == {}
            assert device.entity("article", other)["title"] == "Independent offline edit"
            assert device.entity("article", missing) is None


def test_divergent_restores_keep_the_last_agreed_trash_state(tmp_path):
    cloud = DavFolder()
    first, second = [Store(tmp_path / name) for name in ("first", "second")]
    with closing(first.db), closing(second.db):
        article = new_id()
        first.commit([operation("article", article, "title", "Paper in Trash")])
        first.commit([operation("article", article, "trashed", True)])
        cloud.sync(first)
        cloud.sync(second)

        first.commit([operation("article", article, "trashed", False)])
        back_in_trash = first.commit([operation("article", article, "trashed", True)])
        second.commit([operation("article", article, "trashed", False)])
        revised = second.commit([operation("article", article, "title", "Revised paper")])
        for device in (first, second, first):
            cloud.sync(device)

        for device in (first, second):
            record = device.entity("article", article)
            assert record["trashed"] is True
            assert record["title"] == "Revised paper"
            assert {item["commit"]: item["value"] for item in record["conflicts"]["trashed"]} == {
                back_in_trash["id"]: True, revised["id"]: False,
            }


def test_snippets_apply_the_attachment_scope_before_the_ranking_limit(tmp_path):
    store = Store(tmp_path / "index")
    with closing(store.db):
        hidden, visible = (character * 64 for character in "ab")
        store.index(hidden, ["optical " * 20] * 1000, "eng")
        store.index(visible, ["optical analysis " + "other " * 100], "eng")
        assert visible not in store.snippets("optical")
        scoped = store.snippets("optical", digests={visible})
        assert list(scoped) == [visible]
        assert scoped[visible][0]["page"] == 0
        assert "optical analysis" in scoped[visible][0]["text"]
        assert store.snippets("optical", digests=[]) == {}


@pytest.mark.parametrize("remove_first", [True, False])
@pytest.mark.parametrize("edit", ["rename", "filing", "unfiling", "new-child", "reparent"])
def test_collection_removal_conflicts_with_offline_branch_edits(tmp_path, remove_first, edit):
    cloud = DavFolder()
    parent, child, peer, nested, paper, new_paper = (new_id() for _ in range(6))
    member = f"{child}:{paper}"
    changes = {
        "rename": [operation("collection", child, "name", "Renamed child")],
        "filing": [operation("membership", f"{child}:{new_paper}", "present", True)],
        "unfiling": [operation("membership", member, "present", False)],
        "new-child": [operation("collection", nested, "name", "Created offline"),
                      operation("collection", nested, "parent_id", child)],
        "reparent": [operation("collection", child, "parent_id", peer)],
    }
    fresh_root = tmp_path / "fresh"
    with ExitStack() as cleanup:
        devices = [Store(root) for root in (tmp_path / "remove", tmp_path / "edit", fresh_root)]
        for device in devices:
            cleanup.callback(device.db.close)
        first, second, fresh = devices
        initial = first.commit([
            operation("collection", parent, "name", "Branch"),
            operation("collection", child, "name", "Child"),
            operation("collection", child, "parent_id", parent),
            operation("collection", peer, "name", "Other branch"),
            operation("article", paper, "title", "Existing paper"),
            operation("article", new_paper, "title", "Another paper"),
            operation("membership", member, "present", True),
        ])
        assert all(op["field"] != "removed" for op in initial["ops"])
        cloud.sync(first)
        cloud.sync(second)

        removal = operation("collection", parent, "removed", True)
        removed = first.commit([removal])
        changes_on_second = changes[edit] + [operation("article", paper, "abstract", "Independent paper edit")]
        edited = second.commit(changes_on_second)
        assert edited["ops"] == changes_on_second
        a, b = (first, second) if remove_first else (second, first)
        for device in (a, b, a, fresh):
            assert cloud.sync(device)["status"] == "ok"

        expected = first.entity("collection", parent, include_versions=True)
        assert expected["removed"] is False
        assert expected["field_versions"]["removed"] == sorted([removed["id"], edited["id"]])
        assert {variant["commit"]: variant["value"] for variant in expected["conflicts"]["removed"]} == {
            removed["id"]: True, edited["id"]: False,
        }
        for device in devices:
            assert device.entity("collection", parent, include_versions=True) == expected
            assert device.entity("article", paper)["abstract"] == "Independent paper edit"
            assert not device.entity("article", paper)["trashed"]
            assert not device.entity("collection", peer)["conflicts"]
            assert device.entity("membership", member)["present"] is (edit != "unfiling")
            for change in changes[edit]:
                assert device.entity(change["entity"], change["key"])[change["field"]] == change["value"]

        resolution = first.commit([removal])
        for device in devices:
            assert cloud.sync(device)["status"] == "ok"
            resolved = device.entity("collection", parent, include_versions=True)
            assert resolved["removed"] is True and not resolved["conflicts"]
            assert resolved["field_versions"]["removed"] == [resolution["id"]]
        assert cloud.sync(fresh)["downloaded"] == 0

    reopened = Store(fresh_root)
    with closing(reopened.db):
        assert reopened.entity("collection", parent, include_versions=True) == resolved
        reopened.commit([operation("collection", parent, "removed", False)])
        assert reopened.entity("collection", parent)["removed"] is False
        assert reopened.entity("collection", child)["parent_id"] == (peer if edit == "reparent" else parent)
        assert reopened.entity("membership", member)["present"] is (edit != "unfiling")


def test_collection_removal_merges_unrelated_edits_and_cannot_be_implicitly_restored(tmp_path):
    cloud = DavFolder()
    parent, child, peer, paper = (new_id() for _ in range(4))
    first, second = [Store(tmp_path / name) for name in ("first", "second")]
    with closing(first.db), closing(second.db):
        removal = operation("collection", parent, "removed", True)
        with pytest.raises(ValueError, match="requires an existing collection"):
            first.commit([removal])
        member = operation("membership", f"{child}:{paper}", "present", True)
        first.commit([
            operation("collection", parent, "name", "Parent"),
            operation("collection", child, "name", "Child"),
            operation("collection", child, "parent_id", parent),
            operation("collection", peer, "name", "Other branch"),
            operation("article", paper, "title", "Paper"),
            member,
        ])
        cloud.sync(first)
        cloud.sync(second)
        removed = first.commit([removal])
        second.commit([
            member,
            operation("collection", peer, "name", "Independent rename"),
            operation("article", paper, "title", "Independent title"),
        ])
        for device in (second, first, second):
            cloud.sync(device)
        second.commit([operation("collection", child, "name", "Edited after observing removal")])
        for device in (second, first):
            cloud.sync(device)
            record = device.entity("collection", parent, include_versions=True)
            assert record["removed"] is True and not record["conflicts"]
            assert record["field_versions"]["removed"] == [removed["id"]]
            assert device.entity("collection", child)["parent_id"] == parent
            assert device.entity("collection", peer)["name"] == "Independent rename"
            assert device.entity("membership", member["key"])["present"] is True
            assert device.entity("article", paper)["title"] == "Independent title"


if __name__ == "__main__":
    unittest.main()

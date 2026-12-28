import hashlib
import json
from contextlib import closing

import httpx
import pytest

from paper_library.store import Store, canonical, commit_id, new_id, operation
from paper_library.sync import SyncError, fetch_attachment
from test_sync import DavFolder, _URL


class TrackingFolder(DavFolder):
    def __init__(self):
        super().__init__()
        self.requests = []

    def request(self, request):
        self.requests.append((request.method, request.url.path))
        return super().request(request)

    def object_reads(self):
        return [path for method, path in self.requests if method == "GET" and "/objects/" in path]

    def fetch(self, store, digest, **options):
        return fetch_attachment(store, _URL, "user", "fixture", digest,
                                transport=httpx.MockTransport(self.request), **options)


def object_url(digest):
    return f"/dav/library/objects/{digest}.pdf"


def add_file(store, data):
    article, attachment = new_id(), new_id()
    digest = hashlib.sha256(data).hexdigest()
    store.blob(digest).write_bytes(data)
    store.commit([
        operation("article", article, "title", "An optical example"),
        operation("attachment", attachment, "article", article),
        operation("attachment", attachment, "base", digest),
    ])
    return article, attachment, digest


@pytest.fixture
def library(tmp_path):
    cloud = TrackingFolder()
    sender = Store(tmp_path / "source")
    client = Store(tmp_path / "on-demand")
    with closing(sender.db), closing(client.db):
        article, attachment, digest = add_file(sender, b"paper bytes")
        sender.commit([operation("annotation", new_id(), "data", {
            "attachment": attachment, "base": digest, "text": "From source",
        })])
        cloud.sync(sender)
        cloud.requests.clear()
        client.set_settings({"mirror_documents": False})
        yield cloud, sender, client, article, attachment, digest


def test_join_repeat_and_bidirectional_edits_leave_document_on_server(library):
    cloud, sender, client, article, attachment, digest = library
    assert cloud.sync(client)["downloaded"] == 2
    assert client.commits() == sender.commits()
    assert client.deferred_objects() == {digest}
    client.commit([
        operation("article", article, "title", "Edited offline"),
        operation("annotation", new_id(), "data", {
            "attachment": attachment, "base": digest, "text": "From client",
        }),
    ])
    assert cloud.sync(client)["uploaded"] == 1
    assert cloud.sync(sender)["downloaded"] == 1
    assert client.commits() == sender.commits()
    assert cloud.sync(client)["repaired"] == 0
    assert not cloud.object_reads()
    assert not client.blob(digest).exists()
    assert not sender.deferred_objects()


def test_unpublished_local_files_still_upload_and_matching_local_import_clears_deferral(library):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    with pytest.raises(ValueError, match="has not arrived"):
        client.commit([operation("attachment", new_id(), "base", "a" * 64)])
    _, _, local = add_file(client, b"added on demand")
    assert cloud.sync(client)["uploaded"] == 1
    assert cloud.files[object_url(local)] == b"added on demand"
    assert object_url(digest) not in cloud.object_reads()
    assert client.deferred_objects() == {digest}
    add_file(client, b"paper bytes")
    assert not client.deferred_objects()
    assert cloud.sync(client)["uploaded"] == 1
    assert client.blob(digest).read_bytes() == b"paper bytes"


def test_republishing_lost_history_never_downloads_an_intentionally_skipped_file(library):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    history = {path: cloud.files.pop(path) for path in list(cloud.files) if "/commits/" in path}
    assert cloud.sync(client)["uploaded"] == len(history)
    assert all(cloud.files[path] == body for path, body in history.items())
    assert not cloud.object_reads()
    assert client.is_deferred(digest)
    assert not client.blob(digest).exists()


def test_on_demand_mode_still_blocks_invalid_object_publication(library):
    cloud, _, client, _, _, _ = library
    cloud.sync(client)
    _, _, local = add_file(client, b"local")
    client.blob(local).write_bytes(b"damaged")
    with pytest.raises(SyncError, match="SHA-256"):
        cloud.sync(client)
    assert object_url(local) not in cloud.files
    assert not any("/staging/" in path for path in cloud.files)
    assert len([path for path in cloud.files if "/commits/" in path]) == 2


def test_reenabling_mirror_after_restart_fills_only_missing_objects_without_repair(library):
    cloud, sender, client, _, _, digest = library
    _, _, other = add_file(sender, b"second paper")
    cloud.sync(sender)
    cloud.sync(client)
    assert cloud.fetch(client, other)
    cloud.requests.clear()
    client.db.close()
    reopened = Store(client.root)
    with closing(reopened.db):
        assert reopened.deferred_objects() == {digest}
        assert reopened.is_deferred(digest) and not reopened.is_deferred(other)
        assert cloud.sync(reopened)["downloaded"] == 0
        assert not cloud.object_reads()
        reopened.set_settings({"mirror_documents": True})
        repaired = []
        result = cloud.sync(reopened, before_repair=repaired.append)
        assert result["fetched"] == 1
        assert result["downloaded"] == result["repaired"] == 0
        assert not repaired and not reopened.deferred_objects()
        assert not reopened.is_deferred(digest)
        assert reopened.blob(digest).read_bytes() == b"paper bytes"
        assert reopened.blob(other).read_bytes() == b"second paper"
        assert reopened.download_revision == 1
        assert cloud.sync(reopened)["fetched"] == 0
        assert cloud.object_reads() == [object_url(digest)]


def test_interrupted_backfill_keeps_verified_files_and_reconciles_after_restart(library):
    cloud, sender, client, _, _, digest = library
    _, _, other = add_file(sender, b"other paper")
    cloud.sync(sender)
    cloud.sync(client)
    client.set_settings({"mirror_documents": True})
    ready, damaged = sorted([digest, other])
    correct = cloud.files[object_url(damaged)]
    cloud.files[object_url(damaged)] = b"bad transfer"
    with pytest.raises(SyncError, match="SHA-256"):
        cloud.sync(client)
    assert client.blob(ready).read_bytes() == cloud.files[object_url(ready)]
    assert client.deferred_objects() == {damaged}
    assert not client.blob(damaged).exists()
    assert client.download_revision == 1
    client.db.close()

    reopened = Store(client.root)
    with closing(reopened.db):
        assert not reopened.is_deferred(ready)
        # A successful metadata-only retry must still trigger reconciliation of
        # the file already installed, without fetching either file again.
        reopened.set_settings({"mirror_documents": False})
        cloud.requests.clear()
        assert cloud.sync(reopened)["fetched"] == 1
        assert cloud.sync(reopened)["fetched"] == 0
        assert not cloud.object_reads()
        reopened.set_settings({"mirror_documents": True})
        cloud.files[object_url(damaged)] = correct
        assert cloud.sync(reopened)["fetched"] == 1
        assert cloud.object_reads() == [object_url(damaged)]
        assert not reopened.deferred_objects()


@pytest.mark.parametrize("backfill", [False, True])
def test_mirror_can_be_disabled_during_a_join_or_backfill(library, monkeypatch, backfill):
    cloud, sender, client, _, _, digest = library
    _, _, other = add_file(sender, b"other paper")
    cloud.sync(sender)
    if backfill:
        cloud.sync(client)
    client.set_settings({"mirror_documents": True})
    cloud.requests.clear()
    request = cloud.request

    def switch_after_one_get(req):
        response = request(req)
        if req.method == "GET" and "/objects/" in req.url.path:
            client.set_settings({"mirror_documents": False})
        return response

    monkeypatch.setattr(cloud, "request", switch_after_one_get)
    assert cloud.sync(client)["status"] == "ok"
    assert client.commits() == sender.commits()
    assert len(cloud.object_reads()) == 1
    installed = {key for key in (digest, other) if client.blob(key).is_file()}
    assert len(installed) == 1
    assert client.deferred_objects() == {digest, other} - installed
    assert cloud.sync(client)["fetched"] == 0
    assert len(cloud.object_reads()) == 1


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("missing", [True, False])
def test_missing_or_directory_object_is_rejected_without_fetching(library, repeat, missing):
    cloud, _, client, _, _, digest = library
    if repeat:
        cloud.sync(client)
    del cloud.files[object_url(digest)]
    if not missing:
        cloud.folders.add(object_url(digest))
    with pytest.raises(SyncError, match="missing|folder occupies"):
        cloud.sync(client)
    assert not cloud.object_reads()
    assert bool(client.commits()) == repeat
    assert client.deferred_objects() == ({digest} if repeat else set())


def test_malformed_digest_cannot_be_deferred_or_fetched(library):
    cloud, _, client, _, _, _ = library
    key = next(k for k in cloud.files if "/commits/" in k and "00000000000000000001-" in k)
    change = json.loads(cloud.files.pop(key))
    original = change.pop("id")
    change["ops"][-1]["value"] = "../invalid"
    change["id"] = commit_id(change)
    cloud.files[key.replace(original, change["id"])] = canonical(change)
    with pytest.raises(SyncError, match="invalid digest"):
        cloud.sync(client)
    with pytest.raises(SyncError, match="invalid digest"):
        cloud.fetch(client, "../invalid")
    assert not cloud.object_reads()
    assert not client.commits() and not client.deferred_objects()


def test_fetch_is_read_only_verified_and_does_not_queue_initial_ocr(library):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    repairs = []
    cloud.requests.clear()
    assert cloud.fetch(client, digest, before_repair=repairs.append)
    assert cloud.requests == [("GET", "/dav/library/library.json"), ("GET", object_url(digest))]
    assert client.blob(digest).read_bytes() == b"paper bytes"
    assert not repairs and not client.deferred_objects()
    assert not cloud.fetch(client, digest, before_repair=repairs.append)
    assert client.download_revision == 1 and not repairs
    assert cloud.object_reads() == [object_url(digest)]
    client.blob(digest).write_bytes(b"damaged")
    assert cloud.fetch(client, digest, before_repair=repairs.append)
    assert repairs == [digest]
    assert client.blob(digest).read_bytes() == b"paper bytes"


@pytest.mark.parametrize("descriptor", [None, {"format": 1, "library": "b" * 32}, {"format": 999}])
def test_fetch_refuses_missing_invalid_or_different_library(library, descriptor):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    original = client.library_id
    key = "/dav/library/library.json"
    if descriptor is None:
        del cloud.files[key]
    else:
        cloud.files[key] = canonical(descriptor)
    cloud.requests.clear()
    with pytest.raises(SyncError):
        cloud.fetch(client, digest)
    assert cloud.requests == [("GET", key)]
    assert client.library_id == original
    assert not client.blob(digest).exists()
    assert client.deferred_objects() == {digest}


def test_corrupt_fetch_never_installs_or_leaves_partial_data(library):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    path = client.blob(digest)
    cloud.files[object_url(digest)] = b"wrong bytes"
    repairs = []
    with pytest.raises(SyncError, match="SHA-256"):
        cloud.fetch(client, digest, before_repair=repairs.append)
    assert not path.exists()
    assert not list(path.parent.glob("*.part"))
    assert client.deferred_objects() == {digest} and not repairs
    assert client.download_revision == 0


def test_failed_replacement_preserves_existing_bytes_and_can_retry(library, monkeypatch):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    path = client.blob(digest)
    path.write_bytes(b"damaged local copy")

    def fail_replace(stage, target):
        assert target == path and stage.read_bytes() == b"paper bytes"
        raise OSError("in use")

    with monkeypatch.context() as patch:
        patch.setattr("paper_library.sync.os.replace", fail_replace)
        with pytest.raises(SyncError, match="local sync file"):
            cloud.fetch(client, digest)
    assert path.read_bytes() == b"damaged local copy"
    assert not list(path.parent.glob("*.part"))
    assert client.is_deferred(digest)
    assert cloud.fetch(client, digest)
    assert path.read_bytes() == b"paper bytes" and not client.is_deferred(digest)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_sync_repairs_a_previously_downloaded_copy_even_with_mirroring_disabled(library, damage):
    cloud, _, client, _, _, digest = library
    cloud.sync(client)
    cloud.fetch(client, digest)
    target = client.blob(digest)
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(b"wrong")
    repaired = []
    assert cloud.sync(client, before_repair=repaired.append)["repaired"] == 1
    assert repaired == [digest]
    assert target.read_bytes() == b"paper bytes"

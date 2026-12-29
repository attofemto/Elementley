"""Streaming joins must advance without losing causal order or downloading the PDF archive."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import logging
from threading import Event, Lock
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from paper_library import api, sync, sync_progress
from paper_library.store import Store, canonical, commit_id, new_id, operation
from paper_library.sync_progress import SyncProgress
from test_sync import DavFolder, _URL
from test_sync_on_demand import TrackingFolder, add_file


def test_progress_durations_include_active_phase_and_freeze_on_failure(monkeypatch, caplog):
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(sync_progress, "time", clock)
    caplog.set_level(logging.INFO, "uvicorn.error")
    now = 0
    progress = SyncProgress()
    now = 1
    progress.update("scanning")
    now = 2
    progress.update("downloading", remote=302, missing=300)
    now = 7
    progress.update("ingesting", downloaded=1)
    now = 8
    progress.update("downloading", ingested=1)
    now = 78
    slow = progress.snapshot()
    assert slow["phase_seconds"] == slow["idle_seconds"] == 70
    assert slow["timings"] == {"connecting": 1, "scanning": 1, "downloading": 75, "ingesting": 1}
    progress.update("error")
    now = 100
    done = progress.snapshot()
    assert done["elapsed_seconds"] == 78 and done["ended_during"] == "downloading"
    assert "'missing': 300" in caplog.text and "'ingested': 1" in caplog.text


def test_live_status_and_catalog_advance_before_the_last_download(tmp_path, monkeypatch, caplog):
    cloud = DavFolder()
    source = Store(tmp_path / "source")
    with closing(source.db):
        for i in range(12):
            source.commit([operation("article", new_id(), "title", f"Paper {i}")])
        cloud.sync(source)

    real_request = cloud.request
    full, applied, release = Event(), Event(), Event()
    lock = Lock()
    active = peak = 0

    def request(req):
        nonlocal active, peak
        if req.method == "GET" and "/commits/" in req.url.path:
            sequence = int(req.url.path.split("/")[-1][:20])
            with lock:
                active += 1
                peak = max(active, peak)
                if active == sync._DOWNLOAD_WORKERS:
                    full.set()
            try:
                if sequence > 4:
                    assert release.wait(10)
            finally:
                with lock:
                    active -= 1
        return real_request(req)

    class ObservedProgress(SyncProgress):
        def update(self, phase=None, **counts):
            super().update(phase, **counts)
            if counts.get("ingested") == 4:
                applied.set()

    caplog.set_level(logging.INFO, "uvicorn.error")
    monkeypatch.setattr(api, "SyncProgress", ObservedProgress)
    monkeypatch.setattr(cloud, "request", request)
    monkeypatch.setattr(api, "synchronize", lambda store, *_, **kw: cloud.sync(store, **kw))
    monkeypatch.setattr(api.keyring, "get_password", lambda *_: "test-secret")
    app = api.create_app(tmp_path / "receiver", run_worker=False)
    store = app.state.library.store
    store.set_settings({"webdav_url": _URL, "webdav_username": "test-name", "mirror_documents": False})
    with closing(store.db), TestClient(app, headers={"X-Paper-Library": "1"}) as client, ThreadPoolExecutor(1) as pool:
        assert client.get("/api/v1/status").json()["sync_progress"] is None
        ongoing = pool.submit(client.post, "/api/v1/sync")
        try:
            assert full.wait(10) and applied.wait(10)
            data = client.get("/api/v1/library").raise_for_status().json()
            assert len(data["articles"]) == 4
            status = data["status"]
            assert status["sync_state"] == "syncing" and status["last_sync"] is None
            live = status["sync_progress"]
            assert live["phase"] == "downloading" and live["downloaded"] == live["ingested"] == 4
            assert live["remote"] == live["missing"] == 12
            assert client.post("/api/v1/sync").json() == {"status": "syncing"}
        finally:
            release.set()
        assert ongoing.result(10).raise_for_status().json()["downloaded"] == 12
        assert peak == sync._DOWNLOAD_WORKERS
        done = client.get("/api/v1/status").json()["sync_progress"]
        assert done["ingested"] == done["downloaded"] == 12
        assert done["phase"] == "complete" and "refreshing" in done["timings"]
        assert done["elapsed_seconds"] >= done["timings"]["downloading"]
        assert "'ingested': 12" in caplog.text
        assert all(text not in caplog.text for text in ("test-secret", "test-name", _URL, "Paper 0"))


@pytest.mark.parametrize("damage", ["timeout", "wrong_hash", "invalid_field"])
def test_failed_transfer_reopens_at_the_durable_prefix(tmp_path, monkeypatch, damage):
    cloud = TrackingFolder()
    source, receiver = Store(tmp_path / "source"), Store(tmp_path / "target")
    with closing(source.db), closing(receiver.db):
        _, _, digest = add_file(source, b"stored PDF")
        for i in range(7):
            source.commit([operation("article", new_id(), "title", str(i))])
        cloud.sync(source)
        cloud.requests.clear()
        receiver.set_settings({"mirror_documents": False})
        key = next(k for k in cloud.files if "/commits/" in k and "/00000000000000000005-" in k)
        data = cloud.files.pop(key)
        change = source.commits()[4]
        if damage == "wrong_hash":
            cloud.files[key] = data + b" "
        elif damage == "invalid_field":
            body = {k: v for k, v in change.items() if k != "id"}
            body["ops"] = [operation("article", new_id(), "invalid", "test")]
            bad = commit_id(body)
            cloud.files[key.replace(change["id"], bad)] = canonical(dict(body, id=bad))
        else:
            cloud.files[key] = data
            original = cloud.request

            def intercept(req):
                if req.url.path == key:
                    raise httpx.ReadTimeout("interrupted", request=req)
                return original(req)

            monkeypatch.setattr(cloud, "request", intercept)
        progress = SyncProgress()
        with pytest.raises(sync.SyncError):
            cloud.sync(receiver, progress=progress)
        assert progress.snapshot()["ingested"] == 4
        assert receiver.commits() == source.commits()[:4]
        assert receiver.deferred_objects() == {digest} and not cloud.object_reads()
        if damage == "invalid_field":
            del cloud.files[key.replace(change["id"], bad)]
        if damage == "timeout":
            monkeypatch.setattr(cloud, "request", original)
        cloud.files[key] = data
        expected = source.commits()

    cloud.requests.clear()
    reopened = Store(receiver.root)
    with closing(reopened.db):
        progress = SyncProgress()
        result = cloud.sync(reopened, progress=progress)
        assert result["status"] == "ok" and result["downloaded"] == 4
        assert progress.snapshot()["missing"] == 4
        gets = [path for method, path in cloud.requests if method == "GET" and "/commits/" in path]
        assert len(gets) == 4 and all(any(c["id"] in path for c in expected[4:]) for path in gets)
        assert reopened.commits() == expected and not cloud.object_reads()
        assert cloud.fetch(reopened, digest) and len(cloud.object_reads()) == 1
        assert reopened.blob(digest).read_bytes() == b"stored PDF"


def test_merge_waits_for_both_parents_even_if_it_arrives_first():
    merge = dict(id="merge", actor="a", seq=1, parents=["left", "right"])
    child = dict(id="child", actor="a", seq=2, parents=["merge"])
    left = dict(id="left", actor="b", seq=1, parents=[])
    right = dict(id="right", actor="c", seq=1, parents=[])
    assert list(sync._ready([merge, child, left, right], set())) == [left, right, merge, child]
    assert list(sync._ready([merge, child, left], set())) == [left]

r"""Exercise the installed Elementley backend against a synthetic loopback WebDAV library.

From the repo root, use the installed interpreter (adjust the folder for a custom install):
    & "$env:LOCALAPPDATA\Programs\Elementley\runtime\python.exe" -I -B tests\verify_installed_sync.py

Creates temporary source and recipient profiles. Never runs msiexec, opens the
normal library, reads Windows credentials, or contacts a configured server.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import posixpath
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import tomllib
from unittest.mock import patch


PROJECT = Path(__file__).resolve().parents[1]
INSTALLED = Path(sys.executable).resolve().parents[1]
PAPERS = 1024
API = "/api/v1"


@contextmanager
def remote_library(root):
    # Reuse the Android test library and PDF files. Import the installed
    # package first, since the fixture also works as a standalone dev script.
    from paper_library.store import Store
    with patch.object(sys, "path", [*sys.path, str(PROJECT)]):
        from android.tests import serve_library as fixture

    class Dav(fixture.Fixture):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def do_MKCOL(self):
            if self.authorized():
                # All folders already exist. The desktop client verifies via PROPFIND.
                self.reply(405 if self.path.rstrip("/") in self.server.folders else 403, "text/plain", b"")

        def do_GET(self):
            if "/objects/" in self.path:
                self.server.objects.append(self.path)
            if "/commits/" in self.path:
                self.server.changes.append(self.path)
                if len(self.server.changes) >= 300 and not self.server.resume.is_set():
                    self.server.paused.set()
                    if not self.server.resume.wait(30):
                        return self.send_error(504)
            super().do_GET()

        do_HEAD = do_GET

    source = Store(root)
    with closing(source.db), ThreadingHTTPServer(("127.0.0.1", 0), Dav) as dav:
        fixture.populate(source, papers=PAPERS, batch_size=1)
        dav.files = fixture.library_files(source)
        dav.folders = {fixture.ROOT, f"{fixture.ROOT}/staging", f"{fixture.ROOT}/commits",
                       *(posixpath.dirname(path) for path in dav.files)}
        dav.store = source
        dav.delay = 0.002
        dav.changes, dav.objects = [], []
        dav.paused, dav.resume = Event(), Event()
        worker = Thread(target=dav.serve_forever)
        worker.start()
        try:
            yield dav
        finally:
            dav.resume.set()
            dav.shutdown()
            worker.join()


@contextmanager
def backend(profile, version):
    import httpx
    import uvicorn
    from paper_library.api import create_app

    app = create_app(profile, run_worker=False)
    store = app.state.library.store
    with closing(store.db), socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert port != 8765
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}{API}/", trust_env=False,
                              headers={"X-Paper-Library": "1"}, timeout=120) as client:
                deadline = time.monotonic() + 30
                while not server.started and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(.01)
                assert server.started and thread.is_alive()
                health = client.get("health").raise_for_status().json()
                assert health["backend_version"] == version and Path(health["data_root"]) == profile
                yield app, client
        finally:
            server.should_exit = True
            thread.join(30)
            assert not thread.is_alive()


def progress(client):
    status = client.get("status", timeout=10).raise_for_status().json()
    detail = status["sync_progress"]
    assert isinstance(detail["timings"], dict)
    assert all(value >= 0 for value in detail["timings"].values())
    for name in ("remote", "missing", "downloaded", "ingested", "uploaded",
                 "elapsed_seconds", "phase_seconds", "idle_seconds"):
        assert detail[name] >= 0, (name, detail)
    assert detail["ingested"] <= detail["downloaded"] <= detail["missing"] <= detail["remote"]
    assert detail["checked"] <= detail["files"]
    assert abs(sum(detail["timings"].values()) - detail["elapsed_seconds"]) < .02
    assert detail["uploaded"] == 0
    return status["sync_state"], detail


def interrupt(profile, version, dav, total):
    with backend(profile, version) as (app, client), ThreadPoolExecutor(1) as pool:
        assert client.get("status").raise_for_status().json()["sync_progress"] is None
        settings = client.patch("settings", json={"mirror_documents": False}).raise_for_status().json()
        assert settings["mirror_documents"] is False
        # The public settings form enforces HTTPS. Only the test store is seeded
        # directly with a loopback HTTP address, which the sync engine supports.
        library = app.state.library
        library.save_settings({"webdav_url": f"http://127.0.0.1:{dav.server_port}/s/demo",
                               "webdav_username": "anonymous"})
        result = pool.submit(client.post, "sync")
        try:
            assert dav.paused.wait(30), result.result().text if result.done() else "Sync never reached the pause"
            state, active = progress(client)
            assert state == "syncing" and active["phase"] in ("downloading", "ingesting"), active
            assert active["remote"] == active["missing"] == total
            assert 0 < active["ingested"] < total
            app.state.stop_workers.set()
        finally:
            dav.resume.set()
        assert result.result(timeout=30).status_code == 502
        _, stopped = progress(client)
        assert stopped["phase"] == "interrupted", stopped
        accepted = set(library.store.history)
        assert len(accepted) == stopped["ingested"] and 0 < len(accepted) < total
        assert not dav.objects
        print(f"Stopped with {len(accepted)}/{total} committed changes. No attachment requests.")
        return accepted


def resume(profile, version, dav, accepted):
    expected = set(dav.store.history)
    missing = expected - accepted
    dav.changes.clear()
    with backend(profile, version) as (app, client):
        assert client.get("settings").raise_for_status().json()["mirror_documents"] is False
        result = client.post("sync").raise_for_status().json()
        assert result["status"] == "ok" and result["downloaded"] == len(missing), result
        state, finished = progress(client)
        assert state == "ok" and finished["phase"] == "complete", finished
        assert finished["remote"] == len(expected)
        assert finished["checked"] == finished["files"] == 3
        assert finished["ingested"] == finished["downloaded"] == finished["missing"] == len(missing)
        assert len(dav.changes) == len(missing)
        assert {path.rsplit("-", 1)[1].removesuffix(".json") for path in dav.changes} == missing
        assert set(app.state.library.store.history) == expected
        print(f"Restart fetched only the remaining {len(missing)} changes. Timings:", finished["timings"])

        articles = client.get("library").raise_for_status().json()["articles"]
        assert len(articles) == PAPERS
        attachments = [file for paper in articles for file in paper["attachments"]]
        assert len(attachments) == 3 and not any(file["available_offline"] for file in attachments)
        assert not dav.objects and not any((profile / "objects").iterdir())

        record = next(file for file in attachments if file["name"] == "Spectrometer.pdf")
        url = f'attachments/{record["id"]}/pdf'
        pdf = client.get(url).raise_for_status().content
        assert pdf.startswith(b"%PDF-") and hashlib.sha256(pdf).hexdigest() == record["base"]
        assert client.get(url).raise_for_status().content == pdf
        assert len(dav.objects) == 1 and dav.objects[0].endswith(f'/{record["base"]}.pdf')
        assert len(app.state.library.store.deferred_objects()) == len(attachments) - 1
        print(f"All {PAPERS} papers visible without downloading files. Opening a PDF twice fetched one object.")


def main():
    if not sys.flags.isolated or not __debug__ or not sys.dont_write_bytecode:
        raise SystemExit("Use the installed runtime/python.exe with -I -B and assertions enabled.")
    if not (INSTALLED / "paper_library/api.py").is_file() or not (INSTALLED / "Elementley.exe").is_file():
        raise SystemExit("Run this script with the installed Elementley runtime.")
    sys.path.insert(0, str(INSTALLED))
    from paper_library import api

    version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert Path(api.__file__).resolve().is_relative_to(INSTALLED)
    with TemporaryDirectory(prefix="elementley-installed-sync-") as directory:
        folder = Path(directory).resolve()
        profile = folder / "Temporary library"
        with (
            patch.dict(os.environ, PAPER_LIBRARY_HOME=str(profile), NO_PROXY="*", no_proxy="*"),
            patch.object(api.keyring, "get_password", return_value="test"),
            patch.object(api.keyring, "set_password", side_effect=AssertionError),
            remote_library(folder / "Synthetic source") as dav,
        ):
            total = len(dav.store.history)
            assert total > 1000
            print(f"Testing installed Elementley {version} against {total} synthetic changes.")
            accepted = interrupt(profile, version, dav, total)
            resume(profile, version, dav, accepted)


if __name__ == "__main__":
    main()

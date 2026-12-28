import os
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from paper_library import __main__ as backend
from paper_library.library import Library
from paper_library.sync import SyncError
from test_reader_find import pdf_fixture
from test_sync_on_demand import TrackingFolder


def test_stop_during_sync_finishes_current_file_then_resumes(tmp_path):
    stop = Event()

    class StopDuringDownload(TrackingFolder):
        def request(self, request):
            if request.method == "GET" and "/objects/" in request.url.path:
                stop.set()
            return super().request(request)

    dav = StopDuringDownload()
    sender = Library(tmp_path / "source")
    receiver = Library(tmp_path / "local")
    with closing(sender.store.db), closing(receiver.store.db):
        for name in ("left", "right"):
            source = tmp_path / (name + ".pdf")
            source.write_bytes(pdf_fixture(name))
            sender.import_pdf(source, source.name)
        dav.sync(sender.store)
        stop.clear()
        dav.requests.clear()
        with pytest.raises(SyncError, match="resume"):
            dav.sync(receiver.store, stop=stop)
        assert len(dav.object_reads()) == 1
        assert len(receiver.store.commits()) == 1
        assert not list((receiver.store.root / "objects").glob("*.part"))
        assert receiver.reconcile(defer_indexes=True, stop=stop) == []
        assert not list((receiver.store.root / "Papers").rglob("*.pdf"))
        assert dav.sync(receiver.store)["status"] == "ok"
        receiver.reconcile()
        assert len(dav.object_reads()) == 2
        assert len(list((receiver.store.root / "Papers").rglob("*.pdf"))) == 2


def test_non_windows_keeps_uvicorn_signal_handling(monkeypatch):
    monkeypatch.setattr(backend, "sys", SimpleNamespace(platform="linux"))
    with backend._stop_event() as check:
        assert check is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MSI stop event")
def test_installer_event_stops_an_isolated_backend_and_drains_lifespan(tmp_path):
    project = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PAPER_LIBRARY_HOME=str(tmp_path), PYTHONPATH=str(project))
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--isolated-backend"], cwd=tmp_path, env=env,
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert (tmp_path / "shutdown-complete").is_file()


def _isolated_backend():
    """Only signal the test process's own event, on a loopback port chosen by the OS."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.OpenEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.SetEvent.restype = kernel.CloseHandle.restype = wintypes.BOOL
    event = rf"Local\Elementley.Stop.{os.getpid()}"
    home = Path(os.environ["PAPER_LIBRARY_HOME"])
    if home.resolve() != Path.cwd() or any(home.iterdir()):
        raise RuntimeError("The shutdown test requires an empty temporary working directory.")
    app = backend.create_app(home, run_worker=False)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def signal_and_drain(instance):
        async with lifespan(instance):
            handle = kernel.OpenEventW(0x0002, False, event)  # EVENT_MODIFY_STATE
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not kernel.SetEvent(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                kernel.CloseHandle(handle)
            yield
        (home / "shutdown-complete").touch()

    app.router.lifespan_context = signal_and_drain
    backend._run_server(app, port=0)
    assert not kernel.OpenEventW(0x0002, False, event), "The backend leaked its event handle"


if __name__ == "__main__" and sys.argv[1:] == ["--isolated-backend"]:
    _isolated_backend()

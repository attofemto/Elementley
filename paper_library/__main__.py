"""Start the Windows-local browser service."""

import argparse
import logging
import os
import sys
import threading
import webbrowser
from contextlib import contextmanager

import uvicorn

from .api import create_app


@contextmanager
def _stop_event():
    """Expose an installer stop request only to this Windows session and process."""
    if sys.platform != "win32":
        yield None
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL

    name = rf"Local\Elementley.Stop.{os.getpid()}"
    ctypes.set_last_error(0)
    handle = kernel.CreateEventW(None, True, False, name)
    error = ctypes.get_last_error()
    try:
        # Do not adopt a stale signalled event left open across PID reuse.
        if not handle or error == 183:  # ERROR_ALREADY_EXISTS
            logging.getLogger("uvicorn.error").warning("Installer stop event unavailable (Windows error %d)", error)
            yield None
        else:
            yield lambda: kernel.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _run_server(app, *, port=8765):
    with _stop_event() as stop_requested:
        # Uvicorn runs this callback on its own event loop once a second. Its
        # normal shutdown then drains requests and exits the application lifespan.
        async def check_stop():
            if stop_requested():
                app.state.stop_workers.set()
                server.should_exit = True

        config = uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False,
                                callback_notify=check_stop if stop_requested else None, timeout_notify=0)
        server = uvicorn.Server(config)
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        if not server.started:
            raise SystemExit(3)  # Match uvicorn.run's startup failure status.


def main():
    parser = argparse.ArgumentParser(description="Start Elementley")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    args = parser.parse_args()
    if not args.no_browser:
        timer = threading.Timer(1, webbrowser.open, args=("http://127.0.0.1:8765",))
        timer.daemon = True
        timer.start()
    _run_server(create_app())


if __name__ == "__main__":
    main()

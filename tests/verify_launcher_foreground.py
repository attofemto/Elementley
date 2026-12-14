"""Verify native window reuse and foreground handoff on Windows.

Run with --setup-only to check isolation and reuse with a same-title decoy on a private desktop.
Run with --auto-foreground to launch once the starter naturally holds focus, or click Verify foreground.
The probe builds a temporary copy of the launcher and runs an empty library.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
from uuid import uuid4

from fastapi.testclient import TestClient

from paper_library.api import create_app


class ProbeServer(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in {"/", "/same-title"}:
            data = f"<!doctype html><meta charset=utf-8><title>{self.server.title}</title>".encode()
            content_type = "text/html; charset=utf-8"
        elif self.path == "/api/v1/health":
            data = json.dumps(self.server.health).encode()
            content_type = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        pass


@contextmanager
def scratch_directory():
    temporary = TemporaryDirectory(prefix="Elementley-Launcher-Foreground-")
    try:
        yield Path(temporary.name).resolve()
    finally:
        for attempt in range(20):
            try:
                temporary.cleanup()
                break
            except PermissionError:
                if attempt == 19:
                    raise
                sleep(0.5)


def compile_probe(root, port, title, probe_id):
    windows = Path(os.environ["WINDIR"])
    compiler = next((path for framework in ("Framework64", "Framework")
                     if (path := windows / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe").is_file()), None)
    if compiler is None:
        raise RuntimeError("The Windows .NET Framework C# compiler is unavailable")
    tests = Path(__file__).resolve().parent
    code = (tests.parent / "launcher" / "Program.cs").read_text(encoding="utf-8-sig")
    replacements = (
        (r"(?<=\bPort = )8765(?=;)", str(port)),
        (r"(?<=http://127\.0\.0\.1:)8765(?=/)", str(port)),
        (r'(?<=\bAppName = ")Elementley(?=")', title),
        (r"(?<=Didairot\.Elementley\.Launcher)(?=\")", ".Probe." + probe_id),
        (r"var browser = FindBrowser\(\);", "var browser = FindBrowser();\n"
         '        if (browser == null) throw new InvalidOperationException("Edge or Chrome is required by this test.");'),
    )
    for expr, value in replacements:
        code, count = re.subn(expr, value, code)
        if count != 1:
            raise RuntimeError("Update the isolation constants for the current launcher source")
    source = root / "ProbeLauncher.cs"
    source.write_text(code, encoding="utf-8")
    launcher = root / "ProbeLauncher.exe"
    driver = root / "ProbeDriver.exe"
    for executable, target, file, references in (
        (launcher, "winexe", source, ("System.Web.Extensions.dll", "System.Management.dll")),
        (driver, "exe", tests / "launcher_foreground_probe.cs", ("System.Drawing.dll",)),
    ):
        subprocess.run([compiler, "/nologo", f"/target:{target}", "/reference:System.Windows.Forms.dll",
                        *(f"/reference:{assembly}" for assembly in references), f"/out:{executable}", file],
                       check=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    return launcher, driver


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--setup-only", action="store_true", help="Check the owned private desktop without claiming focus")
    mode.add_argument("--auto-foreground", action="store_true", help="Launch after the test starter gains focus")
    parser.add_argument("--timeout", type=int, default=90, help="Seconds to allow for the interactive button click")
    options = parser.parse_args()
    if sys.platform != "win32":
        parser.error("The foreground test requires Windows")
    if not 10 <= options.timeout <= 300:
        parser.error("Choose a timeout between 10 and 300 seconds")
    probe_id = uuid4().hex
    with scratch_directory() as root:
        profile = root / "empty-library"
        app = create_app(profile, run_worker=False)
        with closing(app.state.library.store.db), TestClient(app) as client:
            health = client.get("/api/v1/health").raise_for_status().json()
            if health["data_root"] != str(profile) or client.get("/api/v1/library").raise_for_status().json()["articles"]:
                raise RuntimeError("The launcher test did not start with the dedicated empty library")
        with ThreadingHTTPServer(("127.0.0.1", 0), ProbeServer) as server:
            if server.server_port == 8765:
                raise RuntimeError("The test must use a port other than the installed app port")
            server.title = "Elementley Focus " + probe_id[:12]
            server.health = health
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                launcher, driver = compile_probe(root, server.server_port, server.title, probe_id)
                arguments = [driver, launcher, server.title, str(options.timeout),
                             f"http://127.0.0.1:{server.server_port}/"]
                if options.setup_only:
                    arguments.append("setup")
                elif options.auto_foreground:
                    arguments.append("auto")
                else:
                    print("Click Verify foreground in the Elementley test starter when it appears.", flush=True)
                result = subprocess.run(arguments, cwd=root, env=dict(os.environ, PAPER_LIBRARY_HOME=str(profile)),
                                        timeout=options.timeout + 65, creationflags=subprocess.CREATE_NO_WINDOW,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                if result.stdout:
                    print(result.stdout.strip(), flush=True)
                return result.returncode
            finally:
                server.shutdown()
                worker.join(5)


if __name__ == "__main__":
    sys.exit(main())

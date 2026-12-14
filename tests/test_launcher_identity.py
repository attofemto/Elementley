import json
import os
import re
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from paper_library.api import create_app


class IdentityHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        value = self.server.routes.get(self.path)
        if value is None:
            self.send_error(404)
            return
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, _format, *_args):
        pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher requires the Windows .NET Framework")
def test_launcher_reuses_only_the_requested_verified_library(tmp_path):
    windows = Path(os.environ["WINDIR"])
    compiler = next((path for framework in ("Framework64", "Framework")
                     if (path := windows / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe").is_file()), None)
    if compiler is None:
        pytest.skip("Windows .NET Framework compiler is unavailable")
    profile = tmp_path / "Profile with spaces"
    app = create_app(profile, run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        health = client.get("/api/v1/health").raise_for_status().json()
    assert health["data_root"] == str(profile.resolve())

    with ThreadingHTTPServer(("127.0.0.1", 0), IdentityHandler) as server:
        port = server.server_port
        assert port != 8765, "Use only a disposable port for the launcher probe"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe_launcher(tmp_path, profile, compiler, server, health)
        finally:
            server.shutdown()
            thread.join(5)


def probe_launcher(tmp_path, profile, compiler, server, health):
    source = (Path(__file__).resolve().parents[1] / "launcher" / "Program.cs").read_text(encoding="utf-8-sig")
    source, port_count = re.subn(r"(?<=\bPort = )8765(?=;)", str(server.server_port), source)
    source, url_count = re.subn(r"(?<=http://127\.0\.0\.1:)8765(?=/)", str(server.server_port), source)
    title = "Elementley Launcher Test " + uuid4().hex
    source, title_count = re.subn(r'(?<=\bAppName = ")Elementley(?=")', title, source)
    source, browser_count = re.subn(
        r"var browser = FindBrowser\(\);",
        'var browser = Environment.GetEnvironmentVariable("ELEMENTLEY_TEST_BROWSER") ?? FindBrowser();', source,
    )
    assert port_count == url_count == title_count == browser_count == 1
    code = tmp_path / "LauncherProbe.cs"
    code.write_text(source, encoding="utf-8")
    executable = tmp_path / "LauncherProbe.exe"
    subprocess.run([compiler, "/nologo", "/target:winexe", "/reference:System.Windows.Forms.dll",
                    "/reference:System.Web.Extensions.dll", "/reference:System.Management.dll", f"/out:{executable}", code],
                   check=True, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    script = tmp_path / "probe.ps1"
    script.write_text("""$ErrorActionPreference='Stop'
$program=[Reflection.Assembly]::LoadFile($env:ELEMENTLEY_PROBE_BINARY).GetType('Program')
$flags=[Reflection.BindingFlags]'Static,NonPublic'
$method=$program.GetMethod($env:ELEMENTLEY_PROBE_METHOD,$flags)
try {
    if ($env:ELEMENTLEY_PROBE_METHOD -eq 'SameDirectory') {
        $method.Invoke($null, [object[]]@($env:PAPER_LIBRARY_HOME, $env:ELEMENTLEY_PROBE_PEER))
    } elseif ($env:ELEMENTLEY_PROBE_METHOD -eq 'ReadBrowserWindowSize') {
        $size=$method.Invoke($null, [object[]]@($env:PAPER_LIBRARY_HOME))
        if ($null -eq $size) { 'no saved app size' }
        else { '{0}x{1} maximized={2}' -f $size.Width, $size.Height, $size.Maximized }
    } else {
        $method.Invoke($null, [object[]]@($env:PAPER_LIBRARY_HOME))
        'accepted'
    }
} catch {
    $failure=$_.Exception
    while ($failure.InnerException) { $failure=$failure.InnerException }
    $failure.Message
}
""", encoding="utf-8")
    env = dict(os.environ, PAPER_LIBRARY_HOME=str(profile), ELEMENTLEY_PROBE_BINARY=str(executable))

    def run(routes, *, method="EnsureBackend", timeout=15, **setting):
        server.routes = routes
        result = subprocess.run(["PowerShell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
                                env=dict(env, ELEMENTLEY_PROBE_METHOD=method, **setting), cwd=tmp_path,
                                capture_output=True, text=True, timeout=timeout,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    # The backend may use an equivalent Windows path spelling.
    alternate_spelling = str(profile).swapcase().replace("\\", "/") + "/"
    assert run({"/api/v1/health": dict(health, data_root=alternate_spelling)}) == "accepted"
    assert "different Elementley library" in run({"/api/v1/health": dict(health, data_root=str(tmp_path / "Other"))})
    assert "older Elementley backend" in run({"/api/v1/health": {"service": health["service"], "ready": True}})
    assert "older Elementley backend" in run({"/api/v1/status": {
        "library_id": "a" * 32, "device_id": "b" * 32, "imports": [], "sync_state": "idle",
    }})

    from _winapi import CreateJunction

    alias = tmp_path / "Profile junction"
    CreateJunction(str(profile), str(alias))
    try:
        assert alias.resolve() == profile.resolve()
        assert run({"/api/v1/health": health}, PAPER_LIBRARY_HOME=str(alias)) == "accepted"

        unrelated = tmp_path / "Unrelated directory"
        unrelated.mkdir()
        assert "different Elementley library" in run(
            {"/api/v1/health": dict(health, data_root=str(unrelated))}, PAPER_LIBRARY_HOME=str(alias),
        )

        browser_profile = profile / "launcher-browser"
        browser_profile.mkdir()
        assert run({}, method="SameDirectory", PAPER_LIBRARY_HOME=str(alias / "launcher-browser"),
                   ELEMENTLEY_PROBE_PEER=str(browser_profile)) == "True"
        assert run({}, method="SameDirectory", PAPER_LIBRARY_HOME=str(alias / "launcher-browser"),
                   ELEMENTLEY_PROBE_PEER=str(unrelated)) == "False"
    finally:
        alias.rmdir()

    new_home = tmp_path / "Home created on cold start"
    assert run({}, method="SameDirectory", PAPER_LIBRARY_HOME=str(new_home),
               ELEMENTLEY_PROBE_PEER=str(new_home).swapcase()) == "True"
    assert not new_home.exists()

    geometry_profile = tmp_path / "Window preference profile"

    def saved_app_size():
        return run({}, method="ReadBrowserWindowSize", PAPER_LIBRARY_HOME=str(geometry_profile))

    assert saved_app_size() == "no saved app size"
    preferences = geometry_profile / "Default" / "Preferences"
    preferences.parent.mkdir(parents=True)
    normal = {"left": 10, "top": 20, "right": 987, "bottom": 691, "maximized": False}
    regular = {"left": 0, "top": 0, "right": 450, "bottom": 500, "maximized": False}
    preferences.write_text(json.dumps({"browser": {"window_placement": regular}}), encoding="utf-8")
    assert saved_app_size() == "no saved app size"
    preferences.write_text(json.dumps({"browser": {"app_window_placement": {"127.0.0.1_/": normal}}}),
                           encoding="utf-8")
    assert saved_app_size() == "977x671 maximized=False"
    nested = {"127": {"0": {"0": {"1_/": dict(normal, maximized=True)}}}}
    preferences.write_text(json.dumps({"browser": {"window_placement": regular, "app_window_placement": nested}}),
                           encoding="utf-8")
    assert saved_app_size() == "977x671 maximized=True"
    preferences.write_text('{"browser":', encoding="utf-8")
    assert saved_app_size() == "no saved app size"

    marker = tmp_path / "browser-launched.txt"
    stub_code = tmp_path / "NoWindowBrowser.cs"
    stub_code.write_text('''internal static class NoWindowBrowser {
    private static int Main() {
        var marker = System.Environment.GetEnvironmentVariable("ELEMENTLEY_TEST_BROWSER_MARKER");
        System.IO.File.WriteAllText(marker, "started");
        return 73;
    }
}
''', encoding="utf-8")
    stub = tmp_path / "NoWindowBrowser.exe"
    subprocess.run([compiler, "/nologo", "/target:winexe", f"/out:{stub}", stub_code],
                   check=True, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    error = run({}, method="ShowLibrary", timeout=25,
                ELEMENTLEY_TEST_BROWSER=str(stub), ELEMENTLEY_TEST_BROWSER_MARKER=str(marker))
    assert marker.read_text(encoding="utf-8") == "started"
    assert "could not open its browser window" in error
    assert f"http://127.0.0.1:{server.server_port}/" in error

"""Exercise the MSI process selector against disposable, explicitly allowlisted child processes."""

import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager, ExitStack
from uuid import uuid4

import pytest

from installer.build_msi import TOOLS, build_winexe


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows MSI stop helper")


_FIXTURE = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

class Fixture
{
    static void Respond(TcpClient client, string mode)
    {
        client.ReceiveTimeout = 3000;
        using (var stream = client.GetStream())
        using (var reader = new StreamReader(stream, Encoding.ASCII))
        {
            string path = reader.ReadLine().Split(' ')[1];
            while (!String.IsNullOrEmpty(reader.ReadLine())) { }
            File.AppendAllText("requests", path + "\n");
            string data = "{}";
            if (path == "/api/v1/health")
                data = "{\"service\":\"didairot-paper-library\",\"ready\":true}";
            if (path == "/openapi.json")
                data = "{\"info\":{\"title\":\"Elementley\",\"version\":\"" +
                       (mode == "unknown" ? "99.0.0" : "0.1.2") + "\"}}";
            if (path == "/api/v1/status")
                data = mode == "syncing" ? "{\"sync_state\":\"syncing\"}" : "{\"sync_state\":\"ok\"}";
            if (path == "/api/v1/migration/status")
                data = mode == "migrating" ? "{\"busy\":true}" : "{\"sign_in_pending\":false}";
            byte[] reply = Encoding.ASCII.GetBytes("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" +
                "Content-Length: " + data.Length + "\r\nConnection: close\r\n\r\n" + data);
            stream.Write(reply, 0, reply.Length);
        }
    }

    static int Main()
    {
        string mode = Environment.GetEnvironmentVariable("ELEMENTLEY_FIXTURE_MODE");
        if (String.IsNullOrEmpty(mode)) return 3;
        var server = new TcpListener(IPAddress.Loopback, 0);
        server.Start();
        using (var stop = mode == "event" ? new EventWaitHandle(false, EventResetMode.ManualReset,
                   @"Local\Elementley.Stop." + Process.GetCurrentProcess().Id) : null)
        {
            File.WriteAllText("port.tmp", ((IPEndPoint)server.LocalEndpoint).Port.ToString());
            File.Move("port.tmp", "port");
            var timer = Stopwatch.StartNew();
            while (!File.Exists("finish") && timer.Elapsed.TotalSeconds < 60)
            {
                if (stop != null && stop.WaitOne(0))
                {
                    File.WriteAllText("signaled", "yes");
                    return 0;
                }
                if (server.Pending())
                    using (var client = server.AcceptTcpClient()) Respond(client, mode);
                Thread.Sleep(20);
            }
        }
        return 2;
    }
}
"""


@pytest.fixture(scope="module")
def fixture_binary(tmp_path_factory):
    build = tmp_path_factory.mktemp("stop-helper-fixture")
    source = build / "Fixture.cs"
    source.write_text(_FIXTURE, encoding="utf-8")
    binary = build / "fixture.exe"
    build_winexe(source, binary)
    return binary


@contextmanager
def worker(binary, root, state, *, mode="event", script="start_backend.py", extra=()):
    executable = root / "runtime" / "pythonw.exe"
    if not executable.exists():
        executable.parent.mkdir(parents=True)
        shutil.copyfile(binary, executable)
    bootstrap = root / "launcher" / script
    bootstrap.parent.mkdir(exist_ok=True)
    bootstrap.touch()
    state.mkdir()
    process = subprocess.Popen(
        [executable, "-I", "-B", bootstrap, *extra], cwd=state,
        env=dict(os.environ, ELEMENTLEY_FIXTURE_MODE=mode), creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        deadline = time.monotonic() + 10
        while not (state / "port").is_file():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(.025)
        yield process
    finally:
        (state / "finish").touch()
        process.wait(timeout=10)


def stop_fixture(tmp_path, processes, installed, destination):
    port = int((tmp_path / "target" / "port").read_text())
    assert 0 < port <= 65535 and port != 8765
    source = (TOOLS / "StopBackend.cs").read_text(encoding="utf-8-sig")
    source, ports = re.subn(r"(?<=\bPort = )8765(?=;)", str(port), source)
    source, timeouts = re.subn(r"(?<=\bStopTimeoutMs = )\d+(?=;)", "1800", source)
    # Even a regression in the helper's path checks must not reach a real backend.
    assert all(process.poll() is None for process in processes)
    pids = " OR ".join(f"ProcessId={process.pid}" for process in processes)
    source, selectors = re.subn("WHERE Name='pythonw.exe'", f"WHERE Name='pythonw.exe' AND ({pids})", source)
    source, mutexes = re.subn(r"Didairot\.Elementley\.Launcher", "Elementley.Test." + uuid4().hex, source)
    assert ports == timeouts == selectors == mutexes == 1
    probe = tmp_path / "StopBackend.cs"
    probe.write_text(source, encoding="utf-8")
    helper = tmp_path / "StopBackend.exe"
    build_winexe(probe, helper)
    return subprocess.run([helper, installed, destination, "2"], cwd=tmp_path, timeout=25,
                          creationflags=subprocess.CREATE_NO_WINDOW).returncode


def test_stops_only_the_exact_bootstrap_in_the_selected_installation(tmp_path, fixture_binary):
    root = tmp_path / "Installed Elementley"
    with ExitStack() as stack:
        target = stack.enter_context(worker(fixture_binary, root, tmp_path / "target"))
        untouched = [
            stack.enter_context(worker(fixture_binary, tmp_path / "Other installation", tmp_path / "other")),
            stack.enter_context(worker(fixture_binary, root, tmp_path / "arguments", extra=("--unrelated",))),
            stack.enter_context(worker(fixture_binary, root, tmp_path / "worker", script="worker.py")),
        ]
        assert stop_fixture(tmp_path, [target, *untouched], root, tmp_path / "Destination") == 0
        assert target.poll() == 0
        assert (tmp_path / "target" / "signaled").is_file()
        assert not (tmp_path / "target" / "requests").exists()
        assert all(child.poll() is None for child in untouched)


@pytest.mark.parametrize(("mode", "expected"), [
    ("unknown", "/openapi.json"),
    ("syncing", "/api/v1/status"),
    ("migrating", "/api/v1/migration/status"),
])
def test_refuses_legacy_fallback_for_busy_or_unknown_service(tmp_path, fixture_binary, mode, expected):
    root = tmp_path / "Installed Elementley"
    state = tmp_path / "target"
    with worker(fixture_binary, root, state, mode=mode) as target:
        assert stop_fixture(tmp_path, [target], tmp_path / "Source", root) == 1
        assert target.poll() is None
        assert expected in (state / "requests").read_text().splitlines()

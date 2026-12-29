"""Opt-in Windows Installer exercise with disposable products and a private loopback port.

Run from the repo root with the desktop development Python. Downloads the pinned WiX
tools, uses the selected baseline MSI for its runtime and runs msiexec on isolated test packages.
The real product codes, registry keys, shortcuts, profiles and network folder are unused.
"""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from uuid import uuid4
from xml.etree import ElementTree as ET

import httpx

from msi_payload import extract_payload

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from installer import elementley_msi as msi
from installer.build_msi import build_winexe


# This release contains the Windows baselines below and their checksums.
BASELINE_COMMIT = "d283042d2de5b878666753de26192681dac6563d"
BASELINES = ("0.1.0", "0.1.1", "0.1.2", "0.1.3", "0.1.4", "0.1.5")


def baseline_package(folder, version):
    name = f"Elementley-{version}-win-x64.msi"
    package = PROJECT / "dist" / name
    if not package.is_file():
        package = folder / name
        for path in (package, package.with_suffix(".msi.sha256")):
            try:
                with path.open("xb") as target:
                    subprocess.run(["git", "cat-file", "blob", f"{BASELINE_COMMIT}:dist/{path.name}"],
                                   cwd=PROJECT, stdout=target, check=True)
            except (FileNotFoundError, subprocess.CalledProcessError) as error:
                raise RuntimeError(f"Use a full Git checkout or supply {name} and its .sha256 in dist.") from error
    with package.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if package.with_suffix(".msi.sha256").read_text(encoding="ascii").split() != [digest, name]:
        raise ValueError(f"Checksum mismatch for {name}")
    return package


def fixture_package(folder, code, upgrade, generation, files, helper, previous, wix):
    # Use distinct components, a random per-user registry key, and no Start menu entries.
    root = ET.Element("Wix", xmlns=msi.WIX_NAMESPACE)
    package = ET.SubElement(root, "Package", Name="Elementley MSI lifecycle test " + upgrade.hex,
                            Manufacturer="Elementley Test", Scope="perUser", Language="1033",
                            Version=generation, Compressed="yes", UpgradeCode=str(upgrade), ProductCode=str(code))
    ET.SubElement(package, "MajorUpgrade", Schedule="afterInstallInitialize", DowngradeErrorMessage="Older fixture")
    ET.SubElement(package, "MediaTemplate", EmbedCab="yes")
    user = ET.SubElement(package, "StandardDirectory", Id="LocalAppDataFolder")
    tree = ET.SubElement(user, "Directory", Id="INSTALLFOLDER", Name="ElementleyTest-" + upgrade.hex)
    ET.SubElement(package, "Property", Id="INSTALLFOLDER", Secure="yes")
    feature = ET.SubElement(package, "Feature", Id="Test")
    for item in msi.add_payload(tree, files, files):
        ET.SubElement(feature, "ComponentRef", Id=item)
    if helper:
        msi.add_backend_shutdown(package, ET.SubElement(package, "UI"), helper)
        package.find("SetProperty[@Id='PREVIOUSINSTALLFOLDER']").set("Value", str(previous))
    wxs = folder / (generation + ".wxs")
    target = wxs.with_suffix(".msi")
    ET.ElementTree(root).write(wxs, encoding="utf-8", xml_declaration=True)
    subprocess.run(["dotnet", "--roll-forward", "Major", wix, "build", "-arch", "x64", "-o", target, wxs],
                   check=True, timeout=90)
    return target


def invoke_msi(directory, label, operation, package):
    log = directory / (label + ".log")
    # msiexec requires quotes around only the value of a property containing spaces.
    command = subprocess.list2cmdline([Path(os.environ["WINDIR"]) / "System32/msiexec.exe",
                                      operation, package, "/qn", "/norestart", "/L*v", log])
    command += f' INSTALLFOLDER="{directory / "Installed app"}"'
    result = subprocess.run(command, cwd=directory, timeout=190, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raw = log.read_bytes() if log.exists() else b""
        content = raw.decode("utf-16" if raw.startswith(b"\xff\xfe") else "mbcs", errors="replace")
        for line in content.splitlines():
            if "StopElementleyBackend" in line or "Return value 3" in line or "Error " in line:
                print(line[:200])
        raise RuntimeError(f"{label} exited with {result.returncode}")


def run_backend(location, home, client, version):
    process = subprocess.Popen([location / "runtime/pythonw.exe", "-I", "-B", location / "launcher/start_backend.py"],
                               env=dict(os.environ, PAPER_LIBRARY_HOME=str(home)), cwd=location,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        until = time.monotonic() + 30
        while process.poll() is None and time.monotonic() < until:
            try:
                if client.get("/api/v1/health").json()["data_root"] == str(home):
                    assert client.get("/openapi.json").json()["info"]["version"] == version
                    return process
            except httpx.TransportError:
                pass
            time.sleep(.2)
        raise RuntimeError("The isolated backend failed to start")
    except BaseException:
        if process.poll() is None:
            process.terminate()
            process.wait(10)
        raise


def verify(folder, baseline):
    with (PROJECT / "pyproject.toml").open("rb") as stream:
        current = tomllib.load(stream)["project"]["version"]
    baseline_number = tuple(map(int, baseline.split(".")))
    if baseline_number >= tuple(map(int, current.split("."))):
        raise ValueError(f"Choose an MSI older than {current} to exercise an upgrade")
    baseline_msi = baseline_package(folder, baseline)
    supports_mirroring = baseline_number >= (0, 1, 2)
    supports_shutdown = baseline_number >= (0, 1, 3)
    upgrade, old_code, updated_code = uuid4(), uuid4(), uuid4()
    msi.PRODUCT_NAMESPACE = upgrade
    msi.REGISTRY_KEY = "Software\\ElementleyLifecycleTest-" + upgrade.hex
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert port != 8765
    source = (PROJECT / "installer/StopBackend.cs").read_text(encoding="utf-8")
    assert source.count("Port = 8765;") == 1
    script = folder / "StopBackend.cs"
    script.write_text(source.replace("Port = 8765;", f"Port = {port};"), encoding="utf-8")
    helper = folder / "shutdown.exe"
    build_winexe(script, helper)
    msi.unpack_wix_package(folder / "wix", "wix", msi.WIX_SHA256)
    wix = folder / "wix/tools/net6.0/any/wix.dll"
    home = folder / "Test library"
    installed = folder / "Installed app"
    extract_payload(baseline_msi, installed)
    packages = []
    for version, code in ((baseline, old_code), (current, updated_code)):
        files = folder / ("package-" + version)
        # Stage each version's complete backend so upgrades cannot import old
        # modules from the extracted baseline alongside current API code.
        source_root = installed if code == old_code else PROJECT
        modules = sorted((source_root / "paper_library").glob("*.py"))
        for name in ("runtime/pythonw.exe", "launcher/start_backend.py", "paper_library/citation_styles.json",
                     *(module.relative_to(source_root).as_posix() for module in modules)):
            target = files / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if code == old_code:
                (installed / name).rename(target)
            else:
                shutil.copyfile((folder / f"package-{baseline}" if name.startswith("runtime/") else PROJECT) / name, target)
            if name.endswith("__main__.py"):
                source = target.read_text(encoding="utf-8")
                assert source.count("port=8765") == 1
                target.write_text(source.replace("port=8765", f"port={port}"), encoding="utf-8")
        stop_helper = helper if code == updated_code or supports_shutdown else None
        packages.append(fixture_package(folder, code, upgrade, version, files, stop_helper, installed, wix))
    process = None
    active = None
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"X-Paper-Library": "1"}, trust_env=False) as client:
        try:
            invoke_msi(folder, "install", "/i", packages[0])
            active = old_code
            process = run_backend(installed, home, client, baseline)
            settings = "/api/v1/settings"
            client.patch(settings, json={"auto_mark_read": True}).raise_for_status()
            changed = client.patch(settings, json={"mirror_documents": False})
            if supports_mirroring:
                changed.raise_for_status()
            else:
                assert changed.status_code == 400 and "mirror_documents" in changed.json()["detail"]
            invoke_msi(folder, "upgrade", "/i", packages[1])
            active = updated_code
            exit_code = process.wait(5)
            if supports_shutdown:
                assert exit_code == 0
            print(f"Upgrade stopped the installed {baseline} runtime.")
            process = run_backend(installed, home, client, current)
            saved = client.get(settings).json()
            assert saved["backend_version"] == current
            assert saved["auto_mark_read"] is True and saved["mirror_documents"] is (not supports_mirroring)
            assert client.patch(settings, json={"mirror_documents": False}).json()["mirror_documents"] is False
            invoke_msi(folder, "repair", "/fa", "{" + str(active) + "}")
            assert process.wait(5) == 0
            process = run_backend(installed, home, client, current)
            assert client.get(settings).json()["mirror_documents"] is False
            print("Repair stopped the running backend and preserved the download setting.")
            invoke_msi(folder, "uninstall", "/x", "{" + str(active) + "}")
            active = None
            assert process.wait(5) == 0
            assert not (installed / "runtime/pythonw.exe").exists() and (home / "library.sqlite").exists()
            print(f"{current} kept settings, accepted changes and shut down cleanly on uninstall. Library preserved.")
        finally:
            if process and process.poll() is None:
                process.terminate()
                process.wait(10)
            if active:
                invoke_msi(folder, "cleanup", "/x", "{" + str(active) + "}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", choices=BASELINES, default=BASELINES[-1])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="elementley-msi-lifecycle-") as work:
        verify(Path(work).resolve(), args.baseline)

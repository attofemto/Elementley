"""Build the offline Elementley x64 MSI directly from a clean checkout."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory


PROJECT = Path(__file__).resolve().parents[1]
TOOLS = PROJECT / "installer"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_winexe(source, destination):
    framework = Path(os.environ["WINDIR"]) / "Microsoft.NET"
    compiler = next((path for name in ("Framework64", "Framework")
                     if (path := framework / name / "v4.0.30319/csc.exe").is_file()), None)
    if compiler is None:
        raise ValueError("The Windows .NET Framework C# compiler is unavailable.")
    icon = PROJECT / "paper_library/static/favicon.ico"
    subprocess.run([
        compiler, "/nologo", "/target:winexe", "/platform:anycpu", "/optimize+", "/debug-",
        "/reference:System.Windows.Forms.dll", "/reference:System.Web.Extensions.dll",
        "/reference:System.Management.dll", f"/win32icon:{icon}", f"/out:{destination}",
        source,
    ], check=True)


def stage_app(destination):
    code = PROJECT / "paper_library"
    static = code / "static"
    build_winexe(PROJECT / "launcher/Program.cs", destination / "Elementley.exe")
    launcher = destination / "launcher"
    launcher.mkdir()
    shutil.copy2(PROJECT / "launcher" / "start_backend.py", launcher)

    target = destination / "paper_library"
    target_static = target / "static"
    target_static.mkdir(parents=True)
    for path in [*sorted(code.glob("*.py")), code / "citation_styles.json"]:
        shutil.copy2(path, target)
    for path in sorted(static.iterdir()):
        if path.is_file():
            shutil.copy2(path, target_static)
    subprocess.run([sys.executable, "-I", TOOLS / "prepare_assets.py",
                    "--destination", target_static / "vendor"], check=True)


def build(output_directory, version):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Use a three-part MSI version, for example 0.1.0.")
    output_directory.mkdir(parents=True, exist_ok=True)
    artifact = output_directory / f"Elementley-{version}-win-x64.msi"
    with TemporaryDirectory(prefix="elementley-msi-") as directory:
        stage = Path(directory)
        # Keep the maintenance helper in the MSI binary table, outside the installed files.
        stop_backend = stage / "StopBackend.exe"
        build_winexe(TOOLS / "StopBackend.cs", stop_backend)
        payload = stage / "payload"
        payload.mkdir()
        stage_app(payload)
        subprocess.run(
            [sys.executable, "-B", str(TOOLS / "stage_runtime.py"), str(payload / "runtime")],
            cwd=PROJECT, check=True,
        )
        staged_msi = stage / artifact.name
        subprocess.run(
            [sys.executable, "-B", str(TOOLS / "elementley_msi.py"), str(payload), version, str(staged_msi),
             "--stop-backend", str(stop_backend)],
            cwd=PROJECT, check=True,
        )
        checksum = sha256(staged_msi)
        shutil.copy2(staged_msi, artifact)
    artifact.with_suffix(".msi.sha256").write_text(f"{checksum}  {artifact.name}\n", encoding="ascii")
    print(f"{artifact} ({artifact.stat().st_size:,} bytes)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-directory", type=Path, default=PROJECT / "dist")
    with (PROJECT / "pyproject.toml").open("rb") as stream:
        parser.add_argument("--version", default=tomllib.load(stream)["project"]["version"])
    args = parser.parse_args()
    build(args.output_directory.resolve(), args.version)


if __name__ == "__main__":
    main()

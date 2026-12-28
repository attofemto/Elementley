"""Build the offline Elementley x64 MSI from a prepared source checkout."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory


PROJECT = Path(__file__).resolve().parents[1]
TOOLS = PROJECT / "installer"
PDFJS_FILES = ("pdf.mjs", "pdf.worker.mjs", "PDF.js-LICENSE")
PDFJS_DIRECTORIES = ("cmaps", "standard_fonts", "wasm", "iccs")
CSL_FILES = ("locales-en-US.xml", "CSL-styles-README.md", "CSL-locales-README.md")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stage_app(destination):
    code = PROJECT / "paper_library"
    static = code / "static"
    vendor = static / "vendor"
    if not (vendor / "pdf.mjs").is_file():
        raise ValueError("Run setup.ps1 before building the MSI to prepare the frontend assets.")
    subprocess.run(
        [sys.executable, "-I", str(PROJECT / "launcher" / "install_pdfjs.py"),
         str(PROJECT / ".elementley-setup")],
        cwd=PROJECT, check=True,
    )
    manifest = code / "citation_styles.json"
    styles = json.loads(manifest.read_text(encoding="utf-8"))
    for style in styles:
        path = vendor / f"{style['id']}.csl"
        if sha256(path).casefold() != style["sha256"].casefold():
            raise ValueError(f"{path.name} failed validation. Run setup.ps1 again.")

    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(PROJECT / "launcher" / "build.ps1")],
        cwd=PROJECT, check=True,
    )
    shutil.copy2(PROJECT / "Elementley.exe", destination)
    launcher = destination / "launcher"
    launcher.mkdir()
    shutil.copy2(PROJECT / "launcher" / "start_backend.py", launcher)

    target = destination / "paper_library"
    target_static = target / "static"
    target_vendor = target_static / "vendor"
    target_vendor.mkdir(parents=True)
    for path in [*sorted(code.glob("*.py")), manifest]:
        shutil.copy2(path, target)
    for path in sorted(static.iterdir()):
        if path.is_file():
            shutil.copy2(path, target_static)
    for name in (*PDFJS_FILES, *CSL_FILES, *(f"{style['id']}.csl" for style in styles)):
        shutil.copy2(vendor / name, target_vendor)
    for name in PDFJS_DIRECTORIES:
        shutil.copytree(vendor / name, target_vendor / name)


def build(output_directory, version):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Use a three-part MSI version, for example 0.1.0.")
    output_directory.mkdir(parents=True, exist_ok=True)
    artifact = output_directory / f"Elementley-{version}-win-x64.msi"
    with TemporaryDirectory(prefix="elementley-msi-") as directory:
        stage = Path(directory)
        payload = stage / "payload"
        payload.mkdir()
        stage_app(payload)
        subprocess.run(
            [sys.executable, "-B", str(TOOLS / "stage_runtime.py"), str(payload / "runtime")],
            cwd=PROJECT, check=True,
        )
        staged_msi = stage / artifact.name
        subprocess.run(
            [sys.executable, "-B", str(TOOLS / "elementley_msi.py"), str(payload), version, str(staged_msi)],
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

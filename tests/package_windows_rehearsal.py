"""Package the Windows launcher, verified assets, and synthetic three-PC fixtures."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from paper_library.pdfs import digest_file
from verify_pdf_reader_browser import write_text_pdf


APP = Path(__file__).resolve().parents[1]
PACKAGE_FILES = (
    "Elementley.exe",
    "Install Elementley.cmd",
    "setup.ps1",
    "pyproject.toml",
    "launcher/Program.cs",
    "launcher/start_backend.py",
    "tests/verify_windows_nextcloud_hosts.py",
    "Windows Nextcloud rehearsal.md",
)
FIXTURES = {
    "Merge": ("Agreed merge paper", "Workstation highlight phrase", "Laptop highlight phrase"),
    "Note conflict": ("Agreed note paper", "Sticky note conflict"),
    "Revision conflict": ("Agreed revision paper", "Agreed PDF revision"),
    "Trash conflict": ("Agreed trash paper", "Trash versus edit"),
    "Workstation revision": ("Workstation revision", "Workstation replacement PDF"),
    "Laptop revision": ("Laptop revision", "Laptop replacement PDF"),
}


def package(output):
    static = APP / "paper_library" / "static"
    vendor = static / "vendor"
    frontend = sorted(path for path in vendor.rglob("*") if path.is_file())
    manifest = [{"path": path.relative_to(vendor).as_posix(), "sha256": digest_file(path)} for path in frontend]
    verified = {asset["path"]: asset["sha256"] for asset in manifest}
    styles_path = APP / "paper_library" / "citation_styles.json"
    for style in json.loads(styles_path.read_text(encoding="utf-8")):
        if verified.get(f"{style['id']}.csl", "").casefold() != style["sha256"].casefold():
            raise ValueError(f"Run setup.ps1 to prepare the pinned {style['id']} citation style.")
    for asset in ("pdf.mjs", "pdf.worker.mjs", "PDF.js-LICENSE", "locales-en-US.xml"):
        if asset not in verified:
            raise ValueError(f"Run setup.ps1 to prepare {asset}.")
    sources = [APP / relative for relative in PACKAGE_FILES]
    sources.extend(sorted((APP / "paper_library").glob("*.py")))
    sources.extend(sorted(path for path in static.iterdir() if path.is_file()))
    sources.append(styles_path)
    if any(not path.is_file() for path in sources):
        raise ValueError("A required Elementley package file is missing.")
    if any((APP / "Elementley.exe").stat().st_mtime < path.stat().st_mtime
           for path in (APP / "launcher" / "Program.cs", static / "favicon.ico")):
        raise ValueError("Build the current launcher with launcher/build.ps1 before packaging.")

    with TemporaryDirectory(prefix="elementley-windows-fixtures-") as directory:
        fixtures = []
        for name, lines in FIXTURES.items():
            path = Path(directory) / f"{name}.pdf"
            write_text_pdf(path, lines[0], [[(960 - index * 36, line) for index, line in enumerate(lines)]])
            fixtures.append(path)
        with ZipFile(output, mode="x", compression=ZIP_DEFLATED) as archive:
            for path in sources + frontend:
                archive.write(path, f"Elementley/{path.relative_to(APP).as_posix()}")
            archive.writestr("Elementley/frontend-assets.json", json.dumps(manifest, indent=2))
            for path in fixtures:
                archive.write(path, f"Elementley/fixtures/{path.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.output)
    print(f"{digest_file(args.output)}  {args.output.name}")

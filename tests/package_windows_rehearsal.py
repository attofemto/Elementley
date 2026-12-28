"""Package the versioned Windows MSI, its checksum and synthetic three-PC fixtures."""

import argparse
import re
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from paper_library.pdfs import digest_file
from verify_pdf_reader_browser import write_text_pdf


APP = Path(__file__).resolve().parents[1]
PACKAGE_FILES = (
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
    with (APP / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected a three-part MSI version in pyproject.toml.")
    msi = APP / "dist" / f"Elementley-{version}-win-x64.msi"
    checksum = msi.with_suffix(".msi.sha256")
    if not msi.is_file() or not checksum.is_file():
        raise ValueError(f"Build {msi.name} and its checksum with installer/build_msi.py first.")
    if checksum.read_text(encoding="ascii").split() != [digest_file(msi), msi.name]:
        raise ValueError(f"The SHA-256 file does not match {msi.name}.")
    sources = [APP / relative for relative in PACKAGE_FILES]
    sources.append(checksum)
    if any(not path.is_file() for path in sources):
        raise ValueError("A required Elementley package file is missing.")

    with TemporaryDirectory(prefix="elementley-windows-fixtures-") as directory:
        fixtures = []
        for name, lines in FIXTURES.items():
            path = Path(directory) / f"{name}.pdf"
            write_text_pdf(path, lines[0], [[(960 - index * 36, line) for index, line in enumerate(lines)]])
            fixtures.append(path)
        with ZipFile(output, mode="x", compression=ZIP_DEFLATED) as archive:
            archive.write(msi, f"Elementley/dist/{msi.name}", compress_type=ZIP_STORED)
            for path in sources:
                archive.write(path, f"Elementley/{path.relative_to(APP).as_posix()}")
            for path in fixtures:
                archive.write(path, f"Elementley/fixtures/{path.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.output)
    print(f"{digest_file(args.output)}  {args.output.name}")

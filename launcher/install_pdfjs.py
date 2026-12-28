"""Install the browser assets from the pinned PDF.js npm archive."""

import argparse
import base64
import hashlib
import json
import re
import shutil
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen


FILES = {
    "build/pdf.mjs": "pdf.mjs",
    "build/pdf.worker.mjs": "pdf.worker.mjs",
    "LICENSE": "PDF.js-LICENSE",
}
DIRECTORIES = {"cmaps", "standard_fonts", "wasm", "iccs"}
WINDOWS_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|$)", re.I)


def pinned_archive(project):
    lock = json.loads((project / "package-lock.json").read_text(encoding="utf-8"))
    package = lock["packages"]["node_modules/pdfjs-dist"]
    version = package["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("The PDF.js lockfile version is invalid.")
    filename = f"pdfjs-dist-{version}.tgz"
    url = f"https://registry.npmjs.org/pdfjs-dist/-/{filename}"
    if package["resolved"] != url:
        raise ValueError("The PDF.js lockfile must use the official HTTPS npm archive URL.")
    algorithm, _, encoded = package["integrity"].partition("-")
    if algorithm != "sha512":
        raise ValueError("The PDF.js lockfile must contain SHA-512 integrity.")
    expected = base64.b64decode(encoded, validate=True)
    if len(expected) != hashlib.sha512().digest_size:
        raise ValueError("The PDF.js lockfile SHA-512 integrity is invalid.")
    return filename, url, expected


def archive_matches(path, expected):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha512").digest() == expected


def cached_archive(cache, filename, url, expected):
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / filename
    if not archive_matches(path, expected):
        with TemporaryDirectory(prefix="pdfjs-download-", dir=cache) as directory:
            download = Path(directory) / filename
            with urlopen(url, timeout=45) as response, download.open("xb") as target:
                if response.geturl() != url:
                    raise ValueError("The official PDF.js archive redirected to an unexpected URL.")
                shutil.copyfileobj(response, target)
            if not archive_matches(download, expected):
                raise ValueError("The downloaded PDF.js archive failed SHA-512 verification.")
            download.replace(path)
    return path


def staged_assets(archive, stage):
    assets = []
    names = set()
    present = set()
    with tarfile.open(fileobj=archive, mode="r:gz") as package:
        for member in package:
            parts = member.name.split("/")
            if parts[0] != "package" or any(
                not re.fullmatch(r"[A-Za-z0-9._-]+", part) or part.endswith(".")
                for part in parts
            ):
                raise ValueError(f"Unsafe path in PDF.js archive: {member.name}")
            if len(parts) == 1:
                if not member.isdir():
                    raise ValueError("The PDF.js archive package root is not a directory.")
                continue
            relative = "/".join(parts[1:])
            top_level = parts[1]
            if relative in FILES:
                name = FILES[relative]
                required = name
            elif top_level in DIRECTORIES:
                if member.isdir():
                    continue
                if len(parts) == 2:
                    raise ValueError(f"The PDF.js asset directory is invalid: {top_level}")
                name = relative
                required = top_level
            else:
                continue
            key = name.casefold()
            if key in names or any(WINDOWS_DEVICE_NAME.match(part) for part in name.split("/")):
                raise ValueError(f"Invalid or duplicate PDF.js asset path: {name}")
            if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}:
                raise ValueError(f"PDF.js asset is not a regular file: {name}")
            names.add(key)
            present.add(required)
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with package.extractfile(member) as source, path.open("xb") as target:
                shutil.copyfileobj(source, target)
            assets.append(name)
    missing = (set(FILES.values()) | DIRECTORIES) - present
    if missing:
        raise ValueError(f"PDF.js archive is missing required assets: {', '.join(sorted(missing))}")
    return assets


def install_pdfjs(project, cache):
    project = project.resolve()
    filename, url, expected = pinned_archive(project)
    archive = cached_archive(cache, filename, url, expected)
    vendor = project / "paper_library" / "static" / "vendor"
    with TemporaryDirectory(prefix="elementley-pdfjs-", dir=vendor.parent) as directory:
        stage = Path(directory)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha512").digest() != expected:
                raise ValueError("The cached PDF.js archive changed before installation.")
            stream.seek(0)
            assets = staged_assets(stream, stage)
        targets = {stage / name: vendor / name for name in assets}
        for target in targets.values():
            if target.parent.resolve() != target.parent or target.is_symlink():
                raise ValueError(f"PDF.js asset would overwrite a linked file or directory: {target.name}")
            if target.exists() and not target.is_file():
                raise ValueError(f"PDF.js asset target is not a regular file: {target.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
        for source, target in targets.items():
            source.replace(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache_directory", type=Path)
    arguments = parser.parse_args()
    try:
        install_pdfjs(Path(__file__).resolve().parents[1], arguments.cache_directory)
    except (OSError, KeyError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"PDF.js installation failed: {error}\n")

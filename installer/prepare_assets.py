"""Verify and stage PDF.js and the pinned citation assets for Windows builds and tests."""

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


def install_pdfjs(project, cache, vendor):
    project = project.resolve()
    filename, url, expected = pinned_archive(project)
    archive = cached_archive(cache, filename, url, expected)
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


CSL_STYLES = "https://raw.githubusercontent.com/citation-style-language/styles/3e7cf0b65bafe78080e78beba9050a7b7acf7d6e"
CSL_LOCALES = "https://raw.githubusercontent.com/citation-style-language/locales/1d8cae8dcf374f0afc637d4b2085ccba99efde97"


def install_citations(project, vendor):
    files = {
        "CSL-styles-README.md": (f"{CSL_STYLES}/README.md",
                                 "eeda35e6ab1c71ef74ba98e8d63f3f5c07e1b1c458b92d54cdd7515afcb1b04e"),
        "CSL-locales-README.md": (f"{CSL_LOCALES}/README.md",
                                  "f8e1b34d3e1b66f101b45bc45e5fca0397aa923fe4abeab6f98139c8f731c320"),
        "locales-en-US.xml": (f"{CSL_LOCALES}/locales-en-US.xml",
                              "ac864c7c21166b4390d82c31792cdc509400727fa0060b43d8aa17e07f9cb079"),
    }
    manifest = project / "paper_library" / "citation_styles.json"
    for style in json.loads(manifest.read_text(encoding="utf-8")):
        if not re.fullmatch(r"[a-z0-9-]+", style["id"]):
            raise ValueError("Invalid citation style name.")
        filename = style["id"] + ".csl"
        files[filename] = (f"{CSL_STYLES}/{filename}", style["sha256"].lower())

    with TemporaryDirectory(prefix="elementley-csl-", dir=vendor.parent) as directory:
        for name, (url, expected) in files.items():
            target = vendor / name
            if target.is_file() and not target.is_symlink() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
                continue
            with urlopen(url, timeout=45) as response:
                data = response.read()
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError(f"{name} failed SHA-256 verification.")
            staged = Path(directory) / name
            staged.write_bytes(data)
            staged.replace(target)


if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=project / "paper_library/static/vendor")
    vendor = parser.parse_args().destination.absolute()
    if vendor.resolve() != vendor:
        parser.error("Choose an asset folder without directory links.")
    vendor.mkdir(parents=True, exist_ok=True)
    try:
        install_pdfjs(project, project / ".elementley-setup", vendor)
        install_citations(project, vendor)
    except (OSError, KeyError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"Could not prepare the browser assets: {error}\n")

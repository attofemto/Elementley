"""Capture comparable verification receipts from disposable Elementley homes on three Windows PCs."""

import argparse
import ctypes
import json
import platform
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pypdfium2 as pdfium
from pypdfium2 import raw

# The archive holds the verifier separately from the installed application.
RUNTIME = Path(sys.executable).resolve().parent
INSTALLED = RUNTIME.name.casefold() == "runtime"
APP = RUNTIME.parent if INSTALLED else Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    if not (APP / "paper_library" / "store.py").is_file():
        raise SystemExit("Run this verifier with runtime\\python.exe from the Elementley installation.")
    sys.path.insert(0, str(APP))

from paper_library.pdfs import digest_file
from paper_library.store import DIGEST, ID, Store, canonical, commit_id


MARKER = ".elementley-windows-rehearsal.json"
ROLES = ("workstation", "laptop", "fresh")
PHASES = ("empty", "offline", "conflicted", "converged")


def write_receipt(path, data):
    with path.open("x", encoding="utf-8") as target:
        json.dump(data, target, indent=2, sort_keys=True)
        target.write("\n")


def prepare_home(root, rehearsal, first, role):
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Prepare an empty test home before starting Elementley.")
    write_receipt(root / MARKER, {"rehearsal": rehearsal, "first": first, "role": role})


def windows_identity(rehearsal):
    if platform.system() != "Windows":
        raise ValueError("Capture Windows receipts on the Windows PC running the test library.")
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        installation = UUID(winreg.QueryValueEx(key, "MachineGuid")[0])
    command = "(Get-CimInstance Win32_ComputerSystemProduct).UUID"
    system = UUID(subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, check=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
    ).stdout.strip())
    if any(value.int in (0, (1 << 128) - 1) for value in (installation, system)):
        raise ValueError("Windows did not report usable installation and hardware identities.")
    return {"system": "Windows", "release": platform.version(),
            "installation": sha256(canonical([rehearsal, installation.hex])).hexdigest(),
            "hardware": sha256(canonical([rehearsal, system.hex])).hexdigest()}


def store_snapshot(root):
    uri = (root / "library.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        identity = {key: json.loads(value) for key, value in db.execute(
            "SELECT key, value FROM settings WHERE key IN ('actor', 'library')"
        )}
        commits = []
        objects = set()
        for key, body in db.execute("SELECT id, body FROM changes ORDER BY id"):
            change = json.loads(body)
            if change.pop("id") != key or commit_id(change) != key:
                raise ValueError("The local library contains a change with an incorrect checksum.")
            commits.append(key)
            objects.update(Store.object_refs(change))
        unpublished, = db.execute(
            "SELECT count(*) FROM changes WHERE actor = ? AND id NOT IN (SELECT id FROM published)",
            (identity.get("actor"),),
        ).fetchone()
        projections = {key: json.loads(value) for key, value in db.execute("SELECT key, value FROM projections")}
        indexed = sorted(row[0] for row in db.execute("SELECT digest FROM indexed") if row[0] in objects)
    return identity, commits, objects, unpublished, projections, indexed


def pdf_annotation_fingerprints(path):
    annotations = []
    with pdfium.PdfDocument(path) as document:
        for page_number in range(len(document)):
            with closing(document[page_number]) as page:
                for index in range(raw.FPDFPage_GetAnnotCount(page.raw)):
                    annotation = raw.FPDFPage_GetAnnot(page.raw, index)
                    try:
                        length = raw.FPDFAnnot_GetStringValue(annotation, b"Contents", None, 0)
                        content = (ctypes.c_ushort * ((length + 1) // 2))()
                        if length:
                            raw.FPDFAnnot_GetStringValue(annotation, b"Contents", content, length)
                        annotations.append([page_number, raw.FPDFAnnot_GetSubtype(annotation), sha256(bytes(content)).hexdigest()])
                    finally:
                        raw.FPDFPage_CloseAnnot(annotation)
    return sorted(annotations)


def projected_files(root, settings, projections):
    verified = {}
    for key, record in projections.items():
        if record.get("kind") not in {"managed", "bibtex"}:
            continue
        folder = Path(settings["bibtex" if record["kind"] == "bibtex" else "managed"]).resolve()
        path = (folder / record["relative"]).resolve()
        if not folder.is_relative_to(root) or not path.is_relative_to(folder):
            raise ValueError("Use managed PDF and BibTeX directories inside the disposable test home.")
        if record.get("pending_digest") or digest_file(path) != record.get("digest"):
            raise ValueError("A generated file is still changing or differs from its stored checksum.")
        if record["kind"] == "bibtex":
            verified[key] = record["digest"]
        elif path.suffix.casefold() == ".pdf":
            verified[key] = {"annotations": pdf_annotation_fingerprints(path), "revision": record["revision"]}
    return verified


def capture(root, phase, client):
    marker = json.loads((root / MARKER).read_text(encoding="utf-8"))
    health = client.get("/health").raise_for_status().json()
    if health.get("service") != "didairot-paper-library" or Path(health["data_root"]).resolve() != root:
        raise ValueError("The loopback service must be running the marked disposable test home.")
    status = client.get("/status").raise_for_status().json()
    identity, commits, objects, unpublished, projections, indexed = store_snapshot(root)
    if identity.get("library") != status["library_id"] or identity.get("actor") != status["device_id"]:
        raise ValueError("The journal and running service report different library identities.")
    if phase == "empty" and (commits or identity.get("library")):
        raise ValueError("An empty-home receipt requires a library that has never been initialized.")
    if phase == "offline" and (status["sync_state"] != "error" or not unpublished):
        raise ValueError("An offline receipt requires an observed sync failure and queued edits.")
    if phase == "conflicted" and not status["conflicts"]:
        raise ValueError("Capture the conflicted state before resolving the queued conflicts.")
    if phase == "converged" and (status["sync_state"] != "ok" or status["conflicts"] or not objects):
        raise ValueError("A converged receipt requires successful sync, verified PDFs, and resolved conflicts.")
    for digest in objects:
        if not DIGEST.fullmatch(digest) or digest_file(root / "objects" / f"{digest}.pdf") != digest:
            raise ValueError("A stored PDF does not match the SHA-256 referenced by the journal.")
    settings = client.get("/settings").raise_for_status().json()
    files = projected_files(root, settings, projections)
    articles = client.get("/library").raise_for_status().json()["articles"]
    current_pdfs = {attachment["base"] for article in articles for attachment in article["attachments"]
                    if attachment["is_pdf"]}
    verified_index = sorted(current_pdfs.intersection(indexed))
    if phase == "converged" and set(verified_index) != current_pdfs:
        raise ValueError("The search index is still rebuilding for at least one visible PDF.")
    if store_snapshot(root) != (identity, commits, objects, unpublished, projections, indexed):
        raise ValueError("The library changed while capturing evidence. Retry when the current operation finishes.")
    current_status = client.get("/status").raise_for_status().json()
    if (current_status["sync_state"] != status["sync_state"]
            or (phase == "offline" and current_status["last_sync"] != status["last_sync"])):
        raise ValueError("The device changed its sync state during capture. Retry after the sync operation finishes.")
    launcher = APP / ("Elementley.exe" if INSTALLED else "launcher/Program.cs")
    package_sources = sorted((*APP.glob("paper_library/*.py"), APP / "launcher/start_backend.py", launcher))
    package = sha256(canonical([[path.relative_to(APP).as_posix(), digest_file(path)] for path in package_sources])).hexdigest()
    return {**marker, "phase": phase, "utc": datetime.now(timezone.utc).isoformat(),
            "windows": windows_identity(marker["rehearsal"]), "package_sources": package,
            "library": identity.get("library"), "device": identity["actor"], "sync_state": status["sync_state"],
            "last_sync": status["last_sync"], "changes": len(commits), "journal": sha256(canonical(commits)).hexdigest(),
            "unpublished": unpublished, "conflicts": len(status["conflicts"]), "objects": sorted(objects),
            "indexed": verified_index, "projections": files}


def compare_converged(receipts):
    if len(receipts) != 3 or {row["role"] for row in receipts} != set(ROLES):
        raise ValueError("Supply one converged receipt for each Windows role.")
    if any(row["phase"] != "converged" or row["windows"]["system"] != "Windows" for row in receipts):
        raise ValueError("All three receipts must describe convergence on Windows.")
    if any(row["sync_state"] != "ok" or row["conflicts"] for row in receipts):
        raise ValueError("All three receipts must show a successful sync and a resolved journal.")
    if any(len({row["windows"][field] for row in receipts}) != 3 for field in ("hardware", "installation")):
        raise ValueError("Receipts must come from three different Windows installations on different hardware.")
    if len({row["device"] for row in receipts}) != 3 or not all(ID.fullmatch(row["device"]) for row in receipts):
        raise ValueError("The three Windows library homes must have different device IDs.")
    baseline = receipts[0]
    if any(row[field] != baseline[field] for row in receipts[1:]
           for field in ("rehearsal", "first", "package_sources", "library", "changes", "journal", "objects", "indexed", "projections")):
        raise ValueError("The three receipts differ in scope, journal, verified objects, or local projections.")
    if not baseline["changes"] or not baseline["objects"] or not baseline["projections"]:
        raise ValueError("Convergence evidence must include an imported library and its verified local files.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="Mark an empty home for this test")
    prepare.add_argument("root", type=Path)
    prepare.add_argument("rehearsal", type=UUID)
    prepare.add_argument("first", choices=ROLES[:2])
    prepare.add_argument("role", choices=ROLES)
    read = commands.add_parser("capture", help="Capture the loopback test library without writing to it")
    read.add_argument("root", type=Path)
    read.add_argument("phase", choices=PHASES)
    read.add_argument("output", type=Path)
    compare = commands.add_parser("compare", help="Compare three converged Windows receipts for one reconnect order")
    compare.add_argument("receipts", nargs=3, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare_home(args.root.resolve(), args.rehearsal.hex, args.first, args.role)
        elif args.command == "capture":
            with httpx.Client(base_url="http://127.0.0.1:8765/api/v1", trust_env=False, timeout=10) as client:
                write_receipt(args.output, capture(args.root.resolve(), args.phase, client))
        else:
            compare_converged([json.loads(path.read_text(encoding="utf-8")) for path in args.receipts])
            print("Three distinct Windows PCs agree on the verified journal, PDF objects, and local projections.")
    except (OSError, ValueError, KeyError, httpx.HTTPError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()

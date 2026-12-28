"""Loopback-only desktop sync fixture for the Android reader. Share /s/demo, password test."""

import argparse
import base64
import hashlib
import json
import math
import posixpath
import re
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from paper_library.pdfs import validate_annotation
from paper_library.store import Store, canonical, operation, stable_id
from paper_library.sync import _commit_path, _object_path


ROOT = "/public.php/dav/files/demo"
AUTH = "Basic " + base64.b64encode(b"anonymous:test").decode("ascii")
STAGE = re.compile(ROOT + r"/staging/[0-9a-f]{32}")
ACTOR = re.compile(ROOT + r"/commits/[0-9a-f]{32}")


def pdf_bytes(title, author):
    writer = PdfWriter()
    writer.add_metadata({"/Title": title, "/Author": author})
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for number, (heading, text) in enumerate((
        ("Overview", "The experiment compares light at three wavelengths."),
        ("Method", "Each reading uses the same reference detector."),
        ("Results", "The three traces agree within the calibration range."),
    ), 1):
        page = writer.add_blank_page(450, 600)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        body = DecodedStreamObject()
        lines = [(550, 12, "PHOTONICS    /    READER DEMO"), (491, 23, title),
                 (462, 13, author), (388, 17, heading), (354, 13, text),
                 (45, 12, f"Page {number} of 3")]
        body.set_data("\n".join(f"BT /F1 {size} Tf 32 {y} Td ({line}) Tj ET"
                                for y, size, line in lines).encode("ascii"))
        page.replace_contents(body)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def fixture_id(name):
    return stable_id("android-reader-demo", name)


def populate(store, papers=3, batch_size=1):
    store.actor = fixture_id("device")
    store.set_library_id(fixture_id("library"))
    parent, child = fixture_id("Photonics"), fixture_id("Waveguides")
    store.commit([
        operation("collection", parent, "name", "Photonics"),
        operation("collection", parent, "icon", "atom"),
        operation("collection", child, "name", "Waveguides"),
        operation("collection", child, "icon", "microscope"),
        operation("collection", child, "parent_id", parent),
        operation("collection", fixture_id("Reading list"), "name", "Reading list"),
    ])
    examples = [
        ("Mapping light in optical fibers", ["Chen, Kai", "Franco, Ana"], 2025, child,
         ["Optical fibers.pdf", "Calibration tables.pdf"]),
        ("A compact pulse spectrometer", ["Lin, Ada"], 2024, parent, ["Spectrometer.pdf"]),
        ("Measuring thin films", ["Shah, Dev"], 2023, None, []),
    ]
    for title, authors, year, folder, files in examples:
        paper = fixture_id(title)
        metadata = {
            "title": title, "authors": authors, "year": year, "publication": "Optics Quarterly",
            "added_at": f"{year}-03-01T10:00:00Z", "favorite": folder == child,
            "tags": ["optics", "instrumentation"], "citation_key": f"{authors[0].split(',')[0]}{year}",
            "abstract": "We compare optical measurements at three wavelengths using a common reference.",
        }
        ops = [operation("article", paper, field, value) for field, value in metadata.items()]
        if folder:
            ops.append(operation("membership", f"{folder}:{paper}", "present", True))
        for index, name in enumerate(files):
            attachment = fixture_id(name)
            body = pdf_bytes(Path(name).stem if index else title, "; ".join(authors))
            digest = hashlib.sha256(body).hexdigest()
            store.blob(digest).parent.mkdir(exist_ok=True)
            store.blob(digest).write_bytes(body)
            fields = {"article": paper, "base": digest, "name": name, "format": "pdf",
                      "role": "supplement" if index else "main"}
            ops.extend(operation("attachment", attachment, field, value) for field, value in fields.items())
            if not index and folder == child:
                ops.append(operation("annotation", fixture_id("note"), "data", {
                    "attachment": attachment, "base": digest, "page": 1, "type": "note",
                    "rect": [35, 285, 53, 303], "text": "Check the detector calibration.",
                    "color": [1.0, 0.85, 0.2],
                }))
        store.commit(ops)

    # Keep the three original reader examples first. Synthetic records add
    # metadata traffic only, with deterministic IDs across interrupted runs.
    pending = []
    for number in range(len(examples) + 1, papers + 1):
        paper = fixture_id(f"paper-{number}")
        metadata = {
            "title": f"Optical measurements in sample {number:05d}",
            "authors": ["Taylor, Alex", "Singh, Isha", "Diaz, Cris"],
            "year": 2020, "added_at": "2020-06-01T10:00:00Z",
            "publication": "Synthetic Measurements", "tags": ["test", "sample"],
            "citation_key": f"Sample{number}",
            "abstract": "Instrument readings cover several sample positions and wavelengths. " * 16,
        }
        pending.extend(operation("article", paper, field, value) for field, value in metadata.items())
        pending.append(operation("membership", f"{child}:{paper}", "present", True))
        if (number - len(examples)) % batch_size == 0 or number == papers:
            store.commit(pending)
            pending = []


def library_files(store):
    files = {f"{ROOT}/library.json": canonical({"format": 1, "library": store.library_id})}
    for commit in store.commits():
        files[f"{ROOT}/{_commit_path(commit)}"] = canonical(commit)
        for digest in store.object_refs(commit):
            files[f"{ROOT}/{_object_path(digest)}"] = store.blob(digest).read_bytes()
    return files


def ingest_annotations(store, target, raw):
    change = json.loads(raw)
    if canonical(change) != raw or target != f"{ROOT}/{_commit_path(change)}":
        raise ValueError("Noncanonical change or wrong destination")
    for op in change["ops"]:
        if op["entity"] != "annotation" or op["field"] != "data":
            raise ValueError("Only annotations can be published by the reader")
        mark = op["value"]
        attachment = store.entity("attachment", mark["attachment"])
        if not attachment or attachment["base"] != mark["base"]:
            raise ValueError("Annotation references a different PDF")
        validate_annotation(PdfReader(store.blob(mark["base"])), mark)
    store.ingest(change)
    for op in change["ops"]:
        mark = store.entity("annotation", op["key"])["data"]
        print(f"Desktop accepted {mark['type']} on page {mark['page'] + 1} ({op['key']})", flush=True)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)

    def authorized(self):
        if self.headers.get("Authorization") == AUTH:
            return True
        self.send_error(401)
        return False

    def reply(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if not self.authorized():
            return
        data = self.server.files.get(self.path)
        if data is None:
            self.send_error(404)
            return
        if self.server.delay and self.path.startswith(f"{ROOT}/commits/"):
            time.sleep(self.server.delay)
        mime = "application/pdf" if self.path.endswith(".pdf") else "application/json"
        self.reply(200, mime, data)

    do_HEAD = do_GET

    def do_MKCOL(self):
        if not self.authorized():
            return
        folder = self.path.rstrip("/")
        if not ACTOR.fullmatch(folder):
            return self.send_error(403)
        with self.server.store.lock:
            if folder in self.server.folders:
                return self.send_error(405)
            self.server.folders.add(folder)
        self.reply(201, "text/plain", b"")

    def do_PUT(self):
        if not self.authorized():
            return
        if not STAGE.fullmatch(self.path) or self.headers.get("If-None-Match") != "*":
            return self.send_error(403)
        size = self.headers.get("Content-Length", "")
        if not size.isdecimal() or not 0 < int(size) <= 1024 * 1024:
            return self.send_error(413)
        data = self.rfile.read(int(size))
        if len(data) != int(size):
            return self.send_error(400)
        with self.server.store.lock:
            if self.path in self.server.files:
                return self.send_error(412)
            self.server.files[self.path] = data
        self.reply(201, "text/plain", b"")

    def do_DELETE(self):
        if not self.authorized():
            return
        if not STAGE.fullmatch(self.path):
            return self.send_error(403)
        with self.server.store.lock:
            self.server.files.pop(self.path, None)
        self.reply(204, "text/plain", b"")

    def do_MOVE(self):
        if not self.authorized():
            return
        target = urlsplit(self.headers.get("Destination", ""))
        folder = posixpath.dirname(target.path)
        if (not STAGE.fullmatch(self.path) or not ACTOR.fullmatch(folder)
                or self.headers.get("Overwrite") != "F" or target.scheme != "http"
                or target.netloc != self.headers.get("Host")):
            return self.send_error(403)
        with self.server.store.lock:
            if self.path not in self.server.files or folder not in self.server.folders:
                return self.send_error(409)
            if target.path in self.server.files:
                return self.send_error(412)
            try:
                ingest_annotations(self.server.store, target.path, self.server.files[self.path])
            except (ValueError, KeyError, TypeError) as error:
                self.log_message("Rejected annotation upload: %s", error)
                return self.send_error(400)
            self.server.files[target.path] = self.server.files.pop(self.path)
        self.reply(201, "text/plain", b"")

    def do_PROPFIND(self):
        if not self.authorized():
            return
        # Drain the request before reading a subsequent request on a persistent connection.
        size = self.headers.get("Content-Length", "0")
        if not size.isdecimal() or int(size) > 65536:
            return self.send_error(413)
        self.rfile.read(int(size))
        folder = self.path.rstrip("/")
        if folder not in self.server.folders:
            self.send_error(404)
            return
        entries = [folder]
        if self.headers.get("Depth") == "1":
            with self.server.store.lock:
                paths = self.server.folders | self.server.files.keys()
            entries.extend(sorted(path for path in paths
                                  if posixpath.dirname(path) == folder))
        rows = ['<d:multistatus xmlns:d="DAV:">']
        for entry in entries:
            resource = "<d:collection/>" if entry in self.server.folders else ""
            rows.append(f"<d:response><d:href>{escape(entry)}</d:href><d:propstat>"
                        f"<d:prop><d:resourcetype>{resource}</d:resourcetype></d:prop>"
                        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")
        rows.append("</d:multistatus>")
        self.reply(207, "application/xml", "".join(rows).encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=19281)
    parser.add_argument("--papers", type=int, default=3, help="Total papers, including the three reader examples")
    parser.add_argument("--batch-size", type=int, default=1, help="Synthetic papers per added change record")
    parser.add_argument("--delay", type=float, default=0, help="Seconds to delay each change download")
    parser.add_argument("--keep-alive", action="store_true", help="Reuse HTTP connections for large records")
    args = parser.parse_args()
    if args.keep_alive:
        Fixture.protocol_version = "HTTP/1.1"
    if args.papers < 3 or args.batch_size < 1 or not math.isfinite(args.delay) or args.delay < 0:
        parser.error("Use at least three papers, a positive batch size and a nonnegative delay.")
    with TemporaryDirectory(prefix="elementley-mobile-") as directory:
        store = Store(Path(directory))
        with closing(store.db), ThreadingHTTPServer(("127.0.0.1", args.port), Fixture) as server:
            populate(store, args.papers, args.batch_size)
            server.delay = args.delay
            server.store = store
            server.files = library_files(store)
            server.folders = {ROOT, f"{ROOT}/commits", f"{ROOT}/staging",
                              *(posixpath.dirname(path) for path in server.files)}
            print(f"Share http://127.0.0.1:{server.server_port}/s/demo  Password test", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()

"""Immutable commit and PDF exchange with a Nextcloud WebDAV folder."""

import hashlib
import heapq
import io
import ipaddress
import json
import os
import re
import tempfile
import uuid
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx

from .store import MAX_SYNC_RECORD_BYTES, canonical, commit_id


_DAV = "{DAV:}"
_CHUNK = 1024 * 1024
_IDENTIFIER = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMMIT_NAME = re.compile(r"([0-9]{20})-([0-9a-f]{64})\.json")
_SHARE_LINK = re.compile(r"(.*?)/(?:index\.php/)?s/([A-Za-z0-9_-]+)/?")
_PUBLIC_DAV = re.compile(r".*/public\.php/dav/files/[A-Za-z0-9_-]+(?:/.*)?")
_MAX_SEQUENCE = (1 << 63) - 1
_LISTING = b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'


class SyncError(RuntimeError):
    """The local library is intact, but a DAV exchange could not finish."""


def _file_hash(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        normalized = str(httpx.URL(url))
        origin = _origin(urlsplit(normalized))
    except (ValueError, httpx.InvalidURL) as exc:
        raise SyncError("Enter a valid Nextcloud WebDAV folder URL.") from exc
    if (
        not host or not parsed.path.strip("/") or parsed.query or parsed.fragment
        or parsed.username is not None or parsed.password is not None
        or not (parsed.scheme == "https" or (parsed.scheme == "http" and _is_loopback(host)))
    ):
        raise SyncError("Enter the HTTPS URL of the dedicated WebDAV folder, without credentials or a query.")
    return origin, normalized.rstrip("/")


def _origin(parsed):
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def webdav_connection(url, username):
    """Resolve Nextcloud's public browser link to its authenticated DAV endpoint."""
    parsed = urlsplit(url)
    if "/remote.php/" in parsed.path:
        return url, username
    if _PUBLIC_DAV.fullmatch(parsed.path):
        return url, "anonymous"
    if "/public.php/" in parsed.path:
        return url, username
    share = _SHARE_LINK.fullmatch(parsed.path)
    if share:
        prefix, token = share.groups()
        endpoint = urlunsplit(parsed._replace(path=f"{prefix}/public.php/dav/files/{token}"))
        return endpoint, "anonymous"
    return url, username


def _limited_body(response):
    result = bytearray()
    for block in response.iter_bytes(_CHUNK):
        result.extend(block)
        if len(result) > MAX_SYNC_RECORD_BYTES:
            raise SyncError("A Nextcloud sync record exceeds the supported size.")
    return bytes(result)


def _check(status, accepted, action):
    if status in accepted:
        return
    if status in (401, 403):
        detail = "Check your Nextcloud credentials and folder permissions. A shared link needs editing access."
    elif status in (413, 507):
        detail = "Check the Nextcloud upload limit and available storage."
    elif status == 409:
        detail = "Check that the parent WebDAV folder exists."
    elif 300 <= status < 400:
        detail = "Use the final WebDAV folder URL."
    else:
        detail = "Check the folder and try again."
    raise SyncError(f"{action} failed on Nextcloud (HTTP {status}). {detail}")


class _Dav:
    def __init__(self, client, url):
        self.client = client
        self.origin, self.root = _check_url(url)

    def url(self, path):
        return self.root + ("/" + quote(path, safe="/") if path else "")

    def properties(self, path, depth):
        with self.client.stream(
            "PROPFIND", self.url(path),
            content=_LISTING,
            headers={"Depth": str(depth), "Content-Type": "application/xml"},
        ) as response:
            if response.status_code == 404:
                return None
            _check(response.status_code, {207}, "Listing the sync folder")
            raw = _limited_body(response)
        try:
            xml = raw.decode("utf-8")
            if "<!DOCTYPE" in xml.upper():
                raise SyncError("A Nextcloud folder listing contains an unsupported document type.")
            listing = ElementTree.fromstring(xml)
        except (ElementTree.ParseError, UnicodeDecodeError) as exc:
            raise SyncError("Nextcloud sent an invalid folder listing.") from exc
        if listing.tag != _DAV + "multistatus":
            raise SyncError("Nextcloud sent an unexpected folder listing.")
        expected = unquote(urlsplit(self.url(path)).path).rstrip("/")
        entries = {}
        for item in listing.findall(_DAV + "response"):
            href = item.findtext(_DAV + "href")
            if not href:
                continue
            try:
                location = urlsplit(urljoin(self.url(path) + "/", href))
                same_origin = _origin(location) == self.origin
            except ValueError:
                continue
            if not same_origin:
                continue
            name = unquote(location.path).rstrip("/")
            if name == expected:
                child = ""
            elif name.startswith(expected + "/"):
                child = name[len(expected) + 1:]
                if "/" in child or child in {".", ".."}:
                    continue
            else:
                continue
            for entry in item.findall(_DAV + "propstat"):
                status = entry.findtext(_DAV + "status", "").split()
                if len(status) < 2 or status[1] != "200":
                    continue
                resource = entry.find(f"{_DAV}prop/{_DAV}resourcetype")
                if resource is not None:
                    entries[child] = resource.find(_DAV + "collection") is not None
                    break
        if "" not in entries:
            raise SyncError("Nextcloud did not identify the requested folder in its listing.")
        return entries

    def folder(self, path):
        response = self.client.request("MKCOL", self.url(path))
        if response.status_code == 405:
            properties = self.properties(path, 0)
            if properties and properties[""]:
                return
            raise SyncError("A Nextcloud file occupies a path reserved for a sync folder.")
        _check(response.status_code, {201}, "Creating the sync folder")

    def files(self, path):
        entries = self.properties(path, 1)
        if entries is None or not entries[""]:
            raise SyncError("A required Nextcloud sync folder is missing.")
        return {name: folder for name, folder in entries.items() if name}

    def bytes(self, path, *, missing=False):
        with self.client.stream("GET", self.url(path)) as response:
            if response.status_code == 404 and missing:
                return None
            _check(response.status_code, {200}, "Reading sync metadata")
            return _limited_body(response)

    def digest(self, path, *, output=None, missing=False):
        with self.client.stream("GET", self.url(path)) as response:
            if response.status_code == 404 and missing:
                return None
            _check(response.status_code, {200}, "Verifying a synchronized file")
            digest = hashlib.sha256()
            for block in response.iter_bytes(_CHUNK):
                digest.update(block)
                if output is not None:
                    output.write(block)
            return digest.hexdigest()

    def _discard_stage(self, path):
        try:
            self.client.delete(self.url(path))
        except httpx.TransportError:
            pass

    def publish(self, target, source, size, digest, content_type):
        stage = "staging/" + uuid.uuid4().hex
        needs_cleanup = True
        try:
            response = self.client.put(
                self.url(stage), content=iter(lambda: source.read(_CHUNK), b""),
                headers={"Content-Length": str(size), "Content-Type": content_type, "X-Hash": "sha256"},
            )
            _check(response.status_code, {200, 201, 204}, "Staging a sync file")
            observed = response.headers.get("X-Hash-SHA256")
            if observed is None:
                observed = self.digest(stage)
            if observed.lower() != digest:
                raise SyncError("A staged Nextcloud file failed its SHA-256 integrity check.")
            try:
                moved = self.client.request(
                    "MOVE", self.url(stage),
                    headers={"Destination": self.url(target), "Overwrite": "F"},
                )
            except httpx.TransportError:
                if self.digest(target, missing=True) == digest:
                    return True
                raise
            if moved.status_code == 412:
                return False
            _check(moved.status_code, {201, 204}, "Publishing a sync file")
            needs_cleanup = False
            return True
        finally:
            if needs_cleanup:
                self._discard_stage(stage)

    def publish_json(self, path, data):
        if len(data) > MAX_SYNC_RECORD_BYTES:
            raise SyncError("A local sync record exceeds the supported size.")
        return self.publish(path, io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest(), "application/json")

    def upload_pdf(self, digest, path, *, file_hash=_file_hash, before_repair=None):
        target = _object_path(digest)
        observed = self.digest(target, missing=True)
        if observed is not None:
            if observed != digest:
                raise SyncError("A Nextcloud attachment object has changed since publication.")
            return self.download_pdf(digest, path, file_hash=file_hash, before_replace=before_repair)
        with path.open("rb") as source:
            published = self.publish(target, source, path.stat().st_size, digest, "application/octet-stream")
        if not published and self.digest(target) != digest:
            raise SyncError("A Nextcloud attachment object has changed since publication.")
        return False

    def download_pdf(self, digest, target, *, file_hash=_file_hash, before_replace=None):
        if target.is_file() and file_hash(target) == digest:
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        stage = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix="dav-", suffix=".part", delete=False) as file:
                stage = Path(file.name)
                if self.digest(_object_path(digest), output=file) != digest:
                    raise SyncError("A downloaded attachment failed its SHA-256 integrity check.")
                file.flush()
                os.fsync(file.fileno())
            if before_replace is not None:
                before_replace(digest)
            os.replace(stage, target)
            return True
        finally:
            if stage is not None:
                stage.unlink(missing_ok=True)


def _object_path(digest):
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise SyncError("A synchronized attachment has an invalid digest.")
    return f"objects/{digest}.pdf"


def _decode(raw, label):
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise SyncError(f"Nextcloud returned an invalid {label}.") from exc
    if not isinstance(value, dict):
        raise SyncError(f"Nextcloud returned an invalid {label}.")
    return value


def _library_id(raw):
    descriptor = _decode(raw, "library descriptor")
    remote = descriptor.get("library")
    if (
        type(descriptor.get("format")) is not int or descriptor["format"] != 1
        or not isinstance(remote, str) or not _IDENTIFIER.fullmatch(remote)
    ):
        raise SyncError("The Nextcloud folder has an unsupported library descriptor.")
    return remote


def _initialize(dav, store, local):
    root = dav.properties("", 0)
    if root is None:
        dav.folder("")
    elif not root[""]:
        raise SyncError("The configured Nextcloud path is a file. Choose a dedicated folder.")
    raw = dav.bytes("library.json", missing=True)
    if raw is None:
        library = store.library_id or uuid.uuid4().hex
        dav.folder("staging")
        dav.publish_json("library.json", canonical({"format": 1, "library": library}))
        raw = dav.bytes("library.json")
    remote = _library_id(raw)
    if store.library_id != remote:
        if local:
            raise SyncError("This PC and the Nextcloud folder contain different libraries.")
        store.set_library_id(remote)
    for folder in ("staging", "commits", "objects"):
        dav.folder(folder)
    return remote


def _commit_path(commit):
    return f'commits/{commit["actor"]}/{commit["seq"]:020d}-{commit["id"]}.json'


def _scan(dav):
    result = {}
    seen = set()
    for actor, is_folder in sorted(dav.files("commits").items()):
        if not is_folder or not _IDENTIFIER.fullmatch(actor):
            continue
        for name, is_folder in sorted(dav.files(f"commits/{actor}").items()):
            match = _COMMIT_NAME.fullmatch(name)
            if is_folder or not match:
                continue
            sequence, digest = int(match[1]), match[2]
            key = (actor, sequence)
            if not 0 < sequence <= _MAX_SEQUENCE:
                raise SyncError("A Nextcloud change has an invalid device sequence.")
            if key in seen or digest in result:
                raise SyncError("Nextcloud contains divergent changes with the same device sequence.")
            seen.add(key)
            result[digest] = (actor, sequence, f"commits/{actor}/{name}")
    return result


def _read_commit(dav, entry, digest, library):
    actor, sequence, path = entry
    raw = dav.bytes(path)
    change = _decode(raw, "change record")
    if (
        change.get("id") != digest or change.get("library") != library
        or change.get("actor") != actor or type(change.get("seq")) is not int
        or change["seq"] != sequence or not isinstance(change.get("ops"), list)
        or not isinstance(change.get("parents"), list)
        or any(not isinstance(parent, str) or not _DIGEST.fullmatch(parent) for parent in change["parents"])
        or canonical(change) != raw
        or commit_id({key: value for key, value in change.items() if key != "id"}) != digest
    ):
        raise SyncError("A Nextcloud change record does not match its stored identity.")
    for operation in change["ops"]:
        if not isinstance(operation, dict) or set(operation) != {"entity", "field", "key", "value"}:
            raise SyncError("A Nextcloud change has an invalid operation.")
        if operation["entity"] == "attachment" and operation["field"] == "base" and operation["value"] is not None:
            _object_path(operation["value"])
    return change


def _ready(pending, known):
    """Yield changes only after their parents have been applied or published."""
    required = {}
    waiters = defaultdict(list)
    ready = []
    for key, change in pending.items():
        missing = set(change["parents"]) - known
        required[key] = len(missing)
        for parent in missing:
            waiters[parent].append(key)
        if not missing:
            heapq.heappush(ready, (change["seq"], change["actor"], key))
    while ready:
        _, _, key = heapq.heappop(ready)
        yield pending[key]
        del pending[key]
        for dependent in waiters[key]:
            required[dependent] -= 1
            if required[dependent] == 0:
                change = pending[dependent]
                heapq.heappush(ready, (change["seq"], change["actor"], dependent))


def _listed_object(entries, digest):
    _object_path(digest)
    is_folder = entries.get(f"{digest}.pdf")
    if is_folder:
        raise SyncError("A Nextcloud folder occupies a path reserved for an attachment file.")
    return is_folder is not None


def _exchange(dav, store, verify_commits, file_hash, before_repair, stop=None):
    def checkpoint():
        # Leave completed commits intact. No interruption inside a file publication.
        if stop is not None and stop.is_set():
            raise SyncError("Elementley is closing. Sync will resume on the next launch.")

    checkpoint()
    mirror = store.setting("mirror_documents", True) if hasattr(store, "setting") else True

    def mirror_enabled():
        # A long run can be stopped between files. Enabling the mirror takes
        # effect on the next sync so we also revisit any objects skipped earlier.
        nonlocal mirror
        if mirror and hasattr(store, "setting"):
            mirror = store.setting("mirror_documents", True)
        return mirror

    pending = store.deferred_objects() if hasattr(store, "deferred_objects") else set()
    local = {commit["id"]: commit for commit in store.commits()}
    library = _initialize(dav, store, local)
    remote = _scan(dav)
    remote_sequences = {(entry[0], entry[1]): key for key, entry in remote.items()}
    for digest, change in local.items():
        if remote_sequences.get((change["actor"], change["seq"]), digest) != digest:
            raise SyncError("A local change and a Nextcloud change claim the same device sequence.")

    # A deferred object has already been published, even if its change needs to
    # be republished after a server rollback. Check its listing on every sync.
    checked_downloads = pending | {
        digest for key in local.keys() & remote.keys() for digest in store.object_refs(local[key])
    }
    remote_objects = dav.files("objects") if checked_downloads else None
    deferred = set()
    repaired = 0
    for digest in sorted(checked_downloads):
        checkpoint()
        listed = _listed_object(remote_objects, digest)
        path = store.blob(digest)
        if digest in pending and not path.is_file():
            if not listed:
                raise SyncError("A referenced Nextcloud attachment is missing.")
            if mirror_enabled():
                dav.download_pdf(digest, path, file_hash=file_hash)
            else:
                deferred.add(digest)
        elif not listed and path.is_file() and file_hash(path) == digest:
            # A fresh device still needs the PDF even when all of its change records are already published.
            repaired += dav.upload_pdf(digest, path, file_hash=file_hash, before_repair=before_repair)
        else:
            repaired += dav.download_pdf(digest, path, file_hash=file_hash, before_replace=before_repair)
        if digest in pending and digest not in deferred:
            store.complete_downloads([digest], backfill=True)

    downloads = {}
    for key, entry in remote.items():
        if key not in local:
            checkpoint()
            downloads[key] = _read_commit(dav, entry, key, library)
    uploads = {key: change for key, change in local.items() if key not in remote}
    unpublished_objects = {
        digest for change in uploads.values() for digest in store.object_refs(change)
    } if downloads else set()
    downloaded = 0
    for change in _ready(downloads, set(local)):
        checkpoint()
        for digest in store.object_refs(change) - checked_downloads:
            checkpoint()
            _object_path(digest)
            path = store.blob(digest)
            checked_downloads.add(digest)
            if not mirror_enabled():
                if remote_objects is None:
                    remote_objects = dav.files("objects")
                if not _listed_object(remote_objects, digest):
                    raise SyncError("A referenced Nextcloud attachment is missing.")
                if not path.is_file() and digest not in unpublished_objects:
                    deferred.add(digest)
                    continue
            previously_known = digest in unpublished_objects
            restored = dav.download_pdf(digest, path, file_hash=file_hash,
                                        before_replace=before_repair if previously_known else None)
            repaired += int(restored and previously_known)
        if deferred:
            downloaded += bool(store.ingest(change, remote_objects=deferred))
        else:
            downloaded += bool(store.ingest(change))

    uploaded = 0
    published = set()
    checked_uploads = pending - deferred
    actors = set()
    for change in _ready(uploads, set(remote)):
        checkpoint()
        for digest in store.object_refs(change) - checked_uploads - deferred:
            checkpoint()
            _object_path(digest)
            repaired += int(dav.upload_pdf(digest, store.blob(digest), file_hash=file_hash, before_repair=before_repair))
            checked_uploads.add(digest)
        actor = change["actor"]
        if actor not in actors:
            dav.folder("commits/" + actor)
            actors.add(actor)
        path = _commit_path(change)
        data = canonical(change)
        if not dav.publish_json(path, data) and dav.bytes(path) != data:
            raise SyncError("A Nextcloud change record has changed since publication.")
        uploaded += 1
        published.add(change["id"])

    for key in verify_commits:
        checkpoint()
        if key not in local or key not in remote or key in published:
            continue
        change = local[key]
        if dav.bytes(remote[key][2]) != canonical(change):
            raise SyncError("A Nextcloud change record has changed since publication.")
        for digest in store.object_refs(change) - checked_uploads:
            if dav.digest(_object_path(digest)) != digest:
                raise SyncError("A Nextcloud PDF object has changed since publication.")
            checked_uploads.add(digest)
        published.add(key)

    return {
        "status": "waiting_for_dependencies" if downloads or uploads else "ok",
        "downloaded": downloaded,
        "uploaded": uploaded,
        "repaired": repaired,
        "fetched": store.take_completed_backfill() if hasattr(store, "take_completed_backfill") else 0,
        "waiting": len(downloads) + len(uploads),
        "published": sorted(published),
    }


@contextmanager
def _connection(url, username, password, transport):
    try:
        endpoint, username = webdav_connection(url, username)
        with httpx.Client(
            auth=(username, password), transport=transport,
            timeout=httpx.Timeout(60, connect=10), follow_redirects=False,
            headers={"User-Agent": "PaperLibrary/0.1", "X-Requested-With": "XMLHttpRequest"},
        ) as client:
            yield _Dav(client, endpoint)
    except httpx.TransportError as exc:
        raise SyncError("Could not finish the Nextcloud exchange. Check the connection and retry.") from exc
    except OSError as exc:
        raise SyncError("Could not read or write a local sync file. Check storage and file access.") from exc
    except ValueError as exc:
        raise SyncError(f"Could not apply a library change. {exc}") from exc


def synchronize(store, url, username, password, *, verify_commits=(), transport=None,
                file_hash=_file_hash, before_repair=None, stop=None):
    """Exchange durable changes once and preserve all local work on failure."""
    with _connection(url, username, password, transport) as dav:
        return _exchange(dav, store, verify_commits, file_hash, before_repair, stop)


def fetch_attachment(store, url, username, password, digest, *, transport=None,
                     file_hash=_file_hash, before_repair=None):
    """Read one immutable attachment from the configured library without initializing or writing to DAV."""
    _object_path(digest)
    with _connection(url, username, password, transport) as dav:
        if _library_id(dav.bytes("library.json")) != store.library_id:
            raise SyncError("This PC and the Nextcloud folder contain different libraries.")
        target = store.blob(digest)
        installed = dav.download_pdf(digest, target, file_hash=file_hash,
                                     before_replace=before_repair if target.is_file() else None)
        store.complete_downloads([digest])
        return installed

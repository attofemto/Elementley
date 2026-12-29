"""Immutable commit and PDF exchange with an HTTPS WebDAV folder."""

import errno
import hashlib
import heapq
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import tempfile
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx

from .store import MAX_SYNC_RECORD_BYTES, canonical, commit_id
from .sync_progress import SyncProgress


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
    except (ValueError, httpx.InvalidURL):
        raise SyncError("Enter a valid WebDAV folder URL.") from None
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
    """Keep direct WebDAV URLs intact and translate supported public links."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise SyncError("Enter a valid WebDAV folder URL.") from None
    if "/remote.php/" in parsed.path:
        return url, username
    if _PUBLIC_DAV.fullmatch(parsed.path):
        return url, "anonymous"
    if "/public.php/" in parsed.path:
        return url, username
    share = _SHARE_LINK.fullmatch(parsed.path)
    if share:
        prefix, token = share.groups()
        # A normal account folder can also end in /s/name. Saved short links
        # have the anonymous login, while explicit share paths are unambiguous.
        if username and username != "anonymous" and not parsed.path[len(prefix):].startswith("/index.php/s/"):
            return url, username
        endpoint = urlunsplit(parsed._replace(path=f"{prefix}/public.php/dav/files/{token}"))
        return endpoint, "anonymous"
    return url, username


def _limited_body(response):
    result = bytearray()
    for block in response.iter_bytes(_CHUNK):
        result.extend(block)
        if len(result) > MAX_SYNC_RECORD_BYTES:
            raise SyncError("A remote sync record exceeds the supported size.")
    return bytes(result)


def _transport_detail(error):
    """Classify HTTPX → httpcore → socket/TLS failures without exposing a URL or credentials."""
    if isinstance(error, httpx.ProxyError):
        return "The proxy connection failed. Check the proxy settings and sign-in on this PC."
    if isinstance(error, httpx.ConnectTimeout):
        return "Connecting timed out. Check that the server is online and any required VPN is connected."
    if isinstance(error, httpx.ReadTimeout):
        return "Reading from the WebDAV server timed out. Check the connection and retry when the server responds."
    if isinstance(error, httpx.WriteTimeout):
        return "Sending data to the WebDAV server timed out. Check your upload connection and retry."
    if isinstance(error, httpx.PoolTimeout):
        return "Waiting for a free connection timed out. Wait for other transfers to finish and retry."

    causes = []
    while error is not None and error not in causes:
        causes.append(error)
        error = error.__cause__ or error.__context__
    codes = {code for cause in causes for code in (getattr(cause, "errno", None), getattr(cause, "winerror", None))}
    # Some transports keep only the platform message. Match known reason tokens,
    # but never include any of the original text in the displayed diagnostic.
    message = " ".join(str(cause) for cause in causes).casefold()
    certificate = next((cause for cause in causes if isinstance(cause, ssl.SSLCertVerificationError)), None)
    if certificate is not None or "certificate_verify_failed" in message or "certificate verify failed" in message:
        code = getattr(certificate, "verify_code", None)
        if code in (62, 64) or "hostname mismatch" in message or "ip address mismatch" in message:
            return "The HTTPS certificate does not match the hostname. Use the server name on the certificate."
        if code in (9, 10) or "certificate has expired" in message or "not yet valid" in message:
            return "The HTTPS certificate is outside its valid dates. Check this PC’s clock and the certificate dates."
        return ("The HTTPS certificate could not be verified. Check the server’s certificate chain "
                "and whether its issuing certificate authority is trusted.")
    if any(isinstance(cause, ssl.SSLError) for cause in causes) or "[ssl:" in message:
        return "The TLS handshake failed. Check the server’s HTTPS configuration and port."
    if (any(isinstance(cause, socket.gaierror) for cause in causes) or codes & {11001, 11002, 11003, 11004}
            or "getaddrinfo failed" in message or "name resolution" in message or "name or service not known" in message):
        return ("DNS could not resolve the server name. Check the hostname and network. "
                "If you use Tailscale, check its connection and DNS settings.")
    if (any(isinstance(cause, ConnectionRefusedError) for cause in causes)
            or codes & {errno.ECONNREFUSED, 10061} or "refused" in message or "winerror 10061" in message):
        return "The connection was refused. Check that the server is running and the HTTPS port is correct."
    if (codes & {errno.ENETUNREACH, errno.EHOSTUNREACH, 10051, 10065}
            or "unreachable" in message or "no route to host" in message):
        return "The server is unreachable. Check this PC’s network and connect to any required VPN."
    if codes & {errno.ETIMEDOUT, 10060} or "timed out" in message:
        return "The connection timed out. Check the server and any required VPN, then retry."
    if isinstance(causes[0], httpx.ConnectError):
        return "Could not connect to the WebDAV server. Check the server address, network and any required VPN."
    if isinstance(causes[0], (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
        return "The connection was interrupted. Check the network and retry the transfer."
    return "Check the connection and retry."


def _check(status, accepted, action):
    if status in accepted:
        return
    if status == 401:
        detail = "Sign-in was rejected. Check the share password or your WebDAV username and password."
    elif status == 403:
        detail = "Access was denied. Check the folder permissions. Library sync needs editing access."
    elif status == 404:
        detail = "The file or folder was not found. Check the WebDAV folder URL or share link."
    elif status == 405 or (status == 200 and 207 in accepted):
        detail = "Check that the URL points to a writable WebDAV folder or supported share link."
    elif status == 407:
        detail = "The proxy requires sign-in. Check this PC’s proxy settings."
    elif status in (413, 507):
        detail = "Check the server’s upload limit and available storage."
    elif status == 409:
        detail = "Check that the parent WebDAV folder exists."
    elif status == 423:
        detail = "The file or folder is locked. Wait for other transfers to finish and retry."
    elif status == 429:
        detail = "The server is limiting requests. Wait a few minutes before retrying."
    elif 300 <= status < 400:
        detail = "The server redirected the request. Use the final WebDAV folder URL or share link."
    elif 500 <= status < 600:
        detail = "The server or its gateway returned an error. Check server availability and retry."
    else:
        detail = "Check the folder and try again."
    raise SyncError(f"{action} failed on the WebDAV server (HTTP {status}). {detail}")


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
                raise SyncError("A WebDAV folder listing contains an unsupported document type.")
            listing = ElementTree.fromstring(xml)
        except (ElementTree.ParseError, UnicodeDecodeError) as exc:
            raise SyncError("The WebDAV server sent an invalid folder listing.") from exc
        if listing.tag != _DAV + "multistatus":
            raise SyncError("The WebDAV server sent an unexpected folder listing.")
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
            raise SyncError("The WebDAV server did not identify the requested folder in its listing.")
        return entries

    def folder(self, path):
        response = self.client.request("MKCOL", self.url(path))
        if response.status_code == 405:
            properties = self.properties(path, 0)
            if properties and properties[""]:
                return
            if properties:
                raise SyncError("A remote file occupies a path reserved for a sync folder.")
        _check(response.status_code, {201}, "Creating the sync folder")

    def files(self, path):
        entries = self.properties(path, 1)
        if entries is None or not entries[""]:
            raise SyncError("A required remote sync folder is missing.")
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
                raise SyncError("A staged file on the server failed its SHA-256 integrity check.")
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
                raise SyncError("A remote attachment has changed since publication.")
            return self.download_pdf(digest, path, file_hash=file_hash, before_replace=before_repair)
        with path.open("rb") as source:
            published = self.publish(target, source, path.stat().st_size, digest, "application/octet-stream")
        if not published and self.digest(target) != digest:
            raise SyncError("A remote attachment has changed since publication.")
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
        raise SyncError(f"The WebDAV server returned an invalid {label}.") from exc
    if not isinstance(value, dict):
        raise SyncError(f"The WebDAV server returned an invalid {label}.")
    return value


def _library_id(raw):
    descriptor = _decode(raw, "library descriptor")
    remote = descriptor.get("library")
    if (
        type(descriptor.get("format")) is not int or descriptor["format"] != 1
        or not isinstance(remote, str) or not _IDENTIFIER.fullmatch(remote)
    ):
        raise SyncError("The sync folder has an unsupported library descriptor.")
    return remote


def _initialize(dav, store, local):
    root = dav.properties("", 1)
    if root is None:
        dav.folder("")
    elif not root[""]:
        raise SyncError("The configured WebDAV path is a file. Choose a dedicated folder.")
    raw = dav.bytes("library.json", missing=True)
    if raw is None:
        library = store.library_id or uuid.uuid4().hex
        dav.folder("staging")
        dav.publish_json("library.json", canonical({"format": 1, "library": library}))
        raw = dav.bytes("library.json")
    remote = _library_id(raw)
    if store.library_id != remote:
        if local:
            raise SyncError("This PC and the remote folder contain different libraries.")
        store.set_library_id(remote)
    for folder in ("staging", "commits", "objects"):
        if not root or not root.get(folder):
            dav.folder(folder)
    return remote


def _commit_path(commit):
    return f'commits/{commit["actor"]}/{commit["seq"]:020d}-{commit["id"]}.json'


def _scan(dav, progress):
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
                raise SyncError("A remote change has an invalid device sequence.")
            if key in seen or digest in result:
                raise SyncError("The sync folder contains divergent changes with the same device sequence.")
            seen.add(key)
            result[digest] = (actor, sequence, f"commits/{actor}/{name}")
        progress.update(remote=len(result))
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
        raise SyncError("A remote change record does not match its stored identity.")
    for operation in change["ops"]:
        if not isinstance(operation, dict) or set(operation) != {"entity", "field", "key", "value"}:
            raise SyncError("A remote change has an invalid operation.")
        if operation["entity"] == "attachment" and operation["field"] == "base" and operation["value"] is not None:
            _object_path(operation["value"])
    return change


# Only HTTP reads and canonical/hash verification run in parallel. Consume the
# bounded window in submission order so a slow request cannot build a backlog
# or reorder a device's changes. Only the sync thread touches SQLite.
_DOWNLOAD_WORKERS = 4


def _prefetch(dav, missing, library, checkpoint, progress):
    # Interleave devices by sequence so a device waiting for a parent from
    # another device does not keep the entire catalog waiting behind it.
    keys = iter(sorted(missing, key=lambda key: missing[key][1]))
    with ThreadPoolExecutor(max_workers=_DOWNLOAD_WORKERS, thread_name_prefix="elementley-dav") as pool:
        window = deque()

        def schedule():
            key = next(keys, None)
            if key is not None:
                checkpoint()
                window.append(pool.submit(_read_commit, dav, missing[key], key, library))

        try:
            for _ in range(min(_DOWNLOAD_WORKERS, len(missing))):
                schedule()
            verified = 0
            while window:
                checkpoint()
                change = window.popleft().result()
                verified += 1
                progress.update(downloaded=verified)
                schedule()
                yield change
        finally:
            for task in window:
                task.cancel()


def _ready(incoming, known):
    """Stream ready records, waking dependents only after their parents have been applied."""
    waiters = defaultdict(list)
    required = {}
    ready = []
    for change in incoming:
        missing = set(change["parents"]) - known
        if missing:
            required[change["id"]] = len(missing)
            for parent in missing:
                waiters[parent].append(change)
            continue
        ready.append((change["seq"], change["actor"], change["id"], change))
        while ready:
            _, _, key, current = heapq.heappop(ready)
            yield current
            known.add(key)
            for dependent in waiters.pop(key, ()):
                child = dependent["id"]
                required[child] -= 1
                if not required[child]:
                    del required[child]
                    heapq.heappush(ready, (dependent["seq"], dependent["actor"], child, dependent))


def _listed_object(entries, digest):
    _object_path(digest)
    is_folder = entries.get(f"{digest}.pdf")
    if is_folder:
        raise SyncError("A remote folder occupies a path reserved for an attachment file.")
    return is_folder is not None


def _exchange(dav, store, verify_commits, file_hash, before_repair, stop, progress):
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
    progress.update("scanning")
    remote = _scan(dav, progress)
    missing = {key: entry for key, entry in remote.items() if key not in local}
    progress.update(remote=len(remote), missing=len(missing))
    remote_sequences = {(entry[0], entry[1]): key for key, entry in remote.items()}
    for digest, change in local.items():
        if remote_sequences.get((change["actor"], change["seq"]), digest) != digest:
            raise SyncError("A local change and a remote change claim the same device sequence.")

    # A deferred object has already been published, even if its change needs to
    # be republished after a server rollback. Check its listing on every sync.
    checked_downloads = pending | {
        digest for key in local.keys() & remote.keys() for digest in store.object_refs(local[key])
    }
    progress.update("checking_files", files=len(checked_downloads))
    remote_objects = dav.files("objects") if checked_downloads else None
    deferred = set()
    repaired = 0
    for index, digest in enumerate(sorted(checked_downloads), 1):
        checkpoint()
        listed = _listed_object(remote_objects, digest)
        path = store.blob(digest)
        if digest in pending and not path.is_file():
            if not listed:
                raise SyncError("A referenced remote attachment is missing.")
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
        progress.update(checked=index)

    uploads = {key: change for key, change in local.items() if key not in remote}
    unpublished_objects = {
        digest for change in uploads.values() for digest in store.object_refs(change)
    } if missing else set()
    downloaded = 0

    def ingest(change):
        nonlocal remote_objects, repaired
        checkpoint()
        progress.update("ingesting")
        for digest in store.object_refs(change) - checked_downloads:
            checkpoint()
            _object_path(digest)
            path = store.blob(digest)
            checked_downloads.add(digest)
            progress.update("checking_files", files=len(checked_downloads))
            if not mirror_enabled():
                if remote_objects is None:
                    remote_objects = dav.files("objects")
                if not _listed_object(remote_objects, digest):
                    raise SyncError("A referenced remote attachment is missing.")
                if not path.is_file() and digest not in unpublished_objects:
                    deferred.add(digest)
                    progress.update(checked=len(checked_downloads))
                    continue
            previously_known = digest in unpublished_objects
            restored = dav.download_pdf(digest, path, file_hash=file_hash,
                                        before_replace=before_repair if previously_known else None)
            repaired += int(restored and previously_known)
            progress.update(checked=len(checked_downloads))
        progress.update("ingesting")
        if deferred:
            return store.ingest(change, remote_objects=deferred)
        return store.ingest(change)

    if missing:
        progress.update("downloading")
        with closing(_prefetch(dav, missing, library, checkpoint, progress)) as stream:
            for change in _ready(stream, set(local)):
                downloaded += bool(ingest(change))
                progress.update("downloading", ingested=downloaded)

    progress.update("uploading")
    uploaded = 0
    published = set()
    checked_uploads = pending - deferred
    actors = set()
    for change in _ready(uploads.values(), set(remote)):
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
            raise SyncError("A remote change record has changed since publication.")
        uploaded += 1
        progress.update(uploaded=uploaded)
        published.add(change["id"])

    progress.update("verifying")
    for key in verify_commits:
        checkpoint()
        if key not in local or key not in remote or key in published:
            continue
        change = local[key]
        if dav.bytes(remote[key][2]) != canonical(change):
            raise SyncError("A remote change record has changed since publication.")
        for digest in store.object_refs(change) - checked_uploads:
            if dav.digest(_object_path(digest)) != digest:
                raise SyncError("A remote PDF has changed since publication.")
            checked_uploads.add(digest)
        published.add(key)

    waiting = len(missing) - downloaded + len(uploads) - uploaded
    return {
        "status": "waiting_for_dependencies" if waiting else "ok",
        "downloaded": downloaded,
        "uploaded": uploaded,
        "repaired": repaired,
        "fetched": store.take_completed_backfill() if hasattr(store, "take_completed_backfill") else 0,
        "waiting": waiting,
        "published": sorted(published),
    }


def _client(username, password, transport):
    try:
        return httpx.Client(
            auth=(username, password), transport=transport,
            timeout=httpx.Timeout(60, connect=10), follow_redirects=False,
            headers={"User-Agent": "PaperLibrary/0.1", "X-Requested-With": "XMLHttpRequest"},
        )
    except (ValueError, httpx.InvalidURL, ImportError):
        # HTTPX configuration errors can include the entire authenticated proxy URL.
        raise SyncError("Could not configure the connection. Check the proxy settings on this PC.") from None
    except OSError:
        raise SyncError("Could not load the HTTPS trust settings. Check the certificate bundle on this PC.") from None


@contextmanager
def _connection(url, username, password, transport):
    try:
        endpoint, username = webdav_connection(url, username)
        with _client(username, password, transport) as client:
            yield _Dav(client, endpoint)
    except (httpx.HTTPError, socket.gaierror, ssl.SSLError, ConnectionError, TimeoutError) as exc:
        raise SyncError(f"Could not finish WebDAV sync. {_transport_detail(exc)}") from None
    except httpx.InvalidURL:
        raise SyncError("Check the WebDAV folder URL and the proxy address on this PC.") from None
    except OSError:
        raise SyncError("Could not read or write a local sync file. Check storage and file access.") from None
    except ValueError:
        raise SyncError("Could not apply a library change. Check the sync folder and library history.") from None


def synchronize(store, url, username, password, *, verify_commits=(), transport=None,
                file_hash=_file_hash, before_repair=None, stop=None, progress=None):
    """Exchange durable changes once and preserve all local work on failure."""
    progress = progress or SyncProgress()
    with _connection(url, username, password, transport) as dav:
        return _exchange(dav, store, verify_commits, file_hash, before_repair, stop, progress)


def probe_webdav(url, username, password, *, transport=None):
    """Check folder access and identify an existing library without creating or changing anything."""
    with _connection(url, username, password, transport) as dav:
        root = dav.properties("", 0)
        if root is None:
            raise SyncError("The WebDAV server could not find this folder (HTTP 404). Check the folder URL and permissions.")
        if not root[""]:
            raise SyncError("This URL points to a file. Choose a dedicated WebDAV folder.")
        raw = dav.bytes("library.json", missing=True)
        return _library_id(raw) if raw is not None else None


def fetch_attachment(store, url, username, password, digest, *, transport=None,
                     file_hash=_file_hash, before_repair=None):
    """Read one immutable attachment from the configured library without initializing or writing to DAV."""
    _object_path(digest)
    with _connection(url, username, password, transport) as dav:
        if _library_id(dav.bytes("library.json")) != store.library_id:
            raise SyncError("This PC and the remote folder contain different libraries.")
        target = store.blob(digest)
        installed = dav.download_pdf(digest, target, file_hash=file_hash,
                                     before_replace=before_repair if target.is_file() else None)
        store.complete_downloads([digest])
        return installed

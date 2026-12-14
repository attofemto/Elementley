"""Read-only, user-approved migration from the Mendeley API and a local archive."""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
import secrets
import stat
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit

import httpx
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .pdfs import read_only
from .store import canonical, normalize_library_timestamp, stable_id


API_ORIGIN = "https://api.mendeley.com"
PILOT_DOCUMENT_LIMIT = 25
PILOT_RESOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
DOI_PREFIX = re.compile(r"^(?:https?://(?:(?:dx\.)?doi\.org)/|doi:\s*)", re.I)


class MendeleyError(ValueError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class OAuthSession:
    """Authorize API reads and delegate optional refresh-token storage to the caller."""

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str,
                 *, transport: httpx.BaseTransport | None = None,
                 remembered_refresh_token: str | None = None,
                 on_credentials: Callable[[dict[str, str]], None] | None = None):
        callback = urlsplit(redirect_uri)
        if (callback.scheme not in {"http", "https"} or
                callback.hostname not in {"127.0.0.1", "localhost", "::1"} or
                callback.username is not None or callback.fragment or callback.query):
            raise MendeleyError("The Mendeley callback must be a registered loopback URL.")
        if not client_id.strip() or not client_secret.strip():
            raise MendeleyError("Enter the Mendeley application ID and secret.")
        if remembered_refresh_token is not None and (
            not isinstance(remembered_refresh_token, str) or not re.fullmatch(r"\S+", remembered_refresh_token)
        ):
            raise MendeleyError("The remembered Mendeley sign-in is invalid.")
        self._client_id = client_id.strip()
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._transport = transport
        self._state: str | None = None
        self._state_deadline = 0.0
        self._access_token: str | None = None
        self._refresh_token = remembered_refresh_token
        self._on_credentials = on_credentials
        self._token_deadline = 0.0

    @property
    def connected(self) -> bool:
        return self._access_token is not None or self._refresh_token is not None

    @property
    def pending(self) -> bool:
        return self._state is not None and time.monotonic() <= self._state_deadline

    def remembered_credentials(self) -> dict[str, str] | None:
        if self._refresh_token is None:
            return None
        return {"client_id": self._client_id, "client_secret": self._client_secret, "refresh_token": self._refresh_token}

    def remember_signin(self, on_credentials: Callable[[dict[str, str]], None]) -> None:
        """Store the active sign-in and report subsequent refresh-token rotations."""
        credentials = self.remembered_credentials()
        if credentials is None:
            raise MendeleyError("Sign in to Mendeley again before remembering this connection.")
        on_credentials(credentials)
        self._on_credentials = on_credentials

    def authorization_url(self) -> str:
        if not self._client_secret:
            raise MendeleyError("Start a new Mendeley migration to sign in again.")
        self._state = secrets.token_urlsafe(32)
        self._state_deadline = time.monotonic() + 900
        return API_ORIGIN + "/oauth/authorize?" + urlencode({
            "response_type": "code",
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "scope": "all",
            "state": self._state,
        })

    def _require_state(self, state: str) -> None:
        if not self.pending or not hmac.compare_digest(self._state.encode(), state.encode()):
            raise MendeleyError("The Mendeley sign-in session has expired or does not match.")

    def authorize(self, code: str, state: str) -> None:
        self._require_state(state)
        self._state = None
        try:
            if not code:
                raise MendeleyError("Mendeley did not return an authorization code.")
            with self._client() as client:
                self._exchange(client, "authorization_code", code=code)
        except MendeleyError:
            self.disconnect()
            raise

    def deny(self, state: str) -> None:
        self._require_state(state)
        self.disconnect()

    def disconnect(self) -> None:
        self._access_token = None
        self._refresh_token = None
        self._on_credentials = None
        self._state = None
        self._state_deadline = 0.0
        self._client_id = ""
        self._client_secret = ""
        self._token_deadline = 0.0

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=40.0, transport=self._transport, follow_redirects=False)

    def _exchange(self, client: httpx.Client, grant: str, **fields: str) -> None:
        try:
            response = client.post(
                API_ORIGIN + "/oauth/token",
                auth=(self._client_id, self._client_secret),
                data={"grant_type": grant, "redirect_uri": self._redirect_uri, **fields},
            )
        except httpx.RequestError as exc:
            raise MendeleyError("Could not reach the Mendeley sign-in service.") from exc
        if not response.is_success:
            raise MendeleyError(f"Mendeley sign-in failed (HTTP {response.status_code}).", response.status_code)
        try:
            payload = response.json()
            token = payload["access_token"]
            lifetime = int(payload.get("expires_in", 3600))
            if not isinstance(token, str) or not token or re.search(r"\s", token):
                raise ValueError("Invalid bearer token")
        except (ValueError, KeyError, TypeError) as exc:
            raise MendeleyError("Mendeley returned an invalid sign-in response.") from exc
        self._access_token = token
        self._token_deadline = time.monotonic() + max(0, lifetime - 30)
        refresh = payload.get("refresh_token")
        if isinstance(refresh, str) and re.fullmatch(r"\S+", refresh):
            self._refresh_token = refresh
            if self._on_credentials is not None and (credentials := self.remembered_credentials()) is not None:
                self._on_credentials(credentials)

    def _get(self, client: httpx.Client, url: str, resource: str, *, redirect: bool = False) -> httpx.Response:
        if not self.connected:
            raise MendeleyError("Sign in to Mendeley before previewing the migration.")
        try:
            if self._refresh_token and (self._access_token is None or time.monotonic() >= self._token_deadline):
                self._exchange(client, "refresh_token", refresh_token=self._refresh_token)
            headers = {} if redirect else {"Accept": f"application/vnd.mendeley-{resource}.1+json"}
            for attempt in range(2):
                headers["Authorization"] = f"Bearer {self._access_token}"
                response = client.get(url, headers=headers)
                if response.status_code != 401 or not self._refresh_token or attempt:
                    break
                self._exchange(client, "refresh_token", refresh_token=self._refresh_token)
        except httpx.RequestError as exc:
            raise MendeleyError(f"Could not read the Mendeley {resource} collection.") from exc
        if not response.is_success and not (redirect and response.status_code == 303):
            raise MendeleyError(
                f"Mendeley could not return {resource} records (HTTP {response.status_code}).",
                response.status_code,
            )
        return response

    def attachment_redirect(self, path: str) -> httpx.Response:
        if not re.fullmatch(r"/files/[A-Za-z0-9][A-Za-z0-9_-]{0,127}", path):
            raise MendeleyError("Invalid Mendeley attachment identifier.")
        with self._client() as client:
            return self._get(client, API_ORIGIN + path, "file", redirect=True)

    def attachment_snapshot(self) -> dict:
        with self._client() as client:
            files = self._pages(client, "/files?limit=100", "file")
            try:
                annotations = self._pages(client, "/annotations?limit=100", "annotation")
            except MendeleyError as error:
                if error.status not in {403, 404, 410}:
                    raise
                return {"files": files, "annotations": [], "warnings": [str(error)]}
        return {"files": files, "annotations": annotations, "warnings": []}

    def _pages(self, client: httpx.Client, path: str, resource: str, *,
               personal_folders: bool = False) -> list[dict]:
        url = API_ORIGIN + path
        target_path = urlsplit(url).path
        document_scope = parse_qs(urlsplit(url).query).get("document_id")
        seen: set[str] = set()
        rows = []
        while url:
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.netloc.lower() not in
                    {"api.mendeley.com", "api.mendeley.com:443"} or
                    parts.fragment or parts.path != target_path or url in seen):
                raise MendeleyError("Mendeley returned an unexpected or repeated pagination link.")
            if document_scope and parse_qs(parts.query).get("document_id") != document_scope:
                raise MendeleyError("Mendeley pagination left the selected document.")
            if personal_folders:
                # Mendeley includes its forward ordering defaults in next links.
                params = parse_qs(parts.query, keep_blank_values=True)
                if (params.keys() - {"limit", "marker", "reverse", "order"} or
                        params.get("reverse", ["false"]) != ["false"] or
                        params.get("order", ["asc"]) != ["asc"]):
                    raise MendeleyError("Mendeley pagination left the personal folder listing.")
            seen.add(url)
            response = self._get(client, url, resource)
            try:
                payload = response.json()
            except ValueError as exc:
                raise MendeleyError(f"Mendeley returned invalid {resource} data.") from exc
            if resource == "annotation" and isinstance(payload, dict) and payload.get("id"):
                payload = [payload]
            if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
                raise MendeleyError(f"Mendeley returned an unexpected {resource} collection.")
            rows.extend(payload)
            next_url = response.links.get("next", {}).get("url")
            url = urljoin(url, next_url) if next_url else ""
        return rows

    def _pilot_collections(self, client: httpx.Client, document_ids: set[str]) -> tuple[list[dict], dict[str, list[str]]]:
        if not document_ids:
            return [], {}
        folders = {}
        for row in self._pages(client, "/folders?limit=100", "folder", personal_folders=True):
            folder_id = row.get("id")
            if folder_id == "root" or row.get("group_id"):
                continue
            if not isinstance(folder_id, str) or not PILOT_RESOURCE_ID.fullmatch(folder_id):
                raise MendeleyError("Mendeley returned an invalid personal folder identifier.")
            parent_id = _text(row.get("parent_id"))
            folder = {"id": folder_id, "name": _text(row.get("name")),
                      "parent_id": None if parent_id in {"", "root"} else parent_id}
            if folder_id in folders and folder != folders[folder_id]:
                raise MendeleyError("Mendeley returned conflicting information about a personal folder.")
            folders[folder_id] = folder

        direct = {}
        for folder_id in folders:
            path = f"/folders/{quote(folder_id, safe='')}/documents?limit=100"
            rows = self._pages(client, path, "document", personal_folders=True)
            members = {value for row in rows if isinstance(value := row.get("id"), str) and value in document_ids}
            if members:
                direct[folder_id] = sorted(members)

        kept = {}
        for folder_id in direct:
            trail, visited = [], set()
            ancestor = folder_id
            while ancestor and ancestor not in kept:
                if ancestor in visited:
                    raise MendeleyError("A Mendeley pilot collection has a cycle in its parent folders.")
                if ancestor not in folders:
                    raise MendeleyError("A Mendeley pilot collection has a missing personal parent folder.")
                visited.add(ancestor)
                trail.append(ancestor)
                ancestor = folders[ancestor]["parent_id"]
            for ancestor in reversed(trail):
                kept[ancestor] = folders[ancestor]
        return list(kept.values()), {folder_id: direct.get(folder_id, []) for folder_id in kept}

    def _pilot_snapshot(self, client: httpx.Client, document_ids: tuple[str, ...]) -> dict:
        snapshot = {"documents": [], "folders": [], "memberships": {}, "files": [], "annotations": [], "warnings": []}
        for document_id in document_ids:
            path = f"/documents/{quote(document_id, safe='')}?view=all"
            try:
                response = self._get(client, API_ORIGIN + path, "document")
            except MendeleyError as exc:
                if exc.status not in {403, 404, 410}:
                    raise
                snapshot["warnings"].append(f"Could not read Mendeley pilot document {document_id}: {exc}")
                continue
            try:
                document = response.json()
            except ValueError as exc:
                raise MendeleyError("Mendeley returned invalid pilot document data.") from exc
            if not isinstance(document, dict) or document.get("id") != document_id:
                raise MendeleyError("Mendeley returned a different document than the selected pilot paper.")
            snapshot["documents"].append(document)
            for key, resource in (("files", "file"), ("annotations", "annotation")):
                path = f"/{key}?" + urlencode({"document_id": document_id})
                try:
                    rows = self._pages(client, path, resource)
                except MendeleyError as exc:
                    if exc.status not in {403, 404, 410}:
                        raise
                    snapshot["warnings"].append(f"Could not read {key} for Mendeley pilot document {document_id}: {exc}")
                    continue
                if any(row.get("document_id") != document_id for row in rows):
                    raise MendeleyError(f"Mendeley returned {resource} data for a different pilot paper.")
                snapshot[key].extend(rows)
        return snapshot

    def snapshot(self, *, document_ids: tuple[str, ...] | None = None, include_collections: bool = False) -> dict:
        if document_ids is not None and (
            not 1 <= len(document_ids) <= PILOT_DOCUMENT_LIMIT or
            any(not isinstance(value, str) or not PILOT_RESOURCE_ID.fullmatch(value)
                for value in document_ids) or len(set(document_ids)) != len(document_ids)
        ):
            raise MendeleyError(f"Choose between 1 and {PILOT_DOCUMENT_LIMIT} distinct existing pilot papers.")
        with self._client() as client:
            if document_ids is not None:
                snapshot = self._pilot_snapshot(client, document_ids)
                if include_collections:
                    returned_ids = {row["id"] for row in snapshot["documents"]}
                    snapshot["folders"], snapshot["memberships"] = self._pilot_collections(client, returned_ids)
                return snapshot
            documents = self._pages(client, "/documents?view=all&limit=100", "document")
            folders = self._pages(client, "/folders?limit=100", "folder")
            memberships = {}
            for folder in folders:
                folder_id = _text(folder.get("id"))
                if folder_id:
                    path = f"/folders/{quote(folder_id, safe='')}/documents?limit=100"
                    memberships[folder_id] = [row["id"] for row in self._pages(client, path, "document")
                                              if row.get("id")]
            snapshot = {"documents": documents, "folders": folders, "memberships": memberships,
                        "warnings": []}
            for key, resource in (("files", "file"), ("annotations", "annotation")):
                try:
                    snapshot[key] = self._pages(client, f"/{key}?limit=100", resource)
                except MendeleyError as exc:
                    if exc.status not in {403, 404, 410}:
                        raise
                    snapshot[key] = []
                    snapshot["warnings"].append(str(exc))
            return snapshot

    def preview(self, archive_root: Path, inspect_pdf: Callable[[Path], dict] | None, *,
                document_ids: tuple[str, ...] | None = None, archive_paths: tuple[Path, ...] | None = None,
                include_collections: bool = False) -> dict:
        snapshot = self.snapshot(document_ids=document_ids, include_collections=include_collections)
        return build_preview(snapshot, archive_root, inspect_pdf, archive_paths=archive_paths)


@dataclass(frozen=True)
class ArchivePdf:
    path: Path
    sha1: str
    sha256: str
    size: int

    def preview_fields(self) -> dict:
        return {"path": str(self.path), "sha1": self.sha1, "sha256": self.sha256, "size": self.size}


def _signature(file_stat: os.stat_result) -> tuple:
    return file_stat.st_dev, file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns


def _reparse(file_stat: os.stat_result) -> bool:
    return stat.S_ISLNK(file_stat.st_mode) or bool(
        getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _hash_pdf(path: Path) -> ArchivePdf:
    start = path.lstat()
    if not stat.S_ISREG(start.st_mode) or _reparse(start):
        raise ValueError("The archive entry is not a regular PDF file.")
    legacy = hashlib.sha1(usedforsecurity=False)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        header = stream.read(1024)
        if b"%PDF-" not in header:
            raise ValueError("The file has no PDF header.")
        legacy.update(header)
        digest.update(header)
        while block := stream.read(1024 * 1024):
            legacy.update(block)
            digest.update(block)
        end = os.fstat(stream.fileno())
    if _signature(start) != _signature(end) or _signature(end) != _signature(path.lstat()):
        raise ValueError("The file changed during the scan.")
    return ArchivePdf(path, legacy.hexdigest(), digest.hexdigest(), end.st_size)


def _scan_archive(root: Path, warnings: list[str]) -> list[ArchivePdf]:
    if not root.is_dir():
        raise ValueError("Choose an existing folder for the local PDF archive.")
    files = []

    def inaccessible(exc: OSError) -> None:
        warnings.append(f"Could not list archive folder {exc.filename}.")

    for directory, subdirectories, names in os.walk(root, onerror=inaccessible, followlinks=False):
        folder = Path(directory)
        allowed = []
        for name in sorted(subdirectories, key=lambda value: (value.casefold(), value)):
            path = folder / name
            try:
                if not _reparse(path.lstat()):
                    allowed.append(name)
            except OSError:
                warnings.append(f"Could not access archive folder {path}.")
        subdirectories[:] = allowed
        for name in sorted(names, key=lambda value: (value.casefold(), value)):
            path = folder / name
            if path.suffix.casefold() != ".pdf":
                continue
            try:
                files.append(_hash_pdf(path))
            except (OSError, ValueError) as exc:
                warnings.append(f"Skipped {path}: {exc}")
    return files


def verify_attachment(archive_root: Path, candidate: dict) -> Path:
    """Reject paths or bytes that no longer match the server-held preview."""
    root = Path(archive_root).resolve(strict=True)
    path = Path(candidate["path"])
    if not path.is_absolute():
        raise ValueError("A migration selection must identify a scanned archive file.")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or resolved != path or _reparse(path.lstat()):
        raise ValueError("The selected PDF is outside the archive or no longer a regular archive file.")
    if _hash_pdf(resolved).sha256 != candidate.get("sha256"):
        raise ValueError("The selected PDF changed since the migration preview. Scan it again.")
    return resolved


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def attachment_selection_id(document_id: str, file_id: str) -> str:
    """Identify a preview row independently of Mendeley's bare file ID."""
    pair = canonical((document_id, file_id)).decode("utf-8")
    return "attachment:" + stable_id("mendeley-attachment-selection", pair)


def _declared_file_size(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def _doi(value: Any) -> str:
    normalized = DOI_PREFIX.sub("", unquote(_text(value))).strip().casefold()
    return normalized if re.fullmatch(r"10\.\d{4,9}/\S+", normalized) else ""


def _metadata(row: dict) -> dict:
    authors = []
    for person in row.get("authors") or []:
        if isinstance(person, dict):
            first = _text(person.get("first_name"))
            last = _text(person.get("last_name"))
            name = f"{last}, {first}" if first and last else first or last
        else:
            name = _text(person)
        if name:
            authors.append(name)
    tags = [_text(value) for field in ("tags", "keywords")
            if isinstance(row.get(field), list) for value in row[field]]
    identifiers = row.get("identifiers")
    doi = identifiers.get("doi") if isinstance(identifiers, dict) else None
    try:
        year = int(row.get("year"))
        if not 1 <= year <= 9999:
            year = None
    except (TypeError, ValueError):
        year = None
    added_at = normalize_library_timestamp(row.get("created"))
    return {
        "title": _text(row.get("title")), "authors": authors, "year": year,
        "publication": _text(row.get("source")), "type": _text(row.get("type")) or "generic",
        "doi": _doi(doi or row.get("doi")),
        "tags": list(dict.fromkeys(value for value in tags if value)),
        **{field: row[source] for source, field in (("starred", "favorite"), ("read", "read"))
           if type(row.get(source)) is bool},
        **{key: _text(row.get(key)) for key in ("abstract", "citation_key", "pages", "publisher")},
        **{key: str(row[key]) for key in ("volume", "issue") if row.get(key) is not None},
        **({"added_at": added_at} if added_at else {}),
    }


def _position(position: dict, reader: PdfReader) -> tuple[int, tuple[float, ...], tuple[float, ...], tuple[float, float]]:
    page_index = position.get("page")
    if type(page_index) is not int or not 1 <= page_index <= len(reader.pages):
        raise ValueError("the page number is outside the PDF")
    page = reader.pages[page_index - 1]
    if page.user_unit != 1:
        raise ValueError("the PDF page uses a non-standard coordinate scale")
    left = max(float(page.cropbox.left), float(page.mediabox.left))
    bottom = max(float(page.cropbox.bottom), float(page.mediabox.bottom))
    right = min(float(page.cropbox.right), float(page.mediabox.right))
    top = min(float(page.cropbox.top), float(page.mediabox.top))
    try:
        x1, y1 = (float(position["top_left"][axis]) for axis in ("x", "y"))
        x2, y2 = (float(position["bottom_right"][axis]) for axis in ("x", "y"))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("the annotation has invalid coordinates") from exc
    if not all(math.isfinite(value) for value in (x1, y1, x2, y2, left, bottom, right, top)):
        raise ValueError("the annotation or page has non-finite coordinates")
    x_low, x_high = sorted((x1, x2))
    y_low, y_high = sorted((y1, y2))
    if left >= right or bottom >= top or not (left <= x_low <= x_high <= right and
                                               bottom <= y_low <= y_high <= top):
        raise ValueError("the annotation coordinates lie outside the visible page")
    return page_index - 1, (x_low, y_low, x_high, y_high), (left, bottom, right, top), (x1, y1)


def convert_annotation(row: dict, reader: PdfReader) -> list[dict]:
    """Convert one-based PDF positions on the exact attachment revision."""
    source_type = _text(row.get("type"))
    if source_type == "note":
        raise ValueError("it is a document-level note without a PDF position")
    if source_type not in {"", "sticky_note", "highlight", "highlight_rectangle"}:
        raise ValueError(f"Elementley cannot preserve the annotation type {source_type}")
    source_id = _text(row.get("id"))
    positions = row.get("positions")
    if not source_id or not isinstance(positions, list) or not positions:
        raise ValueError("the annotation has no identifier or positioned content")
    if source_type == "sticky_note" and len(positions) != 1:
        raise ValueError("the sticky note has more than one PDF position")
    groups = defaultdict(list)
    for position in positions:
        if not isinstance(position, dict):
            raise ValueError("the annotation has invalid geometry")
        page, rect, bounds, anchor = _position(position, reader)
        groups[page].append((rect, bounds, anchor))
    color = row.get("color") or {}
    channels = [color.get(key) for key in ("r", "g", "b")] if isinstance(color, dict) else []
    rgb = [value / 255 for value in channels] if len(channels) == 3 and all(
        type(value) is int and 0 <= value <= 255 for value in channels) else None
    annotations = []
    for page, page_positions in sorted(groups.items()):
        rects = [rect for rect, _, _ in page_positions]
        dimensions = [(right - left, top - bottom) for left, bottom, right, top in rects]
        if source_type == "sticky_note" and dimensions != [(0, 0)]:
            raise ValueError("the sticky note position must be a point with zero width and height")
        annotation = {
            "id": source_id if len(groups) == 1 else f"{source_id}-page-{page + 1}",
            "source_id": source_id, "page": page,
            "text": _text(row.get("text")),
        }
        if rgb is not None:
            annotation["color"] = rgb
        if source_type == "sticky_note" or (not source_type and dimensions == [(0, 0)]):
            x, y = page_positions[0][2]
            left, bottom, right, top = page_positions[0][1]
            width, height = min(18, right - left), min(18, top - bottom)
            x, y = min(x, right - width), min(y, top - height)
            annotation.update(type="note", rect=[x, y, x + width, y + height])
        elif all(width > 0 and height > 0 for width, height in dimensions):
            quads = []
            for left, bottom, right, top in rects:
                quads.extend((left, top, right, top, left, bottom, right, bottom))
            annotation.update(type="highlight", quads=quads, rect=[
                min(rect[0] for rect in rects), min(rect[1] for rect in rects),
                max(rect[2] for rect in rects), max(rect[3] for rect in rects),
            ])
        else:
            raise ValueError("the annotation has unsupported zero-area or mixed geometry")
        annotations.append(annotation)
    return annotations


def _skipped_annotation(row: dict, reason: str) -> str:
    source_id = _text(row.get("id")) or "without an ID"
    text = " ".join(_text(row.get("text")).split())
    excerpt = text[:160] + "…" if len(text) > 160 else text
    suffix = f" “{excerpt}”" if excerpt else ""
    return f"Skipped Mendeley annotation {source_id} ({reason}).{suffix}"


def _attachment_annotations(pdf: ArchivePdf, rows: list[dict], warnings: list[str]) -> list[dict]:
    if not rows:
        return []
    try:
        with pdf.path.open("rb") as stream:
            start = _signature(os.fstat(stream.fileno()))
            if hashlib.file_digest(stream, "sha256").hexdigest() != pdf.sha256:
                raise ValueError("the PDF changed since the archive scan")
            stream.seek(0)
            reader = PdfReader(stream)
            if read_only(reader):
                reason = "the PDF is encrypted" if reader.is_encrypted else "the PDF is signed or read-only"
                warnings.extend(_skipped_annotation(row, f"{reason}: {pdf.path.name}") for row in rows)
                return []
            annotations = {}
            for row in rows:
                try:
                    for annotation in convert_annotation(row, reader):
                        annotations[annotation["id"]] = annotation
                except (PdfReadError, ValueError, TypeError) as exc:
                    warnings.append(_skipped_annotation(row, f"{exc} in {pdf.path.name}"))
            if start != _signature(os.fstat(stream.fileno())):
                raise ValueError("the PDF changed during annotation verification")
            return list(annotations.values())
    except (OSError, PdfReadError, ValueError) as exc:
        warnings.append(f"Could not verify old annotations on {pdf.path.name}: {exc}.")
        return []


def build_preview(snapshot: dict, archive_root: Path, inspect_pdf: Callable[[Path], dict] | None, *,
                  archive_paths: tuple[Path, ...] | None = None) -> dict:
    """Match and describe the import without copying files or saving any credentials."""
    root = Path(archive_root).resolve(strict=True)
    warnings = list(snapshot.get("warnings", []))
    if archive_paths is None:
        archive = _scan_archive(root, warnings)
    else:
        archive = []
        for path in archive_paths:
            try:
                if path.resolve(strict=True) != path or not path.is_relative_to(root):
                    raise ValueError("The PDF is outside its archive or is no longer a regular archive file.")
                archive.append(_hash_pdf(path))
            except (OSError, ValueError) as exc:
                warnings.append(f"Skipped {path}: {exc}")
    by_sha1 = defaultdict(list)
    for pdf in archive:
        by_sha1[pdf.sha1].append(pdf)
    by_document = defaultdict(list)
    documents = {
        document_id: _metadata(row) for row in snapshot.get("documents", [])
        if (document_id := _text(row.get("id")))
    }
    files_by_pair = defaultdict(list)
    for row in snapshot.get("files", []):
        document_id, file_id = _text(row.get("document_id")), _text(row.get("id"))
        if document_id in documents and file_id:
            files_by_pair[(document_id, file_id)].append(row)

    exact, ambiguous, matched = {}, set(), set()
    for pair, rows in files_by_pair.items():
        document_id, file_id = pair
        media_types = {value for row in rows if (value := _text(row.get("mime_type")).casefold())}
        if media_types and "application/pdf" not in media_types:
            continue
        name = next((value for row in rows if (value := _text(row.get("file_name")))), "")
        by_document[document_id].append({"id": file_id, "file_name": name})
        hashes = {value for row in rows if (value := _text(row.get("filehash")).lower())}
        sizes = {size for row in rows if (size := _declared_file_size(row.get("size"))) is not None}
        if len(hashes) > 1 or len(sizes) > 1 or len(media_types) > 1:
            warnings.append(f"Mendeley returned conflicting file records for attachment {file_id} on document {document_id}.")
            ambiguous.add(pair)
            continue
        sha1 = next(iter(hashes), "")
        size = next(iter(sizes), None)
        matches = [pdf for pdf in by_sha1.get(sha1, []) if size is None or size == pdf.size]
        if len({pdf.sha256 for pdf in matches}) > 1:
            warnings.append(f"Mendeley attachment {file_id} matches different PDF versions with the same SHA-1.")
        elif matches:
            exact[pair] = matches
            matched.update(pdf.path for pdf in matches)

    by_doi = defaultdict(list)
    needs_doi = any(
        metadata["doi"] and (not by_document[document_id] or any(
            (document_id, file["id"]) not in exact and (document_id, file["id"]) not in ambiguous
            for file in by_document[document_id]))
        for document_id, metadata in documents.items()
    )
    if needs_doi and inspect_pdf is not None:
        for pdf in archive:
            if pdf.path in matched:
                continue
            try:
                doi = _doi((inspect_pdf(pdf.path).get("metadata") or {}).get("doi"))
                if doi:
                    by_doi[doi].append(pdf)
            except (OSError, PdfReadError, RuntimeError, TypeError, ValueError) as exc:
                warnings.append(f"Could not read metadata for {pdf.path}: {exc}")

    memberships = defaultdict(list)
    collections = []
    for row in snapshot.get("folders", []):
        folder_id = _text(row.get("id"))
        if not folder_id:
            continue
        collections.append({"mendeley_id": folder_id, "name": _text(row.get("name")) or "Untitled collection",
                            "parent_id": _text(row.get("parent_id")) or None})
        for document_id in snapshot.get("memberships", {}).get(folder_id, []):
            if folder_id not in memberships[document_id]:
                memberships[document_id].append(folder_id)

    source_annotations = defaultdict(list)
    unmatched_annotations = {}
    for row in snapshot.get("annotations", []):
        document_id, file_key = _text(row.get("document_id")), _text(row.get("filehash")).lower()
        source_annotations[(document_id, file_key)].append(row)
        if annotation_id := _text(row.get("id")):
            unmatched_annotations[(document_id, file_key, annotation_id)] = row

    articles = []
    for document_id, metadata in documents.items():
        attachments = []
        remote_files = by_document[document_id]
        if not remote_files and by_doi[metadata["doi"]]:
            remote_files = [{"id": f"document:{document_id}"}]
        for file in remote_files:
            file_id = file["id"]
            pair = (document_id, file_id)
            matches = exact.get(pair, [])
            attachment = {"mendeley_file_id": file_id, "name": _text(file.get("file_name")),
                          "selection_id": attachment_selection_id(*pair),
                          "path": None, "sha1": None, "sha256": None,
                          "match": "unmatched", "candidates": [], "annotations": []}
            if matches:
                match = matches[0]
                attachment.update(match.preview_fields(), match="exact",
                                  aliases=[str(pdf.path) for pdf in matches[1:]])
                rows = source_annotations[(document_id, match.sha1)]
                attachment["annotations"] = _attachment_annotations(match, rows, warnings)
                for annotation in rows:
                    unmatched_annotations.pop((document_id, match.sha1, _text(annotation.get("id"))), None)
            elif pair not in ambiguous:
                if candidates := by_doi[metadata["doi"]]:
                    attachment.update(match="doi", candidates=[pdf.preview_fields() for pdf in candidates])
            attachments.append(attachment)
        articles.append({"mendeley_id": document_id, "metadata": metadata, "attachments": attachments,
                         "collection_ids": memberships[document_id]})

    for annotation in unmatched_annotations.values():
        warnings.append(_skipped_annotation(annotation, "its file hash did not identify an exact local attachment"))
    return {"archive_root": str(root), "articles": articles, "collections": collections,
            "unmatched_pdfs": [str(pdf.path) for pdf in archive if pdf.path not in matched],
            "warnings": warnings}

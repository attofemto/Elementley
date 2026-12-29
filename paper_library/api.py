"""Loopback HTTP interface for the standalone library."""

import json
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import Counter, defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, time as local_time, timedelta, timezone
from hashlib import sha256
from html import escape
from io import BytesIO
from pathlib import Path
from threading import Condition, Event, Lock, Thread
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

import httpx
import keyring
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, FiniteFloat, ValidationInfo, field_validator
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .library import (
    CITATION_STYLES, KEY_PATTERN, Library, MetadataChanged, article_trash_locked, attachment_name, bib_entry, is_pdf_attachment,
    valid_bibliography_keys,
    primary_attachment,
)
from .mendeley_download import MendeleyDownloadError, stage_mendeley_pdf
from .mendeley_recovery import recovery_preview, recovery_receipt_key
from .migration import (
    PILOT_DOCUMENT_LIMIT, MendeleyError, OAuthSession, _attachment_annotations, _hash_pdf,
    attachment_selection_id, verify_attachment,
)
from .pdfs import inspect_pdf, managed_annotation_refs, normalize_doi, original_annotations, read_only, validate_annotation
from .store import DIGEST, FIELDS, ID, normalize_library_timestamp, operation, stable_id
from .sync import SyncError, fetch_attachment, probe_webdav, synchronize, webdav_connection
from .sync_progress import SyncProgress


STATIC = Path(__file__).parent / "static"
API = "/api/v1"
CALLBACK = "http://127.0.0.1:8765/api/v1/migration/callback"
RECENTLY_ADDED_DAYS = 14
RECENTLY_READ_LIMIT = 20
MAX_BIBTEX_BYTES = 16 * 1024 * 1024


class ReaderPosition(BaseModel):
    base: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: int = Field(strict=True, ge=0, le=9_007_199_254_740_991)
    page: int = Field(strict=True, ge=0, le=2_147_483_647)
    top: FiniteFloat = Field(strict=True, ge=0)
    left: FiniteFloat = Field(strict=True, ge=0)
    zoom_mode: Literal["fixed", "fit-width", "fit-page"] = "fixed"
    rotation: int = Field(default=0, strict=True, ge=0, le=270, multiple_of=90)
    scale: FiniteFloat = Field(strict=True, ge=.1, le=2.5)

    @field_validator("scale")
    @classmethod
    def fixed_scale_minimum(cls, scale, info: ValidationInfo):
        if info.data.get("zoom_mode") == "fixed" and scale < .5:
            raise ValueError("Fixed zoom must be at least 50%")
        return scale


class PaperSelection(BaseModel):
    article_ids: list[Annotated[str, Field(pattern=ID)]] = Field(min_length=1)


class TagSelection(PaperSelection):
    tags: list[str] = Field(min_length=1)


class AttachmentLifecycle(BaseModel):
    detached: bool = Field(strict=True)
    expected_versions: list[Annotated[str, Field(pattern=DIGEST)]]
    restore_base: str | None = Field(default=None, pattern=DIGEST)


class AttachmentRecycle(BaseModel):
    path: str = Field(min_length=1)
    digest: str = Field(pattern=DIGEST)
    expected_versions: list[Annotated[str, Field(pattern=DIGEST)]]


class MergeSelection(BaseModel):
    primary: Annotated[str, Field(pattern=ID)]
    sources: list[Annotated[str, Field(pattern=ID)]] = Field(min_length=1)


class MergeApplication(MergeSelection):
    token: str = Field(pattern=DIGEST)
    choices: dict[Annotated[str, Field(pattern=ID)], Literal["add", "reuse", "keep_separate", "skip"]] = Field(default_factory=dict)


class CollectionRemoval(BaseModel):
    removed: bool = Field(strict=True)
    expected_versions: list[Annotated[str, Field(pattern=DIGEST)]]


def bibtex_upload(file):
    if Path(file.filename or "").suffix.casefold() != ".bib":
        raise ValueError("Choose a BibTeX (.bib) file.")
    content = file.file.read(MAX_BIBTEX_BYTES + 1)
    if len(content) > MAX_BIBTEX_BYTES:
        raise HTTPException(status_code=413, detail="Split BibTeX files larger than 16 MB before importing.")
    return content


def _article_metadata(crossref):
    authors = [", ".join(part for part in (person.get("family"), person.get("given")) if part)
               or person.get("name", "") for person in crossref.get("author", [])]
    short_titles = crossref.get("short-container-title")
    if not isinstance(short_titles, list):
        short_titles = []
    publication_short = next((name.strip() for name in short_titles if isinstance(name, str) and name.strip()), None)
    return {
        "title": next(iter(crossref.get("title", [])), ""),
        "authors": [a for a in authors if a],
        "publication": next(iter(crossref.get("container-title", [])), ""),
        "publication_short": publication_short,
        "year": (crossref.get("issued", {}).get("date-parts") or [[None]])[0][0],
        "volume": crossref.get("volume"), "issue": crossref.get("issue"),
        "pages": crossref.get("page"), "publisher": crossref.get("publisher"), "type": crossref.get("type"),
    }


def lookup_doi(value):
    doi = normalize_doi(value)
    if not doi:
        raise ValueError("Enter a valid DOI")
    suffix = quote(doi, safe="")
    with httpx.Client(timeout=12, headers={"User-Agent": "Elementley/0.1 (DOI metadata lookup)"}) as client:
        response = client.get(f"https://api.crossref.org/works/{suffix}")
        if response.status_code != 404:
            response.raise_for_status()
            provider = "Crossref"
            record = response.json()["message"]
            if normalize_doi(record.get("DOI")) != doi:
                raise ValueError("The DOI registry returned a different record")
            metadata = _article_metadata(record)
        else:
            response = client.get(f"https://api.datacite.org/dois/{suffix}")
            response.raise_for_status()
            provider = "DataCite"
            record = response.json()["data"]["attributes"]
            if normalize_doi(record.get("doi")) != doi:
                raise ValueError("The DOI registry returned a different record")
            metadata = {
                "title": next((row["title"] for row in record.get("titles", []) if row.get("title")), ""),
                "authors": [row["name"] for row in record.get("creators", []) if row.get("name")],
                "year": record.get("publicationYear"), "publisher": record.get("publisher"),
                "type": record.get("types", {}).get("resourceTypeGeneral"),
            }
    return {"provider": provider, "metadata": {**{k: v for k, v in metadata.items() if v}, "doi": doi}}


def csl_reference(article):
    csl_type = {"journal": "article-journal", "article": "article-journal",
                "journal-article": "article-journal", "article-journal": "article-journal",
                "book": "book", "book_section": "chapter", "book-chapter": "chapter", "chapter": "chapter",
                "proceedings-article": "paper-conference",
                "conference_proceedings": "paper-conference", "thesis": "thesis"}.get(article.get("type"), "article-journal")
    authors = []
    for name in article.get("authors") or []:
        if "," in name:
            family, given = name.split(",", 1)
            authors.append({"family": family.strip(), "given": given.strip()})
        elif " " in name:
            given, family = name.rsplit(" ", 1)
            authors.append({"family": family, "given": given})
        else:
            authors.append({"literal": name})
    data = {"id": article["id"], "type": csl_type, "title": article.get("title") or "Untitled", "author": authors}
    for source, target in {"publication": "container-title", "publication_short": "container-title-short",
                           "pages": "page", "doi": "DOI", "volume": "volume", "issue": "issue",
                           "publisher": "publisher"}.items():
        if article.get(source):
            data[target] = article[source]
    if article.get("year"):
        data["issued"] = {"date-parts": [[article["year"]]]}
    return data


def formatted_bibliography(articles, style):
    from citeproc import Citation, CitationItem, CitationStylesBibliography, CitationStylesStyle, formatter
    from citeproc.source.json import CiteProcJSON

    style_path = STATIC / "vendor" / f"{style}.csl"
    if not style_path.is_file():
        raise ValueError("Citation styles are missing. Run the Elementley MSI and select Repair.")
    style_object = CitationStylesStyle(str(style_path), validate=False)
    bibliography_style = style_object.root.bibliography
    if bibliography_style.get("second-field-align"):
        # A plain-text clipboard entry needs a space where CSL aligns the number in a separate field.
        first_field = bibliography_style.layout[0]
        if first_field.get("variable") == "citation-number":
            first_field.set("suffix", first_field.get("suffix", "").rstrip() + " ")
    bibliography = CitationStylesBibliography(
        style_object, CiteProcJSON([csl_reference(article) for article in articles]), formatter.plain,
    )
    bibliography.register(Citation([CitationItem(article["id"]) for article in articles]))
    bibliography.sort()
    return "\n".join(str(reference) for reference in bibliography.bibliography())


def create_app(root=None, *, run_worker=True):
    if root is None:
        root = os.environ.get("PAPER_LIBRARY_HOME") or str(Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Elementley")
    library = Library(Path(root).resolve())
    store = library.store
    migration_lock = Lock()
    migration = {"session": None, "preview": None, "vault_checked": False,
                 "remembered": False, "remember_requested": False, "remember_error": False}
    stopped = Event()
    pending_indexes = deque()
    indexes_ready = Condition()
    index_reconciliation = Lock()
    download_locks = [Lock() for _ in range(32)]
    server_revision = secrets.token_hex(8)
    status_snapshot = None
    sync_progress = None
    catalog_snapshot = None
    credential_service = f"Elementley {store.root}"
    mendeley_service = f"{credential_service} Mendeley"

    def credentials(settings):
        if not settings["webdav_url"] or not settings["webdav_username"]:
            return None
        account = f"{settings['webdav_username']}@{settings['webdav_url']}"
        return keyring.get_password(credential_service, account)

    def ensure_downloaded(attachment, digest, *, pdf):
        """Fetch only a previously accepted remote reference. Never hold the catalog lock over DAV."""
        if not store.is_deferred(digest):
            return
        # Coalesce simultaneous PDF.js requests without serializing all file opens behind sync.
        with download_locks[int(digest[:2], 16) % len(download_locks)]:
            if not store.is_deferred(digest):
                return
            # Recover a verified file if the app stopped after the atomic rename but before the DB commit.
            target = store.blob(digest)
            if target.is_file() and library.managed_digest(target) == digest:
                store.complete_downloads([digest])
            else:
                settings = library.settings()
                try:
                    password = credentials(settings)
                except keyring.errors.KeyringError:
                    raise HTTPException(503, "Windows credential storage is unavailable.") from None
                if not password:
                    raise HTTPException(503, "Connect to Nextcloud in Settings to download this file.")
                try:
                    fetch_attachment(store, settings["webdav_url"], settings["webdav_username"], password, digest,
                                     file_hash=library.managed_digest, before_repair=library.queue_object_repair)
                except SyncError as error:
                    raise HTTPException(502, f"Could not download this file. {error}") from error
        if pdf:
            job = library.downloaded_pdf_index(digest, attachment)
            if job and run_worker:
                with indexes_ready:
                    pending_indexes.appendleft(job)
                    indexes_ready.notify()
            elif job:
                library.index_deferred_pdf(job)

    def ensure_attachment(attachment, *, pdf_only=False):
        row = store.entity("attachment", attachment)
        if not row or not row.get("base") or (pdf_only and not is_pdf_attachment(row)):
            raise LookupError("PDF attachment is unavailable" if pdf_only else "Attachment is unavailable")
        ensure_downloaded(attachment, row["base"], pdf=is_pdf_attachment(row))

    def reconcile_in_background():
        # Keep job publication ordered without holding the library lock during the whole pass.
        with index_reconciliation:
            jobs = library.reconcile(defer_indexes=True, stop=stopped)
            with indexes_ready:
                pending_indexes.clear()
                pending_indexes.extend(jobs)
                indexes_ready.notify()

    def index_worker():
        while True:
            with indexes_ready:
                indexes_ready.wait_for(lambda: stopped.is_set() or pending_indexes)
                if stopped.is_set():
                    return
                job = pending_indexes.popleft()
            try:
                library.index_deferred_pdf(job)
                library.warnings.pop("index-worker", None)
            except Exception as error:
                library.warnings["index-worker"] = str(error)

    def sync(*, defer_indexes=False):
        nonlocal sync_progress
        if not library.sync_lock.acquire(blocking=False):
            return {"status": "syncing"}
        try:
            settings = library.settings()
            if not settings["webdav_url"]:
                return {"status": "not_configured"}
            sync_progress = SyncProgress()
            library.sync_state = "syncing"
            library.sync_error = None
            password = credentials(settings)
            if not password:
                raise ValueError("Enter a Nextcloud app password in Settings")
            pending = [job["commit"] for job in store.records("jobs").values()
                       if job.get("commit") and job.get("state") == "imported" and not store.published(job["commit"])]
            result = synchronize(store, settings["webdav_url"], settings["webdav_username"], password,
                                 verify_commits=pending, file_hash=library.managed_digest,
                                 before_repair=library.queue_object_repair, stop=stopped, progress=sync_progress)
            store.mark_published(result["published"])
            if result["downloaded"] or result.get("fetched") or result["repaired"] or library.pending_object_repairs():
                sync_progress.update("refreshing")
                if defer_indexes:
                    reconcile_in_background()
                else:
                    library.reconcile()
                if library.pending_object_repairs():
                    raise ValueError("A repaired attachment still needs its local copy rebuilt. See Activity.")
            sync_progress.update("complete" if result["status"] == "ok" else "waiting")
            library.sync_state = result["status"]
            library.sync_error = None
            library.last_sync = datetime.now(timezone.utc).isoformat()
            return result
        except Exception as error:
            if sync_progress is not None:
                sync_progress.update("interrupted" if stopped.is_set() else "error")
            library.sync_state = "error"
            library.sync_error = str(error)
            raise
        finally:
            library.sync_lock.release()

    def worker():
        next_sync = 0
        next_reconcile = 0
        while not stopped.is_set():
            try:
                if time.monotonic() >= next_reconcile:
                    reconcile_in_background()
                    next_reconcile = time.monotonic() + 60
                if stopped.is_set():
                    break
                library.watch(stop=stopped)
                library.warnings.pop("worker", None)
            except Exception as error:
                library.warnings["worker"] = str(error)
            if not stopped.is_set() and time.monotonic() >= next_sync and library.settings()["webdav_url"]:
                try:
                    sync(defer_indexes=True)
                except Exception:
                    pass
                next_sync = time.monotonic() + 30
            stopped.wait(2)

    @asynccontextmanager
    async def lifespan(_app):
        threads = (
            Thread(target=index_worker, name="paper-library-indexer", daemon=True),
            Thread(target=worker, name="paper-library-worker", daemon=True),
        ) if run_worker else ()
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            stopped.set()
            with indexes_ready:
                indexes_ready.notify_all()
            # Finish the current file or transaction before the MSI replaces the runtime.
            # The installer has its own deadline and refuses to replace a busy backend.
            for thread in threads:
                thread.join()

    app = FastAPI(title="Elementley", version="0.1.5", lifespan=lifespan)
    app.state.stop_workers = stopped
    app.state.library = library
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if request.headers.get("X-Paper-Library") != "1" or (origin and origin != str(request.base_url).rstrip("/")):
                return JSONResponse({"detail": "Open Elementley on its local address"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(ValueError)
    async def invalid(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(MetadataChanged)
    async def metadata_changed(_request, error):
        return JSONResponse({"detail": {"message": str(error), "fields": error.fields}}, status_code=409)

    @app.exception_handler(LookupError)
    async def missing(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(PdfReadError)
    async def unreadable_pdf(_request, _error):
        return JSONResponse({"detail": "Elementley could not read this PDF. Check that the file opens in a PDF reader."},
                            status_code=422)

    @app.exception_handler(httpx.HTTPError)
    async def external_error(_request, error):
        return JSONResponse({"detail": f"External service request failed: {error}"}, status_code=502)

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon")

    @app.get(API + "/health")
    def health():
        return {"service": "didairot-paper-library", "ready": True, "data_root": str(store.root),
                "backend_version": app.version}

    def needs_review(article, duplicate_keys):
        return bool(article.get("review") or article["id"] in duplicate_keys)

    def review_summary(articles):
        active = [article for article in articles if not article.get("trashed")]
        duplicate_keys = library.duplicate_citation_keys(active)
        return {"review_count": sum(needs_review(article, duplicate_keys) for article in active),
                "duplicate_citation_keys": duplicate_keys}

    def status(citation_review=None, *, articles=None, files=None):
        nonlocal status_snapshot
        with store.lock:
            revision = len(store.history)
            if status_snapshot is None or status_snapshot[0] != revision:
                if articles is None:
                    articles = store.entities("article")
                collections = store.entities("collection")
                if files is None:
                    files = store.entities("attachment")
                entity_rows = {"article": articles, "collection": collections, "attachment": files}
                conflicts = []
                for kind in FIELDS:
                    rows = entity_rows[kind] if kind in entity_rows else store.entities(kind)
                    for row in rows:
                        for field, values in row["conflicts"].items():
                            conflict = {"entity": kind, "key": row["id"], "field": field, "variants": values}
                            if kind == "article" and field == "trashed":
                                conflict["title"] = row.get("title")
                            if kind == "collection" and field == "removed":
                                conflict["title"] = row.get("name")
                            if kind == "attachment" and field == "base":
                                conflict.update(title=row.get("name"), agreed_value=row.get("base"),
                                                is_pdf=is_pdf_attachment(row))
                            conflicts.append(conflict)
                status_snapshot = (revision, {
                    "trash_readonly_ids": sorted(row["id"] for row in articles if article_trash_locked(row)),
                    "collection_removals": sorted(row["id"] for row in collections if row["removed"]),
                    "conflicts": conflicts,
                    **(citation_review if citation_review is not None else review_summary(articles)),
                })
            return {"sync_state": library.sync_state, "last_sync": library.last_sync, "error": library.sync_error,
                    "sync_progress": sync_progress.snapshot() if sync_progress else None,
                    "library_id": store.library_id, "device_id": store.actor, "backend_version": app.version,
                    "library_revision": f"{server_revision}:{revision}:{store.download_revision}",
                    "pdf_revision": f"{server_revision}:{store.pdf_revision}",
                    "search_revision": store.search_revision,
                    "imports": list(store.records("jobs").values()),
                    "warnings": list(dict.fromkeys(library.warnings.copy().values())), **status_snapshot[1]}

    @app.get(API + "/status")
    def get_status():
        return JSONResponse(status())

    @app.post(API + "/sync")
    def sync_now():
        try:
            return sync(defer_indexes=run_worker)
        except Exception as error:
            raise HTTPException(502, str(error)) from error

    @app.get(API + "/settings")
    def get_settings():
        settings = library.settings()
        try:
            has_secret = bool(credentials(settings))
        except keyring.errors.KeyringError:
            has_secret = False
        return dict(settings, citation_styles=CITATION_STYLES, webdav_password_set=has_secret,
                    backend_version=app.version)

    def connection_settings(data):
        password = data.pop("webdav_password", None)
        settings = {**library.settings(), **data}
        url, username = settings["webdav_url"], settings["webdav_username"]
        if not isinstance(url, str) or not isinstance(username, str) or len(url) > 2048 or len(username) > 2048:
            raise ValueError("Check the Nextcloud folder URL and username.")
        if password is not None and not isinstance(password, str):
            raise ValueError("Enter a Nextcloud app or share password.")
        if url:
            try:
                parsed = urlsplit(url)
                valid = (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                         and parsed.password is None and not parsed.query and not parsed.fragment
                         and parsed.path.strip("/") and parsed.port != 0 and not any(c in url for c in "\r\n\t\\"))
                if not valid:
                    raise ValueError
            except ValueError:
                raise ValueError("Enter an HTTPS Nextcloud folder URL without credentials, query or fragment.") from None
            _, login = webdav_connection(url, username)
            if login != username:
                settings["webdav_username"] = data["webdav_username"] = login
        if password and (not url or not settings["webdav_username"]):
            raise ValueError("Enter a sync folder URL and a username, or paste a Nextcloud share link.")
        return settings, password

    @app.post(API + "/settings/test-connection")
    def test_connection(data: dict):
        if set(data) - {"webdav_url", "webdav_username", "webdav_password"}:
            raise ValueError("Only Nextcloud connection details can be tested.")
        settings, password = connection_settings(data)
        url, username = settings["webdav_url"], settings["webdav_username"]
        if not url:
            raise ValueError("Enter a Nextcloud sync folder URL.")
        if not username:
            raise ValueError("Enter your Nextcloud username for this WebDAV account.")
        share = webdav_connection(url, "")[1] == "anonymous"
        if not password:
            try:
                password = credentials(settings)
            except keyring.errors.KeyringError:
                raise HTTPException(503, "Windows credential storage is unavailable. Enter the password to test.") from None
        if not password:
            raise ValueError("Enter the share password." if share else "Enter your Nextcloud app password.")
        try:
            remote = probe_webdav(url, username, password)
        except SyncError as error:
            raise HTTPException(502, str(error)) from error
        with store.lock:
            if remote is None:
                state, message = "empty", "Folder accessible. No Elementley library was found here."
            elif remote == store.library_id:
                state, message = "same", "Connected. This folder contains your current Elementley library."
            elif store.history:
                state, message = "different", "Connected to a different library. Check the folder before syncing."
            else:
                state, message = "available", "Connected. This PC can join the Elementley library in this folder."
        return {"mode": "share" if share else "account", "library": state, "message": message}

    @app.patch(API + "/settings")
    def patch_settings(data: dict):
        settings, password = connection_settings(data)
        url = settings["webdav_url"]
        with library.lock:
            library.save_settings(data)
            if password:
                try:
                    keyring.set_password(credential_service, f"{settings['webdav_username']}@{url}", password)
                except keyring.errors.KeyringError as error:
                    raise ValueError("Windows credential storage is unavailable") from error
        return get_settings()

    def with_paper_context(article, collection_ids, duplicate_keys):
        article["collection_ids"] = sorted(collection_ids)
        article["duplicate_citation_key"] = duplicate_keys.get(article["id"])
        return article

    def catalog():
        nonlocal catalog_snapshot
        with store.lock:
            revision = len(store.history)
            if catalog_snapshot is None or catalog_snapshot[0] != revision:
                collections, removed = library.collection_views()
                memberships = library.memberships(collections)
                article_collections = defaultdict(list)
                for key, members in memberships.items():
                    for member in members:
                        article_collections[member].append(key)
                articles = {row["id"]: row for row in store.entities("article", include_versions=True)}
                files = store.entities("attachment", include_versions=True)
                attachments = defaultdict(list)
                for file in files:
                    attachments[file.get("article")].append(file)
                catalog_snapshot = (revision, {
                    "articles": articles, "files": files, "attachments": dict(attachments),
                    "collections": collections, "removed": removed, "memberships": memberships,
                    "article_collections": dict(article_collections), "citation_review": review_summary(articles.values()),
                })
            return catalog_snapshot[1]

    def require_article(key):
        with store.lock:
            current = catalog()
            record = current["articles"].get(key)
            if record is None:
                raise LookupError("Unknown article")
            article = library.describe_article(record, current["attachments"].get(key, ()))
            return with_paper_context(article, current["article_collections"].get(key, ()),
                                      current["citation_review"]["duplicate_citation_keys"])

    @app.get(API + "/library")
    def read_library(query: str = "", title: str = "", author: str = "", publication: str = "",
                     year: str = "", doi: str = "", tag: str = "", collection: str = "", review: bool = False,
                     trash: bool = False, facet_author: str = "", facet_publication: str = "",
                     facet_tag: str = "", facet_year: str = "",
                     view: Literal["favorites", "unsorted", "recently-added", "recently-read"] | None = None):
        with store.lock:
            current = catalog()
            collections = current["collections"]
            removed_collections = current["removed"]
            memberships = current["memberships"]
            article_collections = current["article_collections"]
            records = current["articles"]
            articles = records.values()
            citation_review = current["citation_review"]
            duplicate_keys = citation_review["duplicate_citation_keys"]
            contents = library.collection_contents(collections, memberships).get(collection, set()) if collection else None
            files = current["files"]
            view_ids = None
            if view:
                active = [row for row in articles if not row.get("trashed")]
                if view == "favorites":
                    view_ids = {row["id"] for row in active if row["favorite"]}
                elif view == "unsorted":
                    assigned = {article for item in collections for article in memberships.get(item["id"], ())}
                    view_ids = {row["id"] for row in active} - assigned
                elif view == "recently-added":
                    day = datetime.now().date() - timedelta(days=RECENTLY_ADDED_DAYS)
                    cutoff = datetime.combine(day, local_time.min).astimezone()
                    stamp = normalize_library_timestamp(cutoff.isoformat())
                    view_ids = {row["id"] for row in active if row["added_at"] and row["added_at"] >= stamp}
                else:
                    active_ids = {row["id"] for row in active}
                    recent = sorted((file["last_read_at"], file["id"], file["article"]) for file in files
                                    if file.get("last_read_at") and file.get("base") and is_pdf_attachment(file)
                                    and file.get("article") in active_ids)
                    view_ids = {key for _, _, key in recent[-RECENTLY_READ_LIMIT:]}
            if view_ids is not None:
                contents = view_ids if contents is None else contents & view_ids
            terms = query.casefold().split()
            author_terms = author.casefold().split()
            title, publication, year, doi, tag = (
                value.casefold() for value in (title, publication, year, doi, tag)
            )
            eligible = {}
            for row in articles:
                if (bool(row.get("trashed")) != trash or (contents is not None and row["id"] not in contents)
                        or (review and not needs_review(row, duplicate_keys))):
                    continue
                if ((facet_author and facet_author not in (row.get("authors") or []))
                        or (facet_publication and facet_publication != row.get("publication"))
                        or (facet_tag and facet_tag not in (row.get("tags") or []))
                        or (facet_year and facet_year != str(row.get("year") or ""))):
                    continue
                publication_names = (row.get("publication") or "", row.get("publication_short") or "")
                if publication and not any(publication in name.casefold() for name in publication_names):
                    continue
                filters = [(title, row.get("title")), (year, row.get("year")),
                           (doi, row.get("doi")), (tag, " ".join(row.get("tags") or []))]
                if any(value not in str(field or "").casefold() for value, field in filters if value):
                    continue
                authors = " ".join(row.get("authors") or [])
                if author_terms:
                    author_names = authors.casefold()
                    if not all(term in author_names for term in author_terms):
                        continue
                if terms:
                    search_fields = [str(field) for _, field in filters if field]
                    haystack = " ".join((authors, *search_fields, *publication_names)).casefold()
                    eligible[row["id"]] = all(term in haystack for term in terms)
                else:
                    eligible[row["id"]] = True
            attachments = current["attachments"]
            snippets = store.snippets(query, digests={file["base"] for key in eligible for file in attachments.get(key, ())
                                                       if file.get("base") and is_pdf_attachment(file)}) if query else {}
            deferred = store.deferred_objects()
            items = []
            for key, metadata_match in eligible.items():
                files_for_article = attachments.get(key, ())
                if not metadata_match and not any(file.get("base") in snippets and is_pdf_attachment(file)
                                                  for file in files_for_article):
                    continue
                item = with_paper_context(library.describe_article(records[key], files_for_article, deferred),
                                          article_collections.get(key, ()), duplicate_keys)
                item["snippets"] = [dict(s, attachment_id=a["id"]) for a in item["attachments"] if a["is_pdf"]
                                    for s in snippets.get(a["base"], [])]
                items.append(item)
            current_status = status(citation_review, articles=articles, files=files)
        order = {"recently-added": "added_at", "recently-read": "last_read_at"}.get(view)
        if order:
            items.sort(key=lambda article: (article[order], article["id"]), reverse=True)
        else:
            items.sort(key=lambda article: (article.get("title") or "").casefold())
        return JSONResponse({"articles": items, "collections": collections,
                             "removed_collections": removed_collections if trash else [], "status": current_status})

    @app.post(API + "/articles", status_code=201)
    def create_reference(data: dict):
        return require_article(library.create_reference(data.get("metadata"), data.get("collection_id")))

    @app.post(API + "/articles/merge/preview")
    def preview_article_merge(data: MergeSelection):
        return library.preview_article_merge(data.primary, data.sources)

    @app.post(API + "/articles/merge")
    def merge_articles(data: MergeApplication):
        for file in library.merge_downloads(data.primary, data.sources, data.choices, data.token):
            ensure_downloaded(file["id"], file["base"], pdf=file["is_pdf"])
        return library.merge_articles(data.primary, data.sources, data.choices, data.token)

    @app.get(API + "/articles/{article}/local-files")
    def local_attachment_files(article: str):
        return {"files": library.local_attachment_files(article)}

    @app.get(API + "/articles/{article}")
    def get_article(article: str):
        return require_article(article)

    @app.post(API + "/attachments/{attachment}/opened", status_code=204)
    def record_pdf_open(attachment: str):
        library.record_pdf_open(attachment)
        return Response(status_code=204)

    @app.patch(API + "/articles/{article}")
    def edit_article(article: str, data: dict):
        expected_versions = data.pop("expected_versions", None)
        with library.lock:
            library.patch_article(article, data, expected_versions=expected_versions)
            return require_article(article)

    @app.post(API + "/articles/tags")
    def tag_selected_articles(data: TagSelection):
        return {"changed": library.add_tags(data.article_ids, data.tags)}

    @app.put(API + "/articles/{article}/trash")
    def trash_article(article: str, data: dict):
        library.set_trashed(article, data.get("trashed"), data.get("expected_versions"))
        return require_article(article)

    def selected_articles(data):
        with store.lock:
            articles = []
            for article_id in dict.fromkeys(data.article_ids):
                article = store.entity("article", article_id)
                if article is None:
                    raise LookupError("Unknown article")
                articles.append(article)
            return articles

    def citation_response(articles, format, style=None):
        if format == "formatted":
            style = style or library.settings()["citation_style"]
            if style not in CITATION_STYLES:
                raise ValueError("Unknown citation style")
            return {"text": formatted_bibliography(articles, style)}
        keys = [library.effective_citation_key(article) for article in articles]
        if not valid_bibliography_keys(articles, keys):
            raise ValueError("Resolve duplicate or invalid citation keys before copying.")
        if format == "latex":
            return {"text": "\\cite{" + ",".join(keys) + "}"}
        return {"text": "\n".join(bib_entry(dict(article, citation_key=key)) for article, key in zip(articles, keys))}

    @app.get(API + "/articles/{article}/citation")
    def citation(article: str, style: str | None = None, format: Literal["formatted", "latex", "bibtex"] = "formatted"):
        return citation_response([require_article(article)], format, style)

    @app.post(API + "/citations/latex")
    def selected_latex(data: PaperSelection):
        return citation_response(selected_articles(data), "latex")

    @app.post(API + "/citations/formatted")
    def selected_formatted(data: PaperSelection, style: str | None = None):
        return citation_response(selected_articles(data), "formatted", style)

    @app.post(API + "/citations/bibtex")
    def selected_bibtex(data: PaperSelection):
        return citation_response(selected_articles(data), "bibtex")

    @app.post(API + "/articles/{article}/doi-lookup")
    def correct_doi(article: str, data: dict):
        require_article(article)
        return lookup_doi(data.get("doi", ""))

    @app.post(API + "/collections")
    def create_collection(data: dict):
        with library.lock:
            return library.set_collection(None, data.get("name"), data.get("parent_id"), icon=data.get("icon"))

    @app.patch(API + "/collections/{collection}")
    def edit_collection(collection: str, data: dict):
        with library.lock:
            old = store.entity("collection", collection)
            if not old:
                raise LookupError("Unknown collection")
            icon = {"icon": data["icon"]} if "icon" in data else {}
            return library.set_collection(collection, data.get("name", old.get("name")),
                                          data.get("parent_id", old.get("parent_id")), **icon)

    @app.put(API + "/collections/{collection}/removed")
    def set_collection_removed(collection: str, data: CollectionRemoval):
        return library.set_collection_removed(collection, **data.model_dump())

    @app.put(API + "/collections/{collection}/members/{article}")
    def member(collection: str, article: str, data: dict):
        with library.lock:
            library.member(collection, article, data.get("present"))
            return require_article(article)

    @app.put(API + "/collections/{collection}/members")
    def add_selected_members(collection: str, data: PaperSelection):
        with library.lock:
            return library.add_members(collection, data.article_ids)

    @app.post(API + "/imports")
    def upload(file: UploadFile = File(...), collection_id: str | None = Form(None)):
        name = Path((file.filename or "").replace("\\", "/")).name
        if not name.lower().endswith(".pdf"):
            raise ValueError("Choose a PDF file")
        with tempfile.TemporaryDirectory(dir=store.root, prefix="upload-") as directory:
            path = Path(directory) / "upload.pdf"
            with path.open("wb") as target:
                shutil.copyfileobj(file.file, target)
            return library.import_pdf(path, name, collection_id)

    @app.post(API + "/imports/bibtex/preview")
    def preview_bibtex(file: UploadFile = File(...), collection_id: str | None = Form(None)):
        from .bibtex_import import parse_bibtex

        content = bibtex_upload(file)
        references, warnings = parse_bibtex(content)
        plan = library.bibtex_import_plan(references, collection_id)
        return {"sha256": sha256(content).hexdigest(), "warnings": warnings,
                "references": [{**reference, "status": status} for _, reference, status in plan]}

    @app.post(API + "/imports/bibtex/apply")
    def apply_bibtex(file: UploadFile = File(...), expected: str = Form(alias="sha256"),
                     collection_id: str | None = Form(None)):
        from .bibtex_import import parse_bibtex

        content = bibtex_upload(file)
        if sha256(content).hexdigest() != expected:
            raise HTTPException(status_code=409, detail="The BibTeX file changed. Preview it again before importing.")
        references, warnings = parse_bibtex(content)
        if not references:
            raise ValueError("No usable references were found in this BibTeX file.")
        result = library.import_bibtex_references(references, collection_id)
        return {**result, "warnings": warnings + result["warnings"]}

    @app.get(API + "/attachments/{attachment}/pdf")
    def pdf(attachment: str):
        ensure_attachment(attachment, pdf_only=True)
        return FileResponse(library.projected_path(attachment, pdf_only=True), media_type="application/pdf",
                            headers={"Cache-Control": "no-store"})

    @app.get(API + "/attachments/{attachment}/text")
    def attachment_text(attachment: str, base: str):
        with store.lock:
            row = store.entity("attachment", attachment)
            if not row or not row.get("base") or not is_pdf_attachment(row):
                raise LookupError("PDF attachment is unavailable")
            if row["base"] != base:
                raise HTTPException(409, "The PDF changed. Reopen it to search its indexed text.")
            return {"pages": [{"page": int(page), "text": text} for page, text in store.page_text(base)]}

    @app.post(API + "/articles/{article}/main-pdf")
    def attach_main_pdf(article: str, file: UploadFile = File(...)):
        if not file.filename or not file.filename.lower().endswith(".pdf"):
            raise ValueError("Choose a PDF file")
        with tempfile.TemporaryDirectory(dir=store.root, prefix="main-pdf-") as directory:
            path = Path(directory) / "upload.pdf"
            with path.open("wb") as target:
                shutil.copyfileobj(file.file, target)
            attachment = library.attach_main_pdf(article, path, file.filename)
        return {"id": attachment}

    @app.post(API + "/articles/{article}/supplements")
    def add_supplement(article: str, file: UploadFile = File(...)):
        if not file.filename:
            raise ValueError("Choose a supplementary file")
        with tempfile.TemporaryDirectory(dir=store.root, prefix="supplement-") as directory:
            path = Path(directory) / "upload"
            with path.open("wb") as target:
                shutil.copyfileobj(file.file, target)
            attachment = library.add_supplement(article, path, file.filename)
        return next(row for row in require_article(article)["attachments"] if row["id"] == attachment)

    @app.get(API + "/attachments/{attachment}/download")
    def download_attachment(attachment: str):
        ensure_attachment(attachment)
        path, name, is_pdf = library.download_attachment(attachment)
        return FileResponse(path, filename=name, media_type="application/pdf" if is_pdf else "application/octet-stream",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.put(API + "/attachments/{attachment}/detached")
    def set_attachment_detached(attachment: str, data: AttachmentLifecycle):
        if not data.detached and data.restore_base and data.restore_base in store.attachment_restore_bases(attachment):
            row = store.entity("attachment", attachment)
            if row and row.get("base") is None:
                ensure_downloaded(attachment, data.restore_base, pdf=is_pdf_attachment(row))
        article = library.set_attachment_detached(attachment, **data.model_dump())
        return require_article(article)

    @app.post(API + "/attachments/{attachment}/recycle")
    def recycle_local_attachment(attachment: str, data: AttachmentRecycle):
        article = library.recycle_local_attachment(attachment, **data.model_dump())
        return require_article(article)

    @app.get(API + "/attachments/{attachment}/revisions/{digest}/pdf")
    def pdf_revision(attachment: str, digest: str):
        library.require_pdf_revision(attachment, digest)
        ensure_downloaded(attachment, digest, pdf=True)
        return FileResponse(library.attachment_revision_path(attachment, digest), media_type="application/pdf",
                            headers={"Cache-Control": "no-store"})

    @app.post(API + "/attachments/{attachment}/replace")
    def replace_pdf(attachment: str, file: UploadFile = File(...), expected_base: str = Form(...)):
        if not (file.filename or "").lower().endswith(".pdf"):
            raise ValueError("Choose a PDF file")
        with tempfile.TemporaryDirectory(dir=store.root, prefix="replacement-") as directory:
            path = Path(directory) / "replacement.pdf"
            with path.open("wb") as target:
                shutil.copyfileobj(file.file, target)
            row = store.entity("attachment", attachment)
            if row and is_pdf_attachment(row) and row.get("base") == expected_base:
                ensure_downloaded(attachment, expected_base, pdf=True)
            return library.replace_attachment(attachment, path, expected_base)

    @app.get(API + "/attachments/{attachment}/annotations")
    def read_annotations(attachment: str, include_embedded: bool = False):
        with library.lock:
            paper, rows, rendered, revision, readonly = library.attachment_state(attachment, allow_deferred=True)
            available = rendered is not None
            trash_readonly = article_trash_locked(store.entity("article", paper.get("article")))
            refs = managed_annotation_refs(library.materialize(attachment)) if rendered and not library.readonly_by_digest[paper["base"]] else {}
            result = {"annotations": [dict(row, pdf_ref=refs.get(row["id"])) for row in rows],
                      "base": paper["base"], "revision": revision, "readonly": readonly or trash_readonly,
                      "pdf_readonly": readonly, "trash_readonly": trash_readonly, "available_offline": available,
                      "reading_position": store.reader_position(attachment, paper["base"])}
            if include_embedded:
                result["embedded"] = original_annotations(store.blob(paper["base"])) if available else []
            return result

    @app.put(API + "/attachments/{attachment}/reading-position", status_code=204)
    def save_reader_position(attachment: str, position: ReaderPosition):
        with store.lock:
            row = store.entity("attachment", attachment)
            article = store.entity("article", row["article"]) if row and row.get("article") else None
            if not article or not is_pdf_attachment(row):
                raise LookupError("PDF attachment is unavailable")
            if row.get("base") != position.base:
                raise HTTPException(409, "The PDF changed before its reading position could be saved.")
            if not article_trash_locked(article):
                store.save_reader_position(attachment, **position.model_dump())
        return Response(status_code=204)

    @app.post(API + "/attachments/{attachment}/annotations")
    def add_annotation(attachment: str, data: dict):
        key = library.edit_annotation(attachment, None, data, data.get("revision"))
        return dict(read_annotations(attachment), id=key)

    @app.patch(API + "/attachments/{attachment}/annotations/{annotation}")
    def update_annotation(attachment: str, annotation: str, data: dict):
        library.edit_annotation(attachment, annotation, data, data.get("revision"))
        return read_annotations(attachment)

    @app.delete(API + "/attachments/{attachment}/annotations/{annotation}")
    def delete_annotation(attachment: str, annotation: str, revision: str):
        library.edit_annotation(attachment, annotation, None, revision)
        return read_annotations(attachment)

    @app.post(API + "/conflicts/resolve")
    def resolve(data: dict):
        kind, key, field = (data.get(k) for k in ("entity", "key", "field"))
        if kind == "attachment" and field == "base" and data.get("value"):
            row = store.entity(kind, key)
            if row and any(v["value"] == data["value"] for v in row["conflicts"].get(field, [])):
                ensure_downloaded(key, data["value"], pdf=is_pdf_attachment(row))
        with library.lock, store.lock:
            row = store.entity(kind, key)
            variants = row["conflicts"].get(field) if row else None
            if not variants or sorted(data.get("versions", [])) != sorted(v["commit"] for v in variants):
                raise ValueError("The conflict changed. Refresh before resolving")
            value = data.get("value")
            if value not in [v["value"] for v in variants]:
                raise ValueError("Choose one of the recorded values")
            store.commit([operation(kind, key, field, value)])
        library.reconcile()
        return status()

    @app.post(API + "/organize/preview")
    def suggest_moves():
        with library.lock, store.lock:
            return {"moves": library.organize_moves()}

    @app.post(API + "/organize/apply")
    def apply_moves(data: dict):
        moves = data.get("moves", [])
        with library.lock, store.lock:
            allowed = library.organize_moves()
            if (not isinstance(moves, list) or not all(move in allowed for move in moves)
                    or len({move["attachment"] for move in moves}) != len(moves)):
                raise ValueError("Folder preview changed. Refresh it before applying")
            for move in moves:
                library.materialize(move["attachment"], move["to"])
        return {"moved": len(moves)}

    def clear_migration():
        if migration["session"]:
            migration["session"].disconnect()
        migration.update(session=None, preview=None, remembered=False, remember_requested=False, remember_error=False)

    def save_mendeley_signin(credentials):
        try:
            secret = json.dumps(credentials, separators=(",", ":"))
            keyring.set_password(mendeley_service, "OAuth", secret)
        except keyring.errors.KeyringError:
            migration.update(remembered=False, remember_error=True)
        else:
            migration.update(remembered=True, remember_error=False)

    def restore_mendeley_signin():
        if migration["vault_checked"]:
            return
        migration["vault_checked"] = True
        try:
            secret = keyring.get_password(mendeley_service, "OAuth")
            if secret is None:
                return
            saved = json.loads(secret)
            if not isinstance(saved, dict) or set(saved) != {"client_id", "client_secret", "refresh_token"} or not all(
                isinstance(value, str) and value.strip() for value in saved.values()
            ):
                raise ValueError("Invalid saved credentials")
            session = OAuthSession(saved["client_id"], saved["client_secret"], CALLBACK,
                                   remembered_refresh_token=saved["refresh_token"],
                                   on_credentials=save_mendeley_signin)
        except keyring.errors.KeyringError:
            return
        except (TypeError, ValueError):
            migration["remember_error"] = True
        else:
            migration.update(session=session, remembered=True, remember_requested=True)

    def forget_mendeley_signin():
        try:
            if keyring.get_password(mendeley_service, "OAuth") is not None:
                keyring.delete_password(mendeley_service, "OAuth")
        except keyring.errors.KeyringError:
            raise HTTPException(503, "Windows Credential Manager could not clear the saved Mendeley sign-in.") from None

    def active_migration_session():
        restore_mendeley_signin()
        session = migration["session"]
        if session and not (session.connected or session.pending):
            clear_migration()
            return None
        return session

    @app.post(API + "/migration/connect")
    def connect(data: dict):
        remember = data.get("remember", False)
        if not isinstance(remember, bool):
            raise ValueError("Choose whether to remember the Mendeley sign-in")
        client_id, client_secret = data.get("client_id", ""), data.get("client_secret", "")
        if not isinstance(client_id, str) or not isinstance(client_secret, str):
            raise ValueError("Enter the Mendeley application ID and secret")
        with migration_lock:
            kwargs = {"on_credentials": save_mendeley_signin} if remember else {}
            session = OAuthSession(client_id, client_secret, CALLBACK, **kwargs)
            url = session.authorization_url()
            restore_mendeley_signin()
            if migration["remembered"]:
                forget_mendeley_signin()
            clear_migration()
            migration.update(session=session, remember_requested=remember)
        return JSONResponse({"authorization_url": url}, headers={"Cache-Control": "no-store"})

    def migration_callback_page(connected, message):
        title = "Mendeley connected" if connected else "Mendeley sign-in did not finish"
        guidance = ("Return to Elementley and select Check sign-in to preview the import." if connected else
                    "Return to Elementley and select Check sign-in. If it is still waiting, cancel the pending sign-in before trying again.")
        return HTMLResponse(
            f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title>'
            f"<h1>{title}</h1><p>{escape(message)}</p><p>{guidance}</p></html>",
            status_code=200 if connected else 400, headers={"Cache-Control": "no-store"},
        )

    @app.get(API + "/migration/callback", response_class=HTMLResponse)
    def callback(code: str = "", state: str = "", error: str = ""):
        with migration_lock:
            session = active_migration_session()
            if not session:
                return migration_callback_page(False, "Start a new Mendeley sign-in in Elementley.")
            if error:
                if state:
                    try:
                        session.deny(state)
                    except MendeleyError as failure:
                        return migration_callback_page(False, str(failure))
                    clear_migration()
                message = ("Mendeley did not grant Elementley access." if error == "access_denied" else
                           "Mendeley could not authorize Elementley. Check the registered application details.")
                return migration_callback_page(False, message)
            try:
                session.authorize(code, state)
            except MendeleyError as failure:
                active_migration_session()
                return migration_callback_page(False, str(failure))
            if migration["remember_requested"] and not migration["remembered"]:
                migration["remember_error"] = True
            if migration["remembered"]:
                message = "Mendeley approved access. Elementley remembers this sign-in on this PC."
            elif migration["remember_error"]:
                message = "Mendeley approved access for this session. Elementley could not remember it."
            else:
                message = "Mendeley approved this one-time import."
        return migration_callback_page(True, message)

    def pilot_document_ids():
        return tuple(sorted(
            legacy for article in store.entities("article")
            if (legacy := article.get("legacy_id")) and "legacy_id" not in article["conflicts"]
            and article["id"] == stable_id("mendeley-document", legacy)
        ))

    @app.get(API + "/migration/status")
    def migration_status():
        acquired = migration_lock.acquire(blocking=False)
        try:
            session = active_migration_session() if acquired else migration["session"]
            status = {"connected": bool(session and session.connected),
                      "sign_in_pending": bool(session and session.pending), "has_preview": bool(migration["preview"]),
                      "pilot_count": len(pilot_document_ids()), "pilot_limit": PILOT_DOCUMENT_LIMIT,
                      "redirect_uri": CALLBACK}
            if not acquired:
                status["busy"] = True
            for field in ("remembered", "remember_error"):
                if migration[field]:
                    status[field] = True
            return JSONResponse(status, headers={"Cache-Control": "no-store"})
        finally:
            if acquired:
                migration_lock.release()

    @app.post(API + "/migration/preview")
    def preview_migration(data: dict):
        with migration_lock:
            session = active_migration_session()
            if not session or not session.connected:
                raise ValueError("Connect to Mendeley to preview the migration")
            migration["preview"] = None
            document_ids = pilot_document_ids()
            pilot_available = 1 <= len(document_ids) <= PILOT_DOCUMENT_LIMIT
            scope = data.get("scope", "pilot" if pilot_available else None)
            if scope not in ("pilot", "full", "attachments"):
                raise ValueError("Choose a migration scope before previewing")
            include_collections = data.get("include_collections", False)
            if not isinstance(include_collections, bool) or (include_collections and scope != "pilot"):
                raise ValueError("Choose whether to include collections in the pilot preview")
            if scope == "attachments":
                preview = recovery_preview(library, session.attachment_snapshot())
                preview["preview_id"] = secrets.token_urlsafe(24)
                migration["preview"] = preview
                return preview
            if scope == "pilot" and not pilot_available:
                raise ValueError(f"Pilot completion requires 1 to {PILOT_DOCUMENT_LIMIT} existing Mendeley papers")
            archive = data.get("archive_root") or ""
            if not isinstance(archive, str):
                raise ValueError("Choose the absolute path to the archive folder")
            if archive or scope == "full":
                root = Path(archive)
                if not root.is_absolute() or not root.is_dir():
                    raise ValueError("Choose the absolute path to the archive folder")
            else:
                root = store.root / "objects"
            if scope == "pilot":
                article_ids = {stable_id("mendeley-document", item) for item in document_ids}
                archive_paths = None if archive else tuple(sorted({
                    store.blob(attachment["base"]) for attachment in store.entities("attachment")
                    if attachment.get("article") in article_ids and attachment.get("base")
                    and is_pdf_attachment(attachment) and not attachment["conflicts"]
                }))
                preview = session.preview(
                    root, None, document_ids=document_ids, archive_paths=archive_paths,
                    include_collections=include_collections,
                )
                preview["pilot_count"] = len(document_ids)
                preview["include_collections"] = include_collections
            else:
                preview = session.preview(root, lambda path: inspect_pdf(path, page_limit=1))
            preview["scope"] = scope
            preview["archive_input"] = archive
            preview["citation_key_changes"] = mendeley_citation_key_changes(library, preview["articles"])
            preview["preview_id"] = secrets.token_urlsafe(24)
            migration["preview"] = preview
            return preview

    @app.post(API + "/migration/preview/resume")
    def resume_migration_preview():
        with migration_lock:
            session = active_migration_session()
            return migration["preview"] if session and session.connected else None

    @app.post(API + "/migration/apply")
    def apply_migration(data: dict):
        with migration_lock:
            preview = migration["preview"]
            if not preview or data.get("preview_id") != preview["preview_id"]:
                raise HTTPException(status_code=409, detail="Migration preview changed. Preview the import again.")
            if preview.get("scope") == "attachments":
                session = active_migration_session()
                if not session or not session.connected:
                    raise ValueError("Sign in to Mendeley to recover its original PDFs")
                report = apply_mendeley_recovery(library, preview, session)
            else:
                report = apply_mendeley(library, preview, data.get("selections", {}))
            if not report["errors"]:
                migration["preview"] = None
                if not migration["remember_requested"]:
                    clear_migration()
            return report

    @app.post(API + "/migration/remember")
    def remember_migration():
        with migration_lock:
            session = active_migration_session()
            if not session or not session.connected:
                raise HTTPException(409, "Sign in to Mendeley before saving the session.")
            session.remember_signin(save_mendeley_signin)
            migration["remember_requested"] = True
            if not migration["remembered"]:
                raise HTTPException(503, "Windows Credential Manager could not save the Mendeley sign-in.")
        return {"remembered": True}

    @app.post(API + "/migration/disconnect")
    def disconnect():
        with migration_lock:
            restore_mendeley_signin()
            was_remembered = migration["remembered"]
            try:
                forget_mendeley_signin()
            except HTTPException:
                clear_migration()
                migration.update(remembered=was_remembered, remember_error=True)
                raise
            clear_migration()
        return {"connected": False}

    return app


def _migration_generated_key(library, article, mendeley_id):
    store = library.store
    writes = store.values[("article", article["id"])].get("citation_key", [])
    if not writes:
        return True
    if len(writes) != 1:
        return False
    commit, key = writes[0]
    original = {
        op["field"]: op["value"] for op in store.history[commit]["ops"]
        if op["entity"] == "article" and op["key"] == article["id"]
    }
    return original.get("legacy_id") == mendeley_id and key == library.citation_key(original, article["id"])


def mendeley_citation_key_changes(library, articles):
    """Preview original keys while protecting later local edits and collisions."""
    incoming = Counter(key.casefold() for item in articles if (key := item["metadata"].get("citation_key")))
    store = library.store
    changes = []
    with store.lock:
        existing = {article["id"]: article for article in store.entities("article")}
        key_owners = defaultdict(set)
        for article_id, article in existing.items():
            variants = article["conflicts"].get("citation_key", [])
            keys = [article.get("citation_key"), *(entry["value"] for entry in variants)]
            for key in keys:
                if key:
                    key_owners[key.casefold()].add(article_id)
        for item in articles:
            proposed = item["metadata"].get("citation_key")
            if not proposed:
                continue
            proposed_folded = proposed.casefold()
            remote_id = item["mendeley_id"]
            article_id = stable_id("mendeley-document", remote_id)
            article = existing.get(article_id)
            current = article.get("citation_key") if article else None
            action, reason = "restore", ""
            if not KEY_PATTERN.fullmatch(proposed):
                action, reason = "review", "Original key has unsupported BibTeX characters."
            elif incoming[proposed_folded] > 1 or key_owners[proposed_folded] - {article_id}:
                action, reason = "review", "More than one paper uses this key."
            elif article is None:
                continue
            elif article.get("legacy_id") != remote_id or "legacy_id" in article["conflicts"]:
                action, reason = "keep", "The Elementley record no longer matches this Mendeley paper."
            elif article_trash_locked(article):
                action, reason = "keep", "Resolve the paper's Trash status before restoring its citation key."
            elif "citation_key" in article["conflicts"]:
                action, reason = "keep", "The local key has an unresolved conflict."
            elif current == proposed:
                continue
            elif not _migration_generated_key(library, article, remote_id):
                action, reason = "keep", "The existing key is not an untouched migration fallback."
            changes.append({
                "document_id": remote_id, "title": item["metadata"].get("title") or remote_id,
                "current": current, "proposed": proposed, "action": action, "reason": reason,
            })
    return changes


def _restore_mendeley_citation_keys(library, preview):
    store = library.store
    approved = {entry["document_id"]: entry for entry in preview.get("citation_key_changes", [])
                if entry["action"] == "restore"}
    warnings = []
    with store.lock:
        actions = []
        current_changes = mendeley_citation_key_changes(library, preview["articles"])
        for entry in current_changes:
            remote_id = entry["document_id"]
            if entry["action"] == "restore" and entry == approved.get(remote_id):
                article_id = stable_id("mendeley-document", remote_id)
                actions.append(operation("article", article_id, "citation_key", entry["proposed"]))
            elif entry["action"] != "restore" or remote_id in approved:
                reason = entry["reason"] or "The local key changed since the preview."
                warnings.append(f'{entry["title"]}: {entry["proposed"]}. {reason}')
        store.commit(actions)
    return len(actions), warnings


def _migration_attachment_choices(articles, selections):
    rows = {}
    aliases = defaultdict(set)
    for item in articles:
        document_id = item["mendeley_id"]
        for row in item["attachments"]:
            file_id = row["mendeley_file_id"]
            identity = (document_id, file_id)
            if identity in rows:
                raise ValueError("The migration preview repeats an attachment for one paper. Preview the import again.")
            rows[identity] = row
            aliases[attachment_selection_id(*identity)].add(identity)
            aliases[file_id].add(identity)

    verified = {identity: row for identity, row in rows.items() if row.get("match") == "exact"}
    for selection, path in selections.items():
        identities = aliases.get(selection, set())
        if len(identities) != 1:
            raise ValueError("The migration selection is stale or ambiguous. Preview the import again.")
        identity, = identities
        row = rows[identity]
        if row.get("match") != "doi" or identity in verified:
            raise ValueError("Only select one suggested PDF for each attachment in the migration preview.")
        candidate = next((candidate for candidate in row.get("candidates", []) if candidate["path"] == path), None)
        if candidate is None:
            raise ValueError("Only select a PDF from the migration preview.")
        verified[identity] = candidate
    return verified


def _require_migration_article(library, article, document_id):
    row = library.require_editable_article(article)
    if row.get("legacy_id") != document_id or "legacy_id" in row["conflicts"]:
        raise ValueError("The Elementley record no longer matches this Mendeley paper")


def _require_migration_attachment(store, attachment, article, digest):
    row = store.entity("attachment", attachment)
    if not row or row.get("article") != article:
        raise ValueError("The PDF attachment no longer belongs to this paper")
    if row.get("base") != digest:
        raise ValueError("This Mendeley attachment already has a different managed revision")
    if row["conflicts"] or not is_pdf_attachment(row):
        raise ValueError("The managed PDF is unavailable or has an unresolved attachment conflict")
    return row


def _save_mendeley_annotations(library, article, document_id, attachment, digest, notes):
    if not notes:
        return 0
    store = library.store
    contents = store.blob(digest).read_bytes()
    if sha256(contents).hexdigest() != digest:
        raise ValueError("The managed PDF changed since the migration preview")
    reader = PdfReader(BytesIO(contents))
    if read_only(reader):
        raise ValueError("Legacy annotations could not be embedded because the PDF is read only")
    count = 0
    for note in notes:
        key = stable_id("mendeley-annotation", f"{attachment}:{note['id']}")
        with store.lock:
            _require_migration_attachment(store, attachment, article, digest)
            _require_migration_article(library, article, document_id)
            previous = store.entity("annotation", key)
            if previous:
                saved = previous.get("data") or {}
                if (previous["conflicts"] or "source_id" in saved or
                        saved.get("attachment") != attachment or saved.get("base") != digest):
                    continue
                annotation = dict(saved, source_id=note["source_id"])
            else:
                annotation = validate_annotation(reader, note)
                annotation.update(attachment=attachment, base=digest, source_id=note["source_id"])
            store.commit([operation("annotation", key, "data", annotation)])
            if previous is None:
                count += 1
    return count


def _recover_cloud_attachment(library, article, document_id, row, source, siblings, warnings):
    store = library.store
    pdf = _hash_pdf(source)
    digest = pdf.sha256
    remote_id = row["mendeley_file_id"]
    key = stable_id("mendeley-file", f"{document_id}:{remote_id}")
    with store.lock:
        _require_migration_article(library, article, document_id)
        same_file = next((attachment for attachment in siblings
                          if attachment.get("base") == digest and not attachment["conflicts"]), None)
        if same_file:
            key = same_file["id"]
        else:
            previous = store.entity("attachment", key)
            if previous and previous.get("base") != digest:
                key = stable_id("mendeley-file-recovered", f"{document_id}:{remote_id}:{digest}")
        existing = store.entity("attachment", key)
        if existing:
            _require_migration_attachment(store, key, article, digest)
    library.store_file(source, expected=digest)
    if not existing:
        name = attachment_name(row.get("name") or f"{remote_id}.pdf")
        supplement_name = re.search(
            r"(?:^|[\s_.-])(?:supplement(?:al|ary)?|supporting[\s_.-]+information)(?:[\s_.-]|$)",
            name, re.IGNORECASE,
        )
        role = "supplement" if primary_attachment(siblings) or supplement_name else "main"
        with store.lock:
            _require_migration_article(library, article, document_id)
            store.commit([operation("attachment", key, field, value) for field, value in {
                "article": article, "name": name, "base": digest, "role": role, "format": "pdf",
            }.items()])
            siblings.append(_require_migration_attachment(store, key, article, digest))
    exact = row["expected_sha1"] == pdf.sha1
    differs = row["expected_sha1"] is not None and not exact
    notes = _attachment_annotations(pdf, row["source_annotations"], warnings) if exact else []
    annotations = _save_mendeley_annotations(library, article, document_id, key, digest, notes)
    with store.lock:
        _require_migration_attachment(store, key, article, digest)
        _require_migration_article(library, article, document_id)
        library.materialize(key)
        if not exact:
            store.record("projections", recovery_receipt_key(document_id, remote_id), {
                "kind": "mendeley_source", "base": digest, "provider_sha1": row["expected_sha1"],
                "provider_size": row["expected_size"], "received_sha1": pdf.sha1,
            })
    return int(not existing), annotations, differs


def apply_mendeley_recovery(library, preview, session):
    report = {
        "articles": 0, "attachments": 0, "annotations": 0, "collections": 0, "citation_keys_restored": 0,
        "cloud_downloaded": 0, "cloud_unavailable": 0, "cloud_checksum_differences": 0,
        "cloud_annotations_skipped": 0, "errors": [], "warnings": list(preview["warnings"]),
    }
    store = library.store
    with library.lock, tempfile.TemporaryDirectory(dir=store.root, prefix="mendeley-recovery-") as directory:
        siblings = defaultdict(list)
        for attachment in store.entities("attachment"):
            if attachment.get("article") and attachment.get("base") and is_pdf_attachment(attachment):
                siblings[attachment["article"]].append(attachment)
        candidates = ((item, row) for item in preview["articles"] for row in item["attachments"])
        for item, row in candidates:
            if row.get("recovery_outcome") == "downloaded":
                continue
            document_id = item["mendeley_id"]
            article = stable_id("mendeley-document", document_id)
            name = row.get("name") or row["mendeley_file_id"]
            title = item["metadata"]["title"] or document_id
            try:
                _require_migration_article(library, article, document_id)
                with stage_mendeley_pdf(
                    row["mendeley_file_id"], Path(directory), get_redirect=session.attachment_redirect,
                    expected_sha1=row["expected_sha1"], expected_size=row["expected_size"],
                    allow_catalog_sha1_mismatch=True,
                ) as source:
                    copied, annotations, differs = _recover_cloud_attachment(
                        library, article, document_id, row, source, siblings[article], report["warnings"],
                    )
            except MendeleyDownloadError as error:
                message = f"{title} ({name}). {error}"
                if error.stage == "api" and error.status in {403, 404, 410}:
                    report["cloud_unavailable"] += 1
                    report["warnings"].append(message)
                    continue
                report["errors"].append(message)
                if error.stage == "api" and error.status in {None, 401, 429}:
                    break
            except (OSError, ValueError, LookupError) as error:
                report["errors"].append(f"{title} ({name}). {error}")
            else:
                row["recovery_outcome"] = "downloaded"
                report["cloud_downloaded"] += 1
                report["attachments"] += copied
                report["annotations"] += annotations
                if differs:
                    report["cloud_checksum_differences"] += 1
                    report["cloud_annotations_skipped"] += len(row["source_annotations"])
    return report


def apply_mendeley(library, preview, selections):
    if not isinstance(selections, dict) or not all(isinstance(v, str) for v in selections.values()):
        raise ValueError("Invalid attachment selections")
    store = library.store
    counts = {"articles": 0, "attachments": 0, "annotations": 0, "collections": 0, "errors": []}
    archive = Path(preview["archive_root"])
    with library.lock:
        if preview.get("scope") == "pilot":
            if preview.get("include_collections") is not True and (
                preview["collections"] or any(item["collection_ids"] for item in preview["articles"])
            ):
                raise ValueError("Preview pilot collections before applying collection changes")
            existing = [
                store.entity("article", stable_id("mendeley-document", item["mendeley_id"])) or {}
                for item in preview["articles"]
            ]
            if selections or any(
                article.get("legacy_id") != item["mendeley_id"] or "legacy_id" in article.get("conflicts", {})
                for article, item in zip(existing, preview["articles"], strict=True)
            ):
                raise ValueError("Pilot migration can only update existing Mendeley papers with exact PDF matches")
        verified = _migration_attachment_choices(preview["articles"], selections)
        pdf_attachments = [row for row in store.entities("attachment")
                           if row.get("article") and "base" in row and is_pdf_attachment(row)]
        attached = {(row["article"], row["base"]): row for row in pdf_attachments if row["base"] and not row["conflicts"]}
        detached = {(row["article"], digest) for row in pdf_attachments if row["base"] is None and not row["conflicts"]
                    for digest in store.attachment_restore_bases(row["id"])}
        attachments_by_article = defaultdict(list)
        for row in pdf_attachments:
            if row["base"]:
                attachments_by_article[row["article"]].append(row)
        counts["citation_keys_restored"], counts["warnings"] = _restore_mendeley_citation_keys(library, preview)
        counts["warnings"].extend(preview.get("warnings", []))
        collections = {row["mendeley_id"]: stable_id("mendeley-folder", row["mendeley_id"])
                       for row in preview["collections"]}
        for row in preview["collections"]:
            cid = collections[row["mendeley_id"]]
            if not store.entity("collection", cid):
                store.commit([operation("collection", cid, "name", row["name"]),
                              operation("collection", cid, "parent_id", collections.get(row["parent_id"]))])
                counts["collections"] += 1
        for item in preview["articles"]:
            document_id = item["mendeley_id"]
            aid = stable_id("mendeley-document", document_id)
            native_added_at = normalize_library_timestamp(item["metadata"].get("added_at"))
            with store.lock:
                current = store.entity("article", aid)
                if article_trash_locked(current):
                    title = item["metadata"].get("title") or aid
                    counts["warnings"].append(f"{title}: Resolve its Trash status before migrating changes.")
                    continue
                if current and (current.get("legacy_id") != document_id or "legacy_id" in current["conflicts"]):
                    title = item["metadata"].get("title") or aid
                    counts["errors"].append(f"{title}: The Elementley record no longer matches this Mendeley paper.")
                    continue
                if not current:
                    metadata = {k: v for k, v in item["metadata"].items()
                                if k in FIELDS["article"] - {"trashed", "added_at"}}
                    metadata.update(legacy_id=item["mendeley_id"])
                    if native_added_at:
                        metadata["added_at"] = native_added_at
                    if not metadata.get("citation_key"):
                        metadata["citation_key"] = library.citation_key(metadata, aid)
                    store.commit([operation("article", aid, k, v) for k, v in metadata.items()])
                    counts["articles"] += 1
                else:
                    saved = store.values[("article", aid)]
                    changes = {
                        field: item["metadata"][field] for field in ("favorite", "read")
                        if field in item["metadata"] and not saved.get(field)
                    }
                    if native_added_at and (not current["added_at"] or native_added_at < current["added_at"]):
                        changes["added_at"] = native_added_at
                    if changes:
                        store.commit([operation("article", aid, field, value) for field, value in changes.items()])
                for mid in item["collection_ids"]:
                    if mid in collections:
                        key = f"{collections[mid]}:{aid}"
                        if not store.entity("membership", key):
                            store.commit([operation("membership", key, "present", True)])
            article_attachments = attachments_by_article[aid]
            main_digest = None
            for row in item["attachments"]:
                remote = row["mendeley_file_id"]
                candidate = verified.get((document_id, remote))
                if candidate is None:
                    continue
                fid = stable_id("mendeley-file", f"{document_id}:{remote}")
                digest = candidate["sha256"]
                try:
                    existing = store.entity("attachment", fid)
                    if existing is None:
                        existing = attached.get((aid, digest))
                        if existing is not None:
                            fid = existing["id"]
                    if ((existing and existing.get("article") == aid and "base" in existing
                         and existing["base"] is None and not existing["conflicts"])
                            or (existing is None and (aid, digest) in detached)):
                        counts["warnings"].append(f"{item['metadata'].get('title') or aid}: A detached PDF stayed detached.")
                        continue
                    if existing:
                        _require_migration_attachment(store, fid, aid, digest)
                        if store.is_deferred(digest):
                            source = verify_attachment(archive, candidate)
                            library.store_file(source, digest)
                            library.index_pdf(digest)
                        base = store.blob(digest)
                        verify_attachment(base.parent, {"path": str(base), "sha256": digest})
                    else:
                        # Reserve the main role before copying so a failed copy cannot promote a later attachment.
                        if main_digest is None and not primary_attachment(article_attachments):
                            main_digest = digest
                        role = "main" if digest == main_digest else "supplement"
                        source = verify_attachment(archive, candidate)
                        library.store_file(source, digest)
                        library.index_pdf(digest)
                        with store.lock:
                            _require_migration_article(library, aid, document_id)
                            if not store.entity("attachment", fid):
                                store.commit([operation("attachment", fid, k, v) for k, v in
                                              {"article": aid, "name": source.name, "base": digest, "role": role}.items()])
                                counts["attachments"] += 1
                            attachment = _require_migration_attachment(store, fid, aid, digest)
                        attached[(aid, digest)] = attachment
                        article_attachments.append(attachment)
                    if row.get("match") == "exact":
                        counts["annotations"] += _save_mendeley_annotations(
                            library, aid, document_id, fid, digest, row["annotations"],
                        )
                    with store.lock:
                        _require_migration_attachment(store, fid, aid, digest)
                        _require_migration_article(library, aid, document_id)
                        library.materialize(fid)
                except Exception as error:
                    name = row.get("name") or Path(candidate["path"]).name
                    title = item["metadata"].get("title") or aid
                    counts["errors"].append(f"{title} ({name}). {error}")
        library.refresh_bibtex()
    return counts

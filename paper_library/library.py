"""Local import, PDF projection, collection exports, and background work."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from threading import Lock, RLock
from time import sleep

from pypdf import PdfReader
from send2trash import send2trash

from .pdfs import (
    author_identities, digest_file, inspect_pdf, normalize_doi, read_only, render_pdf, text_index_profile,
    validate_annotation,
)
from .store import (
    COLLECTION_ICONS, DIGEST, FIELDS, ID, MAX_SYNC_RECORD_BYTES, Store, canonical, commit_id, new_id,
    operation, stable_id,
)


FILESYSTEM_FIELDS = {"inbox", "managed", "bibtex"}
DEFAULT_TEMPLATE = "{year}/{firstAuthor}/{title}.pdf"
_ICON_UNSET = object()
CITATION_STYLES = {
    style["id"]: style["label"]
    for style in json.loads(Path(__file__).with_name("citation_styles.json").read_text(encoding="utf-8"))
}
DEFAULT_SETTINGS = {
    "template": DEFAULT_TEMPLATE, "ocr_languages": "eng", "citation_style": "apa",
    "shortcut": "Ctrl+Shift+Y", "webdav_url": "", "webdav_username": "", "recycle_inbox": False,
    "auto_mark_read": False, "mirror_documents": True,
    "pdf_default_layout": "single", "pdf_default_zoom_mode": "fixed", "pdf_default_zoom_percent": "100",
}
WINDOWS_NAMES = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)
TOKEN = re.compile(r"\{([A-Za-z]+)\}")
KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+/-]*\Z")


def safe_component(value, fallback="Unknown"):
    value = unicodedata.normalize("NFC", str(value or "")).strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).rstrip(" .")
    if WINDOWS_NAMES.match(value):
        value = f"_{value}"
    return value[:85].rstrip(" .") or fallback


def bibtex_export_name(name, collection, occupied):
    decomposed = unicodedata.normalize("NFKD", name or "")
    letters = "".join(character for character in decomposed if not unicodedata.combining(character))
    stem = re.sub(r"[^A-Za-z0-9]+", "-", letters).strip("-") or "Collection"
    if WINDOWS_NAMES.fullmatch(stem):
        stem = f"Collection-{stem}"
    attempt = 0
    while True:
        suffix = "" if not attempt else f"-{collection[:8]}"
        if attempt > 1:
            suffix += f"-{attempt}"
        relative = f"{stem[:85 - len(suffix)].rstrip('-')}{suffix}.bib"
        normalized = relative.casefold()
        if normalized not in occupied:
            occupied.add(normalized)
            return relative
        attempt += 1


def bibtex_export_path(root, relative):
    if Path(relative).name != relative or Path(relative).suffix.lower() != ".bib":
        raise ValueError("Invalid BibTeX export filename")
    path = root / relative
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("The BibTeX filename is occupied by a link or other file type")
    rooted(root, relative)
    return path


def attachment_name(value):
    base = Path((value or "").replace("\\", "/").rsplit("/", 1)[-1])
    suffix = safe_component(base.suffix, fallback="") if base.suffix else ""
    return safe_component(base.stem, fallback="Supplement") + suffix


def is_pdf_attachment(row):
    # Older change records only contained PDF attachments.
    return row.get("format") != "file"


def article_trash_locked(article):
    return bool(article and (article.get("trashed") or "trashed" in article["conflicts"]))


def primary_attachment(rows):
    eligible = (row for row in rows if row.get("base") and is_pdf_attachment(row)
                and row.get("role") != "supplement" and "role" not in row["conflicts"])
    return min(eligible, key=lambda row: (row.get("role") != "main", row["id"]), default=None)


def main_attachment_conflicted(row):
    conflicts = row["conflicts"]
    return bool(conflicts and (row.get("role") != "supplement" or "role" in conflicts)
                and (is_pdf_attachment(row) or "format" in conflicts))


def validated_metadata(data):
    allowed = FIELDS["article"] - {"legacy_id", "trashed", "added_at", "merged_into"}
    if not isinstance(data, dict) or not data or data.keys() - allowed:
        raise ValueError("Unknown metadata field")
    if any(type(data[field]) is not bool for field in data.keys() & {"favorite", "read"}):
        raise ValueError("Favorite and read status must be boolean")
    if "authors" in data and (
        not isinstance(data["authors"], list) or not all(isinstance(name, str) for name in data["authors"])
    ):
        raise ValueError("Invalid author list")
    data = dict(data)
    publication_short = data.get("publication_short")
    if publication_short is not None:
        if not isinstance(publication_short, str):
            raise ValueError("Publication abbreviation must be text")
        data["publication_short"] = publication_short.strip() or None
    if "doi" in data and data["doi"] is not None:
        value = normalize_doi(data["doi"])
        if data["doi"] and not value:
            raise ValueError("Enter a valid DOI")
        data["doi"] = value
    key = data.get("citation_key")
    if key is not None and (not isinstance(key, str) or (key and not KEY_PATTERN.fullmatch(key))):
        raise ValueError("Invalid BibTeX citation key")
    return data


def same_bibliographic_reference(article, reference):
    stored_doi, supplied_doi = normalize_doi(article.get("doi")), normalize_doi(reference.get("doi"))
    if stored_doi and supplied_doi:
        return stored_doi == supplied_doi
    stored_authors, supplied_authors = article.get("authors") or [], reference.get("authors") or []
    return bool(
        reference.get("year") and article.get("year") == reference["year"]
        and " ".join((article.get("title") or "").casefold().split()) == " ".join(reference["title"].casefold().split())
        and stored_authors and [author_identities([name]) for name in stored_authors]
        == [author_identities([name]) for name in supplied_authors]
    )


def rooted(root, relative):
    root = root.resolve()
    result = (root / relative).resolve()
    if result == root or not result.is_relative_to(root):
        raise ValueError("File path must stay inside its configured folder")
    return result


def available_attachment_path(root, relative, attachment, *, current=None, reserved=()):
    relative = Path(relative)
    candidate = relative
    attempt = 0
    while True:
        # A linked filename belongs to the link's owner, even if its target is absent.
        if not (root / candidate).is_symlink():
            path = rooted(root, candidate)
            if candidate == current or (str(candidate).casefold() not in reserved and not path.exists()):
                return candidate, path
        attempt += 1
        suffix = attachment[:12] if attempt == 1 else f"{attachment[:12]}-{attempt}"
        candidate = relative.with_name(f"{relative.stem} [{suffix}]{relative.suffix}")


@contextmanager
def stable_inbox_source(path, *, allow_delete=False):
    if os.name != "nt":
        yield True
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    # Share reads but exclude writers. Allow Windows to rename the source during recycling.
    share = 0x01 | (0x04 if allow_delete else 0)
    handle = open_file(str(path), 0x80000000, share, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error not in (2, 3, 32, 33):  # Missing file, missing path, sharing violation, file locked.
            raise ctypes.WinError(error)
        yield False
        return
    try:
        yield True
    finally:
        close_handle(handle)


def stage_path(parent):
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=parent, prefix=".paper-", suffix=".tmp", delete=False) as file:
        return Path(file.name)


def publish_new(stage, destination):
    # A same-volume hard link creates the final name atomically without replacing a file.
    os.link(stage, destination)


def write_bytes(stage, content):
    with stage.open("wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


BIBTEX_MATH_SYMBOLS = {
    **dict(zip("αβγδεζηθικλμνξπρστυφχψω", ("\\" + name for name in (
        "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi pi rho sigma tau upsilon phi chi psi omega"
    ).split()), strict=True)),
    **dict(zip("ΓΔΘΛΞΠΣΥΦΨΩ", ("\\" + name for name in "Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega".split()),
               strict=True)),
    "±": r"\pm", "×": r"\times", "÷": r"\div", "−": "-", "·": r"\cdot",
    "≤": r"\leq", "≥": r"\geq", "≈": r"\approx", "∞": r"\infty", "∂": r"\partial", "∇": r"\nabla", "→": r"\rightarrow",
}
BIBTEX_NUMERIC_SCRIPTS = {
    "^": dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾", "0123456789+-=()", strict=True)),
    "_": dict(zip("₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎", "0123456789+-=()", strict=True)),
}
_SCRIPT_MARKERS = {character: marker for marker, digits in BIBTEX_NUMERIC_SCRIPTS.items() for character in digits}


def _greek_letter(character):
    return character.isalpha() and unicodedata.name(character, "").startswith("GREEK ")


def latex(value, *, scientific=True):
    escapes = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "%": r"\%", "&": r"\&",
               "#": r"\#", "_": r"\_", "$": r"\$", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    text = " ".join(str(value).split())
    if not scientific:
        return "".join(escapes.get(character, character) for character in text)
    parts = []
    for marker, run in groupby(enumerate(text), key=lambda indexed: _SCRIPT_MARKERS.get(indexed[1])):
        if marker is not None:
            digits = "".join(BIBTEX_NUMERIC_SCRIPTS[marker][character] for _, character in run)
            parts.append("{$" + marker + "{" + digits + "}$}")
            continue
        for index, character in run:
            macro = BIBTEX_MATH_SYMBOLS.get(character)
            # Greek letters in words or attached to accents are prose rather than isolated notation.
            if macro and _greek_letter(character):
                neighbors = text[max(0, index - 1):index] + text[index + 1:index + 2]
                if any(_greek_letter(other) or unicodedata.category(other).startswith("M") for other in neighbors):
                    macro = None
            parts.append("{$" + macro + "$}" if macro else escapes.get(character, character))
    return "".join(parts)


def bib_entry(article):
    kind = {"journal": "article", "journal-article": "article", "article-journal": "article",
            "article": "article", "book": "book", "conference_proceedings": "inproceedings",
            "proceedings-article": "inproceedings", "book_section": "incollection", "book-chapter": "incollection",
            "chapter": "incollection", "thesis": "phdthesis"}.get(
        article.get("type"), "article" if article.get("publication") else "misc")
    publication_field = {"article": "journal", "inproceedings": "booktitle", "incollection": "booktitle"}.get(kind, "howpublished")
    publisher_field = "school" if kind == "phdthesis" else "publisher"
    authors = []
    for name in article.get("authors") or []:
        escaped = latex(name, scientific=False)
        # BibTeX allows at most two commas in a parsed name. Keep ambiguous entries intact as literals.
        authors.append("{" + escaped + "}" if name.count(",") > 2 else escaped)
    fields = {
        "title": article.get("title"), "author": " and ".join(authors),
        "year": article.get("year"), publication_field: article.get("publication"),
        "shortjournal": article.get("publication_short") if kind == "article" else None,
        "volume": article.get("volume"), "number": article.get("issue"),
        "pages": article.get("pages"), publisher_field: article.get("publisher"), "doi": article.get("doi"),
    }
    return f"@{kind}{{{article['citation_key']},\n" + "".join(
        f"  {field} = {{{value if field == 'author' else latex(value, scientific=field == 'title')}}},\n"
        for field, value in fields.items() if value
    ) + "}\n"


def valid_bibliography_keys(articles, keys):
    return len(keys) == len({key.casefold() for key in keys}) and all(
        KEY_PATTERN.fullmatch(key) and (article.get("citation_key") or "citation_key" not in article["conflicts"])
        for article, key in zip(articles, keys, strict=True)
    )


class MetadataChanged(ValueError):
    def __init__(self, fields, message="Review the saved values before applying your metadata edits."):
        super().__init__(message)
        self.fields = fields


@dataclass(frozen=True)
class DeferredIndex:
    digest: str
    ocr: str
    profile: str
    warning_key: str
    previous_profile: str | None


class Library:
    def __init__(self, root):
        self.store = Store(root)
        self.lock = RLock()
        self.sync_lock = Lock()
        self._reconcile_lock = Lock()
        self.warnings = {}
        self.seen_inbox = {}
        self.last_sync = None
        self.sync_state = "idle"
        self.sync_error = None
        self.readonly_by_digest = {}
        self.verified_files = {}
        self._deferred_indexes_in_progress = set()
        self._annotation_cache_size = -1
        self._annotations_by_pdf = {}
        self._object_repair_generations = {}
        for field, name in {"inbox": "Inbox", "managed": "Papers", "bibtex": "BibTeX"}.items():
            path = root / name
            if self.store.setting(field) is None:
                self.store.set_settings({field: str(path)})
            Path(self.store.setting(field)).mkdir(parents=True, exist_ok=True)

    def settings(self):
        keys = set(DEFAULT_SETTINGS) | FILESYSTEM_FIELDS
        return {key: self.store.setting(key, DEFAULT_SETTINGS.get(key)) for key in keys}

    def save_settings(self, updates):
        settings = self.settings()
        unknown = set(updates) - set(settings)
        if unknown:
            raise ValueError("Unknown settings: " + ", ".join(sorted(unknown)))
        switches = {"recycle_inbox": "Recycle", "auto_mark_read": "Automatic mark-as-read",
                    "mirror_documents": "Download all documents"}
        for field, value in updates.items():
            if field in switches:
                if type(value) is not bool:
                    raise ValueError(f"{switches[field]} setting must be on or off")
            elif not isinstance(value, str) or len(value) > 2048:
                raise ValueError("Settings values must be text")
        settings.update(updates)
        roots = {}
        for key in FILESYSTEM_FIELDS:
            path = Path(settings[key])
            if not path.is_absolute():
                raise ValueError(f"{key} must be an absolute folder path")
            roots[key] = path.resolve()
            if key != "inbox" and settings[key] != self.store.setting(key):
                if any(record.get("kind") == key for record in self.store.records("projections").values()):
                    raise ValueError(f"The {key} folder is already in use; configure a new device library to relocate it")
            if path.exists() and not path.is_dir():
                raise ValueError(f"{key} must be a folder")
        if any(a == b or a.is_relative_to(b) or b.is_relative_to(a)
               for i, a in enumerate(roots.values()) for b in list(roots.values())[i + 1:]):
            raise ValueError("Inbox, managed PDFs, and BibTeX need separate folders")
        if any(path.is_relative_to(self.store.root / "objects") or self.store.root.is_relative_to(path)
               for path in roots.values()):
            raise ValueError("Choose folders separate from internal database storage")
        self.relative_pdf({"title": "Title", "authors": ["Author"], "year": 2020}, settings["template"])
        if not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", settings["ocr_languages"]):
            raise ValueError("OCR languages use Tesseract codes, for example eng+ces")
        if settings["citation_style"] not in CITATION_STYLES:
            raise ValueError("Unknown citation style")
        if settings["pdf_default_layout"] not in {"single", "continuous", "two-page"}:
            raise ValueError("Choose a supported default PDF page layout")
        if settings["pdf_default_zoom_mode"] not in {"fixed", "fit-width", "fit-page"}:
            raise ValueError("Choose a supported default PDF zoom mode")
        zoom_percent = settings["pdf_default_zoom_percent"]
        if not re.fullmatch(r"[0-9]{2,3}", zoom_percent) or not 50 <= int(zoom_percent) <= 250:
            raise ValueError("Fixed PDF zoom must be a whole percentage from 50 to 250")
        for path in roots.values():
            path.mkdir(parents=True, exist_ok=True)
        for key in roots.keys() & updates.keys():
            updates[key] = str(roots[key])
        self.store.set_settings(updates)

    def relative_pdf(self, article, template):
        author = (article.get("authors") or [""])[0]
        fields = {"year": article.get("year"), "firstAuthor": author,
                  "title": article.get("title"), "publication": article.get("publication")}
        parts = template.replace("\\", "/").split("/")
        if len(parts) > 5 or any(not part or part in {".", ".."} or ":" in part for part in parts):
            raise ValueError("Use a relative PDF template with up to five components")
        if set(TOKEN.findall(template)) - fields.keys() or "{" in TOKEN.sub("", template) or "}" in TOKEN.sub("", template):
            raise ValueError("Unknown PDF path template field")
        if not parts[-1].lower().endswith(".pdf"):
            raise ValueError("The PDF template must end in .pdf")
        values = [safe_component(TOKEN.sub(lambda match: safe_component(fields[match[1]]), part))
                  for part in parts[:-1]]
        return Path(*values, safe_component(TOKEN.sub(lambda match: safe_component(fields[match[1]]), parts[-1][:-4])) + ".pdf")

    def relative_attachment(self, attachment, article, template, rows=None):
        if is_pdf_attachment(attachment) and attachment.get("role") != "supplement":
            siblings = rows if rows is not None else self.store.entities("attachment")
            main = primary_attachment(row for row in siblings if row.get("article") == article["id"])
            if main and main["id"] == attachment["id"]:
                return self.relative_pdf(article, template)
        folder = f"{safe_component(article.get('title'), 'Paper')} [{article['id'][:12]}]"
        return Path("Supplements", folder, attachment_name(attachment.get("name")))

    def citation_key(self, article, key):
        author = (article.get("authors") or ["Paper"])[0].split(",")[0].split() or ["Paper"]
        name = unicodedata.normalize("NFKD", author[-1]).encode("ascii", "ignore").decode()
        return f"{re.sub('[^A-Za-z0-9]', '', name) or 'Paper'}{article.get('year') or ''}-{key[:10]}"

    def effective_citation_key(self, article):
        return article.get("citation_key") or self.citation_key(article, article["id"])

    def duplicate_citation_keys(self, articles):
        papers_by_key = {}
        for article in articles:
            if article.get("trashed"):
                continue
            key = self.effective_citation_key(article)
            papers_by_key.setdefault(key.casefold(), []).append((article["id"], key))
        return {paper: key for papers in papers_by_key.values() if len(papers) > 1 for paper, key in papers}

    def store_file(self, source, expected=None):
        stage = stage_path(self.store.root / "objects")
        try:
            with source.open("rb") as src, stage.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            digest = digest_file(stage)
            if expected and expected != digest:
                raise ValueError("The source file changed after it was selected")
            dst_path = self.store.blob(digest)
            try:
                publish_new(stage, dst_path)
            except FileExistsError:
                if digest_file(dst_path) != digest:
                    raise ValueError("Stored file failed checksum verification")
            self.store.complete_downloads({digest})
            return digest
        finally:
            stage.unlink(missing_ok=True)

    def reference_operations(self, key, data, collection):
        metadata = validated_metadata(data)
        title = metadata.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Enter a reference title")
        metadata["title"] = title.strip()
        if not metadata.get("citation_key"):
            metadata["citation_key"] = self.citation_key(metadata, key)
        metadata["added_at"] = datetime.now(timezone.utc).isoformat()
        changes = [operation("article", key, field, value) for field, value in metadata.items()]
        if collection is not None:
            changes.append(operation("membership", f"{collection}:{key}", "present", True))
        return changes

    def create_reference(self, data, collection=None):
        if collection is not None and not isinstance(collection, str):
            raise ValueError("Choose a collection")
        key = new_id()
        changes = self.reference_operations(key, data, collection)
        with self.lock:
            with self.store.lock:
                if collection is not None:
                    self.require_active_collection(collection)
                self.store.commit(changes)
            self.refresh_bibtex()
        return key

    def bibtex_import_plan(self, references, collection=None):
        with self.store.lock:
            if collection is not None:
                self.require_active_collection(collection)
            articles = {article["id"]: article for article in self.store.entities("article")}
            by_key = {}
            for article in articles.values():
                by_key.setdefault(self.effective_citation_key(article).casefold(), []).append(article)
            plan = []
            for reference in references:
                key = stable_id("bibtex-reference", hashlib.sha256(canonical(reference)).hexdigest())
                possible = by_key.get(reference["citation_key"].casefold(), [])
                existing = articles.get(key)
                if existing is None:
                    matches = [article for article in possible
                               if self.effective_citation_key(article) == reference["citation_key"]
                               and same_bibliographic_reference(article, reference)]
                    if len(matches) == 1:
                        existing = matches[0]
                if existing is not None:
                    status = "trashed" if article_trash_locked(existing) else "existing"
                    plan.append((existing["id"], reference, status))
                else:
                    status = "duplicate_key" if any(not article.get("trashed") for article in possible) else "new"
                    plan.append((key, reference, status))
            return plan

    def import_bibtex_references(self, references, collection=None):
        counts = {"created": 0, "filed": 0, "existing": 0, "skipped": 0}
        warnings = []
        with self.lock:
            with self.store.lock:
                changes = []
                for article, reference, status in self.bibtex_import_plan(references, collection):
                    if status == "trashed":
                        counts["skipped"] += 1
                        warnings.append(f"Skipped {reference['citation_key']}. Restore the existing paper from Trash first.")
                    elif status == "existing":
                        counts["existing"] += 1
                        if collection is not None:
                            key = f"{collection}:{article}"
                            membership = self.store.entity("membership", key)
                            if not membership or not membership.get("present"):
                                changes.append(operation("membership", key, "present", True))
                                counts["filed"] += 1
                    else:
                        changes.extend(self.reference_operations(article, reference, collection))
                        counts["created"] += 1
                        counts["filed"] += int(collection is not None)
                        if status == "duplicate_key":
                            warnings.append(f"Citation key {reference['citation_key']} is shared by multiple papers. Review the keys.")
                self.store.commit(changes, max_bytes=MAX_SYNC_RECORD_BYTES)
            if changes:
                self.refresh_bibtex()
        return {**counts, "warnings": warnings}

    def import_pdf(self, source, name, collection=None):
        with self.lock:
            if collection:
                self.require_active_collection(collection)
            digest = self.store_file(source)
            attachment_id = stable_id("inbox-pdf", digest)
            prior = next((a for a in self.store.entities("attachment")
                          if a.get("base") == digest and is_pdf_attachment(a) and a.get("role") != "supplement"), None)
            if prior:
                self.require_editable_article(prior["article"])
                if self.store.index_profile(digest) is None:
                    self.index_pdf(digest)
                self.materialize(prior["id"])
                if collection:
                    self.member(collection, prior["article"], True)
                return {"id": prior["article"], "attachment": prior["id"], "commit": None}
            existing = self.store.entity("attachment", attachment_id)
            if existing and "base" in existing and existing["base"] is None:
                with self.store.lock:
                    existing = self.store.entity("attachment", attachment_id)
                    article = existing["article"]
                    self._check_attachment_restore(existing, digest)
                    ops = [operation("attachment", attachment_id, "base", digest)]
                    if collection:
                        self.require_active_collection(collection)
                        ops.append(operation("membership", f"{collection}:{article}", "present", True))
                    change = self.store.commit(ops)
                self.materialize(attachment_id)
                self.refresh_bibtex()
                return {"id": article, "attachment": attachment_id, "commit": change["id"]}
            article_id = stable_id("inbox-article", digest)
            parsed = self.index_pdf(digest)
            metadata = dict(parsed["metadata"])
            if metadata.get("title") == digest:
                metadata["title"] = Path(name).stem
            metadata["citation_key"] = self.citation_key(metadata, article_id)
            ops = [operation("article", article_id, key, val) for key, val in metadata.items()]
            ops.extend(operation("attachment", attachment_id, key, val)
                       for key, val in {"article": article_id, "base": digest, "name": name, "role": "main"}.items())
            with self.store.lock:
                if collection:
                    self.require_active_collection(collection)
                    ops.append(operation("membership", f"{collection}:{article_id}", "present", True))
                if self.store.entity("article", article_id):
                    self.require_editable_article(article_id)
                else:
                    ops.append(operation("article", article_id, "added_at", datetime.now(timezone.utc).isoformat()))
                change = self.store.commit(ops)
            self.materialize(attachment_id)
            self.refresh_bibtex()
            return {"id": article_id, "attachment": attachment_id, "commit": change["id"]}

    def _existing_main_pdf(self, article, digest):
        self.require_editable_article(article)
        attachments = [row for row in self.store.entities("attachment") if row.get("article") == article]
        if any(main_attachment_conflicted(row) for row in attachments):
            raise MetadataChanged({"main_pdf": {"conflicted": True}}, "Resolve the main PDF conflict before attaching a file.")
        main = primary_attachment(attachments)
        if main and main["base"] != digest:
            raise MetadataChanged({"main_pdf": {"value": main["id"]}}, "This reference already has a main PDF. Use Replace PDF to change it.")
        if not main and any(
            row.get("role") == "supplement" and (row.get("base") == digest or
                any(variant["value"] == digest for variant in row["conflicts"].get("base", [])))
            for row in attachments
        ):
            raise MetadataChanged({"main_pdf": {"duplicate": True}},
                                  "This PDF is already attached as a supplementary file. Choose a different main PDF.")
        return main

    def _detached_main_slot(self, article, key):
        detached = [row for row in self.store.entities("attachment")
                    if row.get("article") == article and "base" in row and row["base"] is None and not row["conflicts"]
                    and is_pdf_attachment(row) and row.get("role") != "supplement"]
        return min(detached, key=lambda row: (row["id"] != key, row.get("role") != "main", row["id"]),
                   default={"id": key})["id"]

    def attach_main_pdf(self, article, source, name):
        key = stable_id("reference-main-pdf", article)
        with self.lock:
            digest = digest_file(source)
            with self.store.lock:
                main = self._existing_main_pdf(article, digest)
                if main and not self.store.is_deferred(digest):
                    self.materialize(main["id"])
                    return main["id"]
            self.store_file(source, expected=digest)
            self.index_pdf(digest)
            with self.store.lock:
                main = self._existing_main_pdf(article, digest)
                if main:
                    key = main["id"]
                else:
                    key = self._detached_main_slot(article, key)
                    existing = self.store.entity("attachment", key)
                    if existing and (existing.get("article") != article or existing.get("base") or existing["conflicts"]):
                        raise MetadataChanged({"main_pdf": {"conflicted": True}}, "Resolve the main PDF conflict before attaching a file.")
                    self.store.commit([operation("attachment", key, field, value) for field, value in {
                        "article": article, "base": digest, "name": attachment_name(name), "role": "main", "format": "pdf",
                    }.items()])
                self.materialize(key)
        return key

    def add_supplement(self, article, source, name):
        with self.lock:
            self.require_editable_article(article)
            if not source.is_file() or source.is_symlink():
                raise ValueError("Choose a regular supplementary file")
            with source.open("rb") as stream:
                header = stream.read(5)
            if not header:
                raise ValueError("Choose a nonempty supplementary file")
            name = attachment_name(name)
            is_pdf = name.lower().endswith(".pdf") or header.startswith(b"%PDF-")
            digest = digest_file(source)
            aid = stable_id("supplement", f"{article}:{digest}")
            with self.store.lock:
                siblings = [row for row in self.store.entities("attachment") if row.get("article") == article]
                main = primary_attachment(siblings)
                if main and main["base"] == digest:
                    raise ValueError("This file is already attached as the main PDF")
                prior = next((row for row in siblings if row.get("base") == digest), None)
                existing = self.store.entity("attachment", aid)
                if not prior and not existing:
                    detached_matches = [
                        row for row in siblings if row.get("role") == "supplement" and not row["conflicts"]
                        and row.get("base") is None and digest in self.store.attachment_restore_bases(row["id"])
                    ]
                    if len(detached_matches) == 1:
                        existing, = detached_matches
                        aid = existing["id"]
                if not prior and existing and (existing.get("base") or existing["conflicts"]):
                    raise ValueError("This supplementary file already has a different managed revision")
            if prior:
                if self.store.is_deferred(digest):
                    self.store_file(source, expected=digest)
                    if is_pdf:
                        self.index_pdf(digest)
                self.materialize(prior["id"])
                return prior["id"]
            self.store_file(source, expected=digest)
            if is_pdf:
                self.index_pdf(digest)
            with self.store.lock:
                self.require_editable_article(article)
                existing = self.store.entity("attachment", aid)
                if existing and existing.get("base") is None:
                    self._check_attachment_restore(existing, digest)
                    self.store.commit([operation("attachment", aid, "base", digest)])
                elif not existing:
                    self.store.commit([operation("attachment", aid, field, value) for field, value in {
                        "article": article, "base": digest, "name": name, "role": "supplement",
                        "format": "pdf" if is_pdf else "file",
                    }.items()])
            self.materialize(aid)
            return aid

    def index_pdf(self, digest, profile=None):
        base = self.verified_object(digest)
        ocr = self.store.setting("ocr_languages", DEFAULT_SETTINGS["ocr_languages"])
        profile = profile or text_index_profile(ocr)
        parsed = inspect_pdf(base, ocr)
        self._save_pdf_index(digest, profile, parsed)
        return parsed

    def _save_pdf_index(self, digest, profile, parsed):
        self.readonly_by_digest[digest] = parsed["readonly"]
        if parsed["warnings"]:
            self.warnings[f"ocr:{digest}"] = " · ".join(parsed["warnings"])
        else:
            self.warnings.pop(f"ocr:{digest}", None)
        index_version = profile if not parsed["warnings"] else f"{profile}:partial"
        self.store.index(digest, parsed["pages"], index_version)

    def downloaded_pdf_index(self, digest, attachment):
        ocr = self.store.setting("ocr_languages", DEFAULT_SETTINGS["ocr_languages"])
        profile = text_index_profile(ocr)
        previous = self.store.index_profile(digest)
        if previous not in (profile, f"{profile}:partial"):
            return DeferredIndex(digest, ocr, profile, f"pdf:{attachment}", previous)

    def _deferred_index_current(self, job):
        if (job.digest in self.pending_object_repairs()
                or self.store.index_profile(job.digest) != job.previous_profile):
            return False
        ocr = self.store.setting("ocr_languages", DEFAULT_SETTINGS["ocr_languages"])
        return text_index_profile(ocr) == job.profile

    def index_deferred_pdf(self, job):
        digest, profile = job.digest, job.profile
        identity = (digest, profile)
        with self.lock:
            if identity in self._deferred_indexes_in_progress or not self._deferred_index_current(job):
                return
            self._deferred_indexes_in_progress.add(identity)
        try:
            with self.lock:
                base = self.verified_object(digest)
                revision = self.verified_files[base][0]
            parsed = inspect_pdf(base, job.ocr)
            with self.lock, self.store.lock:
                if not self._deferred_index_current(job):
                    return
                self.verified_object(digest)
                if self.verified_files[base][0] != revision:
                    return
                if job.previous_profile is not None and parsed["warnings"]:
                    # An incomplete reindex can miss pages that were searchable before.
                    pages = list(parsed["pages"])
                    for page, previous in self.store.page_text(digest):
                        if page >= len(pages):
                            pages.extend([""] * (page + 1 - len(pages)))
                        if len(previous.strip()) > len(pages[page].strip()):
                            pages[page] = previous
                    parsed["pages"] = pages
                self._save_pdf_index(digest, profile, parsed)
        except (OSError, ValueError) as error:
            with self.lock:
                if self._deferred_index_current(job):
                    self.warnings.setdefault(job.warning_key, str(error))
        finally:
            with self.lock:
                self._deferred_indexes_in_progress.discard(identity)

    def article(self, key, attachments=None):
        record = self.store.entity("article", key, include_versions=True)
        if record is None:
            return None
        rows = attachments if attachments is not None else self.store.entities("attachment", include_versions=True)
        return self.describe_article(record, [row for row in rows if row.get("article") == key])

    def describe_article(self, record, rows, deferred=None):
        if deferred is None:
            deferred = self.store.deferred_objects()
        record = {**record, "field_versions": record["field_versions"].copy()}
        record.setdefault("trashed", False)
        record["field_versions"].setdefault("trashed", [])
        record["main_pdf_conflicted"] = any(main_attachment_conflicted(row) for row in rows)
        detached = [row for row in rows if "base" in row and row["base"] is None and not row["conflicts"]]
        record["detached_attachments"] = [
            {"id": row["id"], "name": row.get("name"), "role": row.get("role", "main"),
             "is_pdf": is_pdf_attachment(row), "base_versions": row["field_versions"]["base"],
             "restore_bases": self.store.attachment_restore_bases(row["id"])}
            for row in sorted(detached, key=lambda row: ((row.get("name") or "").casefold(), row["id"]))
        ]
        rows = [row for row in rows if row.get("base")]
        record["last_read_at"] = max((row["last_read_at"] for row in rows if row.get("last_read_at")), default=None)
        main = primary_attachment(rows)
        rows.sort(key=lambda row: (row is not main, (row.get("name") or "").casefold(), row["id"]))
        record["attachments"] = [
            {"id": row["id"], "name": row.get("name"), "base": row["base"],
             "base_versions": row["field_versions"]["base"], "readonly": bool(row["conflicts"]),
             "available_offline": row["base"] not in deferred,
             "role": "main" if row is main else "supplement", "is_pdf": is_pdf_attachment(row)}
            for row in rows
        ]
        return record

    @staticmethod
    def trash_field(article):
        return {"value": article.get("trashed", False),
                "versions": article["field_versions"].get("trashed", []),
                "conflicted": "trashed" in article["conflicts"]}

    def require_editable_article(self, article, *, include_versions=False):
        with self.store.lock:
            current = self.store.entity("article", article, include_versions=include_versions)
            if not current:
                raise LookupError("Unknown article")
            if article_trash_locked(current):
                if not include_versions:
                    current = self.store.entity("article", article, include_versions=True)
                field = self.trash_field(current)
                message = ("Resolve this paper's Trash conflict before editing it." if field["conflicted"]
                           else "Restore this paper from Trash before editing it.")
                raise MetadataChanged({"trashed": field}, message)
            return current

    def set_trashed(self, article, trashed, expected_versions):
        if (type(trashed) is not bool or not isinstance(expected_versions, list)
                or any(not isinstance(cid, str) or not DIGEST.fullmatch(cid) for cid in expected_versions)
                or expected_versions != sorted(set(expected_versions))):
            raise ValueError("Invalid Trash state or field versions")
        with self.lock:
            with self.store.lock:
                current = self.store.entity("article", article, include_versions=True)
                if not current:
                    raise LookupError("Unknown article")
                field = self.trash_field(current)
                if field["conflicted"] or (trashed != field["value"] and expected_versions != field["versions"]):
                    raise MetadataChanged({"trashed": field}, "The paper's Trash status changed. Review it before trying again.")
                if trashed != field["value"]:
                    self.store.commit([operation("article", article, "trashed", trashed)])
            self.refresh_bibtex()

    def annotations(self, attachment, base):
        def link(data):
            return (data.get("attachment"), data.get("base")) if data else None

        with self.store.lock:
            history_size = len(self.store.history)
            if self._annotation_cache_size != history_size:
                indexed = defaultdict(list)
                for row in self.store.entities("annotation"):
                    data = row.get("data")
                    agreed = link(data)
                    variants = row["conflicts"].get("data", [])
                    targets = {agreed, *(link(variant["value"]) for variant in variants)} - {None}
                    for target in targets:
                        indexed[target].append(dict(data if target == agreed else {}, id=row["id"], conflicts=row["conflicts"]))
                self._annotations_by_pdf = indexed
                self._annotation_cache_size = history_size
            return deepcopy(self._annotations_by_pdf.get((attachment, base), []))

    def _pdf_projection_annotations(self, row):
        data = self.annotations(row["id"], row["base"])
        revision = commit_id({"base": row["base"], "annotations": sorted(data, key=lambda a: a["id"])})
        return data, revision

    def _base_readonly(self, digest, path):
        if digest not in self.readonly_by_digest:
            with path.open("rb") as stream:
                self.readonly_by_digest[digest] = read_only(PdfReader(stream))
        return self.readonly_by_digest[digest]

    def attachment_state(self, attachment, *, allow_deferred=False):
        row = self.store.entity("attachment", attachment)
        if not row or not row.get("base") or not is_pdf_attachment(row):
            raise LookupError("PDF attachment is unavailable")
        data, revision = self._pdf_projection_annotations(row)
        if allow_deferred and self.store.is_deferred(row["base"]):
            # Synced notes can be read before the PDF's permissions or embedded notes are known.
            return row, data, None, revision, True
        base = self.verified_object(row["base"])
        base_annotations = [a for a in data if a.get("type")]
        readonly = self._base_readonly(row["base"], base)
        return row, data, base_annotations, revision, bool(row["conflicts"]) or readonly

    def managed_digest(self, path):
        stat = path.stat()
        revision = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
        previous = self.verified_files.get(path)
        if previous is not None and previous[0] == revision:
            return previous[1]
        digest = digest_file(path)
        self.verified_files[path] = (revision, digest)
        return digest

    def verified_object(self, digest):
        path = self.store.blob(digest)
        try:
            actual = self.managed_digest(path)
        except FileNotFoundError as error:
            raise ValueError("The local attachment object is missing") from error
        if actual != digest:
            raise ValueError("The local attachment object failed its SHA-256 integrity check")
        return path

    @staticmethod
    def _projected_local_file(root, projection):
        if not projection or projection["kind"] != "managed" or not projection.get("digest"):
            return None
        if projection.get("pending_digest"):
            return None
        relative = Path(projection["relative"])
        if relative.is_absolute() or ".." in relative.parts:
            return None
        try:
            path = rooted(root, relative)
            if path != root / relative or not path.is_file():
                return None
        except (OSError, ValueError):
            return None
        return path

    def local_attachment_files(self, article):
        # A file location is a read-only snapshot. Recycling checks it again under both locks.
        with self.store.lock:
            if not self.store.entity("article", article):
                raise LookupError("Unknown article")
            managed = self.store.setting("managed")
            projections = self.store.records("projections")
            deferred = self.store.deferred_objects()
            candidates = [(row, projections.get(f"pdf:{row['id']}"))
                          for row in self.store.entities("attachment", include_versions=True)
                          if row.get("article") == article and row.get("base") not in deferred]
        root = Path(managed).resolve()
        files = {}
        for row, projection in candidates:
            path = self._projected_local_file(root, projection)
            if path is not None:
                files[row["id"]] = {"path": str(path), "digest": projection["digest"],
                                    "expected_versions": row["field_versions"].get("base", [])}
        return files

    def recycle_local_attachment(self, attachment, path, digest, expected_versions):
        with self.lock, self.store.lock:
            row = self.store.entity("attachment", attachment, include_versions=True)
            if not row or not row.get("article") or "base" not in row:
                raise LookupError("Attachment is unavailable")
            article = row["article"]
            self.require_editable_article(article)
            versions = row["field_versions"]["base"]
            if row["conflicts"] or expected_versions != versions:
                raise MetadataChanged({"base": {"value": row["base"], "versions": versions}},
                                      "The attachment changed. Open Contents again before recycling it.")
            root = Path(self.settings()["managed"]).resolve()
            key = f"pdf:{attachment}"
            projections = self.store.records("projections")
            projection = projections.get(key)
            managed = self._projected_local_file(root, projection)
            if managed is None or str(managed) != path or projection["digest"] != digest:
                raise ValueError("The managed file changed or is no longer available. Open Contents again.")
            if any(other_key != key and self._projected_local_file(root, other) == managed
                   for other_key, other in projections.items() if other.get("relative") == projection["relative"]):
                raise ValueError("This managed file is shared by another attachment.")
            restore_bases = [row["base"]] if row["base"] else self.store.attachment_restore_bases(attachment)
            if not restore_bases:
                raise ValueError("The library has no revision to restore.")
            for base in restore_bases:
                self.verified_object(base)
            with stable_inbox_source(managed, allow_delete=True) as stable:
                if not stable or self._projected_local_file(root, projection) != managed:
                    raise ValueError("Close the file in other apps and try again.")
                if digest_file(managed) != digest:
                    raise ValueError("The managed file was edited outside Elementley. The file was preserved.")
                try:
                    send2trash(str(managed))
                except OSError as error:
                    raise ValueError(f"Could not move the managed file to the Recycle Bin: {error}") from None
            if row["base"]:
                self.set_attachment_detached(attachment, True, expected_versions, None)
            self.store.record("projections", key, dict(projection, digest=None, revision=None))
            return article

    def projected_path(self, attachment, *, pdf_only=False):
        with self.lock:
            row = self.store.entity("attachment", attachment)
            if not row or (pdf_only and not is_pdf_attachment(row)):
                raise LookupError("PDF attachment is unavailable" if pdf_only else "Attachment is unavailable")
            return self.materialize(attachment)

    def download_attachment(self, attachment):
        with self.lock:
            row = self.store.entity("attachment", attachment)
            if not row:
                raise LookupError("Attachment is unavailable")
            return self.materialize(attachment), attachment_name(row.get("name")), is_pdf_attachment(row)

    def require_pdf_revision(self, attachment, digest):
        with self.store.lock:
            row = self.store.entity("attachment", attachment)
            if not row or not is_pdf_attachment(row):
                raise LookupError("PDF attachment is unavailable")
            history = self.store.values.get(("attachment", attachment), {})
            if not any(value == digest for _, value in history.get("base", [])):
                raise LookupError("This PDF revision does not belong to the attachment")

    def attachment_revision_path(self, attachment, digest):
        with self.store.lock:
            self.require_pdf_revision(attachment, digest)
            path = self.store.blob(digest)
            if not path.is_file():
                raise LookupError("This PDF revision is unavailable")
            return self.verified_object(digest)

    def _check_attachment_restore(self, row, digest):
        self.require_editable_article(row["article"])
        if row["conflicts"] or row.get("base") is not None:
            raise MetadataChanged({"base": {"value": row.get("base")}}, "The attachment changed. Review it before restoring.")
        siblings = [file for file in self.store.entities("attachment")
                    if file["id"] != row["id"] and file.get("article") == row["article"]]
        if is_pdf_attachment(row) and row.get("role") != "supplement":
            if any(main_attachment_conflicted(file) for file in siblings):
                raise MetadataChanged({"main_pdf": {"conflicted": True}}, "Resolve the main PDF conflict before restoring.")
            if primary_attachment(siblings):
                raise MetadataChanged({"main_pdf": {"duplicate": True}}, "Remove the current main PDF before restoring this one.")
        if any(file.get("base") == digest or any(variant["value"] == digest
                                                for variant in file["conflicts"].get("base", [])) for file in siblings):
            raise MetadataChanged({"base": {"duplicate": True}}, "This file is already attached to the paper.")

    def set_attachment_detached(self, attachment, detached, expected_versions, restore_base):
        if expected_versions != sorted(set(expected_versions)) or detached != (restore_base is None):
            raise ValueError("Invalid attachment state or versions")
        with self.lock:
            with self.store.lock:
                row = self.store.entity("attachment", attachment, include_versions=True)
                if not row or not row.get("article") or "base" not in row:
                    raise LookupError("Attachment is unavailable")
                article = row["article"]
                self.require_editable_article(article)
                base = row.get("base")
                versions = row["field_versions"]["base"]
                if row["conflicts"] or (base != restore_base and versions != expected_versions):
                    field = {"value": base, "versions": versions, "conflicted": bool(row["conflicts"])}
                    raise MetadataChanged({"base": field}, "The attachment changed. Review it before trying again.")
                if base == restore_base:
                    return article
                if not detached:
                    if restore_base not in self.store.attachment_restore_bases(attachment):
                        raise ValueError("Choose a recorded revision of this detached file.")
                    self._check_attachment_restore(row, restore_base)
                    self.verified_object(restore_base)
                self.store.commit([operation("attachment", attachment, "base", restore_base)])
                key = f"pdf:{attachment}"
                self.warnings.pop(key, None)
                if not detached:
                    try:
                        self.materialize(attachment)
                    except (OSError, ValueError) as error:
                        self.warnings[key] = str(error)
            return article

    def _check_replacement_base(self, attachment, expected_base):
        row = self.store.entity("attachment", attachment)
        if not row or not is_pdf_attachment(row):
            raise LookupError("PDF attachment is unavailable")
        self.require_editable_article(row.get("article"))
        if row["conflicts"]:
            raise ValueError("Resolve the PDF conflict before replacing the attachment")
        if row.get("base") != expected_base:
            raise ValueError("The PDF changed. Reload the library before replacing it")

    def replace_attachment(self, attachment, source, expected_base):
        with self.lock:
            self._check_replacement_base(attachment, expected_base)
            digest = digest_file(source)
            reader = PdfReader(str(source))
            if reader.is_encrypted or not reader.pages:
                raise ValueError("Choose a readable PDF with at least one page")
            if digest != expected_base:
                self.store_file(source, expected=digest)
                self.index_pdf(digest)
            with self.store.lock:
                self._check_replacement_base(attachment, expected_base)
                self.materialize(attachment)
                if digest != expected_base:
                    self.store.commit([operation("attachment", attachment, "base", digest)])
                    try:
                        self.materialize(attachment)
                    except (OSError, ValueError) as error:
                        raise ValueError(f"Replacement recorded. The managed PDF update is pending: {error}") from error
            return {"id": attachment, "base": digest}

    def materialize(self, attachment, new_relative=None, *, rebuild=False):
        row = self.store.entity("attachment", attachment)
        if not row or not row.get("base"):
            raise LookupError("Attachment is unavailable")
        is_pdf = is_pdf_attachment(row)
        label = "PDF" if is_pdf else "file"
        if is_pdf:
            data, revision = self._pdf_projection_annotations(row)
            base = self.verified_object(row["base"])
        else:
            revision = row["base"]
            base = self.store.blob(revision)
        key = f"pdf:{attachment}"
        root = Path(self.store.setting("managed"))
        old = self._recover_projection(root, key, self.store.get_record("projections", key))
        previous = rooted(root, old["relative"]) if old else None
        automatic = new_relative is None and old is None
        if automatic:
            article = self.store.entity("article", row["article"]) or {"id": row["article"]}
            template = self.store.setting("template", DEFAULT_TEMPLATE)
            preferred = self.relative_attachment(row, article, template)
            reserved = self._reserved_projection_paths(key)
            relative, dest = available_attachment_path(root, preferred, attachment, reserved=reserved)
        else:
            relative = Path(new_relative or old["relative"])
            if (root / relative).is_symlink():
                raise ValueError("The target filename is already in use")
            dest = previous if old and relative == Path(old["relative"]) else rooted(root, relative)
            if dest != previous and (dest.exists() or str(relative).casefold() in self._reserved_projection_paths(key)):
                raise ValueError("The target filename is already in use")
        existing = not automatic and dest.exists()
        if existing and previous == dest:
            actual = self.managed_digest(dest)
            if actual != old.get("digest"):
                raise ValueError(f"The managed {label} was edited outside the app; the external file was preserved")
            if old.get("revision") == revision and not rebuild:
                return dest
        if previous and previous != dest and previous.exists() and digest_file(previous) != old.get("digest"):
            raise ValueError(f"The managed {label} was edited outside the app; the external file was preserved")
        stage = stage_path(dest.parent)
        try:
            if is_pdf:
                annotations = [] if self._base_readonly(row["base"], base) else [item for item in data if item.get("type")]
                render_pdf(base, annotations, stage)
            else:
                with base.open("rb") as src, stage.open("wb") as target:
                    shutil.copyfileobj(src, target, length=1024 * 1024)
                    target.flush()
                    os.fsync(target.fileno())
            staged_hash = digest_file(stage)
            if not is_pdf and staged_hash != row["base"]:
                raise ValueError("The supplementary file failed checksum verification")
            while True:
                pending = dict(old or {"kind": "managed", "relative": str(relative), "digest": None, "revision": None},
                               pending_relative=str(relative), pending_digest=staged_hash, pending_revision=revision)
                self.store.record("projections", key, pending)
                try:
                    if existing:
                        if digest_file(dest) != pending["digest"]:
                            raise ValueError(f"The managed {label} changed during the save")
                        os.replace(stage, dest)
                    else:
                        publish_new(stage, dest)
                except FileExistsError as error:
                    if old:
                        self.store.record("projections", key, old)
                    if not automatic:
                        raise ValueError("The target filename is already in use. Refresh the move preview.") from error
                    reserved.add(str(relative).casefold())
                    relative, dest = available_attachment_path(root, preferred, attachment, reserved=reserved)
                else:
                    break
            self._finish_projection(key, relative, dest, staged_hash, revision, previous, old and old["digest"])
            return dest
        finally:
            stage.unlink(missing_ok=True)

    def _reserved_projection_paths(self, key):
        return {str(Path(record["relative"])).casefold() for name, record in self.store.records("projections").items()
                if name != key and record.get("kind") == "managed" and record.get("digest")}

    def _recover_projection(self, root, key, old):
        if old is None:
            return None
        if old.get("pending_digest") is None:
            return old if old.get("digest") else None
        relative = old.get("pending_relative", old["relative"])
        if not (root / relative).is_symlink():
            target = rooted(root, relative)
            if target.is_file() and self.managed_digest(target) == old["pending_digest"]:
                previous = rooted(root, old["relative"]) if old.get("digest") else None
                return self._finish_projection(key, relative, target, old["pending_digest"], old["pending_revision"],
                                               previous, old.get("digest"))
        if not old.get("digest"):
            return None
        stable = {name: old[name] for name in ("kind", "relative", "digest", "revision")}
        self.store.record("projections", key, stable)
        return stable

    def _finish_projection(self, key, relative, dest, digest, revision, previous, previous_digest):
        if previous and previous != dest and previous.is_file() and digest_file(previous) == previous_digest:
            previous.unlink()
        record = {"kind": "managed", "relative": str(relative), "digest": digest, "revision": revision}
        self.store.record("projections", key, record)
        return record

    def edit_annotation(self, attachment, key, data, revision):
        with self.lock:
            with self.store.lock:
                row, existing, _, current, readonly = self.attachment_state(attachment)
                self.require_editable_article(row.get("article"))
                if readonly:
                    raise ValueError("This PDF is read only")
                if revision != current:
                    raise ValueError("The PDF changed. Reopen it before saving your annotation")
                annotation = None
                if key is not None:
                    annotation = next((item for item in existing if item["id"] == key), None)
                    if annotation is None:
                        raise LookupError("Unknown annotation")
                    if annotation["conflicts"]:
                        raise ValueError("Resolve this annotation's conflicting changes in Conflicts before editing or deleting it")
                self.materialize(attachment)
                key = key or new_id()
                payload = None
                if data is not None:
                    payload = validate_annotation(PdfReader(str(self.store.blob(row["base"]))), data)
                    payload.update(attachment=attachment, base=row["base"])
                    if annotation and "source_id" in annotation:
                        payload["source_id"] = annotation["source_id"]
                self.store.commit([operation("annotation", key, "data", payload)])
            try:
                self.materialize(attachment)
            except (OSError, ValueError) as error:
                raise ValueError(f"Annotation recorded; the PDF update is pending: {error}") from error
            return key

    def record_pdf_open(self, attachment):
        with self.store.lock:
            file = self.store.entity("attachment", attachment)
            if not file or not file.get("base") or not is_pdf_attachment(file):
                raise LookupError("Unknown PDF")
            article = self.store.entity("article", file.get("article"))
            if not article or article_trash_locked(article):
                return
            opened = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            if not file.get("last_read_at") or file["last_read_at"] < opened:
                self.store.commit([operation("attachment", attachment, "last_read_at", opened)])

    def patch_article(self, article, data, *, expected_versions=None):
        data = validated_metadata(data)
        if expected_versions is not None and (
            not isinstance(expected_versions, dict) or expected_versions.keys() != data.keys()
            or any(not isinstance(versions, list)
                   or any(not isinstance(cid, str) or not DIGEST.fullmatch(cid) for cid in versions)
                   or versions != sorted(set(versions)) for versions in expected_versions.values())
        ):
            raise ValueError("Invalid metadata field versions")
        with self.store.lock:
            current = self.require_editable_article(article, include_versions=expected_versions is not None)
            if expected_versions is not None:
                changed = {}
                for field, value in data.items():
                    versions = current["field_versions"].get(field, [])
                    conflicted = field in current["conflicts"]
                    if conflicted or (versions != expected_versions[field] and value != current.get(field)):
                        changed[field] = {"value": current.get(field), "versions": versions, "conflicted": conflicted}
                if changed:
                    raise MetadataChanged(changed)
            self.store.commit([operation("article", article, field, value) for field, value in data.items()
                               if field in current["conflicts"] or value != current.get(field)])
        if data.keys() - {"favorite", "read"}:
            self.refresh_bibtex()
        return self.article(article)

    @staticmethod
    def _merge_source_ids(primary, sources):
        if (not isinstance(sources, (list, tuple)) or not sources
                or not all(isinstance(key, str) and ID.fullmatch(key) for key in [primary, *sources])
                or len({primary, *sources}) != len(sources) + 1):
            raise ValueError("Choose a primary paper and at least one different source paper")
        return sorted(sources)

    def _article_merge_plan(self, primary, sources):
        papers = [self.require_editable_article(key, include_versions=True) for key in [primary, *sources]]
        if any(row["conflicts"] for row in papers):
            raise ValueError("Resolve the selected papers' conflicts before merging")
        paper_ids = {row["id"] for row in papers}
        attachments = defaultdict(list)
        for row in self.store.entities("attachment", include_versions=True):
            owner = row.get("article")
            if owner not in paper_ids and not any(item["value"] in paper_ids
                                                 for item in row["conflicts"].get("article", [])):
                continue
            if row["conflicts"]:
                raise ValueError("Resolve the selected papers' file conflicts before merging")
            if row.get("base"):
                attachments[owner].append(row)

        active = {row["id"]: row["base"] for rows in attachments.values() for row in rows}
        notes = defaultdict(list)
        for row in self.store.entities("annotation", include_versions=True):
            data = row.get("data")
            for value in [data, *(item["value"] for item in row["conflicts"].get("data", []))]:
                if value and active.get(value["attachment"]) == value["base"]:
                    if row["conflicts"]:
                        raise ValueError("Resolve the selected papers' annotation conflicts before merging")
                    notes[value["attachment"]].append(row)

        memberships = [row for row in self.store.entities("membership", include_versions=True)
                       if row["id"].split(":")[1] in paper_ids]
        collection_ids = {row["id"].split(":")[0] for row in memberships if row.get("present")}
        collections = {key: self.store.entity("collection", key, include_versions=True) for key in collection_ids}
        collections = {key: row for key, row in collections.items() if row is not None}
        main = {key: primary_attachment(attachments[key]) for key in [primary, *sources]}
        main_ids = {row["id"] for row in main.values() if row}
        target_files = sorted(attachments[primary], key=lambda row: (row["id"] not in main_ids, row["id"]))
        source_files = sorted((row for key in sources for row in attachments[key]),
                              key=lambda row: (row["id"] not in main_ids, row["article"], row["id"]))

        known, files = {}, []
        for row in target_files + source_files:
            identity = (row["base"], is_pdf_attachment(row))
            prior = known.setdefault(identity, row["id"])
            if row["article"] != primary:
                files.append({"id": row["id"], "article_id": row["article"], "name": row.get("name"),
                              "base": row["base"], "is_pdf": identity[1],
                              "role": "main" if row["id"] in main_ids else "supplement",
                              "annotation_count": len(notes[row["id"]]),
                              "duplicate_of": prior if prior != row["id"] else None,
                              "action": "reuse" if prior != row["id"] else "add"})

        def summarize(row):
            return {"id": row["id"], "title": row.get("title"), "citation_key": self.effective_citation_key(row)}

        token = commit_id({
            "papers": papers, "files": target_files + source_files,
            "notes": sorted((row for group in notes.values() for row in group), key=lambda row: row["id"]),
            "memberships": sorted(memberships, key=lambda row: row["id"]), "collections": collections,
        })
        preview = {"primary": summarize(papers[0]), "sources": [summarize(row) for row in papers[1:]],
                   "collections": [{"id": key, "name": collections[key].get("name")} for key in sorted(collections)],
                   "attachments": files, "token": token}
        return preview, target_files, source_files, notes, memberships, collections

    def preview_article_merge(self, primary, sources):
        sources = self._merge_source_ids(primary, sources)
        with self.store.lock:
            return self._article_merge_plan(primary, sources)[0]

    def _already_merged(self, primary, source):
        row = self.store.entity("article", source, include_versions=True)
        if not row or row.get("merged_into") != primary or not row.get("trashed") or row["conflicts"]:
            return False
        versions = row["field_versions"]
        return bool(set(versions["merged_into"]).intersection(versions["trashed"]))

    def merge_downloads(self, primary, sources, choices, expected_token):
        """Return only selected remote files. The merge rechecks the preview after transfer."""
        sources = self._merge_source_ids(primary, sources)
        with self.store.lock:
            deferred = self.store.deferred_objects()
            if not deferred or all(self._already_merged(primary, source) for source in sources):
                return []
            preview = self._article_merge_plan(primary, sources)[0]
            if preview["token"] != expected_token:
                raise MetadataChanged({}, "The selected papers changed. Preview the merge again.")
            files = preview["attachments"]
            if not choices.keys() <= {file["id"] for file in files}:
                raise ValueError("Choose files from the merge preview")
            return [file for file in files if file["base"] in deferred
                    and choices.get(file["id"], file["action"]) != "skip"]

    def merge_articles(self, primary, sources, choices, expected_token):
        sources = self._merge_source_ids(primary, sources)
        if (not isinstance(expected_token, str) or not DIGEST.fullmatch(expected_token)
                or not isinstance(choices, dict)
                or any(not isinstance(value, str) or value not in {"add", "reuse", "keep_separate", "skip"}
                       for value in choices.values())):
            raise ValueError("Invalid merge preview or attachment choices")
        counts = {"primary": primary, "archived": sources, "attachments_added": 0, "attachments_reused": 0,
                  "attachments_skipped": 0, "annotations_added": 0, "memberships_added": 0,
                  "already_merged": False, "warnings": []}
        with self.lock:
            with self.store.lock:
                if all(self._already_merged(primary, source) for source in sources):
                    self.require_editable_article(primary)
                    counts["already_merged"] = True
                    deferred = self.store.deferred_objects()
                    affected = {row["id"] for row in self.store.entities("attachment")
                                if row.get("article") == primary and row.get("base") and row["base"] not in deferred}
                else:
                    plan = self._article_merge_plan(primary, sources)
                    if plan[0]["token"] != expected_token:
                        raise MetadataChanged({}, "The selected papers changed. Preview the merge again.")
                    affected = self._commit_article_merge(primary, sources, choices, plan, counts)
            for attachment in sorted(affected):
                key = f"pdf:{attachment}"
                try:
                    self.materialize(attachment)
                    self.warnings.pop(key, None)
                except (LookupError, OSError, ValueError) as error:
                    warning = f"The merged file's local copy needs attention: {error}"
                    self.warnings[key] = warning
                    counts["warnings"].append(warning)
            self.refresh_bibtex()
        return counts

    def _commit_article_merge(self, primary, sources, choices, plan, counts):
        preview, target_files, source_files, notes, memberships, collections = plan
        entries = {item["id"]: item for item in preview["attachments"]}
        if not choices.keys() <= entries.keys():
            raise ValueError("Choose files from the merge preview")
        known, verified, affected = {}, set(), set()
        target_main = primary_attachment(target_files)
        for row in target_files:
            known.setdefault((row["base"], is_pdf_attachment(row)), row["id"])

        ops = [operation("article", primary, "trashed", False)]
        for source in sources:
            ops.extend([operation("article", source, "merged_into", primary),
                        operation("article", source, "trashed", True)])
        current_memberships = {row["id"] for row in memberships if row.get("present")}
        for collection in sorted(collections):
            coordinate = f"{collection}:{primary}"
            if coordinate not in current_memberships:
                ops.append(operation("membership", coordinate, "present", True))
                counts["memberships_added"] += 1

        for row in source_files:
            source = row["id"]
            entry = entries[source]
            action = choices.get(source, entry["action"])
            if action == "skip":
                counts["attachments_skipped"] += 1
                continue
            digest = row["base"]
            if digest not in verified:
                self.verified_object(digest)
                verified.add(digest)
            identity = (digest, entry["is_pdf"])
            target = known.get(identity) if action == "reuse" else None
            promote = not target_main and entry["role"] == "main"
            if target:
                counts["attachments_reused"] += 1
                existing = self.store.entity("attachment", target)
            else:
                target = stable_id("merged-attachment", f"{primary}:{source}:{digest}")
                existing = self.store.entity("attachment", target)
                if existing and (existing.get("article") != primary or existing.get("base") != digest
                                 or existing["conflicts"] or is_pdf_attachment(existing) != entry["is_pdf"]):
                    raise ValueError("A previously merged file has changed. Review it before merging again.")
                if not existing:
                    fields = {"article": primary, "base": digest, "name": row.get("name"),
                              "format": "pdf" if entry["is_pdf"] else "file",
                              "role": "main" if promote else "supplement"}
                    if row.get("last_read_at"):
                        fields["last_read_at"] = row["last_read_at"]
                    ops.extend(operation("attachment", target, field, value) for field, value in fields.items())
                    counts["attachments_added"] += 1
                known.setdefault(identity, target)

            if promote:
                if existing and existing.get("role") == "supplement":
                    ops.append(operation("attachment", target, "role", "main"))
                target_main = target
            for note in notes[source]:
                key = stable_id("merged-annotation", f"{target}:{note['id']}")
                if self.store.entity("annotation", key) is None:
                    ops.append(operation("annotation", key, "data", dict(note["data"], attachment=target)))
                    counts["annotations_added"] += 1
            affected.add(target)

        self.store.commit(ops, max_bytes=MAX_SYNC_RECORD_BYTES)
        return affected

    def add_tags(self, articles, tags):
        additions = {}
        for tag in tags:
            name = tag.strip()
            if name:
                additions.setdefault(name.casefold(), name)
        if not additions:
            raise ValueError("Enter at least one tag.")
        with self.store.lock:
            changes = []
            for article in dict.fromkeys(articles):
                current = self.require_editable_article(article, include_versions=True)
                if "tags" in current["conflicts"]:
                    title = current.get("title") or "Untitled paper"
                    field = {"value": current.get("tags"), "versions": current["field_versions"]["tags"], "conflicted": True}
                    raise MetadataChanged({"tags": field}, f"Resolve the tag conflict on {title} before applying tags.")
                existing = current.get("tags", [])
                names = {name.strip().casefold() for name in existing}
                new_tags = [name for key, name in additions.items() if key not in names]
                if new_tags:
                    changes.append(operation("article", article, "tags", existing + new_tags))
            self.store.commit(changes)
            return len(changes)

    @staticmethod
    def _collection_ancestors(row, lookup):
        parents = []
        seen = {row["id"]}
        parent = row.get("parent_id")
        while parent:
            record = lookup(parent)
            if not record or parent in seen:
                return []
            seen.add(parent)
            parents.append(record)
            parent = record.get("parent_id")
        return parents

    @staticmethod
    def _collection_locked(row):
        return row.get("removed") or "removed" in row["conflicts"]

    def collection_views(self):
        rows = {row["id"]: row for row in self.store.entities("collection", include_versions=True)}
        active = []
        removed = []
        for row in rows.values():
            ancestors = self._collection_ancestors(row, rows.get)
            view = dict(row, parent_id=ancestors[0]["id"] if ancestors else None,
                        locked="removed" in row["conflicts"] or any(self._collection_locked(parent) for parent in ancestors))
            if row["removed"]:
                view["can_restore"] = not view["locked"]
                view["path"] = [part["name"] for part in reversed(ancestors) if part.get("name")]
                removed.append(view)
            elif not any(parent["removed"] for parent in ancestors):
                active.append(view)
        return active, removed

    def collections(self):
        return self.collection_views()[0]

    def require_active_collection(self, collection):
        with self.store.lock:
            row = self.store.entity("collection", collection)
            if not row:
                raise LookupError("Unknown collection")
            ancestors = self._collection_ancestors(row, lambda key: self.store.entity("collection", key))
            blocked = next((part for part in [row, *ancestors] if self._collection_locked(part)), None)
            if blocked:
                raise MetadataChanged({"removed": {"collection": blocked["id"], "value": blocked["removed"]}},
                                      "Restore the collection in Trash or resolve its removal conflict before editing it.")
            return row

    def set_collection(self, key, name, parent, *, icon=_ICON_UNSET):
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("Enter a collection name")
        if parent is not None and not isinstance(parent, str):
            raise ValueError("Choose a parent collection")
        if icon is not _ICON_UNSET and icon is not None and (not isinstance(icon, str) or icon not in COLLECTION_ICONS):
            raise ValueError("Choose a collection icon from the catalog")
        with self.store.lock:
            current = self.require_active_collection(key) if key else None
            key = key or new_id()
            if parent:
                if not self.store.entity("collection", parent):
                    raise ValueError("Invalid parent collection")
                self.require_active_collection(parent)
            visited = {key}
            ancestor = parent
            while ancestor:
                row = self.store.entity("collection", ancestor)
                if not row or ancestor in visited:
                    raise ValueError("Invalid parent collection")
                visited.add(ancestor)
                ancestor = row.get("parent_id")
            fields = {"name": name.strip(), "parent_id": parent}
            if icon is not _ICON_UNSET and (current or icon is not None):
                fields["icon"] = icon
            self.store.commit([operation("collection", key, field, value) for field, value in fields.items()
                               if not current or field in current["conflicts"] or value != current.get(field)])
        self.refresh_bibtex()
        return self.store.entity("collection", key)

    def set_collection_removed(self, collection, removed, expected_versions):
        if (type(removed) is not bool or not isinstance(expected_versions, list)
                or any(not isinstance(cid, str) or not DIGEST.fullmatch(cid) for cid in expected_versions)
                or expected_versions != sorted(set(expected_versions))):
            raise ValueError("Invalid collection state or versions")
        with self.lock:
            with self.store.lock:
                row = self.store.entity("collection", collection, include_versions=True)
                if not row:
                    raise LookupError("Unknown collection")
                current = row["removed"]
                versions = row["field_versions"]["removed"]
                conflicted = "removed" in row["conflicts"]
                if conflicted or (removed != current and expected_versions != versions):
                    field = {"value": current, "versions": versions, "conflicted": conflicted}
                    raise MetadataChanged({"removed": field}, "The collection changed. Review it before trying again.")
                if removed == current:
                    return row
                ancestors = self._collection_ancestors(row, lambda key: self.store.entity("collection", key))
                if any(self._collection_locked(parent) for parent in ancestors):
                    raise MetadataChanged({"removed": {"value": current}},
                                          "Restore the parent collection or resolve its removal conflict first.")
                self.store.commit([operation("collection", collection, "removed", removed)])
                row = self.store.entity("collection", collection, include_versions=True)
            self.refresh_bibtex()
            return row

    def member(self, collection, article, present):
        with self.store.lock:
            self.require_active_collection(collection)
            self.require_editable_article(article)
            key = f"{collection}:{article}"
            self.store.commit([operation("membership", key, "present", present)])
        self.refresh_bibtex()

    def add_members(self, collection, articles):
        with self.store.lock:
            target = self.require_active_collection(collection)
            changes = []
            for article in dict.fromkeys(articles):
                self.require_editable_article(article)
                key = f"{collection}:{article}"
                membership = self.store.entity("membership", key)
                if not membership or not membership.get("present"):
                    changes.append(operation("membership", key, "present", True))
            self.store.commit(changes)
        self.refresh_bibtex()
        return target

    def memberships(self, collections=None):
        active = {row["id"] for row in collections} if collections is not None else None
        memberships = {}
        for row in self.store.entities("membership"):
            if row.get("present"):
                collection, article = row["id"].split(":")
                if active is None or collection in active:
                    memberships.setdefault(collection, set()).add(article)
        return memberships

    @staticmethod
    def collection_contents(collections, memberships):
        parents = {row["id"]: row.get("parent_id") for row in collections}
        contents = {key: set(memberships.get(key, ())) for key in parents}
        for key, articles in memberships.items():
            parent = parents.get(key)
            while parent:
                contents[parent].update(articles)
                parent = parents[parent]
        return contents

    def refresh_bibtex(self):
        with self.lock:
            root = Path(self.settings()["bibtex"]).resolve()
            try:
                root.mkdir(parents=True, exist_ok=True)
                disk_names = {path.name.casefold() for path in root.iterdir()}
            except OSError as error:
                self.warnings["bibtex-folder"] = str(error)
                return
            self.warnings.pop("bibtex-folder", None)
            with self.store.lock:
                projections = self.store.records("projections")
                active = self.collections()
                collections = self.store.entities("collection")
                contents = self.collection_contents(active, self.memberships(active))
                articles = {a["id"]: a for a in self.store.entities("article") if not a.get("trashed")}
            occupied = disk_names.copy()
            for record in projections.values():
                if record.get("kind") == "bibtex":
                    occupied.update(record[field].casefold() for field in ("relative", "previous_relative", "pending_relative")
                                    if record.get(field))
            for key in list(self.warnings):
                if key.startswith("bib:"):
                    self.warnings.pop(key, None)
            for collection in sorted(collections, key=lambda row: row["id"]):
                collection_id = collection["id"]
                key = f"bib:{collection_id}"
                old = projections.get(key)
                if collection_id not in contents and not old:
                    continue
                try:
                    if old:
                        old = self._migrate_bibtex_name(root, collection, key, old, occupied, disk_names)
                    if collection_id not in contents:
                        continue
                    items = [articles[a] for a in contents[collection_id] if a in articles]
                    keys = [self.effective_citation_key(a) for a in items]
                    if not valid_bibliography_keys(items, keys):
                        self.warnings[key] = f"{collection.get('name') or 'Collection'} has duplicate or invalid citation keys"
                        continue
                    content = ("% Generated by Elementley.\n\n" + "\n".join(bib_entry(dict(a, citation_key=k))
                               for k, a in sorted(zip(keys, items), key=lambda row: row[0]))).encode("utf-8")
                    if not old:
                        old = {"kind": "bibtex", "relative": bibtex_export_name(collection.get("name"), collection_id,
                                                                              occupied), "named": True}
                    self._write_bibtex_export(root, key, old, content, disk_names)
                except (OSError, ValueError) as error:
                    self.warnings[key] = str(error)

    def _migrate_bibtex_name(self, root, collection, key, old, occupied, disk_names):
        collection_id = collection["id"]
        legacy = f"collection-{collection_id}.bib"
        if old["relative"] == legacy and not old.get("named"):
            source = self._verified_legacy_bibtex(root, legacy, old.get("digest"))
            relative = old.get("pending_relative")
            linked = False
            if relative:
                try:
                    path = bibtex_export_path(root, relative)
                except ValueError:
                    relative = None
                else:
                    if path.exists():
                        linked = source is not None and path.samefile(source)
                        if not linked:
                            relative = None
                    elif relative.casefold() in disk_names:
                        relative = None
            if relative is None:
                relative = bibtex_export_name(collection.get("name"), collection_id, occupied)
                path = bibtex_export_path(root, relative)
            renamed = {"kind": "bibtex", "relative": relative, "previous_relative": legacy, "named": True}
            if source is not None:
                if not linked:
                    self.store.record("projections", key, dict(old, pending_relative=relative))
                    publish_new(source, path)
                if not path.samefile(source) or self._verified_legacy_bibtex(root, legacy, old["digest"]) is None:
                    raise ValueError("The original BibTeX file changed during the filename migration")
                renamed.update(digest=old["digest"], remove_previous=True)
            self.store.record("projections", key, renamed)
            old = renamed
        if old.get("remove_previous"):
            source = self._verified_legacy_bibtex(root, old["previous_relative"], old["digest"])
            path = bibtex_export_path(root, old["relative"])
            if source is not None:
                if not path.exists() and path.name.casefold() not in disk_names:
                    publish_new(source, path)
                if path.exists() and path.samefile(source):
                    source.unlink()
            old = {field: value for field, value in old.items() if field != "remove_previous"}
            self.store.record("projections", key, old)
        return old

    @staticmethod
    def _verified_legacy_bibtex(root, relative, digest):
        if digest:
            try:
                path = bibtex_export_path(root, relative)
                if digest_file(path) == digest:
                    return path
            except (FileNotFoundError, ValueError):
                pass
        return None

    def _write_bibtex_export(self, root, key, old, content, disk_names):
        path = bibtex_export_path(root, old["relative"])
        desired = hashlib.sha256(content).hexdigest()
        current = self.managed_digest(path) if path.exists() else None
        if current == desired and old.get("digest") == desired:
            return
        if current is not None and current not in (desired, old.get("digest")):
            raise ValueError("This BibTeX file was edited outside the app")
        if current != desired:
            stage = stage_path(path.parent)
            try:
                write_bytes(stage, content)
                if digest_file(stage) != desired:
                    raise OSError("BibTeX export verification failed")
                path = bibtex_export_path(root, old["relative"])
                if current is None:
                    if path.name.casefold() in disk_names:
                        raise ValueError("The BibTeX filename is already in use")
                    publish_new(stage, path)
                else:
                    if self.managed_digest(path) != current:
                        raise ValueError("This BibTeX file was edited outside the app")
                    os.replace(stage, path)
            finally:
                stage.unlink(missing_ok=True)
        self.store.record("projections", key, dict(old, digest=desired))

    def organize_moves(self):
        records = self.store.records("projections")
        template = self.settings()["template"]
        root = Path(self.settings()["managed"])
        occupied = {str(Path(record["relative"])).casefold() for record in records.values()
                    if record.get("kind") == "managed" and record.get("digest")}
        moves = []
        attachments = sorted(self.store.entities("attachment"), key=lambda a: a["id"])
        deferred = self.store.deferred_objects()
        for row in attachments:
            if row.get("base") in deferred:
                continue
            old = records.get(f"pdf:{row['id']}")
            article = self.store.entity("article", row.get("article"))
            if (not old or not old.get("digest") or old.get("pending_digest") or not article or article.get("trashed") or article["conflicts"]
                    or row["conflicts"] or not row.get("base")):
                continue
            target = self.relative_attachment(row, article, template, attachments)
            current = Path(old["relative"])
            target, _ = available_attachment_path(root, target, row["id"], current=current, reserved=occupied)
            occupied.add(str(target).casefold())
            if target != current:
                moves.append({"attachment": row["id"], "from": str(current), "to": str(target)})
        return moves

    def pending_object_repairs(self):
        return set(self.store.setting("pending_object_repairs", ()))

    def queue_object_repair(self, digest):
        with self.lock:
            self._object_repair_generations[digest] = self._object_repair_generations.get(digest, 0) + 1
            pending = self.pending_object_repairs()
            if digest not in pending:
                self.store.set_settings({"pending_object_repairs": sorted(pending | {digest})})

    def reconcile(self, *, defer_indexes=False, stop=None):
        deferred = {}
        with self._reconcile_lock:
            with self.lock:
                repairs = {digest: self._object_repair_generations.get(digest, 0)
                           for digest in self.pending_object_repairs()}
                attachment_ids = [row["id"] for row in self.store.entities("attachment")]
                remote_only = self.store.deferred_objects()
            rebuilt, reindexed = set(), set()
            ocr = profile = None
            for attachment in attachment_ids:
                if stop is not None and stop.is_set():
                    # Incomplete repairs remain queued for the next launch.
                    return []
                with self.lock:
                    row = self.store.entity("attachment", attachment)
                    digest = row.get("base") if row else None
                    key = f"pdf:{attachment}"
                    if not digest or digest in remote_only:
                        self.warnings.pop(key, None)
                        continue
                    rebuild = digest in repairs
                    try:
                        if is_pdf_attachment(row):
                            configured = self.store.setting("ocr_languages", DEFAULT_SETTINGS["ocr_languages"])
                            if configured != ocr:
                                ocr, profile = configured, text_index_profile(configured)
                            previous_profile = self.store.index_profile(digest)
                            if rebuild:
                                if (digest, profile) not in reindexed:
                                    self.index_pdf(digest, profile)
                                    reindexed.add((digest, profile))
                            # Keep incomplete results until the PDF or the indexing profile changes.
                            elif previous_profile not in (profile, f"{profile}:partial"):
                                if defer_indexes or (previous_profile or "").endswith(":partial"):
                                    prior = deferred.get(digest)
                                    if prior is None or prior.profile != profile:
                                        deferred[digest] = DeferredIndex(digest, ocr, profile, key, previous_profile)
                                else:
                                    self.index_pdf(digest, profile)
                        self.materialize(attachment, rebuild=rebuild)
                        if rebuild:
                            rebuilt.add((attachment, digest))
                        self.warnings.pop(key, None)
                    except (LookupError, OSError, ValueError) as error:
                        self.warnings[key] = str(error)
                # Let a queued reader or editor take the lock between independent projections.
                sleep(0)
            with self.lock:
                self.refresh_bibtex()
                if repairs:
                    self._complete_object_repairs(repairs, rebuilt)
        jobs = sorted(deferred.values(), key=lambda job: job.previous_profile is not None)
        if defer_indexes:
            return jobs
        for job in jobs:
            self.index_deferred_pdf(job)

    def _complete_object_repairs(self, repairs, rebuilt):
        with self.store.lock:
            pending = self.pending_object_repairs()
            unrebuilt = {row.get("base") for row in self.store.entities("attachment")
                         if (row["id"], row.get("base")) not in rebuilt}
            complete = {digest for digest in (pending & repairs.keys()) - unrebuilt
                        if self._object_repair_generations.get(digest, 0) == repairs[digest]}
            if complete:
                self.store.set_settings({"pending_object_repairs": sorted(pending - complete)})
                for digest in complete:
                    self._object_repair_generations.pop(digest, None)

    def watch(self, *, stop=None):
        with self.lock:
            settings = self.settings()
            inbox = Path(settings["inbox"])
            jobs = self.store.records("jobs")
            for source in sorted(inbox.glob("*")):
                if stop is not None and stop.is_set():
                    break
                if source.suffix.lower() != ".pdf" or not source.is_file() or source.is_symlink() or source.resolve().parent != inbox.resolve():
                    continue
                stat = source.stat()
                identity = [stat.st_size, stat.st_mtime_ns]
                key = str(source)
                previous = self.seen_inbox.get(key)
                if not previous or previous[0] != identity:
                    self.seen_inbox[key] = (identity, time.monotonic())
                    continue
                if time.monotonic() - previous[1] < 2:
                    continue
                job = jobs.get(key)
                if job and job.get("identity") == identity and job.get("state") in {"imported", "recycled", "error"}:
                    if job["state"] == "imported" and settings["recycle_inbox"] and job.get("commit"):
                        if self.store.published(job["commit"]):
                            from send2trash import send2trash
                            try:
                                with stable_inbox_source(source, allow_delete=True) as ready:
                                    if ready and self.protected_copy_matches(job, source):
                                        send2trash(str(source))
                                        self.store.record("jobs", key, dict(job, state="recycled"))
                            except OSError as error:
                                self.warnings["recycle"] = str(error)
                    continue
                job = {"name": source.name, "identity": identity, "state": "error"}
                try:
                    with stable_inbox_source(source) as ready:
                        if not ready:
                            continue
                        source_hash = digest_file(source)
                        current = source.stat()
                        if [current.st_size, current.st_mtime_ns] != identity:
                            continue
                        result = self.import_pdf(source, source.name)
                        if digest_file(source) != source_hash:
                            raise ValueError("Source changed during import; it was retained")
                        job.update(result, state="imported", digest=source_hash)
                except Exception as error:
                    job["error"] = str(error)
                self.store.record("jobs", key, job)

    def protected_copy_matches(self, job, source):
        attachment = self.store.entity("attachment", job["attachment"])
        if not attachment or attachment.get("base") != job["digest"]:
            return False
        try:
            return (digest_file(source) == job["digest"]
                    and digest_file(self.store.blob(job["digest"])) == job["digest"]
                    and self.materialize(job["attachment"]).is_file())
        except (OSError, ValueError):
            return False

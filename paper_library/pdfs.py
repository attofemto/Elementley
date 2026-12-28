"""PDF inspection and durable, portable annotation output."""

import csv
import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from collections import defaultdict
from contextlib import closing
from ctypes import c_double
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from itertools import groupby, pairwise
from pathlib import Path
from statistics import median
from threading import Lock
from urllib.parse import unquote, urlsplit

from pypdf import PdfReader, PdfWriter, mult
from pypdf.annotations import Highlight, Text
from pypdf.generic import ArrayObject, BooleanObject, FloatObject, NameObject, TextStringObject


DOI_PATTERN = re.compile(r"10\.\d{4,9}/(?:[-._;()/:A-Z0-9]|<[-._;()/:A-Z0-9]+>)+", re.I)
DOI_NAME = re.compile(r"10\.\d{4,9}/\S+", re.I)
DOI_URL = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.I)
DOI_LABEL = re.compile(r"^doi\s*[:=]\s*", re.I)
LABELED_DOI = re.compile(
    rf"(?:\bdoi\s*[:=]\s*|https?://(?:dx\.)?doi\.org/)({DOI_PATTERN.pattern})", re.I,
)
AFFILIATION = re.compile(
    r"\b(?:universit\w*|department|institut\w*|college|faculty|laborator\w*|"
    r"school|centre|center|academy|research group|division|hospital)\b|@",
    re.I,
)
BYLINE_END = re.compile(
    r"^(?:abstract|references|bibliography|(?:first )?published|submitted|received|revised|"
    r"accepted|(?:key\s*)?words|copyright|available online|corresponding author|doi|introduction)\b",
    re.I,
)
BYLINE_SEPARATOR = re.compile(r"\s*(?:[,;]|\band\b|&)\s*", re.I)
RAISED_AFFILIATION = re.compile(r"(?:[a-z]|\d+)(?:\s*[,–-]\s*(?:[a-z]|\d+))*[*†‡§¶]*")
BYLINE_GUTTER_MULTIPLIER = 3
NAME_TOKEN = re.compile(r"[^\W\d_]+(?:[.'’‐‑-]+[^\W\d_]+)*\.?")
NAME_PARTICLES = {"al", "bin", "da", "de", "del", "della", "den", "der", "di", "dos",
                  "du", "el", "la", "le", "ten", "ter", "van", "von", "zu"}
PDFIUM_LOCK = Lock()


def normalize_doi(value):
    if not isinstance(value, str):
        return ""
    value = DOI_LABEL.sub("", value.strip())
    if DOI_URL.match(value):
        value = unquote(urlsplit(value).path[1:])
    if DOI_NAME.fullmatch(value) and value.isprintable():
        return value.lower()
    match = DOI_PATTERN.search(value)
    return match.group().rstrip(".,;:").lower() if match else ""


def digest_file(path, algorithm="sha256"):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def read_only(reader):
    if reader.is_encrypted:
        return True
    fields = reader.get_fields() or {}
    return any(field.get("/FT") == "/Sig" and field.get("/V") for field in fields.values()) or bool(reader.trailer["/Root"].get("/Perms"))


def _xmp(reader, field, fallback):
    try:
        return getattr(reader.xmp_metadata, field, None) or fallback
    except Exception:
        return fallback


def _ocr_opening_layout(path, image_height):
    words = defaultdict(list)
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE):
                word = (row.get("text") or "").strip()
                if row.get("level") != "5" or not word:
                    continue
                left, top, width, height = (int(row[key]) for key in ("left", "top", "width", "height"))
                confidence = float(row["conf"])
                if width <= 0 or height <= 0 or not math.isfinite(confidence):
                    continue
                key = tuple(row[name] for name in ("page_num", "block_num", "par_num", "line_num"))
                words[key].append((left, left + width, top + height / 2, height, confidence, word))
    except (OSError, KeyError, TypeError, ValueError, csv.Error):
        # A text-capable Tesseract installation can lack its optional TSV configuration.
        return [], {}

    geometry = {}
    paragraphs = defaultdict(list)
    for key, line in words.items():
        size = median(word[3] for word in line)
        if size <= 0 or median(word[4] for word in line) < 60:
            continue
        y = image_height - median(word[2] for word in line)
        text = " ".join(word[5] for word in line)
        left, right = min(word[0] for word in line), max(word[1] for word in line)
        gutter = any(next_word[0] - word[1] > size * BYLINE_GUTTER_MULTIPLIER
                     for word, next_word in pairwise(sorted(line)))
        line_key = byline_key(text)
        geometry[line_key] = (left, right, y, size, gutter) if line_key not in geometry else None
        if not gutter and .59 * image_height <= y <= .95 * image_height:
            paragraphs[key[:-1]].append((left, y, size, text))

    spans = []
    for paragraph in paragraphs.values():
        sizes = [span[2] for span in paragraph]
        if max(sizes) <= min(sizes) * 1.27:
            # Glyph-box heights can vary between lines set in the same OCR paragraph.
            size = median(sizes)
            spans.extend((x, y, size, text) for x, y, _, text in paragraph)
        else:
            spans.extend(paragraph)
    return spans, geometry


def _ocr_page(document, index, language, executable, tessdata=None, *, include_layout=False):
    with tempfile.TemporaryDirectory(prefix="paper-ocr-") as directory:
        path = Path(directory) / "page.png"
        # PDFium shares process state even when threads use different documents.
        with PDFIUM_LOCK:
            page = document[index]
            try:
                extent = max(page.get_width(), page.get_height())
                if extent <= 0:
                    raise ValueError("Invalid scanned page dimensions")
                bitmap = page.render(scale=min(3, 3600 / extent))
                try:
                    with bitmap.to_pil() as image:
                        image_height = image.height
                        image.save(path)
                finally:
                    bitmap.close()
            finally:
                page.close()
        data_arguments = ["--tessdata-dir", str(tessdata)] if tessdata else []
        arguments = [*data_arguments, "-l", language]
        options = dict(capture_output=True, timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       env={**os.environ, "OMP_THREAD_LIMIT": "1"})
        if include_layout:
            output = path.with_suffix("")
            result = subprocess.run([executable, str(path), str(output), *arguments, "txt", "tsv"], **options)
            text = output.with_suffix(".txt")
            if result.returncode == 0 and text.is_file():
                # The file renderer uses LF while the stdout renderer uses platform line endings.
                body = text.read_text(encoding="utf-8", errors="replace").replace("\n", os.linesep)
                return body, _ocr_opening_layout(output.with_suffix(".tsv"), image_height)
        result = subprocess.run([executable, str(path), "stdout", *arguments], check=True, **options)
        return result.stdout.decode("utf-8", "replace"), ([], {}) if include_layout else None


def ocr_command():
    command = shutil.which("tesseract")
    if command:
        return command, None
    portable = Path(__file__).resolve().parents[1] / ".ocr-runtime"
    executable = portable / "Library" / "bin" / "tesseract.exe"
    if executable.is_file():
        return str(executable), portable / "share" / "tessdata"
    return None, None


@lru_cache(maxsize=1)
def pdf_text_versions():
    try:
        fonttools = version("fonttools")
    except PackageNotFoundError:
        fonttools = "unavailable"
    return f"pypdf={version('pypdf')};fonttools={fonttools}"


def text_index_profile(language):
    executable, data_directory = ocr_command()
    runtime = "unavailable"
    if executable:
        try:
            path = Path(executable).resolve()
            runtime = f"{path}:{path.stat().st_mtime_ns}:{data_directory or ''}"
        except OSError:
            pass
    return f"{pdf_text_versions()};ocr={language};runtime={runtime}"


def usable_title(value):
    title = " ".join(unicodedata.normalize("NFKC", str(value or "")).split())
    if (not any(char.isalpha() for char in title) or title.casefold() in
            {"untitled", "untitled document", "document", "article", "full text"}):
        return ""
    source_filename = "_" in title and re.fullmatch(r"[A-Z\d_]+(?:\s+[\d.]+)*", title)
    if source_filename or re.search(r"^(?:microsoft word\b|pii\s*:)|\.(?:pdf|docx?)$", title, re.I):
        return ""
    return title


def title_from_layout(spans):
    """Prefer a prominent opening-page line and its adjacent lines of matching type size."""
    lines = []
    for x, y, size, text in sorted(spans, key=lambda span: (-span[1], span[0])):
        line = next((line for line in reversed(lines)
                     if abs(y - line[0]) <= min(size, line[1]) * .3), None)
        if line is None:
            lines.append((y, size, [(x, size, text)]))
        else:
            line[2].append((x, size, text))
    candidates = []
    for position, (y, _, parts) in enumerate(lines):
        size = max((size for _, size, part in parts if len(part) >= 5), default=0)
        if not size:
            continue
        main_parts = [(x, text) for x, scale, text in parts if scale >= size * .82]
        for x, marker_y, scale, marker in spans:
            if scale >= size * .82 or abs(marker_y - y) > size * .62:
                continue
            preceding = max(((left, text) for left, text in main_parts if left < x),
                            default=None, key=lambda part: part[0])
            if not preceding or x - preceding[0] > size * max(1.05, .69 * len(preceding[1])):
                continue
            numeric = re.fullmatch(r"[0-9+−-]{1,5}", marker.replace(" ", ""))
            mixed_formula = len(preceding[1]) <= 3 and re.match(r"^\d[0-9+−-]*\s+[A-Za-z]", marker)
            if numeric or mixed_formula:
                main_parts.append((x, marker))
        text = " ".join(part for _, part in sorted(main_parts))
        letters = sum(char.isalpha() for char in text)
        if (letters < 9 or text.casefold() in
            {"perspective", "perspectives", "rapid communications", "research article", "review article",
             "original article", "research paper", "communication", "communications"} or re.match(
            r"^(?:vol(?:ume)?\.?\s+\d|doi\b|contents list|copyright|received\b|"
            r"physical review\b|journal of\b|downloaded\b|research article\b|open access\b)",
            text, re.I,
        )):
            continue
        candidates.append((position, y, size, text))
    if not candidates:
        return "", None
    first = max(candidates, key=lambda item: (round(item[2], 1), item[1]))
    index, previous_y, size, first_text = first
    title_lines = [first_text]
    for next_index, y, next_size, text in candidates:
        if next_index <= index:
            continue
        if previous_y - y > size * 1.8:
            break
        if abs(next_size - size) > size * .12:
            continue
        title_lines.append(text)
        previous_y = y
        if len(title_lines) == 4:
            break
    return usable_title(" ".join(title_lines)), size


def opening_title_end(lines, title):
    def compact(value):
        return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())

    expected = compact(title)
    if not expected:
        return None
    for start in range(min(len(lines), 20)):
        text = ""
        for end in range(start, min(len(lines), start + 5)):
            text += compact(lines[end])
            if text == expected:
                return end + 1
            if not expected.startswith(text):
                break
    return None


def byline_key(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def byline_without_raised_affiliations(characters, glyphs, size, text, pdfium):
    smaller = {index for index, (_, _, _, glyph_size) in glyphs.items() if glyph_size < size * .8}
    if not smaller:
        return None
    origin_x, origin_y = c_double(), c_double()
    origins = {}
    for index in glyphs:
        if pdfium.FPDFText_GetCharOrigin(text.raw, index, origin_x, origin_y):
            origins[index] = origin_y.value
    baseline = [origin for index, origin in origins.items() if index not in smaller and characters[index].isalpha()]
    if not baseline:
        return None
    baseline_y = median(baseline)
    raised = {index for index in smaller if index in origins and size * .18 <= origins[index] - baseline_y <= size}
    if not raised:
        return None

    row_start, row_end = min(glyphs), max(glyphs) + 1
    omitted = set()
    previous = None
    for is_raised, run in groupby(glyphs, key=raised.__contains__):
        indices = tuple(run)
        if not is_raised:
            previous = indices[-1]
            continue
        start, end = indices[0], indices[-1] + 1
        if previous is None or not characters[previous].isalpha():
            continue
        if glyphs[start][0] - glyphs[previous][1] > size * .8:
            continue
        following = characters[end] if end < row_end else ""
        if following and not (following.isspace() or following in ",;&*†‡§¶"):
            continue
        marker = "".join(characters[start:end])
        if "\n" not in marker and "\r" not in marker and RAISED_AFFILIATION.fullmatch(unicodedata.normalize("NFKC", marker)):
            omitted.update(range(start, end))
    if omitted:
        return "".join(characters[index] for index in range(row_start, row_end) if index not in omitted)
    return None


def byline_geometry(path, lines, *, page_index=0):
    """Use glyph bounds to recover byline order and identify raised affiliations."""
    keys = [byline_key(line) for line in lines[:12] if line.strip()]
    if not keys:
        return {}, {}
    try:
        import pypdfium2
        from pypdfium2 import raw as pdfium

        with (
            PDFIUM_LOCK,
            closing(pypdfium2.PdfDocument(str(path))) as document,
            closing(document[page_index]) as page,
            closing(page.get_textpage()) as text,
        ):
            characters = []
            indices = []
            native_characters = []
            # Whitespace can differ between extractors at style changes and column gaps.
            for index in range(min(text.count_chars(), 20000)):
                code = pdfium.FPDFText_GetUnicode(text.raw, index)
                character = chr(code) if 0 < code <= 0x10ffff else "\0"
                native_characters.append(character)
                if character != "\0":
                    key = byline_key(character)
                    characters.append(key)
                    indices.extend([index] * len(key))
            content = "".join(characters)
            rows = {}
            reordered = {}
            native_rows = None
            matrix = pdfium.FS_MATRIX()
            for key in dict.fromkeys(keys):
                start = content.find(key)
                rendered = None
                if start < 0:
                    if native_rows is None:
                        native_text = "".join(native_characters)
                        native_rows = defaultdict(list)
                        for row in re.finditer(r"[^\r\n]+", native_text):
                            native_rows["".join(sorted(byline_key(row[0])))].append(row)
                    matches = native_rows.get("".join(sorted(key)), [])
                    if not matches:
                        continue
                    # The other extractor sees the same glyphs in a different order.
                    # Keep this row under review unless its drawn grouping is clear.
                    reordered[key] = None
                    if len(matches) != 1:
                        continue
                    match, = matches
                    rendered = match[0]
                    glyph_indices = tuple(index for index in range(match.start(), match.end())
                                          if byline_key(native_characters[index]))
                elif content.find(key, start + 1) >= 0:
                    continue
                else:
                    glyph_indices = tuple(dict.fromkeys(indices[start:start + len(key)]))
                glyphs_by_index = {}
                for index in glyph_indices:
                    left, bottom, right, top = text.get_charbox(index)
                    if right > left and top > bottom:
                        size = top - bottom
                        if pdfium.FPDFText_GetMatrix(text.raw, index, matrix):
                            scale = math.hypot(matrix.c, matrix.d)
                            size = max(size, pdfium.FPDFText_GetFontSize(text.raw, index) * scale)
                        glyphs_by_index[index] = (left, right, (bottom + top) / 2, size)
                glyphs = list(glyphs_by_index.values())
                if not glyphs:
                    continue
                size = median(glyph[3] for glyph in glyphs)
                vertical = [glyph[2] for glyph in glyphs if glyph[3] >= size * .75]
                center_y = median(vertical)
                # Raised affiliation markers do not define the byline's baseline.
                off_baseline = sum(abs(y - center_y) > size * .5 for y in vertical)
                if off_baseline > len(vertical) / 5:
                    continue
                left_to_right = all(current[0] >= previous[0] - size * .25
                                    for previous, current in zip(glyphs, glyphs[1:]))
                glyphs.sort()
                right = glyphs[0][1]
                gutter = False
                for left, end, _, _ in glyphs[1:]:
                    gutter = gutter or left - right > size * BYLINE_GUTTER_MULTIPLIER
                    right = max(right, end)
                rows[key] = (glyphs[0][0], right, center_y, size, gutter)
                if gutter or off_baseline or not left_to_right or len(glyphs) != len(glyph_indices):
                    continue
                visible = "".join(native_characters[min(glyph_indices):max(glyph_indices) + 1])
                if any(unicodedata.bidirectional(char) in {"R", "AL"} for char in visible):
                    continue
                cleaned = byline_without_raised_affiliations(native_characters, glyphs_by_index, size, text, pdfium)
                if rendered is None:
                    if cleaned and byline_key(visible) == key:
                        reordered[key] = cleaned
                else:
                    candidate = cleaned or rendered
                    if len([part for part in BYLINE_SEPARATOR.split(candidate) if part.strip()]) >= 2:
                        reordered[key] = candidate
            return rows, reordered
    except (ImportError, OSError, RuntimeError, ValueError):
        return {}, {}


def adjacent_byline_lines(previous, current):
    if previous is None or current is None:
        return False
    left, right, top, size, _ = previous
    next_left, next_right, next_top, next_size, _ = current
    same_left = abs(left - next_left) <= size * .5
    same_center = (right > left and next_right > next_left
                   and abs((left + right) - (next_left + next_right)) <= size)
    return ((same_left or same_center) and abs(size - next_size) <= size * .12
            and size * .5 <= top - next_top <= size * 1.65)


def names_from_byline(lines, spans, *, geometry=None, reordered=None, require_evidence=False, heading_size=None,
                      require_geometry=False):
    names = []
    continued = True
    corroborated = False
    positions = {}
    for x, y, size, text in spans:
        key = byline_key(text)
        positions[key] = (x, x, y, size, False) if key not in positions else None
    positions.update(geometry or {})
    reordered = reordered or {}
    previous = None
    largest_author_size = 0
    for raw in lines[:12]:
        line = unicodedata.normalize("NFKC", raw).strip()
        if not line:
            continue
        if BYLINE_END.match(line) or re.match(r"^\d+\s*[.)]\s", line):
            break
        key = byline_key(line)
        position = positions.get(key)
        if require_geometry and not geometry.get(key):
            break
        confirmed_marker = False
        if key in reordered:
            if reordered[key] is None:
                return ([] if require_evidence else names), True
            line = unicodedata.normalize("NFKC", reordered[key]).strip()
            confirmed_marker = len(byline_key(line)) < len(key)
        if position and position[4]:
            # A flattened row across columns is not a continuous author list.
            return ([], False) if require_evidence else (names, True)
        connector = re.match(r"^(?:and\b|&)\s*", line, re.I) if names else None
        if connector:
            continued = True
            line = line[connector.end():]
            if not line:
                continue
        if AFFILIATION.search(line):
            if not names:
                break
            corroborated = True
            continued = False
            previous = None
            continue
        if continued and previous is not None and position is not None:
            left, right, _, size, _ = previous
            next_left, next_right, _, next_size, _ = position
            gap = max(next_left - right, left - next_right)
            if (right > left and next_right > next_left
                    and gap > max(size, next_size) * BYLINE_GUTTER_MULTIPLIER):
                return ([] if require_evidence else names), True
        lead = re.match(r"^by\s+", line, re.I) if not names else None
        if lead:
            line = line[lead.end():]
        # A text layer may flatten raised affiliation numbers into “Surname,1 Next”
        # or “Surname1*”. The first comma still separates authors.
        markers = r"\d+(?:\s*[,–-]\s*\d+)*"
        raw_names = line
        line = re.sub(rf"(?<=[,;])\s*{markers}", "", line)
        line = re.sub(rf"(?<=[^\W\d_]){markers}(?=\s|[,;*†‡§]|$)", "", line)
        line = line.translate(str.maketrans("", "", "*†‡§¶")).strip()
        candidates = [part for part in BYLINE_SEPARATOR.split(line) if part]
        if not candidates or len(names) + len(candidates) > 40:
            if key in reordered:
                return ([] if require_evidence else names), True
            break
        marked = confirmed_marker or line != raw_names
        if not continued and (
            not adjacent_byline_lines(previous, position)
            or (len(names) == 1 and len(candidates) == 1 and not marked)
        ):
            break
        if not all(
            2 <= len(words) <= 7 and all(
                NAME_TOKEN.fullmatch(word)
                and (not word[0].islower() or word.casefold() in NAME_PARTICLES)
                for word in words
            )
            for words in map(str.split, candidates)
        ):
            if key in reordered:
                return ([] if require_evidence else names), True
            break
        if heading_size is not None:
            if not geometry or not geometry.get(key):
                return [], False
            largest_author_size = max(largest_author_size, position[3])
        corroborated = corroborated or bool(lead) or marked
        names.extend(candidates)
        continued = bool(re.search(r"(?:[,;&]|\band)\s*$", line, re.I))
        previous = position
    # An unmarked title-case subtitle can look like a single person's name.
    if require_evidence and (continued or (len(names) < 2 and not corroborated)):
        return [], False
    if heading_size is not None and not corroborated and largest_author_size * 1.1 >= heading_size:
        return [], False
    return names, bool(names and continued)


def author_identities(names):
    # Treat a displayed name and its Family, Given metadata form as the same name.
    return {
        tuple(sorted(re.findall(r"[^\W\d_]+", unicodedata.normalize("NFKC", name).casefold())))
        for name in names
    }


def opening_page_text(page, spans):
    left, bottom, right, top = map(float, page.cropbox)
    height = top - bottom

    def collect_span(text, user_matrix, text_matrix, _font, raw_size):
        clean = " ".join(unicodedata.normalize("NFKC", text).split())
        if not clean or len(clean) > 250 or len(spans) >= 1800:
            return
        transform = mult(text_matrix, user_matrix)
        x, y = transform[4:6]
        size = abs(raw_size) * math.hypot(transform[2], transform[3])
        if (left <= x <= left + .97 * (right - left)
                and bottom + .59 * height <= y <= bottom + .95 * height and size > 1):
            spans.append((x, y, size, clean))

    return page.extract_text(visitor_text=collect_span)


def page_byline(path, lines, spans, title_end, *, page_index, require_evidence, heading_size=None, ocr_geometry=None):
    if title_end is None:
        return [], False
    byline = lines[title_end:]
    if ocr_geometry is not None:
        geometry, reordered = ocr_geometry, {}
    else:
        geometry, reordered = byline_geometry(path, byline, page_index=page_index) if spans else ({}, {})
    return names_from_byline(
        byline, spans, geometry=geometry, reordered=reordered,
        require_evidence=require_evidence or ocr_geometry is not None, heading_size=heading_size,
        require_geometry=ocr_geometry is not None,
    )


def inspect_pdf(path, ocr=None, *, page_limit=None):
    reader = PdfReader(str(path))
    warnings = []
    if reader.is_encrypted:
        return {"metadata": {"title": path.stem, "authors": [], "tags": [], "review": True},
                "pages": [], "readonly": True, "warnings": ["Password-protected PDF"]}
    if not reader.pages:
        raise ValueError("PDF has no pages")
    info = reader.metadata or {}
    xmp_titles = _xmp(reader, "dc_title", {})
    title = next(iter(xmp_titles.values()), "") if isinstance(xmp_titles, dict) else ""
    title = usable_title(title) or usable_title(info.get("/Title"))
    authors = [author.strip() for author in _xmp(reader, "dc_creator", []) if author.strip()]
    if not authors and "/Author" in info:
        info_author = info["/Author"]
        if isinstance(info_author, TextStringObject):
            authors = [part.strip() for part in info_author.split(";") if part.strip()]
    tags = _xmp(reader, "dc_subject", [])
    pages = []
    opening_spans = [[], []]
    opening_ocr_geometry = [None, None]
    document = None
    command, data_directory = ocr_command() if ocr else (None, None)
    ocr_failed = False
    try:
        for index, page in enumerate(reader.pages):
            if page_limit is not None and index >= page_limit:
                break
            try:
                if index < len(opening_spans):
                    body = opening_page_text(page, opening_spans[index]) or ""
                else:
                    body = page.extract_text() or ""
            except Exception:
                body = ""
                warnings.append(f"Could not extract text from page {index + 1}")
            if ocr and not ocr_failed and len(body.strip()) < 20:
                if not command:
                    warnings.append("Install Tesseract on PATH to index scanned pages")
                    ocr_failed = True
                else:
                    try:
                        if document is None:
                            with PDFIUM_LOCK:
                                import pypdfium2
                                document = pypdfium2.PdfDocument(str(path))
                        body, layout = _ocr_page(document, index, ocr, command, data_directory,
                                                 include_layout=index < len(opening_spans))
                        if layout is not None:
                            opening_spans[index], opening_ocr_geometry[index] = layout
                    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                        warnings.append(f"OCR unavailable on page {index + 1}: {error}")
                        ocr_failed = True
            pages.append(body)
    finally:
        if document is not None:
            with PDFIUM_LOCK:
                document.close()
    first_page = pages[0].splitlines()
    leads = []
    for line in first_page[:20]:
        if re.match(r"^\s*(abstract|references|bibliography)\b", line, re.I):
            break
        leads.append(line)
    candidates = {match[0].rstrip(".,;:").lower() for match in DOI_PATTERN.finditer("\n".join(leads))}
    info_doi = normalize_doi(str(info.get("/DOI") or _xmp(reader, "dc_identifier", "")))
    labeled = {match[1].rstrip(".,;:").lower() for match in LABELED_DOI.finditer(pages[0])}
    doi = info_doi or (next(iter(labeled)) if len(labeled) == 1 else "") or (
        next(iter(candidates)) if len(candidates) == 1 else "")
    title_index = next((i for i, line in enumerate(leads) if 15 <= len(line.strip()) <= 250
                        and not DOI_PATTERN.search(line)), None)
    byline_start = opening_title_end(first_page, title)
    first_ocr_geometry = opening_ocr_geometry[0]
    layout_title, layout_size = "", None
    if byline_start is None or first_ocr_geometry is not None:
        layout_title, layout_size = title_from_layout(opening_spans[0])
    candidate_title = layout_title or (leads[title_index].strip() if title_index is not None else "")
    heading_size = None
    if first_ocr_geometry is not None and (byline_start is None or opening_title_end([layout_title], title) == 1):
        heading_size = layout_size
    if byline_start is None:
        byline_start = opening_title_end(first_page, layout_title)
    printed_authors, review_byline = page_byline(
        path, first_page, opening_spans[0], byline_start, page_index=0, require_evidence=bool(authors),
        heading_size=heading_size, ocr_geometry=first_ocr_geometry,
    )
    authors_from_ocr = False
    if printed_authors and not author_identities(printed_authors) < author_identities(authors):
        authors = printed_authors
        authors_from_ocr = first_ocr_geometry is not None
    if len(pages) > 1 and (not printed_authors or review_byline):
        second_title, heading_size = title_from_layout(opening_spans[1])
        # A publisher cover can precede the article. Its second page must show the same article title as its heading.
        if second_title and opening_title_end([second_title], title or layout_title) == 1:
            second_page = pages[1].splitlines()
            second_page_authors, incomplete = page_byline(
                path, second_page, opening_spans[1], opening_title_end(second_page, second_title),
                page_index=1, require_evidence=True, heading_size=heading_size, ocr_geometry=opening_ocr_geometry[1],
            )
            second_ids = author_identities(second_page_authors)
            if (second_ids and not incomplete and author_identities(printed_authors) <= second_ids
                    and not second_ids < author_identities(authors)):
                authors = second_page_authors
                authors_from_ocr = opening_ocr_geometry[1] is not None
                review_byline = False
    year = re.search(r"\b(?:19|20)\d{2}\b", "\n".join(leads))
    metadata = {
        "title": title or candidate_title or path.stem, "authors": [str(a) for a in authors],
        "year": int(year.group()) if year else None, "tags": [str(t) for t in tags],
        "doi": doi, "review": review_byline or authors_from_ocr or not bool(title and authors and info_doi),
    }
    if info.get("/Journal") or info.get("/Publication"):
        metadata["publication"] = str(info.get("/Journal") or info.get("/Publication"))
    return {"metadata": metadata, "pages": pages, "readonly": read_only(reader), "warnings": warnings}


def _geometry(values, multiple):
    if not isinstance(values, list) or not values or len(values) % multiple or len(values) > 16000:
        raise ValueError("Invalid annotation geometry")
    if not all(type(v) in {int, float} and math.isfinite(v) for v in values):
        raise ValueError("Invalid annotation coordinates")
    return [float(v) for v in values]


def validate_annotation(reader, annotation):
    number = annotation.get("page")
    kind = annotation.get("type")
    if kind not in {"note", "highlight"} or type(number) is not int or not 0 <= number < len(reader.pages):
        raise ValueError("Invalid annotation type or page")
    page = reader.pages[number]
    crop = page.cropbox
    left, bottom, right, top = map(float, crop)
    quads = _geometry(annotation.get("quads"), 8) if kind == "highlight" else []
    if quads:
        xs, ys = quads[::2], quads[1::2]
        rect = [min(xs), min(ys), max(xs), max(ys)]
    else:
        rect = _geometry(annotation.get("rect"), 4)
        if len(rect) != 4:
            raise ValueError("Invalid note bounds")
    if rect[0] < left - 0.1 or rect[1] < bottom - 0.1 or rect[2] > right + 0.1 or rect[3] > top + 0.1:
        raise ValueError("Annotation is outside the visible page")
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        raise ValueError("Annotation is empty")
    text = annotation.get("text", "")
    color = _geometry(annotation.get("color", [1, 0.85, 0.2]), 3)
    if not isinstance(text, str) or len(text) > 15000 or len(color) != 3 or not all(0 <= v <= 1 for v in color):
        raise ValueError("Invalid annotation text or color")
    return {"page": number, "type": kind, "rect": rect, "quads": quads, "text": text, "color": color}


def render_pdf(base, annotations, target):
    """Render a revision into a staging file and verify its annotation objects."""
    reader = PdfReader(str(base))
    if not annotations:
        shutil.copyfile(base, target)
        return
    if read_only(reader):
        raise ValueError("This PDF is signed or password protected")
    writer = PdfWriter(clone_from=str(base))
    expected = set()
    for annotation in annotations:
        data = validate_annotation(reader, annotation)
        color = "".join(f"{round(component * 255):02x}" for component in data["color"])
        if data["type"] == "highlight":
            result = Highlight(
                rect=tuple(data["rect"]), quad_points=ArrayObject([FloatObject(v) for v in data["quads"]]),
                highlight_color=color, printing=True,
            )
            result[NameObject("/Contents")] = TextStringObject(data["text"])
        else:
            result = Text(rect=tuple(data["rect"]), text=data["text"], open=False, flags=4)
            result[NameObject("/Open")] = BooleanObject(False)
            result[NameObject("/C")] = ArrayObject([FloatObject(v) for v in data["color"]])
        identity = f"paper-library:{annotation['id']}"
        result[NameObject("/NM")] = TextStringObject(identity)
        writer.add_annotation(page_number=data["page"], annotation=result)
        expected.add(identity)
    with target.open("wb") as stream:
        writer.write(stream)
        stream.flush()
        os.fsync(stream.fileno())
    confirmed = PdfReader(str(target))
    names = {str(ref.get_object().get("/NM", "")) for page in confirmed.pages for ref in page.get("/Annots", [])}
    if len(confirmed.pages) != len(reader.pages) or not expected.issubset(names):
        raise ValueError("Staged PDF failed annotation verification")


def managed_annotation_refs(path):
    """Return PDF.js object-reference IDs only for annotations the app wrote."""
    with Path(path).open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            return {}
        found = {}
        for page in reader.pages:
            for ref in page.get("/Annots", []):
                name = str(ref.get_object().get("/NM", ""))
                if name.startswith("paper-library:") and hasattr(ref, "idnum"):
                    generation = str(ref.generation) if ref.generation else ""
                    found[name.removeprefix("paper-library:")] = f"{ref.idnum}R{generation}"
        return found


def original_annotations(path):
    with Path(path).open("rb") as stream:
        reader = PdfReader(stream)
        if reader.is_encrypted:
            return []
        annotations = []
        for number, page in enumerate(reader.pages):
            for ref in page.get("/Annots", []):
                item = ref.get_object()
                subtype = item.get("/Subtype")
                if subtype in {"/Text", "/Highlight"}:
                    annotations.append({"page": number, "type": "note" if subtype == "/Text" else "highlight",
                                        "text": str(item.get("/Contents") or ""), "embedded": True})
        return annotations

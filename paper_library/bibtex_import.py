"""Read a BibTeX export as local reference metadata."""

import re
import unicodedata

from .pdfs import DOI_URL, normalize_doi


ENTRY_TYPES = {
    "article": "article",
    "book": "book",
    "booklet": "book",
    "collection": "book",
    "proceedings": "book",
    "conference": "proceedings-article",
    "inproceedings": "proceedings-article",
    "inbook": "book_section",
    "incollection": "book_section",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "thesis": "thesis",
    "misc": "generic",
    "online": "generic",
    "manual": "generic",
    "report": "generic",
    "techreport": "generic",
    "unpublished": "generic",
}
ATTACHMENT_FIELDS = {"file", "filename", "attachment", "attachments", "pdf"}
METADATA_FIELDS = {
    "publication_short": ("shortjournal",),
    "volume": ("volume",),
    "issue": ("number", "issue"),
    "pages": ("pages",),
    "publisher": ("publisher", "institution", "school"),
    "abstract": ("abstract",),
}
BINARY_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
YEAR = re.compile(r"[0-9]{1,4}")
DATE = re.compile(r"([0-9]{4})(?:-[0-9]{2}(?:-[0-9]{2})?)?")
GENERATED_MATH = re.compile(r"(?<!\\)\{\$(?:([_^])\{([0-9+()=\-]+)\}|(\\[A-Za-z]+|-))\$\}")
MAX_EXPANDED_CHARACTERS = 32 * 1024 * 1024


def parse_bibtex(content: bytes) -> tuple[list[dict], list[str]]:
    """Return normalized references and warnings, raising ValueError for invalid syntax."""
    from pybtex.bibtex.utils import split_name_list, split_tex_string
    from pybtex.database import Person
    from pybtex.database.input.bibtex import LowLevelParser, SkipEntry, month_names
    from pybtex.richtext import Text
    from pybtex.scanner import PrematureEOF, PybtexSyntaxError
    from pybtex.textutils import normalize_whitespace
    from pybtex.utils import CaseInsensitiveDict

    from .library import BIBTEX_MATH_SYMBOLS, BIBTEX_NUMERIC_SCRIPTS, KEY_PATTERN

    warnings = []
    try:
        source = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            source = content.decode("cp1252")
        except UnicodeDecodeError:
            raise ValueError("This BibTeX file could not be decoded. Export it as UTF-8.") from None
        warnings.append("This file was decoded as Windows-1252. Review names and titles for encoding errors.")
    if not source.strip() or BINARY_CHARACTERS.search(source):
        raise ValueError("Choose a nonempty BibTeX text file encoded as UTF-8 or Windows-1252.")

    class MetadataParser(LowLevelParser):
        expanded_characters = 0

        def parse_value(self):
            super().parse_value()
            # Bound strings before any join, including recursively expanded @string definitions.
            self.expanded_characters += sum(map(len, self.current_value))
            if self.expanded_characters > MAX_EXPANDED_CHARACTERS:
                raise ValueError("Expanded BibTeX fields are too large. Split the bibliography or simplify its strings.")

        def parse_command(self):
            try:
                return super().parse_command()
            except SkipEntry:
                # Pybtex's iterator resumes scanning at the next @. Consume the comment
                # here so mentions of @ or references inside it cannot become entries.
                if self.text[self.pos - 1] == "{":
                    opening, closing = self.LBRACE, self.RBRACE
                else:
                    opening, closing = self.LPAREN, self.RPAREN
                depth = 1
                while depth:
                    token = self.skip_to([opening, closing])
                    if token is None:
                        raise PrematureEOF(self) from None
                    depth += 1 if token.pattern is opening else -1
                raise

    math_symbols = {macro: character for character, macro in BIBTEX_MATH_SYMBOLS.items()}
    script_characters = {marker: str.maketrans({digit: character for character, digit in characters.items()})
                         for marker, characters in BIBTEX_NUMERIC_SCRIPTS.items()}

    def decode_generated_math(match):
        marker, digits, macro = match.groups()
        if marker is not None:
            return digits.translate(script_characters[marker])
        return math_symbols.get(macro, match.group())

    def plain(value):
        text = str(Text.from_latex(GENERATED_MATH.sub(decode_generated_math, value)))
        return " ".join(unicodedata.normalize("NFC", text).split())

    def field_text(fields, *names):
        for name in names:
            if name in fields and (result := plain("".join(fields[name]))):
                return result
        return ""

    references, seen = [], set()
    skipped_attachment_entries = 0
    ignored_preamble = False
    entry_number = 0
    try:
        parser = MetadataParser(source, macros=CaseInsensitiveDict(month_names))
        for kind, body in parser:
            kind = kind.lower()
            if kind == "string":
                continue
            if kind == "preamble":
                ignored_preamble = True
                continue

            key, raw_fields = body
            entry_number += 1
            if not KEY_PATTERN.fullmatch(key):
                warnings.append(f"Entry {entry_number} was skipped because its citation key is unsupported.")
                continue
            if key.casefold() in seen:
                raise ValueError(f"Duplicate BibTeX citation key: {key[:80]}. Keys are case-insensitive.")
            seen.add(key.casefold())

            fields = {}
            for name, parts in raw_fields:
                name = name.lower()
                if name in fields:
                    raise ValueError(f"Entry {key[:80]} repeats the BibTeX field {name[:80]}.")
                fields[name] = parts
            if ATTACHMENT_FIELDS.intersection(fields):
                skipped_attachment_entries += 1

            title = field_text(fields, "title")
            if not title:
                warnings.append(f"Entry {key[:80]} was skipped because it has no title.")
                continue

            # Validate the BibTeX name grammar before creating Person objects, whose
            # invalid-name handler otherwise consults Pybtex's process-wide error mode.
            author_text = normalize_whitespace("".join(fields.get("author", [])))
            raw_authors = split_name_list(author_text)
            if any(len(split_tex_string(name, ",")) > 3 for name in raw_authors):
                warnings.append(f"Entry {key[:80]} has an invalid author list. Review its authors after importing.")
                raw_authors = []
            authors = [name for raw in raw_authors if (name := plain(str(Person(raw))))]
            year_text = field_text(fields, "year")
            year = int(year_text) if YEAR.fullmatch(year_text) else 0
            if not year and (date := DATE.fullmatch(field_text(fields, "date"))):
                year = int(date[1])
            doi_text = field_text(fields, "doi")
            if not doi_text:
                url = "".join(fields.get("url", [])).strip()
                doi_text = url if DOI_URL.match(url) else ""
            doi = normalize_doi(doi_text)
            if doi_text and not doi:
                warnings.append(f"Entry {key[:80]} has an invalid DOI. Review its DOI after importing.")
            reference = {
                "title": title,
                "citation_key": key,
                "type": ENTRY_TYPES.get(kind, "generic"),
                "authors": authors,
                "review": not authors or not year or bool(doi_text and not doi),
            }
            if year:
                reference["year"] = year
            if doi:
                reference["doi"] = doi
            if publication := field_text(fields, "journal", "journaltitle", "booktitle", "howpublished"):
                reference["publication"] = publication
            for field, names in METADATA_FIELDS.items():
                if item := field_text(fields, *names):
                    reference[field] = item
            tags = {}
            for item in re.split("[,;]", field_text(fields, "keywords", "keyword")):
                if tag := item.strip():
                    tags.setdefault(tag.casefold(), tag)
            if tags:
                reference["tags"] = list(tags.values())
            references.append(reference)
    except PybtexSyntaxError as exc:
        hint = " Check for a truncated entry." if isinstance(exc, PrematureEOF) else " Check the entry or string definition."
        raise ValueError(f"Invalid BibTeX near line {exc.lineno}.{hint}") from None

    if not entry_number:
        raise ValueError("No reference entries were found in this BibTeX file.")
    if ignored_preamble:
        warnings.append("BibTeX preambles are ignored during metadata import.")
    if skipped_attachment_entries:
        warnings.append(f"Attachment fields were ignored on {skipped_attachment_entries} reference(s).")
    return references, warnings

import hashlib
from collections import Counter
from contextlib import closing

import pytest
from pypdf import PdfWriter

from paper_library import mendeley_recovery
from paper_library.library import Library
from paper_library.store import operation, stable_id


@pytest.fixture
def library(tmp_path):
    library = Library(tmp_path / "library")
    with closing(library.store.db):
        yield library


def make_pdf(path, title):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": title})
    writer.write(path)
    return path


def add_article(library, document_id, *, article_id=None, trashed=False):
    key = article_id or stable_id("mendeley-document", document_id)
    library.store.commit([operation("article", key, field, value) for field, value in {
        "legacy_id": document_id, "title": f"Curated title for {document_id}", "trashed": trashed,
    }.items()])
    return key


def add_pdf(library, article, path, *, role="main", format_="pdf"):
    digest = library.store_file(path)
    key = stable_id("test-attachment", f"{article}:{digest}:{role}")
    library.store.commit([operation("attachment", key, field, value) for field, value in {
        "article": article, "base": digest, "name": path.name, "role": role, "format": format_,
    }.items()])
    return digest


def provider_file(document_id, file_id, pdf, **overrides):
    return {"document_id": document_id, "id": file_id, "file_name": pdf.name,
            "mime_type": "application/pdf", "filehash": hashlib.sha1(pdf.read_bytes(), usedforsecurity=False).hexdigest(),
            "size": pdf.stat().st_size, **overrides}


def test_preview_matches_only_active_same_paper_pdfs_and_never_changes_local_attachments(
        library, tmp_path, monkeypatch):
    main = make_pdf(tmp_path / "main.pdf", "Main source")
    supplement = make_pdf(tmp_path / "supplement.pdf", "Supplement source")
    revision = make_pdf(tmp_path / "revision.pdf", "Cloud revision")
    other_format = make_pdf(tmp_path / "other-format.pdf", "Attached as a generic file")
    first = add_article(library, "first")
    second = add_article(library, "second")
    third = add_article(library, "third")
    add_article(library, "trashed", trashed=True)
    add_article(library, "foreign-local-key", article_id=stable_id("other-provider", "foreign-local-key"))
    main_digest = add_pdf(library, first, main)
    supplement_digest = add_pdf(library, first, supplement, role="supplement")
    add_pdf(library, first, other_format, role="supplement", format_="file")
    add_pdf(library, third, main)

    files = [provider_file("first", "shared-file", main), provider_file("second", "shared-file", main),
             provider_file("third", "same-bytes", main, size=None), provider_file("first", "supplement", supplement),
             provider_file("first", "new-revision", revision), provider_file("first", "attachment-binary", other_format),
             provider_file("first", "size-mismatch", main, size=1), provider_file("trashed", "file", main),
             provider_file("foreign-local-key", "file", main), provider_file("absent", "file", main)]
    note = {"document_id": "first", "filehash": files[4]["filehash"].upper(), "id": "matched-note"}
    snapshot = {"files": files, "annotations": [note, {**note, "document_id": "second", "id": "other-paper"},
                                                 {**note, "filehash": files[0]["filehash"], "id": "old-revision"}]}
    hash_pdf = mendeley_recovery._hash_pdf
    computed = Counter()

    def track_fingerprint(path):
        computed[path.stem] += 1
        return hash_pdf(path)

    monkeypatch.setattr(mendeley_recovery, "_hash_pdf", track_fingerprint)
    before = library.store.db.total_changes
    attachments = library.store.entities("attachment")
    objects = set((library.store.root / "objects").iterdir())
    preview = mendeley_recovery.recovery_preview(library, snapshot)

    assert preview["scope"] == "attachments"
    assert preview["warnings"] == preview["collections"] == []
    assert preview["already_linked"] == 3
    assert preview["cloud_candidates"] == 4
    assert computed == {main_digest: 1, supplement_digest: 1}
    papers = {row["mendeley_id"]: row for row in preview["articles"]}
    assert set(papers) == {"first", "second"}
    assert papers["first"]["metadata"] == {"title": "Curated title for first"}
    assert papers["first"]["collection_ids"] == []
    assert papers["first"]["attachments"][0] == {
        "mendeley_file_id": "new-revision", "name": revision.name, "match": "cloud",
        "expected_sha1": files[4]["filehash"], "expected_size": files[4]["size"], "source_annotations": [note],
    }
    assert [row["mendeley_file_id"] for row in papers["first"]["attachments"]] == [
        "new-revision", "attachment-binary", "size-mismatch",
    ]
    assert papers["second"]["attachments"][0]["mendeley_file_id"] == "shared-file"
    assert not papers["second"]["attachments"][0]["source_annotations"]
    assert library.store.db.total_changes == before
    assert library.store.entities("attachment") == attachments
    assert library.store.entity("article", second)["title"] == "Curated title for second"
    assert set((library.store.root / "objects").iterdir()) == objects


@pytest.mark.parametrize(("change", "warning"), [
    ({"filehash": "0" * 40}, "conflicting SHA-1 hashes"),
    ({"size": 1}, "conflicting declared sizes"),
    ({"mime_type": "image/png"}, "conflicting media types"),
    ({"size": True}, "positive integer"),
    ({"size": 123.0}, "positive integer"),
])
def test_preview_excludes_contradictory_declarations_and_collapses_equivalent_rows(library, tmp_path, change, warning):
    add_article(library, "document")
    path = make_pdf(tmp_path / "source.pdf", "Mendeley source")
    conflicting = provider_file("document", "conflict", path)
    eligible = provider_file("document", "eligible", path)
    equivalent = dict(eligible, filehash=eligible["filehash"].upper(), size=str(eligible["size"]),
                      mime_type="APPLICATION/PDF", file_name="Renamed source.pdf")
    snapshot = {"warnings": ["Provider warning"], "files": [conflicting, dict(conflicting, **change),
                eligible, equivalent, eligible, {"document_id": "document", "id": "eligible"},
                provider_file("document", "../invalid", path),
                provider_file("document", "bad-hash", path, filehash="a" * 39),
                provider_file("document", "non-pdf", path, mime_type="image/png")]}

    preview = mendeley_recovery.recovery_preview(library, snapshot)

    assert preview["already_linked"] == 0
    assert preview["cloud_candidates"] == 1
    article, = preview["articles"]
    attachment, = article["attachments"]
    assert attachment["mendeley_file_id"] == "eligible"
    assert attachment["name"] == path.name
    assert preview["warnings"][0] == "Provider warning"
    assert any("conflict" in item and warning in item for item in preview["warnings"])
    assert any("invalid file ID" in item for item in preview["warnings"])
    assert any("bad-hash" in item and "valid declared SHA-1" in item for item in preview["warnings"])
    assert not any("non-pdf" in item for item in preview["warnings"])


def test_preview_does_not_count_an_integrity_failure_as_linked(library, tmp_path):
    expected = make_pdf(tmp_path / "expected.pdf", "Cloud original")
    unexpected = make_pdf(tmp_path / "unexpected.pdf", "Unexpected bytes")
    article = add_article(library, "existing-paper")
    digest = add_pdf(library, article, unexpected)
    library.store.blob(digest).write_bytes(expected.read_bytes())
    snapshot = {"files": [provider_file("existing-paper", "cloud-file", expected)]}

    preview = mendeley_recovery.recovery_preview(library, snapshot)

    assert preview["already_linked"] == 0
    assert preview["cloud_candidates"] == 1
    assert preview["warnings"] == [f"Could not verify managed PDF object {digest}."]


def test_preview_can_offer_a_hashless_pdf_without_assuming_identity_or_legacy_annotations(library, tmp_path, monkeypatch):
    source = make_pdf(tmp_path / "source.pdf", "Already attached original")
    article = add_article(library, "paper")
    add_pdf(library, article, source)
    declared_pdf = provider_file("paper", "declared-pdf", source, file_name="download", size=None)
    known_hash = declared_pdf.pop("filehash")
    filename_pdf = provider_file("paper", "filename-pdf", source, file_name="Reprint.PdF", filehash="")
    filename_pdf.pop("mime_type")
    malformed_mime = dict(filename_pdf, id="malformed-mime", mime_type="application pdf")
    ambiguous_type = dict(filename_pdf, id="missing-type", file_name="other.bin")
    malformed_hash = dict(filename_pdf, id="malformed-hash", filehash=1234)
    note = {"document_id": "paper", "filehash": known_hash, "id": "source-note"}
    snapshot = {"files": [declared_pdf, filename_pdf, malformed_mime, ambiguous_type, malformed_hash],
                "annotations": [note, {**note, "filehash": None, "id": "hashless-note"}]}

    def unexpected_fingerprint(path):
        pytest.fail(f"Hashless declarations cannot identify the existing object {path.name}")

    monkeypatch.setattr(mendeley_recovery, "_hash_pdf", unexpected_fingerprint)
    preview = mendeley_recovery.recovery_preview(library, snapshot)

    assert preview["already_linked"] == 0
    assert preview["cloud_candidates"] == 2
    article, = preview["articles"]
    assert article["attachments"] == [
        {"mendeley_file_id": "declared-pdf", "name": "download", "match": "cloud",
         "expected_sha1": None, "expected_size": None, "source_annotations": []},
        {"mendeley_file_id": "filename-pdf", "name": "Reprint.PdF", "match": "cloud", "expected_sha1": None,
         "expected_size": source.stat().st_size, "source_annotations": []},
    ]
    assert preview["warnings"] == [
        "Skipped Mendeley file malformed-mime for document paper: malformed media type.",
        "Skipped Mendeley file missing-type for document paper: no declared media type or PDF filename.",
        "Skipped Mendeley file malformed-hash for document paper: no valid declared SHA-1 hash.",
    ]

import hashlib

import pytest
from pypdf import PdfWriter

from paper_library.migration import attachment_selection_id, build_preview


def fixture_pdf(archive, name):
    path = archive / name
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": name})
    writer.write(path)
    return path


def source_file(document, path, *, file_id="shared-file"):
    return {"id": file_id, "document_id": document, "file_name": path.name, "mime_type": "application/pdf",
            "filehash": hashlib.sha1(path.read_bytes(), usedforsecurity=False).hexdigest(),
            "size": path.stat().st_size}


def source_note(file, text, *, note_id="reused-source-note-id"):
    position = {"x": 45, "y": 120}
    return {"id": note_id, "document_id": file["document_id"], "filehash": file["filehash"],
            "positions": [{"page": 1, "top_left": position, "bottom_right": position}],
            "type": "sticky_note", "text": text}


def test_preview_keeps_exact_and_doi_rows_with_the_same_bare_file_id_scoped_by_paper(tmp_path):
    alpha = fixture_pdf(tmp_path, "alpha.pdf")
    beta = fixture_pdf(tmp_path, "beta.pdf")
    candidate = fixture_pdf(tmp_path, "candidate.pdf")
    alpha_file, beta_file = source_file("alpha", alpha), source_file("beta", beta)
    doi = "10.1000/example"
    snapshot = {
        "documents": [{"id": "alpha"}, {"id": "beta"},
                      {"id": "doi-paper", "identifiers": {"doi": doi}},
                      {"id": "doi-without-file", "identifiers": {"doi": doi}}],
        "files": [alpha_file, beta_file, {"id": "shared-file", "document_id": "doi-paper", "filehash": "1" * 40}],
        "annotations": [source_note(alpha_file, "Alpha note"), source_note(beta_file, "Beta note"),
                        source_note(dict(alpha_file, document_id="doi-paper"), "No exact match")],
    }

    def inspect(path):
        return {"metadata": {"doi": doi}} if path == candidate else {}

    preview = build_preview(snapshot, tmp_path, inspect)
    attachments = {}
    for article in preview["articles"]:
        item, = article["attachments"]
        attachments[article["mendeley_id"]] = item
        assert item["selection_id"] == attachment_selection_id(article["mendeley_id"], item["mendeley_file_id"])
    assert len({item["selection_id"] for item in attachments.values()}) == 4
    for document_id, source_path, note_text in [("alpha", alpha, "Alpha note"), ("beta", beta, "Beta note")]:
        item = attachments[document_id]
        assert item["match"] == "exact" and item["path"] == str(source_path)
        assert item["mendeley_file_id"] == "shared-file"
        note, = item["annotations"]
        assert note["text"] == note_text and note["source_id"] == "reused-source-note-id"
    for document_id in ["doi-paper", "doi-without-file"]:
        item = attachments[document_id]
        assert item["match"] == "doi" and item["annotations"] == []
        assert [row["path"] for row in item["candidates"]] == [str(candidate)]
    assert any("reused-source-note-id" in warning and "exact local attachment" in warning
               for warning in preview["warnings"])
    assert attachment_selection_id("a:b", "c") != attachment_selection_id("a", "b:c")


@pytest.mark.parametrize("conflict", ["hash", "size", "MIME type"])
def test_preview_reports_conflicting_same_pair_evidence_without_allowing_a_doi_match(tmp_path, conflict):
    first = fixture_pdf(tmp_path, "first.pdf")
    second = fixture_pdf(tmp_path, "second.pdf")
    other = fixture_pdf(tmp_path, "other.pdf")
    first_file = source_file("conflicting", first)
    repeated = dict(first_file)
    if conflict == "hash":
        repeated["filehash"] = source_file("conflicting", second)["filehash"]
    elif conflict == "size":
        repeated["size"] += 1
    else:
        repeated["mime_type"] = "image/png"
    doi = "10.1000/same-doi"
    snapshot = {
        "documents": [{"id": "conflicting", "identifiers": {"doi": doi}},
                      {"id": "doi-paper", "identifiers": {"doi": doi}}, {"id": "other"}],
        "files": [first_file, repeated, source_file("other", other)],
        "annotations": [source_note(first_file, "Note with conflicting file evidence")],
    }

    def inspect(path):
        return {"metadata": {"doi": doi}} if path in {first, second} else {}

    preview = build_preview(snapshot, tmp_path, inspect)
    conflicting, doi_article, unaffected = preview["articles"]
    item, = conflicting["attachments"]
    assert item["mendeley_file_id"] == "shared-file"
    assert item["match"] == "unmatched" and item["path"] is None
    assert item["candidates"] == item["annotations"] == []
    assert any("conflicting file records for attachment shared-file on document conflicting" in warning
               for warning in preview["warnings"])
    assert any("exact local attachment" in warning for warning in preview["warnings"])
    assert {row["path"] for row in doi_article["attachments"][0]["candidates"]} == {str(first), str(second)}
    assert unaffected["attachments"][0]["path"] == str(other)
    assert set(preview["unmatched_pdfs"]) == {str(first), str(second)}


def test_preview_merges_equivalent_same_pair_rows_into_one_exact_match(tmp_path):
    path = fixture_pdf(tmp_path, "exact.pdf")
    original = source_file("paper", path)
    equivalent = dict(original, filehash=original["filehash"].upper(), size=str(original["size"]),
                      mime_type="APPLICATION/PDF", file_name="Renamed locally.pdf")
    incomplete = {"id": original["id"], "document_id": original["document_id"]}
    snapshot = {"documents": [{"id": "paper"}], "files": [incomplete, original, equivalent, original],
                "annotations": [source_note(original, "Once only")]}
    preview = build_preview(snapshot, tmp_path, None)
    article, = preview["articles"]
    item, = article["attachments"]
    assert item["selection_id"] == attachment_selection_id("paper", original["id"])
    assert item["match"] == "exact" and item["path"] == str(path)
    assert [row["text"] for row in item["annotations"]] == ["Once only"]
    assert preview["warnings"] == preview["unmatched_pdfs"] == []

import pytest

from paper_library import bibtex_import
from paper_library.bibtex_import import parse_bibtex
from paper_library.library import validated_metadata


def test_bibtex_preserves_keys_punctuation_and_bibtex_names():
    export = r"""
    @String{J = "Optics " # "{Letters}"}
    @Article{
        García2025, title = "Unsupported key"
    }
    @Article{DeLaCruz:2025/A,
        Author = {de la Cruz, Mar{\'i}a and
                  Ren{\'e} van den Berg and {Research and Development Group}},
        title = {{AFM} at a Caf{\'e} \& Beyond}, journal = j, year = 2025,
        volume = 17, number = 2, pages = {10--15},
        doi = {https://doi.org/10.1000/MiXeD}, publisher = {Example Press},
        keywords = {Optics; metrology, optics}, abstract = {First sentence.  Second sentence.}
    }
    @InProceedings(SecondKEY,
        title = "Conference Paper", author = "O’Neil, Zoe",
        booktitle = {Proceedings of the Fixture Conference}, date = {2024-06-02}
    )
    """
    references, warnings = parse_bibtex(export.encode("utf-8-sig"))
    assert [row["citation_key"] for row in references] == ["DeLaCruz:2025/A", "SecondKEY"]
    assert references[0] == {
        "title": "AFM at a Café & Beyond",
        "citation_key": "DeLaCruz:2025/A",
        "type": "article",
        "authors": ["de la Cruz, María", "van den Berg, René", "Research and Development Group"],
        "publication": "Optics Letters", "year": 2025, "volume": "17", "issue": "2", "pages": "10–15",
        "doi": "10.1000/mixed", "publisher": "Example Press", "tags": ["Optics", "metrology"],
        "abstract": "First sentence. Second sentence.", "review": False,
    }
    assert references[1] == {
        "title": "Conference Paper", "citation_key": "SecondKEY", "type": "proceedings-article",
        "authors": ["O’Neil, Zoe"], "publication": "Proceedings of the Fixture Conference", "year": 2024,
        "review": False,
    }
    assert all(validated_metadata(row) == row for row in references)
    assert warnings == ["Entry 1 was skipped because its citation key is unsupported."]


def test_bibtex_ignores_attachment_values_and_preambles(tmp_path, capsys):
    unavailable_pdf = tmp_path / "do not access.pdf"
    export = r"""
    @comment{Questions? Contact test@example.test. @book{Fake, title = "Comment only"}}
    @preamble{"\input{other-file.bib}"}
    @article{Kept, title = {Paper with an attachment}, file = {%s:application/pdf},
      url = {https://doi.org/10.1000/FromURL}, crossref = {Fake}}
    """ % unavailable_pdf.as_posix()
    references, warnings = parse_bibtex(export.encode())
    assert references == [{
        "title": "Paper with an attachment", "citation_key": "Kept", "type": "article",
        "authors": [], "doi": "10.1000/fromurl", "review": True,
    }]
    assert warnings == ["BibTeX preambles are ignored during metadata import.",
                        "Attachment fields were ignored on 1 reference(s)."]
    assert not unavailable_pdf.exists()
    assert capsys.readouterr() == ("", "")


def test_bibtex_windows_1252_and_unusable_fields():
    export = """
    @article{Empty, title = {}}
    @article{Fallback, title = {Résumé}, author = {Jensen}, year = {forthcoming}, doi = {invalid}}
    @book{BadName, title = {A book}, author = {One, two, three, four}, year = {1997}}
    """
    references, warnings = parse_bibtex(export.encode("cp1252"))
    assert [row["citation_key"] for row in references] == ["Fallback", "BadName"]
    assert references[0]["title"] == "Résumé"
    assert references[0]["authors"] == ["Jensen"]
    assert "year" not in references[0] and "doi" not in references[0] and references[0]["review"]
    assert references[1]["authors"] == [] and references[1]["review"]
    assert len(warnings) == 4
    assert "Windows-1252" in warnings[0]
    assert "no title" in warnings[1]
    assert "invalid DOI" in warnings[2]
    assert "invalid author list" in warnings[3]


@pytest.mark.parametrize(("content", "error"), [
    (b'@book{CaseKey, title = "A"} @book{caseKEY, title = "B"}', "Duplicate BibTeX citation key"),
    (b'@book{Paper, title = "A", TITLE = "B"}', "repeats the BibTeX field"),
    (b'@book{first, title = "Valid"}\n@book{second, title = {PRIVATE TRUNCATED', "near line 2"),
    (b"@article{Paper, title = private_undefined_macro}", "near line 1"),
    (b'@comment{Truncated', "near line 1"),
    (b"just a note", "No reference entries"),
    (b"\x00\x17", "text file"),
    (b"", "nonempty"),
])
def test_bibtex_rejects_duplicate_or_malformed_input_without_echo(content, error, capsys):
    with pytest.raises(ValueError, match=error) as exc:
        parse_bibtex(content)
    assert "PRIVATE TRUNCATED" not in str(exc.value)
    assert "private_undefined_macro" not in str(exc.value)
    assert capsys.readouterr() == ("", "")


def test_bibtex_keeps_local_strictness_and_bounds_expanded_strings(monkeypatch, capsys):
    from pybtex import errors

    monkeypatch.setattr(errors, "strict", False)
    with pytest.raises(ValueError, match="Invalid BibTeX"):
        parse_bibtex(b"@book{Paper, title = undefined}")
    assert errors.strict is False
    assert capsys.readouterr() == ("", "")

    monkeypatch.setattr(bibtex_import, "MAX_EXPANDED_CHARACTERS", 40)
    with pytest.raises(ValueError, match="Expanded BibTeX fields are too large"):
        parse_bibtex(b'@string{label = "Ordinary short string"} @book{Paper, title = label # label}')

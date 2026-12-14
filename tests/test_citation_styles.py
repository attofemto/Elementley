from contextlib import closing
from io import BytesIO

import httpx
from fastapi.testclient import TestClient
from pybtex.database import parse_bytes
from pypdf import PdfWriter

from paper_library import api as api_module
from paper_library.api import create_app
from paper_library.bibtex_import import parse_bibtex
from verify_latex_collection import collection_bibliography


def test_available_styles_format_a_reference_and_save_the_default(tmp_path):
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    pdf = BytesIO()
    writer.write(pdf)
    write = {"X-Paper-Library": "1"}
    with TestClient(create_app(tmp_path / "device", run_worker=False)) as client:
        imported = client.post("/api/v1/imports", headers=write,
                               files={"file": ("calibration.pdf", pdf.getvalue(), "application/pdf")})
        assert imported.status_code == 200
        article = f"/api/v1/articles/{imported.json()['id']}"
        updated = client.patch(article, headers=write, json={
            "title": "Optical Calibration", "authors": ["Lin, Ada"], "year": 2025,
            "publication": "Journal of Library Tests", "volume": "12", "issue": "3", "pages": "123-128",
            "doi": "10.1234/fixture", "type": "journal-article",
        })
        assert updated.status_code == 200
        citation = f"{article}/citation"
        styles = client.get("/api/v1/settings").json()["citation_styles"]
        assert set(styles) == {
            "apa", "ieee", "american-chemical-society", "chicago-author-date", "harvard-cite-them-right",
            "modern-language-association", "nature", "nlm-citation-sequence", "american-medical-association",
            "american-physics-society", "the-optical-society", "science",
        }
        references = {}
        for style in styles:
            result = client.get(citation, params={"style": style})
            assert result.status_code == 200, (style, result.text)
            text = references[style] = result.json()["text"]
            assert "optical calibration" in text.lower() and "Lin" in text and "2025" in text
        assert len(set(references.values())) == len(styles)
        assert references["ieee"].startswith("[1] ")
        assert references["american-chemical-society"].startswith("(1) ")
        assert references["nature"].startswith("1. ")
        assert references["nlm-citation-sequence"].startswith("1. ")
        assert references["american-medical-association"].startswith("1. ")
        assert references["american-physics-society"].startswith("[1] ")
        assert references["the-optical-society"].startswith("1. ")
        assert references["science"].startswith("1. ")

        saved = client.patch("/api/v1/settings", headers=write, json={"citation_style": "nature"})
        assert saved.status_code == 200 and saved.json()["citation_style"] == "nature"
        assert client.get(citation).json()["text"] == references["nature"]
        assert client.get(citation, params={"style": "unknown"}).status_code == 400


def test_selected_references_use_one_bibliography_and_reuse_export_keys(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    api = "/api/v1"
    write = {"X-Paper-Library": "1"}
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(f"{api}/collections", headers=write, json={"name": "Optics"}).raise_for_status().json()["id"]
        references = []
        for author, title, key in (
            ("Young, Anika", "Pulse & Phase", "Young2026Pulse"),
            ("Diaz, Alba", "Field Calibration", "Diaz2026Field"),
            ("Lin, Ada", "Mirror Alignment", None),
        ):
            references.append(client.post(f"{api}/articles", headers=write, json={
                "collection_id": collection,
                "metadata": {"title": title, "authors": [author], "year": 2026, "type": "book", "citation_key": key},
            }).raise_for_status().json())
        article_ids = [article["id"] for article in references]
        selection = {"article_ids": article_ids + [article_ids[0]]}
        formatted = f"{api}/citations/formatted"
        bibtex = f"{api}/citations/bibtex"
        client.patch(f"{api}/settings", headers=write, json={"citation_style": "ieee"}).raise_for_status()
        numbered = client.post(formatted, headers=write, json=selection).raise_for_status().json()["text"].splitlines()
        assert len(numbered) == 3
        for number, (reference, article) in enumerate(zip(numbered, references, strict=True), start=1):
            assert reference.startswith(f"[{number}] ") and article["title"].casefold() in reference.casefold()
        alphabetic = client.post(formatted, params={"style": "apa"}, headers=write, json=selection)
        assert [reference.split(",")[0] for reference in alphabetic.raise_for_status().json()["text"].splitlines()] == [
            "Diaz", "Lin", "Young",
        ]
        assert client.post(formatted, params={"style": "unknown"}, headers=write, json=selection).status_code == 400

        entries = [client.get(f"{api}/articles/{article['id']}/citation", params={"format": "bibtex"})
                   .raise_for_status().json()["text"] for article in references]
        text = client.post(bibtex, headers=write, json=selection).raise_for_status().json()["text"]
        assert text == "\n".join(entries)
        assert r"Pulse \& Phase" in entries[0]
        output = collection_bibliography(app.state.library, collection).read_text(encoding="utf-8")
        assert all(entry in output for entry in entries)
        assert all(entry.startswith(f"@book{{{article['citation_key']},")
                   for entry, article in zip(entries, references, strict=True))

        missing = {"article_ids": [references[0]["id"], "0" * 32]}
        assert client.post(formatted, headers=write, json=missing).status_code == 404
        assert client.post(bibtex, headers=write, json=missing).status_code == 404
        client.patch(f"{api}/articles/{references[1]['id']}", headers=write,
                     json={"citation_key": "young2026pulse"}).raise_for_status()
        assert client.post(bibtex, headers=write, json=selection).status_code == 400
        assert client.post(f"{api}/citations/latex", headers=write, json=selection).status_code == 400
        assert client.post(formatted, headers=write, json=selection).raise_for_status().json()["text"].splitlines() == numbered


def test_bibtex_exports_ambiguous_author_as_one_literal_name(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    api = "/api/v1"
    write = {"X-Paper-Library": "1"}
    ambiguous = "N. Example1, A. Sample2, R. Demo3, M. Proof4 & Lab"
    authors = ["Ada Lin", "van den Berg, René", ambiguous, "García, Jr., Ana"]
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(f"{api}/collections", headers=write, json={"name": "Calibration"}).raise_for_status().json()["id"]
        paper = client.post(f"{api}/articles", headers=write, json={
            "collection_id": collection,
            "metadata": {"title": "Calibration fixture", "authors": authors, "citation_key": "CalibrationFixture"},
        }).raise_for_status().json()
        article = f"{api}/articles/{paper['id']}"
        copied = client.get(f"{article}/citation", params={"format": "bibtex"}).raise_for_status().json()["text"]
        export = collection_bibliography(app.state.library, collection)
        exported = export.read_bytes()
        people = parse_bytes(exported, "bibtex").entries["CalibrationFixture"].persons["author"]
        assert len(people) == len(authors)
        [reference], _ = parse_bibtex(exported)
        assert reference["authors"] == ["Lin, Ada", "van den Berg, René", ambiguous, "García, Jr., Ana"]
        assert (
            "author = {Ada Lin and van den Berg, René and "
            r"{N. Example1, A. Sample2, R. Demo3, M. Proof4 \& Lab} and García, Jr., Ana},"
        ) in copied
        assert copied in exported.decode("utf-8")
        assert client.get(article).raise_for_status().json()["authors"] == authors


def test_imported_chapter_keeps_its_book_context_in_csl_and_bibtex(tmp_path):
    app = create_app(tmp_path / "device", run_worker=False)
    api = "/api/v1"
    write = {"X-Paper-Library": "1"}
    chapter = b"""@incollection{Lin2024Chapter,
        author={Lin, Ada}, title={Interferometric alignment}, booktitle={Optics Handbook},
        year={2024}, pages={42--61}, publisher={Test Press}
    }"""
    upload = {"file": ("chapter.bib", chapter, "application/x-bibtex")}
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(f"{api}/collections", headers=write, json={
            "name": "Optics handbook",
        }).raise_for_status().json()["id"]
        preview = client.post(f"{api}/imports/bibtex/preview", headers=write, files=upload,
                              data={"collection_id": collection}).raise_for_status().json()
        client.post(f"{api}/imports/bibtex/apply", headers=write, files=upload, data={
            "collection_id": collection, "sha256": preview["sha256"],
        }).raise_for_status()
        [paper] = client.get(f"{api}/library", params={"collection": collection}).raise_for_status().json()["articles"]
        assert paper["type"] == "book_section"
        article = f"{api}/articles/{paper['id']}"

        for kind in ("book_section", "book-chapter", "chapter"):
            client.patch(article, headers=write, json={"type": kind}).raise_for_status()
            text = client.get(f"{article}/citation", params={"style": "apa"}).raise_for_status().json()["text"]
            assert "In Optics Handbook (pp. 42–61). Test Press." in text
            copied = client.get(f"{article}/citation", params={"format": "bibtex"}).raise_for_status().json()["text"]
            assert copied.startswith("@incollection{Lin2024Chapter,")
            assert "booktitle = {Optics Handbook}" in copied
            output = collection_bibliography(app.state.library, collection).read_text(encoding="utf-8")
            assert copied in output


def test_doi_publication_abbreviation_is_reviewable_and_only_used_by_short_styles(tmp_path, monkeypatch):
    api = "/api/v1"
    write = {"X-Paper-Library": "1"}
    doi = "10.1234/optics-fixture"
    journal = "Optics Express"
    abbreviation = "Opt. Express"
    short_titles = ["", f" {abbreviation} "]
    client_class = httpx.Client

    def crossref(request):
        assert request.url.host == "api.crossref.org"
        assert request.url.path == f"/works/{doi}"
        return httpx.Response(200, json={"message": {
            "DOI": doi, "container-title": [journal], "short-container-title": short_titles,
            "short-title": ["Abbreviated Article Title"], "type": "journal-article",
        }})

    app = create_app(tmp_path / "device", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(f"{api}/collections", headers=write, json={"name": "Abbreviated journals"}).raise_for_status().json()["id"]
        paper = client.post(f"{api}/articles", headers=write, json={
            "collection_id": collection,
            "metadata": {"title": "Mirror alignment", "authors": ["Lin, Ada"], "year": 2026,
                         "publication": journal, "doi": doi, "type": "journal-article", "citation_key": "Lin2026Mirror"},
        }).raise_for_status().json()
        article = f"{api}/articles/{paper['id']}"
        baseline = client.get(f"{article}/citation", params={"style": "nature"}).raise_for_status().json()["text"]
        assert journal in baseline
        with monkeypatch.context() as mock:
            mock.setattr(api_module.httpx, "Client", lambda **options: client_class(
                transport=httpx.MockTransport(crossref), **options))
            preview = client.post(f"{article}/doi-lookup", headers=write, json={"doi": doi}).raise_for_status().json()
        assert preview["metadata"]["publication"] == journal
        assert preview["metadata"]["publication_short"] == abbreviation
        assert not client.get(article).raise_for_status().json().get("publication_short")

        saved = client.patch(article, headers=write, json={
            "publication_short": preview["metadata"]["publication_short"],
        }).raise_for_status().json()
        assert saved["publication"] == journal and saved["publication_short"] == abbreviation
        short_titles.clear()
        with monkeypatch.context() as mock:
            mock.setattr(api_module.httpx, "Client", lambda **options: client_class(
                transport=httpx.MockTransport(crossref), **options))
            missing = client.post(f"{article}/doi-lookup", headers=write, json={"doi": doi}).raise_for_status().json()
        assert "publication_short" not in missing["metadata"]
        assert client.get(article).raise_for_status().json()["publication_short"] == abbreviation
        for style in ("nature", "american-chemical-society"):
            rendered = client.get(f"{article}/citation", params={"style": style}).raise_for_status().json()["text"]
            assert abbreviation in rendered and journal not in rendered
        apa = client.get(f"{article}/citation", params={"style": "apa"}).raise_for_status().json()["text"]
        assert journal in apa and abbreviation not in apa

        for parameters in ({"publication": journal}, {"publication": abbreviation}, {"query": abbreviation}):
            matches = client.get(f"{api}/library", params=parameters).raise_for_status().json()["articles"]
            assert [match["id"] for match in matches] == [paper["id"]]
        exported = collection_bibliography(app.state.library, collection).read_bytes()
        [reference], _ = parse_bibtex(exported)
        assert reference["publication"] == journal and reference["publication_short"] == abbreviation

        client.patch(article, headers=write, json={"publication_short": " "}).raise_for_status()
        assert client.get(f"{article}/citation", params={"style": "nature"}).raise_for_status().json()["text"] == baseline

"""Compile Elementley’s LaTeX command with a generated collection bibliography."""

import os
import subprocess
from contextlib import closing
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from unicodedata import normalize

from fastapi.testclient import TestClient
from pybtex.richtext import Text

from paper_library.api import create_app
from paper_library.bibtex_import import parse_bibtex


API = "/api/v1"
WRITE = {"X-Paper-Library": "1"}
KEY = "Rao2018Calibration"
TITLE = "Interferometric Calibration Fixture"
COMPANION_KEY = "Lin2026Alignment"
COMPANION_TITLE = "Mirror Alignment Companion Fixture"


def collection_bibliography(library, collection):
    projection = library.store.get_record("projections", f"bib:{collection}")
    assert projection and projection["kind"] == "bibtex", collection
    return Path(library.settings()["bibtex"]) / projection["relative"]


def create_publication(client):
    parent = client.post(f"{API}/collections", headers=WRITE, json={"name": "Expériments: winter 17/18"})
    parent = parent.raise_for_status().json()["id"]
    child = client.post(f"{API}/collections", headers=WRITE, json={"name": "Alignment", "parent_id": parent})
    child = child.raise_for_status().json()["id"]
    paper = client.post(f"{API}/articles", headers=WRITE, json={
        "collection_id": child,
        "metadata": {"title": TITLE, "authors": ["Rao, Sima"], "year": 2018, "type": "book",
                     "publisher": "Fixture Press", "citation_key": KEY},
    }).raise_for_status().json()
    client.put(f"{API}/collections/{parent}/members/{paper['id']}", headers=WRITE,
               json={"present": True}).raise_for_status()
    return parent, child, paper["id"]


def compile_fixture(root, exports, citation, bibliography, commands):
    source = root / "collection-citation.tex"
    source.write_text(
        "\\documentclass{article}\n"
        "\\begin{document}\n"
        f"This fixture cites {citation}.\n"
        "\\bibliographystyle{plain}\n"
        f"\\bibliography{{{bibliography.stem}}}\n"
        "\\end{document}\n",
        encoding="ascii",
    )
    latex, bibtex, pdftext = commands
    environment = {**os.environ, "BIBINPUTS": str(exports) + os.pathsep + os.environ.get("BIBINPUTS", "")}
    build = [latex, "-no-shell-escape", "-halt-on-error", "-interaction=nonstopmode", source.name]
    for command in (build, [bibtex, source.stem], build, build):
        subprocess.run(command, cwd=root, env=environment, timeout=30, check=True, capture_output=True)
    bbl = source.with_suffix(".bbl").read_text(encoding="utf-8")
    pdf = source.with_suffix(".pdf")
    result = subprocess.run([pdftext, str(pdf), "-"], cwd=root, timeout=15, check=True, capture_output=True)
    rendered = " ".join(result.stdout.decode("utf-8").split())
    return bbl, rendered


def verify(root, commands):
    exports = root / "Collection Exports"
    app = create_app(root / "library", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        client.patch(f"{API}/settings", headers=WRITE, json={"bibtex": str(exports)}).raise_for_status()
        parent, child, paper = create_publication(client)
        citation = client.get(f"{API}/articles/{paper}/citation", params={"format": "latex"})
        assert citation.raise_for_status().json()["text"] == f"\\cite{{{KEY}}}"

        companion = client.post(f"{API}/articles", headers=WRITE, json={
            "metadata": {"title": COMPANION_TITLE, "authors": ["Lin, Ada"], "year": 2026,
                         "type": "book", "publisher": "Fixture Press", "citation_key": COMPANION_KEY},
        }).raise_for_status().json()["id"]
        selection = {"article_ids": [companion, paper]}
        client.put(f"{API}/collections/{child}/members", headers=WRITE, json=selection).raise_for_status()
        command = client.post(f"{API}/citations/latex", headers=WRITE, json=selection).raise_for_status().json()["text"]
        assert command == f"\\cite{{{COMPANION_KEY},{KEY}}}"

        parent_file, child_file = [collection_bibliography(app.state.library, key) for key in (parent, child)]
        assert {file.name for file in exports.glob("*.bib")} == {"Experiments-winter-17-18.bib", "Alignment.bib"}
        assert parent_file.name == "Experiments-winter-17-18.bib" and child_file.name == "Alignment.bib"
        original = {file: file.read_bytes() for file in (parent_file, child_file)}
        assert all(data.count(f"@book{{{key},".encode("ascii")) == 1
                   for data in original.values() for key in (KEY, COMPANION_KEY))
        client.patch(f"{API}/collections/{parent}", headers=WRITE,
                     json={"name": "Reorganized experiments"}).raise_for_status()
        assert {file: file.read_bytes() for file in original} == original
        assert not (exports / "Reorganized-experiments.bib").exists()
        bbl, rendered = compile_fixture(root, exports, command, parent_file, commands)
        assert bbl.count(f"\\bibitem{{{KEY}}}") == 1
        assert bbl.count(f"\\bibitem{{{COMPANION_KEY}}}") == 1
        assert "This fixture cites [1, 2]." in rendered
        assert TITLE.casefold() in rendered.casefold()
        assert COMPANION_TITLE.casefold() in rendered.casefold()


def verify_scientific_bibliography(root, commands):
    key = "Garcia2026Calibration"
    title = "Scientific calibration of MoS₂ and α at 10⁻⁴ ± 1 Ω"
    authors = ["García, Ana", "Čmel, Martin"]
    school = "Fixture University"
    app = create_app(root / "library", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        collection = client.post(f"{API}/collections", headers=WRITE, json={"name": "Scientific notation"})
        collection = collection.raise_for_status().json()["id"]
        paper = client.post(f"{API}/articles", headers=WRITE, json={
            "collection_id": collection,
            "metadata": {"title": title, "authors": authors, "year": 2026, "type": "thesis",
                         "publisher": school, "citation_key": key},
        }).raise_for_status().json()["id"]
        article = f"{API}/articles/{paper}/citation"
        citation = client.get(article, params={"format": "latex"}).raise_for_status().json()["text"]
        copied = client.get(article, params={"format": "bibtex"}).raise_for_status().json()["text"]
        exports = Path(client.get(f"{API}/settings").raise_for_status().json()["bibtex"])
        bibliography = collection_bibliography(app.state.library, collection)
        assert copied in bibliography.read_text(encoding="utf-8")
        assert r"MoS{$_{2}$}" in copied and r"10{$^{-4}$}" in copied
        assert r"{$\alpha$}" in copied and r"{$\pm$}" in copied and r"{$\Omega$}" in copied
        assert f"school = {{{school}}}" in copied
        [reference], _ = parse_bibtex(bibliography.read_bytes())
        assert reference["title"] == title and reference["authors"] == authors
        assert reference["publisher"] == school and reference["citation_key"] == key
        bbl, rendered = compile_fixture(root, exports, citation, bibliography, commands)
        assert f"\\bibitem{{{key}}}" in bbl
        assert school in rendered and "Scientific calibration" in rendered
        assert "empty school" not in (root / "collection-citation.blg").read_text(encoding="utf-8")

        greek_title = "Οπτική φυσική με α\u0301"
        greek_author = "Παπαδόπουλος, Νίκος"
        greek_publisher = "Εκδόσεις Ω"
        greek = client.post(f"{API}/articles", headers=WRITE, json={"metadata": {
            "title": greek_title, "authors": [greek_author], "publisher": greek_publisher, "type": "book",
        }}).raise_for_status().json()["id"]
        greek_entry = client.get(f"{API}/articles/{greek}/citation", params={"format": "bibtex"})
        greek_text = greek_entry.raise_for_status().json()["text"]
        for field, literal in (("title", greek_title), ("author", greek_author), ("publisher", greek_publisher)):
            assert f"{field} = {{{literal}}}" in greek_text
        [greek_reference], _ = parse_bibtex(greek_text.encode("utf-8"))
        assert greek_reference["title"] == normalize("NFC", greek_title)
        assert greek_reference["authors"] == [greek_author] and greek_reference["publisher"] == greek_publisher

        literal_math = r"Literal {\$^{2}\$} and {\$\alpha\$}"
        [legacy], _ = parse_bibtex(("@book{Legacy, title={" + literal_math + "}}\n").encode("ascii"))
        assert legacy["title"] == str(Text.from_latex(literal_math))


if __name__ == "__main__":
    programs = [which(name) for name in ("pdflatex", "bibtex", "pdftotext")]
    if not all(programs):
        raise SystemExit("The rehearsal requires pdflatex, bibtex, and pdftotext on PATH.")
    with TemporaryDirectory(prefix="elementley-collection-latex-") as temporary:
        verify(Path(temporary), programs)
        verify_scientific_bibliography(Path(temporary) / "scientific-notation", programs)
    print("The grouped LaTeX command compiled to two resolved citations using the collection BibTeX after a rename.")
    print("The scientific thesis bibliography compiled and round-tripped its author names, title, and school.")

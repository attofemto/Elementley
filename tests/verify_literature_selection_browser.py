"""Verify selection, collection filing, drag and drop, and grouped citations in a disposable browser library."""

import argparse
import re
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_latex_collection import compile_fixture
from verify_literature_browser import copy_as, desktop_clipboard_sequence, expect_browser_clipboard
from verify_pdf_reader_browser import add_browser_options, isolated_app, write_text_pdf


ALPHA, BRAVO, CHARLIE, DELTA = [f"{name} reference" for name in ("Alpha", "Bravo", "Charlie", "Delta")]
AUTHORS = {ALPHA: "Rivera, Ada", BRAVO: "Adams, Bea", CHARLIE: "Young, Casey", DELTA: "Quill, Dana"}


def title_button(page, title):
    return page.locator("#article-list").get_by_role("button", name=title, exact=True)


def paper_row(page, title):
    return page.locator("#article-list tr[data-article]").filter(has=page.get_by_role("button", name=title, exact=True))


def selected(page, *titles):
    rows = expect(page.locator('#article-list tr[aria-selected="true"] .paper-link'))
    if titles:
        rows.to_have_text(list(titles))
    else:
        rows.to_have_count(0)


def seed(root, client):
    client.patch(API + "/settings", json={"citation_style": "ieee"}).raise_for_status()
    target = client.post(API + "/collections", json={"name": "Target collection"}).raise_for_status().json()["id"]
    prior = client.post(API + "/collections", json={"name": "Previous collection"}).raise_for_status().json()["id"]
    papers = {}
    for title, key in zip((ALPHA, BRAVO, CHARLIE, DELTA), ("AlphaKey", "BravoKey", None, "DeltaKey")):
        body = {"metadata": {"title": title, "authors": [AUTHORS[title]], "year": 2024, "citation_key": key}}
        if title in (ALPHA, CHARLIE):
            body["collection_id"] = prior
        elif title == BRAVO:
            body["collection_id"] = target
        papers[title] = client.post(API + "/articles", json=body).raise_for_status().json()
    pdf = root / "reader.pdf"
    write_text_pdf(pdf, DELTA, [[(1000, "One active PDF while several library papers are selected.")]])
    client.post(f"{API}/articles/{papers[DELTA]['id']}/main-pdf",
                files={"file": (pdf.name, pdf.read_bytes(), "application/pdf")}).raise_for_status()
    return papers, target, prior


def bibtex_entries(text):
    text = text.replace("\r\n", "\n")
    matches = list(re.finditer(r"^@\w+\{([^,\n]+),\n.*?^\}", text, re.MULTILINE | re.DOTALL))
    entries = {match[1]: match[0] for match in matches}
    assert len(entries) == len(matches)
    return entries


def check_single_or_zero_selection(page, client, papers):
    title_button(page, ALPHA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    selected(page, ALPHA, BRAVO)
    title_button(page, BRAVO).click(modifiers=["Control"])
    selected(page, ALPHA)
    expect(page.locator("#article-detail").get_by_role("heading", name=BRAVO)).to_be_visible()
    expect(page.locator("#toolbar-trash")).to_be_hidden()
    title_button(page, BRAVO).press("Delete")
    expect(page.get_by_role("dialog")).to_have_count(0)
    citation = f"{API}/articles/{papers[ALPHA]['id']}/citation"
    formatted = client.get(citation).raise_for_status().json()["text"]
    bibtex = client.get(citation, params={"format": "bibtex"}).raise_for_status().json()["text"]
    expect(page.locator("#toolbar-citation")).to_have_text("Copy citation")
    expect_browser_clipboard(page, page.locator("#toolbar-citation").click, formatted)
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Shift+Y"), formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "Formatted citation"), formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "BibTeX"), bibtex)
    assert list(bibtex_entries(bibtex)) == ["AlphaKey"]
    expect_browser_clipboard(
        page, lambda: copy_as(page, "#toolbar-copy-as", "LaTeX citation command"), r"\cite{AlphaKey}",
    )

    title_button(page, ALPHA).click(modifiers=["Control"])
    selected(page)
    expect(page.locator("#article-detail").get_by_role("heading", name=ALPHA)).to_be_visible()
    expect(page.locator("#toolbar-citation")).to_be_disabled()
    expect(page.locator("#toolbar-copy-as")).to_be_disabled()
    expect(page.locator("#toolbar-trash")).to_be_hidden()
    title_button(page, ALPHA).press("Delete")
    expect(page.get_by_role("dialog")).to_have_count(0)
    sequence = desktop_clipboard_sequence()
    page.keyboard.press("Control+Shift+Y")
    assert page.evaluate("navigator.clipboard.readText()") == r"\cite{AlphaKey}"
    assert desktop_clipboard_sequence() == sequence


def check_grouped_copies(page, client, papers, root, latex_programs):
    titles = (DELTA, CHARLIE, BRAVO)
    order = {"article_ids": [papers[title]["id"] for title in titles]}
    keys = [papers[title]["citation_key"] for title in titles]
    assert keys[1] and keys[1] != "CharlieKey"
    formatted = client.post(f"{API}/citations/formatted", params={"style": "ieee"},
                            json=order).raise_for_status().json()["text"]
    entries = formatted.splitlines()
    assert len(entries) == 3
    for number, (title, entry) in enumerate(zip(titles, entries), 1):
        assert entry.startswith(f"[{number}] ") and title.casefold() in entry.casefold()

    expect(page.locator("#toolbar-citation")).to_have_text("Copy citations")
    expect_browser_clipboard(page, page.locator("#toolbar-citation").click, formatted)
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Shift+Y"), formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "Formatted citations"), formatted)

    command = r"\cite{" + ",".join(keys) + "}"
    copied_command = expect_browser_clipboard(
        page, lambda: copy_as(page, "#toolbar-copy-as", "LaTeX citation command"), command,
    )
    bibtex = client.post(f"{API}/citations/bibtex", json=order).raise_for_status().json()["text"]
    copied_bibtex = expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "BibTeX"), bibtex)
    copied_entries = bibtex_entries(copied_bibtex)
    assert list(copied_entries) == keys, (list(copied_entries), keys)
    exports = Path(client.get(API + "/settings").raise_for_status().json()["bibtex"])
    exported = (exports / "Target-collection.bib").read_text(encoding="utf-8")
    assert copied_entries == bibtex_entries(exported)
    if latex_programs:
        fixture = root / "clipboard-latex"
        fixture.mkdir()
        bibliography = fixture / "clipboard-selection.bib"
        bibliography.write_bytes(copied_bibtex.encode("utf-8"))
        bbl, rendered = compile_fixture(fixture, fixture, copied_command, bibliography, latex_programs)
        for key, title in zip(keys, titles):
            assert bbl.count(f"\\bibitem{{{key}}}") == 1
            assert title.casefold() in rendered.casefold()
        markers = re.search(r"This fixture cites \[([^\]]+)\]\.", rendered)
        assert markers and sorted(markers[1].split(", ")) == ["1", "2", "3"]


def check_reader_copies(page, client, paper):
    page.locator("#toolbar-open").click()
    expect(page.locator("#reader-title")).to_have_text(DELTA)
    expect(page.locator("#paper-page")).to_contain_text("One active PDF")
    expect(page.locator("#reader-citation")).to_have_text("Copy citation")
    citation = f"{API}/articles/{paper['id']}/citation"
    formatted = client.get(citation).raise_for_status().json()["text"]
    bibtex = client.get(citation, params={"format": "bibtex"}).raise_for_status().json()["text"]
    assert formatted.startswith("[1] ") and DELTA.casefold() in formatted.casefold()
    assert list(bibtex_entries(bibtex)) == ["DeltaKey"]
    expect_browser_clipboard(page, page.locator("#reader-citation").click, formatted)
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Shift+Y"), formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#reader-copy-as", "Formatted citation"), formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#reader-copy-as", "LaTeX citation command"), r"\cite{DeltaKey}")
    expect_browser_clipboard(page, lambda: copy_as(page, "#reader-copy-as", "BibTeX"), bibtex)
    page.locator("#reader-close").click()
    selected(page, DELTA, CHARLIE, BRAVO)


def check_apa_copies(page, client, papers):
    page.locator("[data-view=settings]").click()
    page.get_by_label("Citation style").select_option("apa")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("#toast")).to_have_text("Settings saved.")
    page.locator("[data-view=library]").click()
    title_button(page, DELTA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    title_button(page, CHARLIE).click(modifiers=["Control"])
    selected_titles = page.locator('#article-list tr[aria-selected="true"] .paper-link').all_text_contents()
    authors_order = [BRAVO, DELTA, CHARLIE]
    assert set(selected_titles) == set(authors_order) and selected_titles != authors_order
    order = {"article_ids": [papers[title]["id"] for title in selected_titles]}
    formatted = client.post(f"{API}/citations/formatted", params={"style": "apa"},
                            json=order).raise_for_status().json()["text"]
    entries = formatted.splitlines()
    assert len(entries) == 3
    for title, entry in zip(authors_order, entries):
        assert entry.startswith(AUTHORS[title].split(",", 1)[0]) and title.casefold() in entry.casefold()
    expect_browser_clipboard(page, page.locator("#toolbar-citation").click, formatted)
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "Formatted citations"), formatted)


def check_drag_filing(page, client, papers, prior, target):
    name = "Nested drop collection"
    child = client.post(API + "/collections", json={"name": name, "parent_id": prior}).raise_for_status().json()["id"]
    tree = page.locator("#collection-tree")
    tree.get_by_role("button", name="Previous collection", exact=True).click()
    page.locator("[data-view=library]").click()

    def memberships(title):
        paper = client.get(f"{API}/articles/{papers[title]['id']}").raise_for_status().json()
        return set(paper["collection_ids"])

    def drop(title, destination, collection):
        path = f"{API}/collections/{collection}/members"
        with page.expect_response(lambda response: response.request.method == "PUT" and path in response.url) as filed:
            title_button(page, title).drag_to(tree.get_by_role("button", name=destination, exact=True))
        assert filed.value.ok

    title_button(page, ALPHA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    expect(paper_row(page, ALPHA)).to_have_attribute("aria-selected", "true")
    expect(paper_row(page, BRAVO)).to_have_attribute("aria-selected", "true")
    drop(BRAVO, name, child)
    assert memberships(ALPHA) == {prior, child}
    assert memberships(BRAVO) == {target, child}
    assert memberships(CHARLIE) == {prior, target}
    assert memberships(DELTA) == {target}

    title_button(page, ALPHA).click()
    title_button(page, BRAVO).click(modifiers=["Control"])
    expect(paper_row(page, DELTA)).to_have_attribute("aria-selected", "false")
    drop(DELTA, "Previous collection", prior)
    assert memberships(ALPHA) == {prior, child}
    assert memberships(BRAVO) == {target, child}
    assert memberships(DELTA) == {prior, target}

    tree.get_by_role("button", name=name, exact=True).click()
    expect(page.locator("#page-title")).to_have_text(name)
    expect(page.locator("#article-list .paper-link")).to_have_count(2)
    expect(title_button(page, ALPHA)).to_be_visible()
    expect(title_button(page, BRAVO)).to_be_visible()


def verify(root, channel, executable, latex_programs=None):
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        papers, target, prior = seed(root, client)
        browser = playwright.chromium.launch(channel=None if executable else channel,
                                            executable_path=executable)
        try:
            with isolated_page(browser, url) as page:
                assert "HeadlessChrome/" in page.evaluate("navigator.userAgent")
                page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
                grid = page.get_by_role("grid", name="Papers")
                expect(grid).to_have_attribute("aria-multiselectable", "true")
                grid.get_by_role("button", name="Title", exact=True).click()
                check_single_or_zero_selection(page, client, papers)
                title_button(page, ALPHA).click()
                selected(page, ALPHA)
                title_button(page, CHARLIE).click(modifiers=["Shift"])
                selected(page, ALPHA, BRAVO, CHARLIE)
                title_button(page, BRAVO).click(modifiers=["Control"])
                selected(page, ALPHA, CHARLIE)
                expect(paper_row(page, BRAVO)).to_have_attribute("data-current", "true")
                expect(page.locator("#article-detail").get_by_role("heading", name=BRAVO)).to_be_visible()
                title_button(page, BRAVO).press("Control+Space")
                selected(page, ALPHA, BRAVO, CHARLIE)
                title_button(page, BRAVO).press("Shift+ArrowDown")
                selected(page, BRAVO, CHARLIE)
                expect(title_button(page, CHARLIE)).to_be_focused()
                title_button(page, CHARLIE).press("Shift+ArrowUp")
                selected(page, BRAVO)
                title_button(page, CHARLIE).click(modifiers=["Control"])
                title_button(page, DELTA).click(modifiers=["Control"])
                selected(page, BRAVO, CHARLIE, DELTA)
                expect(page.locator("#library-result")).to_have_text("4 papers · 3 selected")
                expect(page.locator("#toolbar-trash")).to_be_hidden()
                title_button(page, DELTA).press("Delete")
                expect(page.get_by_role("dialog")).to_have_count(0)
                expect(page.locator("#toolbar-citation")).to_be_enabled()
                favorite = paper_row(page, CHARLIE).get_by_role("button", name=f"Favorite — {CHARLIE}")
                favorite.click()
                expect(favorite).to_have_attribute("aria-pressed", "true")
                selected(page, BRAVO, CHARLIE, DELTA)

                page.get_by_role("button", name="Add selected to collection").click()
                dialog = page.get_by_role("dialog", name="Add selected papers to collection")
                dialog.get_by_label("Collection").select_option(target)
                dialog.get_by_role("button", name="Add papers").click()
                expect(page.locator("#toast")).to_have_text("Collection updated.")
                selected(page, BRAVO, CHARLIE, DELTA)
                for title in (BRAVO, CHARLIE, DELTA):
                    paper = client.get(f"{API}/articles/{papers[title]['id']}").raise_for_status().json()
                    expected = {target, prior} if title == CHARLIE else {target}
                    assert set(paper["collection_ids"]) == expected and not paper["trashed"]
                alpha = client.get(f"{API}/articles/{papers[ALPHA]['id']}").raise_for_status().json()
                assert alpha["collection_ids"] == [prior] and not alpha["trashed"]

                grid.get_by_role("button", name="Title", exact=True).click()
                selected(page, DELTA, CHARLIE, BRAVO)
                check_grouped_copies(page, client, papers, root, latex_programs)
                check_reader_copies(page, client, papers[DELTA])

                search = page.locator("#search")
                search.fill(ALPHA)
                search.press("Enter")
                selected(page, ALPHA)
                expect(page.locator("#add-selected-collection")).to_be_hidden()
                expect(page.locator("#toolbar-citation")).to_be_enabled()
                expect_browser_clipboard(
                    page, lambda: copy_as(page, "#toolbar-copy-as", "LaTeX citation command"), r"\cite{AlphaKey}",
                )
                search.clear()
                search.press("Enter")
                expect(title_button(page, DELTA)).to_be_visible()
                selected(page, ALPHA)
                page.get_by_role("button", name="Target collection", exact=True).click()
                expect(title_button(page, BRAVO)).to_be_visible()
                selected(page, DELTA)
                check_apa_copies(page, client, papers)
                check_drag_filing(page, client, papers, prior, target)
                print(f"{executable.name if executable else channel} {browser.version} passed range and toggle selection, "
                      "collection filing by menu and drag and drop, grouped IEEE and APA citations, BibTeX parity, "
                      "and singular reader copies.")
                if latex_programs:
                    print("The clipboard LaTeX command and BibTeX compiled together with all three citations resolved.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    parser.add_argument("--compile-bibtex", action="store_true", help="Compile the copied LaTeX command and BibTeX")
    args = parser.parse_args()
    commands = [which(name) for name in ("pdflatex", "bibtex", "pdftotext")] if args.compile_bibtex else None
    if commands and not all(commands):
        parser.error("--compile-bibtex requires pdflatex, bibtex, and pdftotext on PATH")
    with TemporaryDirectory(prefix="elementley-literature-selection-") as directory:
        verify(Path(directory), args.channel, args.browser_executable, commands)

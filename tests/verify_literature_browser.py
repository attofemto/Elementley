"""Verify the Elementley literature table with synthetic records in an isolated browser."""

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from paper_library.api import create_app
from paper_library.store import new_id, operation
from verify_article_trash_browser import isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, write_text_pdf


API = "/api/v1"
IMPORTED_TITLE = "Time-domain coherence in an optically driven resonator"
LEGACY_TITLE = "Legacy field notes on dispersive waveguides"
OLDER_TITLE = "Interferometric mapping of thin optical coatings"
RECENT_TITLE = "Polarization and phase noise in fiber resonators"
SEARCHABLE = "Synthetic quartz measurement in the reader fixture."
COLUMNS = ["favorite", "read", "format", "authors", "title", "year", "publication", "added"]
PARENT_COLLECTION = "Optical measurements"
CHILD_COLLECTION = "Resonator design"
SECOND_COLLECTION = "Papers to cite"
SUPPLEMENT_TEXT = "Supplementary calibration for the resonator."
SUPPLEMENT_DATA = b"index,signal\n1,0.10\n"
LATEX_KEY = "LegacyOptics:2026"


def seed_records(store):
    fixtures = [
        (LEGACY_TITLE, ["Ward, Hailey"], 2009, "Optical Measurements", None, False, False),
        (OLDER_TITLE, ["Yang, Meilin", "Carlsen, Johan"], 2018, "Journal of Applied Photonics",
         "2022-03-05T12:00:00+00:00", True, False),
        (RECENT_TITLE, ["Mendez, Sofia", "Lin, Ada"], 2025, "Photonics Research Letters",
         "2025-11-18T12:00:00+00:00", False, True),
    ]
    subjects = ["Coherence", "Dispersion", "Polarization", "Thermal drift", "Phase noise", "Reflection"]
    stages = ["fiber arrays", "silicon resonators", "dielectric coatings", "photonic waveguides"]
    for index, (subject, stage) in enumerate(product(subjects, stages)):
        fixtures.append((
            f"{subject} measurements in {stage}", ["Chen, Kai", "Huang, Mira"], 1995 + index,
            "Experimental Optics" if index % 2 else "Modern Photonics",
            f"2021-06-{index + 1:02d}T12:00:00+00:00", index % 5 == 0, index % 3 != 0,
        ))
    operations = []
    for title, authors, year, publication, added, favorite, read in fixtures:
        article = new_id()
        fields = {"title": title, "authors": authors, "year": year, "publication": publication}
        if added:
            fields.update(added_at=added, favorite=favorite, read=read)
        operations.extend(operation("article", article, field, value) for field, value in fields.items())
    store.commit(operations)


def import_with_supplement(client, source, supplement_pdf):
    parent = client.post(API + "/collections", json={"name": PARENT_COLLECTION}).raise_for_status().json()["id"]
    child = client.post(API + "/collections", json={"name": CHILD_COLLECTION, "parent_id": parent}).raise_for_status().json()["id"]
    another = client.post(API + "/collections", json={"name": SECOND_COLLECTION, "parent_id": parent}).raise_for_status().json()["id"]
    original = source.read_bytes()
    before = datetime.now(timezone.utc)
    paper = client.post(API + "/imports", files={"file": (source.name, original, "application/pdf")}, data={"collection_id": child})
    article = paper.raise_for_status().json()["id"]
    path = f"{API}/articles/{article}"
    record = client.get(path).raise_for_status().json()
    timestamp = datetime.fromisoformat(record["added_at"])
    assert before - timedelta(seconds=1) <= timestamp <= datetime.now(timezone.utc)
    repeat = client.post(API + "/imports", files={"file": ("Renamed.pdf", original, "application/pdf")})
    assert repeat.raise_for_status().json()["id"] == article
    assert client.get(path).raise_for_status().json()["added_at"] == record["added_at"]
    client.post(path + "/supplements", files={"file": ("data.csv", SUPPLEMENT_DATA, "text/csv")}).raise_for_status()
    client.post(path + "/supplements", files={"file": (supplement_pdf.name, supplement_pdf.read_bytes(), "application/pdf")}).raise_for_status()
    client.patch(path, json={"year": 2026, "publication": "Journal of Optical Methods"}).raise_for_status()
    client.put(f"{API}/collections/{another}/members/{article}", json={"present": True}).raise_for_status()
    assert set(client.get(path).raise_for_status().json()["collection_ids"]) == {child, another}
    return article


def row_for(page, title):
    return page.locator("#article-list tbody tr").filter(has=page.get_by_role("button", name=title, exact=True))


def table_titles(page):
    return page.locator("#article-list tbody .col-title button").all_text_contents()


def check_order(page):
    rows = page.locator("#article-list tbody tr")
    expect(rows).to_have_count(28, timeout=15000)
    headers = page.locator("#article-list thead th")
    columns = headers.evaluate_all("cells => cells.map(cell => [...cell.classList].find(name => name.startsWith('col-')))")
    assert columns == ["col-" + column for column in COLUMNS], columns
    expect(row_for(page, LEGACY_TITLE).locator(".col-added")).to_have_text("—")
    indicator = row_for(page, IMPORTED_TITLE).locator(".paper-file-indicator")
    expect(indicator).to_have_attribute("aria-label", re.compile(r"PDF.*2 supplementary files", re.IGNORECASE))

    added = page.locator("#article-list thead .col-added button")
    assert table_titles(page)[:2] == [IMPORTED_TITLE, RECENT_TITLE] and table_titles(page)[-1] == LEGACY_TITLE
    added.click()
    expect(rows.first.locator(".col-title")).to_have_text("Coherence measurements in fiber arrays")
    assert table_titles(page)[-2:] == [IMPORTED_TITLE, LEGACY_TITLE]
    added.click()
    expect(rows.first.locator(".col-title")).to_have_text(IMPORTED_TITLE)
    assert table_titles(page)[-1] == LEGACY_TITLE


def check_density(page):
    heights = page.locator("#article-list tbody tr").evaluate_all(
        "rows => rows.map(row => Math.round(row.getBoundingClientRect().height))",
    )
    assert heights and all(20 <= height <= 34 for height in heights), heights
    print(f"Measured {len(heights)} rows at {min(heights)}–{max(heights)} CSS pixels in the desktop table.")


def check_state_and_reader(page):
    row = row_for(page, IMPORTED_TITLE)
    favorite = row.locator("[data-paper-state=favorite]")
    read = row.locator("[data-paper-state=read]")
    expect(favorite).to_have_attribute("aria-pressed", "false")
    expect(read).to_have_attribute("aria-pressed", "false")
    page.get_by_role("button", name=RECENT_TITLE, exact=True).click()
    expect(row_for(page, RECENT_TITLE)).to_have_attribute("aria-selected", "true")
    favorite.click()
    expect(favorite).to_have_attribute("aria-pressed", "true")
    expect(row_for(page, RECENT_TITLE)).to_have_attribute("aria-selected", "true")
    expect(page.locator("#reader")).to_be_hidden()
    read.press("Space")
    expect(read).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#reader")).to_be_hidden()

    page.reload(wait_until="domcontentloaded")
    expect(favorite).to_have_attribute("aria-pressed", "true")
    expect(read).to_have_attribute("aria-pressed", "true")
    read.press("Enter")
    expect(read).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#reader")).to_be_hidden()
    page.reload(wait_until="domcontentloaded")
    expect(read).to_have_attribute("aria-pressed", "false")
    page.get_by_role("button", name=IMPORTED_TITLE, exact=True).dblclick()
    expect(page.locator("#reader-title")).to_have_text(IMPORTED_TITLE)
    expect(page.locator("#paper-page")).to_contain_text(SEARCHABLE, timeout=15000)
    page.locator("#reader-close").click()
    expect(page.locator("#reader")).to_be_hidden()


def check_narrow_layout(page):
    page.set_viewport_size({"width": 930, "height": 860})
    grid = page.locator("#article-list")
    metrics = grid.evaluate("element => ({view: element.clientWidth, content: element.scrollWidth})")
    assert metrics["content"] > metrics["view"], metrics
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 2")
    grid.evaluate("element => element.scrollLeft = element.scrollWidth")
    assert grid.evaluate("element => element.scrollLeft > 0")
    right_cell = row_for(page, IMPORTED_TITLE).locator(".col-added")
    assert right_cell.evaluate("""cell => {
      const bounds = cell.getBoundingClientRect();
      const view = cell.closest('#article-list').getBoundingClientRect();
      return bounds.left >= view.left - 2 && bounds.right <= view.right + 2;
    }""")


def check_details_and_collections(page, client, article):
    for collection in (PARENT_COLLECTION, CHILD_COLLECTION, SECOND_COLLECTION):
        page.locator("#collection-tree").get_by_role("button", name=collection, exact=True).click()
        expect(page.locator("#page-title")).to_have_text(collection)
        expect(page.locator("#article-list tbody tr")).to_have_count(1)
        expect(row_for(page, IMPORTED_TITLE)).to_be_visible()

    list_editor = page.locator("#article-detail .inspector-form")
    expect(list_editor).to_be_visible()
    publication = list_editor.get_by_label("Publication", exact=True)
    publication.fill("Journal of Calibrated Optical Methods")
    list_editor.get_by_label("Short publication name").fill("J. Calib. Opt. Methods")
    list_editor.get_by_role("button", name="Save details").click()
    expect(row_for(page, IMPORTED_TITLE).locator(".col-publication")).to_have_text("Journal of Calibrated Optical Methods")
    named_inputs = "form => [...form.querySelectorAll('input[name], textarea[name]')].map(el => el.name)"
    list_fields = list_editor.evaluate(named_inputs)
    assert {"title", "authors", "year", "publication", "publication_short", "doi", "tags", "abstract",
            "citation_key", "review"} == set(list_fields)

    page.locator("#toolbar-open").click()
    expect(page.locator("#paper-page")).to_contain_text(SEARCHABLE)
    page.locator("[data-reader-view=details]").click()
    editor = page.locator("#reader-details .inspector-form")
    expect(editor.get_by_label("Publication", exact=True)).to_have_value("Journal of Calibrated Optical Methods")
    expect(editor.get_by_label("Short publication name")).to_have_value("J. Calib. Opt. Methods")
    assert editor.evaluate(named_inputs) == list_fields
    editor.get_by_label("Year").fill("2027")
    editor.get_by_label("Short publication name").fill("J. Calibrated Opt. Methods")
    editor.get_by_role("button", name="Save details").click()
    expect(page.locator("#toast")).to_have_text("Metadata saved.")
    updated = client.get(f"{API}/articles/{article}").raise_for_status().json()
    assert updated["year"] == 2027
    assert updated["publication_short"] == "J. Calibrated Opt. Methods"

    page.locator("[data-reader-view=files]").click()
    files = page.locator("#reader-paper-files")
    with page.expect_download() as downloaded:
        files.get_by_role("link", name="Download data.csv", exact=True).click()
    assert Path(downloaded.value.path()).read_bytes() == SUPPLEMENT_DATA
    files.get_by_role("button", name="methods.pdf", exact=True).click()
    expect(page.locator("#reader-title")).to_have_text("methods.pdf")
    expect(page.locator("#paper-page")).to_contain_text(SUPPLEMENT_TEXT)
    page.locator("[data-reader-view=details]").click()
    expect(editor.get_by_label("Year")).to_have_value("2027")
    page.locator("#reader-close").click()
    expect(list_editor.get_by_label("Year")).to_have_value("2027")
    page.locator("[data-view=library]").click()
    expect(page.locator("#article-list tbody tr")).to_have_count(28)


def desktop_clipboard_sequence():
    if sys.platform != "win32":
        return None
    from ctypes import WinDLL, wintypes

    desktop = WinDLL("user32", use_last_error=True)
    desktop.GetClipboardSequenceNumber.argtypes = []
    desktop.GetClipboardSequenceNumber.restype = wintypes.DWORD
    sequence = desktop.GetClipboardSequenceNumber()
    if not sequence:
        desktop.OpenClipboard.argtypes = [wintypes.HWND]
        assert desktop.OpenClipboard(None), "The Windows clipboard is unavailable for this isolation check"
        try:
            assert not desktop.CountClipboardFormats(), "A populated clipboard must have a readable sequence"
        finally:
            desktop.CloseClipboard()
    return sequence


def expect_browser_clipboard(page, copy, expected):
    before = desktop_clipboard_sequence()
    page.evaluate("navigator.clipboard.writeText('Browser-only clipboard fixture')")
    assert desktop_clipboard_sequence() == before
    copy()
    expect(page.locator("#toast")).to_have_text("Citation copied.")
    expected = expected.replace("\r\n", "\n")
    copied = page.evaluate(r"""async expected => {
      const deadline = performance.now() + 5000;
      let actual = await navigator.clipboard.readText();
      while (actual.replace(/\r\n/g, "\n") !== expected && performance.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 30));
        actual = await navigator.clipboard.readText();
      }
      return actual;
    }""", expected)
    assert copied.replace("\r\n", "\n") == expected, repr(copied)
    assert desktop_clipboard_sequence() == before, "The Windows desktop clipboard changed while copying"
    return copied


def check_clipboard(page, client, url, article):
    # Unified headless Chromium installs a platform-independent clipboard.
    assert page.evaluate("navigator.userAgent.includes('HeadlessChrome/')")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    citation = f"{API}/articles/{article}/citation"
    apa = client.get(citation, params={"style": "apa"}).raise_for_status().json()["text"]
    ieee = client.get(citation, params={"style": "ieee"}).raise_for_status().json()["text"]
    assert apa != ieee and "[1]" in ieee
    row_for(page, IMPORTED_TITLE).locator(".paper-link").click()
    expect_browser_clipboard(page, page.locator("#toolbar-citation").click, apa)

    page.locator("[data-view=settings]").click()
    page.get_by_label("Citation style").select_option("ieee")
    page.get_by_label("Copy citation shortcut").fill("Ctrl+Alt+Y")
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("#toast")).to_have_text("Settings saved.")
    page.locator("[data-view=library]").click()
    row_for(page, IMPORTED_TITLE).locator(".paper-link").click()
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Alt+Y"), ieee)
    print("The real headless browser clipboard returned exact APA and IEEE text for the button and configured shortcut.")


def copy_as(page, button, format_label):
    page.locator(button).click()
    page.get_by_role("dialog", name="Copy as").get_by_role("button", name=format_label, exact=True).click()


def exported_keys(client):
    folder = Path(client.get(API + "/settings").raise_for_status().json()["bibtex"])
    return {match for path in folder.glob("*.bib") for match in re.findall(r"^@\w+\{([^,]+),", path.read_text(encoding="utf-8"), re.MULTILINE)}


def check_library_latex_citation(page, client, article):
    path = f"{API}/articles/{article}"
    client.patch(path, json={"citation_key": LATEX_KEY}).raise_for_status()
    assert LATEX_KEY in exported_keys(client)
    row_for(page, IMPORTED_TITLE).locator(".paper-link").click()
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "LaTeX citation command"), fr"\cite{{{LATEX_KEY}}}")
    formatted = client.get(f"{path}/citation", params={"style": "ieee"}).raise_for_status().json()["text"]
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "Formatted citation"), formatted)

    library = client.get(API + "/library", params={"title": LEGACY_TITLE}).raise_for_status().json()
    legacy = library["articles"][0]
    assert legacy["title"] == LEGACY_TITLE and not legacy.get("citation_key")
    collection = next(collection for collection in library["collections"] if collection["name"] == CHILD_COLLECTION)
    before = exported_keys(client)
    client.put(f"{API}/collections/{collection['id']}/members/{legacy['id']}", json={"present": True}).raise_for_status()
    generated, = exported_keys(client) - before
    row_for(page, LEGACY_TITLE).locator(".paper-link").click()
    expect_browser_clipboard(page, lambda: copy_as(page, "#toolbar-copy-as", "LaTeX citation command"), fr"\cite{{{generated}}}")
    print("The library menu copied commands matching both a preserved citation key and a generated key in the collection BibTeX.")


def check_reader_clipboard(page, client, article, other_source):
    other_title = "Reader citation fixture on optical retardation"
    other_text = "Synthetic retardation measurement for the citation fixture."
    write_text_pdf(other_source, other_title, [[(1000, other_text)]])
    other = client.post(API + "/imports", files={
        "file": (other_source.name, other_source.read_bytes(), "application/pdf"),
    }).raise_for_status().json()["id"]

    def citation(key):
        return client.get(f"{API}/articles/{key}/citation", params={"style": "ieee"}).raise_for_status().json()["text"]

    first_citation, second_citation = citation(article), citation(other)
    assert first_citation != second_citation
    sequence = desktop_clipboard_sequence()
    page.reload(wait_until="domcontentloaded")
    row_for(page, IMPORTED_TITLE).locator(".paper-link").dblclick()
    expect(page.locator("#reader-title")).to_have_text(IMPORTED_TITLE)
    page.locator("#reader-close").click()
    row_for(page, other_title).locator(".paper-link").dblclick()
    expect(page.locator("#reader-title")).to_have_text(other_title)
    expect_browser_clipboard(page, page.locator("#reader-citation").click, second_citation)

    page.get_by_role("tab", name=IMPORTED_TITLE, exact=True).click()
    expect(page.locator("#reader-title")).to_have_text(IMPORTED_TITLE)
    selected_row = page.locator("#article-list tbody tr").filter(has_text=other_title)
    expect(selected_row).to_have_attribute("aria-selected", "true")
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Alt+Y"), first_citation)

    page.get_by_role("tab", name=other_title, exact=True).click()
    expect(page.locator("#reader-title")).to_have_text(other_title)
    page.locator("#reader-details").get_by_label("Title", exact=True).focus()
    page.keyboard.press("Control+Alt+Y")
    assert page.evaluate("navigator.clipboard.readText()") == first_citation

    page.locator("#reader-scroll").focus()
    line = page.locator("#paper-page .textLayer span").filter(has_text=other_text)
    line.evaluate("""line => {
      const range = document.createRange();
      range.selectNodeContents(line);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
    }""")
    page.keyboard.press("Control+Alt+Y")
    assert page.evaluate("window.getSelection().toString()") == other_text
    assert page.evaluate("navigator.clipboard.readText()") == first_citation
    page.evaluate("window.getSelection().removeAllRanges()")
    expect_browser_clipboard(page, lambda: page.keyboard.press("Control+Alt+Y"), second_citation)
    page.get_by_role("tab", name=IMPORTED_TITLE, exact=True).click()
    expect(selected_row).to_have_attribute("aria-selected", "true")
    expect_browser_clipboard(page, lambda: copy_as(page, "#reader-copy-as", "LaTeX citation command"), fr"\cite{{{LATEX_KEY}}}")
    assert desktop_clipboard_sequence() == sequence
    print("The reader copied the active paper's formatted and LaTeX citations across two tabs and left text selection and input focus alone.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    parser.add_argument("--screenshot", type=Path, help="Write the synthetic desktop library view to this PNG path")
    parser.add_argument("--clipboard", action="store_true", help="Test the Clipboard API in a headless Chromium browser")
    args = parser.parse_args()
    captured = []

    def disposable_app(root, **settings):
        app = create_app(root, **settings)
        captured.append(app.state.library)
        return app

    with TemporaryDirectory(prefix="elementley-literature-browser-") as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        source = root / "reader-fixture.pdf"
        supplement = root / "methods.pdf"
        write_text_pdf(source, IMPORTED_TITLE, [[(1000, SEARCHABLE)]])
        write_text_pdf(supplement, "Supplementary methods fixture", [[(1000, SUPPLEMENT_TEXT)]])
        with patch("verify_pdf_reader_browser.create_app", side_effect=disposable_app), isolated_app(root / "library") as (url, client):
            seed_records(captured[0].store)
            article = import_with_supplement(client, source, supplement)
            browser = playwright.chromium.launch(
                channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
            )
            try:
                with isolated_page(browser, url) as page:
                    check_order(page)
                    check_state_and_reader(page)
                    check_details_and_collections(page, client, article)
                    if args.clipboard:
                        check_clipboard(page, client, url, article)
                        check_library_latex_citation(page, client, article)
                    if args.screenshot:
                        page.screenshot(path=args.screenshot)
                    check_narrow_layout(page)
                    page.set_viewport_size({"width": 1440, "height": 890})
                    check_density(page)
                    if args.clipboard:
                        check_reader_clipboard(page, client, article, root / "reader-citation.pdf")
                browser_name = args.browser_executable.name if args.browser_executable else args.channel
                print(f"{browser_name} {browser.version} passed literature, nested collections, Details editing, supplements, keyboard, and reader checks.")
            finally:
                browser.close()


if __name__ == "__main__":
    main()

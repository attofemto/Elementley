"""Verify BibTeX metadata import in a disposable browser library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app


COLLECTION = "BibTeX import fixtures"
TITLE = "Synthesis with García and Müller"
CITATION_KEY = "GarcIAStudy2024"
EXISTING_TITLE = "Existing reference with the reserved key"
COLLISION_TITLE = "Different reference reusing the reserved key"
RESERVED_KEY = "ReservedKey2020"
TRASH_TITLE = "Archived reference in Trash"
TRASH_KEY = "TrashedKey2021"
BIBTEX = """\
@article{GarcIAStudy2024,
  author = {García, Ana and Müller, Béla},
  title = {Synthesis with García and Müller},
  journal = {Synthetic Research},
  year = {2024},
}
@article{ReservedKey2020,
  author = {Other, Researcher},
  title = {Different reference reusing the reserved key},
  year = {2020},
}
@book{TrashedKey2021,
  author = {Quinn, Mara},
  title = {Archived reference in Trash},
  year = {2021},
}
"""


def open_import(page):
    page.get_by_role("button", name="Add reference", exact=True).click()
    manual = page.get_by_role("dialog", name="Add reference", exact=True)
    expect(manual.get_by_label("Title", exact=True)).to_be_visible()
    manual.get_by_role("button", name="Import BibTeX", exact=True).click()
    return page.get_by_role("dialog", name="Import BibTeX", exact=True)


def preview(dialog, source):
    dialog.get_by_label("BibTeX file").set_input_files(source)
    dialog.get_by_role("button", name="Preview import", exact=True).click()
    expect(dialog.get_by_role("heading", name="Import preview")).to_be_visible()


def verify(root, channel, executable):
    source = root / "mendeley-export.bib"
    source.write_text(BIBTEX, encoding="utf-8")
    replacement = root / "replacement.bib"
    replacement.write_text("@article{Unchosen, title = {Unchosen reference}}", encoding="utf-8")
    invalid = root / "wrong-extension.txt"
    invalid.write_text(BIBTEX, encoding="utf-8")
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        collection = client.post(API + "/collections", json={"name": COLLECTION}).raise_for_status().json()
        before = client.post(API + "/articles", json={"metadata": {
            "title": EXISTING_TITLE, "citation_key": RESERVED_KEY, "authors": ["Owens, Ada"], "year": 2020,
        }}).raise_for_status().json()
        trashed = client.post(API + "/articles", json={"metadata": {
            "title": TRASH_TITLE, "citation_key": TRASH_KEY, "authors": ["Quinn, Mara"], "year": 2021,
        }}).raise_for_status().json()
        client.put(f"{API}/articles/{trashed['id']}/trash", json={
            "trashed": True, "expected_versions": trashed["field_versions"]["trashed"],
        }).raise_for_status()
        browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
        try:
            with isolated_page(browser, url) as page:
                page.get_by_role("button", name=COLLECTION, exact=True).click()
                expect(page.locator("#page-title")).to_have_text(COLLECTION)
                dialog = open_import(page)
                expect(dialog.get_by_text("Attach PDFs separately.", exact=False)).to_be_visible()
                expect(dialog.get_by_text(COLLECTION, exact=True)).to_be_visible()
                dialog.get_by_label("BibTeX file").set_input_files(invalid)
                dialog.get_by_role("button", name="Preview import", exact=True).click()
                expect(dialog.get_by_role("alert")).to_have_text("Choose a .bib file.")
                preview(dialog, source)
                offer = dialog.get_by_role("listitem").filter(has_text=TITLE)
                expect(offer).to_contain_text(CITATION_KEY)
                expect(offer).to_contain_text("García, Ana")
                expect(offer).to_contain_text("Müller, Béla")
                expect(offer).to_contain_text("Ready to import")
                collision = dialog.get_by_role("listitem").filter(has_text=COLLISION_TITLE)
                expect(collision).to_contain_text("Citation key in use. Review after import.")
                expect(dialog.get_by_role("listitem").filter(has_text=TRASH_TITLE)).to_contain_text("In Trash. Skipped.")
                assert len(client.get(API + "/library").raise_for_status().json()["articles"]) == 1

                dialog.get_by_label("BibTeX file").set_input_files(replacement)
                apply = dialog.get_by_role("button", name="Import references", exact=True)
                expect(apply).to_have_count(0)
                preview(dialog, source)
                apply.click()
                expect(dialog.get_by_role("heading", name="BibTeX import complete")).to_be_visible()
                expect(dialog.get_by_text("References added · 2", exact=True)).to_be_visible()
                expect(dialog.get_by_text("Added to collection · 2", exact=True)).to_be_visible()
                expect(dialog.get_by_text("Skipped · 1", exact=True)).to_be_visible()
                data = client.get(API + "/library", params={"collection": collection["id"]}).raise_for_status().json()
                filed = {article["title"]: article for article in data["articles"]}
                assert set(filed) == {TITLE, COLLISION_TITLE}
                added, collided = filed[TITLE], filed[COLLISION_TITLE]
                assert added["title"] == TITLE and added["citation_key"] == CITATION_KEY
                assert added["authors"] == ["García, Ana", "Müller, Béla"]
                assert added["collection_ids"] == [collection["id"]] and added["attachments"] == []
                assert collided["citation_key"] == collided["duplicate_citation_key"] == RESERVED_KEY
                assert collided["attachments"] == []
                export = root / "library" / "BibTeX" / "BibTeX-import-fixtures.bib"
                assert f"@article{{{CITATION_KEY}," in export.read_text(encoding="utf-8")

                preview(dialog, source)
                expect(offer).to_contain_text("Already in library")
                apply.click()
                expect(dialog.get_by_text("References added · 0", exact=True)).to_be_visible()
                expect(dialog.get_by_text("Already in library · 2", exact=True)).to_be_visible()
                expect(dialog.get_by_text("Skipped · 1", exact=True)).to_be_visible()
                dialog.get_by_role("button", name="Close dialog").click()
                expect(page.locator("#article-list").get_by_role("button", name=TITLE, exact=True)).to_be_visible()
                expect(page.locator("#article-list").get_by_role("img", name="Duplicate citation key")).to_be_visible()
                data = client.get(API + "/library").raise_for_status().json()["articles"]
                assert {article["id"] for article in data} == {before["id"], added["id"], collided["id"]}
                preserved = next(article for article in data if article["id"] == before["id"])
                assert preserved["title"] == EXISTING_TITLE and preserved["authors"] == before["authors"]
                assert preserved["citation_key"] == preserved["duplicate_citation_key"] == RESERVED_KEY
                assert preserved["collection_ids"] == []
                in_trash, = client.get(API + "/library", params={"trash": True}).raise_for_status().json()["articles"]
                assert in_trash["id"] == trashed["id"] and in_trash["collection_ids"] == []
                assert source.read_text(encoding="utf-8") == BIBTEX
                print(f"{executable.name if executable else channel} {browser.version} passed BibTeX preview, "
                      "metadata-only import, collection export, duplicate-key safety, and repeat without duplicates.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-bibtex-import-browser-") as directory:
        verify(Path(directory), args.channel, args.browser_executable)

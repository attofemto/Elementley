"""Verify manual reference creation and first-PDF attachment in a disposable browser library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


TITLE = "Manual reference browser fixture"
PDF_TEXT = "Independent text indexed from the separate PDF attachment."


def verify(root, channel, executable):
    source = root / "archive.pdf"
    write_text_pdf(source, "Title declared by the PDF", [[(1000, PDF_TEXT)]])
    supplement = root / "appendix.pdf"
    write_text_pdf(supplement, "Supplementary material", [[(1000, "A distinct appendix.")]])
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        collection = client.post(API + "/collections", json={"name": "Manual references"})
        collection_id = collection.raise_for_status().json()["id"]
        browser = playwright.chromium.launch(channel=None if executable else channel,
                                            executable_path=executable)
        try:
            with isolated_page(browser, url) as page:
                page.get_by_role("button", name="Manual references", exact=True).click()
                page.get_by_role("button", name="Add reference", exact=True).click()
                add = page.get_by_role("dialog", name="Add reference")
                add.get_by_label("Reference type").select_option("book")
                add.get_by_label("Title", exact=True).fill(TITLE)
                add.get_by_label("Authors", exact=True).fill("Rivera, Ada\nKlein, Mara")
                add.get_by_label("Year", exact=True).fill("2024")
                add.get_by_role("button", name="Save reference").click()
                expect(page.locator("#toast")).to_have_text("Reference added.")
                row = page.locator("#article-list").get_by_role("button", name=TITLE, exact=True)
                expect(row).to_be_visible()
                expect(page.locator("#toolbar-open")).to_be_disabled()
                article, = client.get(API + "/library").raise_for_status().json()["articles"]
                assert article["collection_ids"] == [collection_id]
                assert article["attachments"] == []
                entry = root / "library" / "BibTeX" / "Manual-references.bib"
                assert f"@book{{{article['citation_key']}," in entry.read_text(encoding="utf-8")

                page.get_by_role("button", name="Recently Added", exact=True).click()
                expect(row).to_be_visible()
                row.click()
                inspector = page.locator("#article-detail")
                inspector.get_by_role("button", name="Contents", exact=True).click()
                client.post(f"{API}/articles/{article['id']}/supplements", files={
                    "file": (supplement.name, supplement.read_bytes(), "application/pdf"),
                }).raise_for_status()
                inspector.get_by_role("button", name="Attach main PDF").click()
                attachment_form = page.get_by_role("dialog", name="Attach main PDF")
                attachment_form.get_by_label("Main PDF").set_input_files(supplement)
                attachment_form.get_by_role("button", name="Attach PDF").click()
                expect(attachment_form.get_by_role("alert")).to_contain_text("already attached as a supplementary file")
                attachment_form.get_by_label("Main PDF").set_input_files(source)
                attachment_form.get_by_role("button", name="Attach PDF").click()
                expect(page.locator("#toast")).to_have_text("Main PDF attached.")
                expect(inspector.get_by_role("button", name=source.name, exact=True)).to_be_visible()
                expect(inspector.get_by_role("button", name="Attach main PDF")).to_have_count(0)
                open_paper(page, TITLE)
                expect(page.locator("#paper-page")).to_contain_text(PDF_TEXT)
                updated = client.get(API + f"/articles/{article['id']}").raise_for_status().json()
                for field in ("added_at", "title", "authors", "citation_key", "collection_ids"):
                    assert updated[field] == article[field]
                attached, appendix = updated["attachments"]
                assert attached["role"] == "main" and appendix["role"] == "supplement"
                stored = client.get(API + f"/attachments/{attached['id']}/pdf")
                assert stored.raise_for_status().content == source.read_bytes()
                print(f"{executable.name if executable else channel} {browser.version} passed manual reference, "
                      "Recently Added, BibTeX, and later main-PDF attachment with metadata intact.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-manual-browser-") as directory:
        verify(Path(directory), args.channel, args.browser_executable)

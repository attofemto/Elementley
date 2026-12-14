"""Verify that an already-open Elementley tab copies current citation metadata."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


TITLE = "Citation freshness fixture"


def copy_expected(page, action, expected):
    count = page.evaluate("window.citationCopies.length")
    action()
    page.wait_for_function("count => window.citationCopies.length > count", arg=count)
    actual = page.evaluate("window.citationCopies.at(-1)")
    assert actual == expected, (actual, expected)


def verify(browser, root):
    source = root / "citation.pdf"
    write_text_pdf(source, TITLE, [[(1000, "Text for a single-paper citation fixture.")]])
    with isolated_app(root / "library") as (url, client):
        paper = import_paper(client, source)["id"]
        article = f"{API}/articles/{paper}"
        client.patch(article, json={"year": 2025}).raise_for_status()

        def formatted(year):
            text = client.get(f"{article}/citation").raise_for_status().json()["text"]
            assert f"({year})" in text, text
            return text

        with isolated_page(browser, url) as viewer, isolated_page(browser, url) as editor:
            viewer.evaluate("""() => {
              window.citationCopies = [];
              Object.defineProperty(navigator, 'clipboard', {value: {
                writeText: async text => { window.citationCopies.push(text); },
              }});
              document.execCommand = () => { throw new Error('Native clipboard fallback is disabled'); };
            }""")
            for page in (viewer, editor):
                page.get_by_role("button", name=TITLE, exact=True).click()
            details = editor.locator("#article-detail .inspector-form")

            def edit_year(year):
                details.get_by_label("Year").fill(str(year))
                with editor.expect_response(lambda response: response.url.endswith(article) and
                                            response.request.method == "PATCH") as saved:
                    details.get_by_role("button", name="Save details").click()
                assert saved.value.ok
                expect(details.get_by_label("Year")).to_have_value(str(year))

            toolbar_copy = viewer.locator("#toolbar-citation")
            copy_expected(viewer, toolbar_copy.click, formatted(2025))
            edit_year(2026)
            copy_expected(viewer, lambda: viewer.keyboard.press("Control+Shift+Y"), formatted(2026))

            open_paper(viewer, TITLE)
            reader_copy = viewer.locator("#reader-citation")
            copy_expected(viewer, reader_copy.click, formatted(2026))
            edit_year(2027)
            copy_expected(viewer, reader_copy.click, formatted(2027))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-citation-refresh-") as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify(browser, Path(temporary))
            print(f"Chromium {browser.version} copied current citations after second-tab edits in the library and reader.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

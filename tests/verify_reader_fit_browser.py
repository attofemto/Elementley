"""Verify responsive PDF fit and its saved mode in a disposable browser library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from pypdf import PdfWriter

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf


TITLE = "Responsive fit browser fixture"
PORTRAIT = "Portrait orientation calibration"
LANDSCAPE = "Rotated orientation calibration"
SUPPLEMENT = "appendix-fit.pdf"
MODE = "#reader-zoom-mode"
PERCENT = "#reader-zoom"

FIT_GEOMETRY = """({ axis, landscape }) => {
    const scroll = document.getElementById('reader-scroll');
    const canvas = document.querySelector('#paper-page canvas');
    if (!canvas || !canvas.offsetWidth) return false;
    const { width, height } = canvas.getBoundingClientRect();
    const style = getComputedStyle(scroll);
    const number = (name) => parseFloat(style[name]);
    const availableWidth = scroll.clientWidth - number('paddingLeft') - number('paddingRight');
    const availableHeight = scroll.clientHeight - number('paddingTop') - number('paddingBottom');
    const fillError = axis === 'width' ? width - availableWidth : height - availableHeight;
    if ((width > height) !== landscape || Math.abs(fillError) > 2) return false;
    const percent = parseFloat(document.getElementById('reader-zoom').textContent);
    const actualPercent = width / (landscape ? 1060 : 450) * 100;
    if (!Number.isFinite(percent) || Math.abs(percent - actualPercent) > 0.51) return false;
    return { width, height, availableWidth, availableHeight, top: scroll.scrollTop };
}"""


def fitting(page, axis, *, landscape=False, whole_page=False):
    result = page.wait_for_function(FIT_GEOMETRY, arg={"axis": axis, "landscape": landscape}).json_value()
    if whole_page:
        assert result["width"] <= result["availableWidth"] + 2, result
        assert result["height"] <= result["availableHeight"] + 2, result
    return result


def select_mode(page, mode):
    page.locator(MODE).select_option(mode)
    expect(page.locator(MODE)).to_have_value(mode)


def save_mode(page, attachment, mode):
    def saved(response):
        return (response.url.endswith(f"/attachments/{attachment}/reading-position") and
                response.request.method == "PUT" and response.request.post_data_json["zoom_mode"] == mode)

    with page.expect_response(saved) as update:
        select_mode(page, mode)
    assert update.value.status == 204


def exercise_fit(root, browser, main, supplement):
    with isolated_app(root) as (url, client):
        ids = import_paper(client, main)
        article, attachment = ids["id"], ids["attachment"]
        appendix = client.post(f"{API}/articles/{article}/supplements",
                               files={"file": (SUPPLEMENT, supplement.read_bytes(), "application/pdf")})
        appendix_id = appendix.raise_for_status().json()["id"]
        with isolated_page(browser, url) as page:
            page.set_viewport_size({"width": 1140, "height": 780})
            open_paper(page, TITLE)
            expect(page.locator(MODE)).to_have_value("fixed")
            expect(page.locator(PERCENT)).to_have_text("100%")

            select_mode(page, "fit-width")
            initial = fitting(page, "width")
            scroll = page.locator("#reader-scroll")
            position = scroll.evaluate("element => { element.scrollTop = 320; return element.scrollTop; }")
            assert position == 320
            page.set_viewport_size({"width": 940, "height": 780})
            resized = fitting(page, "width")
            assert resized["width"] < initial["width"] - 100, (initial, resized)
            assert abs(resized["top"] / resized["height"] - position / initial["height"]) < 0.035, resized
            expect(page.locator("#reader-page")).to_have_value("1")

            prior_zoom = page.locator(PERCENT).inner_text()
            page.get_by_role("button", name="Next page").click()
            expect_page(page, 2, LANDSCAPE)
            rotated = fitting(page, "width", landscape=True)
            assert rotated["width"] / rotated["height"] > 2
            assert page.locator(PERCENT).inner_text() != prior_zoom

            select_mode(page, "fit-page")
            fitting(page, "width", landscape=True, whole_page=True)
            page.get_by_role("button", name="Previous page").click()
            expect_page(page, 1, PORTRAIT)
            before_shorter_viewport = fitting(page, "height", whole_page=True)
            page.set_viewport_size({"width": 940, "height": 575})
            shorter = fitting(page, "height", whole_page=True)
            assert shorter["height"] < before_shorter_viewport["height"] - 100

            fitted_zoom = page.locator(PERCENT).inner_text()
            page.get_by_role("button", name="Zoom in").click()
            expect(page.locator(MODE)).to_have_value("fixed")
            expect(page.locator(PERCENT)).not_to_have_text(fitted_zoom)
            save_mode(page, attachment, "fit-page")
            fitting(page, "height", whole_page=True)

        return article, attachment, appendix_id


def exercise_resume(root, browser, article, attachment, appendix, replacement):
    with isolated_app(root, expect_empty=False) as (url, client), isolated_page(browser, url) as page:
        page.set_viewport_size({"width": 1130, "height": 865})
        open_paper(page, TITLE)
        expect(page.locator(MODE)).to_have_value("fit-page")
        expect_page(page, 1, PORTRAIT)
        fitting(page, "height", whole_page=True)
        page.locator("#reader-close").click()

        page.get_by_role("button", name=TITLE, exact=True).click()
        inspector = page.locator("#article-detail")
        inspector.get_by_role("button", name="Contents", exact=True).click()
        inspector.get_by_role("button", name=SUPPLEMENT, exact=True).click()
        expect(page.locator("#reader-title")).to_have_text(SUPPLEMENT)
        expect(page.locator("#paper-page canvas")).to_be_visible()
        expect(page.locator(MODE)).to_have_value("fixed")
        expect(page.locator(PERCENT)).to_have_text("100%")
        save_mode(page, appendix, "fit-width")
        fitting(page, "width")
        page.locator("#reader-close").click()
        page.get_by_role("button", name=f"Close {TITLE}", exact=True).click()

        current = client.get(f"{API}/attachments/{attachment}/annotations").raise_for_status().json()
        assert current["reading_position"]["zoom_mode"] == "fit-page"
        client.post(f"{API}/attachments/{attachment}/replace", data={"expected_base": current["base"]},
                    files={"file": (replacement.name, replacement.read_bytes(), "application/pdf")}).raise_for_status()
        open_paper(page, TITLE)
        expect_page(page, 1, "Replacement revision calibration")
        expect(page.locator(MODE)).to_have_value("fixed")
        expect(page.locator(PERCENT)).to_have_text("100%")
        saved = client.get(f"{API}/attachments/{appendix}/annotations").raise_for_status().json()
        assert saved["reading_position"]["zoom_mode"] == "fit-width"


def verify(root, channel, executable):
    draft, main, supplement, replacement = (root / name for name in ("draft.pdf", "fit.pdf", SUPPLEMENT, "replace.pdf"))
    write_text_pdf(draft, TITLE, [[(1000, PORTRAIT)], [(1000, LANDSCAPE)]])
    writer = PdfWriter(clone_from=draft)
    writer.pages[1].rotate(90)
    writer.write(main)
    write_text_pdf(supplement, "Separate fit mode", [[(1000, "Supplement calibration")]])
    write_text_pdf(replacement, "Replacement fit mode", [[(1000, "Replacement revision calibration")]])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
        try:
            ids = exercise_fit(root / "library", browser, main, supplement)
            exercise_resume(root / "library", browser, *ids, replacement)
            print(f"{executable.name if executable else channel} {browser.version} passed Fit width, Fit page, "
                  "viewport resizing and scroll anchoring, rotated page sizing, manual zoom, restart, and revision isolation.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    arguments = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-fit-") as directory:
        verify(Path(directory), arguments.channel, arguments.browser_executable)

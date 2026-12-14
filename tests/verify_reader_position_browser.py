"""Verify PDF viewing defaults and durable resume across a backend restart."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


TITLE = "Reader position browser fixture"
SUPPLEMENT = "appendix-resume.pdf"
SNIPPET = "Calibration beacon for the explicit page jump"


def page_number(page, number, expected):
    pager = page.locator("#reader-page")
    pager.fill(str(number))
    pager.press("Enter")
    expect(page.locator("#paper-page")).to_contain_text(expected)


def position(page):
    return page.locator("#reader-scroll").evaluate("element => [element.scrollLeft, element.scrollTop]")


def zoom(page, clicks, expected):
    for _ in range(clicks):
        page.get_by_role("button", name="Zoom in").click()
    expect(page.locator("#reader-zoom")).to_have_text(expected)


def save_offset(page, attachment, number, left, top):
    def saved(response):
        return (response.url.endswith(f"/attachments/{attachment}/reading-position") and response.request.method == "PUT"
                and response.request.post_data_json["page"] == number - 1
                and response.request.post_data_json["top"] == top
                and response.request.post_data_json["left"] == left)

    with page.expect_response(saved) as update:
        page.locator("#reader-scroll").evaluate(
            "(element, point) => { element.scrollLeft = point[0]; element.scrollTop = point[1]; }", [left, top],
        )
    assert update.value.status == 204
    assert position(page) == [left, top]


def open_supplement(page):
    page.get_by_role("button", name=TITLE, exact=True).click()
    inspector = page.locator("#article-detail")
    inspector.get_by_role("button", name="Contents", exact=True).click()
    inspector.get_by_role("button", name=SUPPLEMENT, exact=True).click()
    expect(page.locator("#reader-title")).to_have_text(SUPPLEMENT)


def exercise_initial_session(root, browser, main, supplement):
    with isolated_app(root) as (url, client):
        ids = import_paper(client, main)
        article, attachment = ids["id"], ids["attachment"]
        added = client.post(f"{API}/articles/{article}/supplements",
                            files={"file": (SUPPLEMENT, supplement.read_bytes(), "application/pdf")})
        appendix = added.raise_for_status().json()["id"]
        with isolated_page(browser, url) as page:
            page.set_viewport_size({"width": 980, "height": 790})
            open_paper(page, TITLE)
            page_number(page, 8, "Reader fixture page 8")
            zoom(page, 6, "190%")
            save_offset(page, attachment, 8, 75, 320)
            page.locator("#reader-close").click()

            open_supplement(page)
            page_number(page, 3, "Supplement fixture page 3")
            zoom(page, 1, "115%")
            save_offset(page, appendix, 3, 0, 170)
            saved = client.get(f"{API}/articles/{article}").raise_for_status().json()
            assert saved["read"] is False
            return article, attachment, appendix, saved["last_read_at"]


def exercise_reopened_session(root, browser, article, attachment, appendix, previously_opened, replacement):
    with isolated_app(root, expect_empty=False) as (url, client):
        client.patch(API + "/settings", json={"auto_mark_read": True, "pdf_default_zoom_percent": "140"}).raise_for_status()
        with isolated_page(browser, url) as page:
            page.set_viewport_size({"width": 980, "height": 790})
            page.clock.install()
            reads = []
            page.on("request", lambda request: reads.append(request) if
                    request.method == "PATCH" and request.url.endswith(f"/articles/{article}") else None)
            with page.expect_response(lambda response: response.url.endswith(f"/attachments/{attachment}/opened")):
                open_paper(page, TITLE)
            expect(page.locator("#paper-page")).to_contain_text("Reader fixture page 8")
            expect(page.locator("#reader-page")).to_have_value("8")
            expect(page.locator("#reader-zoom")).to_have_text("190%")
            assert position(page) == [75, 320]
            assert page.locator("#reader-back").is_disabled()
            page.clock.run_for(31_000)
            assert not reads
            reopened = client.get(f"{API}/articles/{article}").raise_for_status().json()
            assert reopened["read"] is False and reopened["last_read_at"] > previously_opened

            page.locator("#reader-scroll").hover()
            with page.expect_response(lambda response: response.request.method == "PATCH" and
                                      response.url.endswith(f"/articles/{article}")) as marked:
                page.mouse.wheel(0, 80)
                page.clock.run_for(31_000)
            assert marked.value.ok and client.get(f"{API}/articles/{article}").json()["read"] is True
            page.locator("#reader-close").click()

            open_supplement(page)
            expect(page.locator("#paper-page")).to_contain_text("Supplement fixture page 3")
            expect(page.locator("#reader-page")).to_have_value("3")
            expect(page.locator("#reader-zoom")).to_have_text("115%")
            assert position(page) == [0, 170]
            page.locator("#reader-close").click()
            page.get_by_role("button", name=f"Close {TITLE}", exact=True).click()

            search = page.locator("#search")
            search.fill("calibration beacon")
            search.press("Enter")
            inspector = page.locator("#article-detail")
            inspector.get_by_role("button", name="Contents", exact=True).click()
            inspector.get_by_role("button", name=f"Page 2 · {SNIPPET}", exact=True).click()
            expect(page.locator("#paper-page")).to_contain_text(SNIPPET)
            expect(page.locator("#reader-page")).to_have_value("2")
            expect(page.locator("#reader-zoom")).to_have_text("190%")

            page.locator("#reader-close").click()
            page.get_by_role("button", name=f"Close {TITLE}", exact=True).click()
            current = client.get(f"{API}/attachments/{attachment}/annotations").raise_for_status().json()
            client.post(f"{API}/attachments/{attachment}/replace", data={"expected_base": current["base"]},
                        files={"file": (replacement.name, replacement.read_bytes(), "application/pdf")}).raise_for_status()
            search.clear()
            search.press("Enter")
            open_paper(page, TITLE)
            expect(page.locator("#paper-page")).to_contain_text("Replacement first page")
            expect(page.locator("#reader-page")).to_have_value("1")
            expect(page.locator("#reader-zoom")).to_have_text("140%")
            assert position(page) == [0, 0]
            assert client.get(f"{API}/attachments/{appendix}/annotations").json()["reading_position"]["page"] == 2


def open_with_default_layout(page, title, layout):
    page.locator('[data-view="library"]').click()
    page.get_by_role("button", name=title, exact=True).click()
    page.locator("#toolbar-open").click()
    expect(page.locator("#reader-title")).to_have_text(title)
    expect(page.locator("#reader-scroll")).to_have_attribute("data-reader-layout", layout)
    expect(page.locator('.reader-layout-page[data-page-number="1"] canvas')).to_be_visible(timeout=15_000)


def exercise_configured_defaults(root, browser):
    continuous = root / "continuous-default.pdf"
    spread = root / "spread-default.pdf"
    continuous_title = "Continuous default PDF"
    spread_title = "Side-by-side default PDF"
    write_text_pdf(continuous, continuous_title, [[(1000, "Continuous first page")]])
    write_text_pdf(spread, spread_title, [[(1000, "Spread first page")], [(1000, "Spread second page")]])
    with isolated_app(root / "library", expect_empty=False) as (url, client):
        for source in (continuous, spread):
            import_paper(client, source)
        with isolated_page(browser, url) as page:
            settings = page.get_by_role("button", name="Settings", exact=True)
            layout = page.get_by_role("combobox", name="Default page layout", exact=True)
            mode = page.get_by_role("combobox", name="Default zoom", exact=True)
            fixed_zoom = page.get_by_label("Fixed zoom (%)", exact=True)
            save = page.get_by_role("button", name="Save settings", exact=True)

            settings.click()
            layout.select_option("continuous")
            mode.select_option("fixed")
            fixed_zoom.fill("145")
            save.click()
            expect(page.locator("#toast")).to_have_text("Settings saved.")
            page.reload(wait_until="domcontentloaded")
            expect(layout).to_have_value("continuous")
            expect(mode).to_have_value("fixed")
            expect(fixed_zoom).to_have_value("145")
            open_with_default_layout(page, continuous_title, "continuous")
            expect(page.get_by_label("PDF zoom mode", exact=True)).to_have_value("fixed")
            expect(page.locator("#reader-zoom")).to_have_text("145%")
            page.locator("#reader-close").click()

            settings.click()
            layout.select_option("two-page")
            mode.select_option("fit-width")
            expect(fixed_zoom).to_be_hidden()
            expect(fixed_zoom).to_be_disabled()
            save.click()
            expect(page.locator("#toast")).to_have_text("Settings saved.")
            open_with_default_layout(page, spread_title, "two-page")
            expect(page.get_by_label("PDF zoom mode", exact=True)).to_have_value("fit-width")
            expect(page.locator('.reader-layout-page[data-page-number="2"] canvas')).to_be_visible(timeout=15_000)


def verify(root, channel, executable):
    main = root / "reader.pdf"
    supplement = root / SUPPLEMENT
    replacement = root / "replacement.pdf"
    write_text_pdf(main, TITLE, [[(1000, SNIPPET if number == 2 else f"Reader fixture page {number}")]
                                 for number in range(1, 11)])
    write_text_pdf(supplement, "Separate supplementary resume", [[(1000, f"Supplement fixture page {number}")]
                                                                 for number in range(1, 6)])
    write_text_pdf(replacement, "Replacement revision", [[(1000, "Replacement first page")]])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=None if executable else channel,
                                             executable_path=executable)
        try:
            ids = exercise_initial_session(root / "library", browser, main, supplement)
            exercise_reopened_session(root / "library", browser, *ids, replacement)
            exercise_configured_defaults(root, browser)
            print(f"{executable.name if executable else channel} {browser.version} passed PDF viewing defaults, durable page, scroll, and zoom, "
                  "per-attachment/revision isolation, explicit page jumps, and automatic Read gating.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-position-") as directory:
        verify(Path(directory), args.channel, args.browser_executable)

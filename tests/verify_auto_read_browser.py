"""Verify opt-in reading status using separate PDF tabs and a disposable library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, write_text_pdf


API = "/api/v1"
TITLE_A = "Synthetic reading progress in the first paper"
TITLE_B = "Synthetic reading progress in the second paper"
OPTION = "Automatically mark papers as read"


def import_paper(root, client, title, filename):
    source = root / filename
    write_text_pdf(source, title, [[(1000, f"Synthetic reading fixture page {number} of 10")] for number in range(1, 11)])
    added = client.post(API + "/imports", files={"file": (source.name, source.read_bytes(), "application/pdf")})
    return f"{API}/articles/{added.raise_for_status().json()['id']}"


def read_article(client, article):
    return client.get(article).raise_for_status().json()


def set_manual_read(client, article, value):
    data = read_article(client, article)
    response = client.patch(article, json={"read": value, "expected_versions": {"read": data["field_versions"].get("read", [])}})
    assert response.raise_for_status().json()["read"] is value


def open_paper(page, title):
    page.get_by_role("button", name=title, exact=True).dblclick()
    expect(page.locator("#reader-title")).to_have_text(title)


def view_page(page, number):
    controls = page.locator("#reader-page")
    controls.fill(str(number))
    controls.press("Enter")
    expect(page.locator("#paper-page")).to_contain_text(f"Synthetic reading fixture page {number} of 10")


def choose_preference(page, enabled):
    page.locator("[data-view=settings]").click()
    option = page.get_by_label(OPTION)
    if enabled:
        expect(option).not_to_be_checked()
    option.set_checked(enabled)
    page.get_by_role("button", name="Save settings").click()
    expect(page.locator("#toast")).to_have_text("Settings saved.")
    expect(option).to_be_checked(checked=enabled)
    page.locator("[data-view=library]").click()


def check_progress(page, client, first, second):
    assert client.get(API + "/settings").raise_for_status().json()["auto_mark_read"] is False
    page.clock.install()
    updates = []

    def observe(request):
        if request.method == "PATCH" and "/articles/" in request.url:
            updates.append(request)

    page.on("request", observe)
    open_paper(page, TITLE_A)
    view_page(page, 10)
    page.clock.run_for(61_000)
    assert not updates and read_article(client, first)["read"] is False

    page.locator("#reader-close").click()
    choose_preference(page, True)
    assert client.get(API + "/settings").raise_for_status().json()["auto_mark_read"] is True
    open_paper(page, TITLE_A)
    view_page(page, 6)
    page.locator("#reader-scroll").evaluate("view => view.scrollTop = view.scrollHeight")
    page.clock.run_for(31_000)
    assert not updates and read_article(client, first)["read"] is False

    view_page(page, 7)
    page.locator("#reader-close").click()
    open_paper(page, TITLE_B)
    page.clock.run_for(31_000)
    assert not updates
    assert read_article(client, first)["read"] is read_article(client, second)["read"] is False

    page.get_by_role("tab", name=TITLE_A, exact=True).click()
    expect(page.locator("#paper-page")).to_contain_text("Synthetic reading fixture page 7 of 10")
    page.clock.run_for(29_000)
    assert not updates
    with page.expect_response(lambda response: response.url.endswith(first) and response.request.method == "PATCH") as marked:
        page.clock.run_for(2_000)
    assert marked.value.ok
    assert marked.value.request.post_data_json == {"read": True, "expected_versions": {"read": []}}
    assert read_article(client, first)["read"] is True
    page.clock.run_for(61_000)
    assert len(updates) == 1

    page.get_by_role("tab", name=TITLE_B, exact=True).click()
    view_page(page, 8)
    # A user in another client sets Read and then explicitly restores Unread.
    set_manual_read(client, second, True)
    set_manual_read(client, second, False)
    versions = read_article(client, second)["field_versions"]["read"]
    with page.expect_response(lambda response: response.url.endswith(second) and response.request.method == "PATCH") as stale:
        page.clock.run_for(31_000)
    assert stale.value.status == 409
    assert stale.value.request.post_data_json == {"read": True, "expected_versions": {"read": []}}
    saved = read_article(client, second)
    assert saved["read"] is False and saved["field_versions"]["read"] == versions
    page.clock.run_for(61_000)
    assert len(updates) == 2

    page.get_by_role("button", name=f"Close {TITLE_B}", exact=True).click()
    page.locator("#reader-close").click()
    choose_preference(page, False)
    open_paper(page, TITLE_B)
    view_page(page, 10)
    page.clock.run_for(31_000)
    assert len(updates) == 2 and read_article(client, second)["read"] is False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-automatic-read-") as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        with isolated_app(root / "library") as (url, client):
            first = import_paper(root, client, TITLE_A, "reading-progress-a.pdf")
            second = import_paper(root, client, TITLE_B, "reading-progress-b.pdf")
            browser = playwright.chromium.launch(
                channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
            )
            try:
                with isolated_page(browser, url) as page:
                    check_progress(page, client, first, second)
                name = args.browser_executable.name if args.browser_executable else args.channel
                print(f"{name} {browser.version} passed opt-in reading progress, timing, tab isolation, and stale manual-read protection.")
            finally:
                browser.close()


if __name__ == "__main__":
    main()

"""Verify live PDF refresh and stale draft safety against two isolated library homes."""

import argparse
from collections import Counter
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader

from test_pdf_revisions import replace_pdf
from test_sync import DavFolder
from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf


TITLE = "Synchronized PDF reader fixture"
ORIGINAL = "Original measurements on page two."
REPLACEMENT = "Replacement measurements on page two."
OFFLINE_NOTE = "Offline note on the agreed PDF"
LATER_NOTE = "Later note on the selected PDF"
REUSED_TITLE = "Retained two-page PDF fixture"
OTHER_TITLE = "Other open PDF fixture"
REUSED_PAGE = "The retained second page carries the reading position."
OTHER_PAGE = "A different PDF is active."
INACTIVE_NOTE = "Synchronized note while another PDF was active"


def sync(*devices):
    for client in devices:
        assert client.post(f"{API}/sync").raise_for_status().json()["status"] == "ok"


def add_note(client, attachment, text):
    url = f"{API}/attachments/{attachment}/annotations"
    state = client.get(url).raise_for_status().json()
    return client.post(url, json={
        "type": "note", "page": 1, "rect": [56, 70, 76, 94], "text": text, "revision": state["revision"],
    }).raise_for_status().json()


def wait_for_status(page, expected_sync):
    for _ in range(2):
        with page.expect_response(lambda response: response.url.endswith(f"{API}/status"), timeout=12000) as received:
            pass
        if received.value.json()["last_sync"] == expected_sync:
            return
    raise AssertionError("The open reader did not receive the completed sync status")


def verify_tab_reuse(browser, root, url, left, right):
    primary = root / "retained-reader.pdf"
    other = root / "other-open-reader.pdf"
    write_text_pdf(primary, REUSED_TITLE, [[(1000, "Retained first page.")], [(990, REUSED_PAGE)]])
    write_text_pdf(other, OTHER_TITLE, [[(1000, OTHER_PAGE)]])
    first = import_paper(left, primary)["attachment"]
    second = import_paper(left, other)["attachment"]
    annotation = f"{API}/attachments/{first}/annotations"
    pdf = f"{API}/attachments/{first}/pdf"
    paths = {annotation, pdf, f"{API}/attachments/{second}/annotations", f"{API}/attachments/{second}/pdf"}
    sync(left, right)

    with isolated_page(browser, url) as page:
        requests = Counter()

        def count_requests(request):
            path = urlsplit(request.url).path
            if request.method == "GET" and path in paths:
                requests[path] += 1

        page.on("request", count_requests)
        open_paper(page, REUSED_TITLE)
        page.locator("#reader-next").click()
        expect_page(page, 2, REUSED_PAGE)
        scroll = page.locator("#reader-scroll")
        scroll.evaluate("element => element.scrollTop = 137")
        page.get_by_role("tab", name="My Library", exact=True).click()
        open_paper(page, OTHER_TITLE)
        expect_page(page, 1, OTHER_PAGE)
        assert all(requests[path] > 0 for path in paths), requests

        for expected_title, expected_page, text, attachment_id in (
            (REUSED_TITLE, 2, REUSED_PAGE, first), (OTHER_TITLE, 1, OTHER_PAGE, second), (REUSED_TITLE, 2, REUSED_PAGE, first),
        ):
            checked, previous = f"{API}/attachments/{attachment_id}/annotations", requests.copy()
            page.get_by_role("tab", name=expected_title, exact=True).click()
            expect_page(page, expected_page, text)
            previous[checked] += 1
            assert requests == previous, (expected_title, requests, previous)
        assert scroll.evaluate("element => element.scrollTop") == 137

        # Settle the opening history before observing a transport pass with no changes.
        sync(left)
        settled = left.get(f"{API}/status").raise_for_status().json()
        wait_for_status(page, settled["last_sync"])
        expect(page.locator("#sync-button")).to_have_attribute("title", settled["last_sync"])
        previous = requests.copy()
        # Playwright emulates focus in each page unless Chromium is told to use the active tab.
        page.context.new_cdp_session(page).send("Emulation.setFocusEmulationEnabled", {"enabled": False})
        with page.expect_popup() as opened:
            page.evaluate("window.open('about:blank', '_blank')")
        browser_tab = opened.value
        page.context.new_cdp_session(browser_tab).send("Emulation.setFocusEmulationEnabled", {"enabled": False})
        browser_tab.bring_to_front()
        page.wait_for_function("!document.hasFocus()")
        page.bring_to_front()
        page.wait_for_function("document.hasFocus()")
        browser_tab.close()
        no_op = left.post(f"{API}/sync").raise_for_status().json()
        assert no_op["status"] == "ok" and no_op["uploaded"] == no_op["downloaded"] == 0, no_op
        settled_again = left.get(f"{API}/status").raise_for_status().json()
        assert settled_again["pdf_revision"] == settled["pdf_revision"]
        wait_for_status(page, settled_again["last_sync"])
        expect(page.locator("#sync-button")).to_have_attribute("title", settled_again["last_sync"])
        expect_page(page, 2, REUSED_PAGE)
        assert scroll.evaluate("element => element.scrollTop") == 137
        assert requests == previous, (requests, previous)

        page.get_by_role("tab", name=OTHER_TITLE, exact=True).click()
        expect_page(page, 1, OTHER_PAGE)
        add_note(right, first, INACTIVE_NOTE)
        sync(right, left)
        updated = left.get(f"{API}/status").raise_for_status().json()
        assert updated["pdf_revision"] != settled_again["pdf_revision"]
        wait_for_status(page, updated["last_sync"])
        expect(page.locator("#sync-button")).to_have_attribute("title", updated["last_sync"])
        previous = requests.copy()
        page.get_by_role("tab", name=REUSED_TITLE, exact=True).click()
        expect_page(page, 2, REUSED_PAGE)
        page.locator('[data-reader-view="notes"]').click()
        expect(page.locator("#reader-notes")).to_contain_text(INACTIVE_NOTE)
        assert requests[annotation] > previous[annotation] and requests[pdf] > previous[pdf]
        assert scroll.evaluate("element => element.scrollTop") == 137


def verify(browser, root):
    original, replacement = root / "agreed.pdf", root / "replacement.pdf"
    write_text_pdf(original, TITLE, [[(1000, "Original first page.")], [(990, ORIGINAL)]])
    write_text_pdf(replacement, TITLE, [[(1000, "Replacement first page.")], [(990, REPLACEMENT)]])
    cloud = DavFolder()
    with (
        patch("paper_library.api.keyring.get_password", return_value="fixture-password"),
        patch("paper_library.api.synchronize", side_effect=lambda store, *_, **options: cloud.sync(store, **options)),
        isolated_app(root / "left") as (url, left), isolated_app(root / "right") as (_, right),
    ):
        for client in (left, right):
            client.patch(f"{API}/settings", json={
                "webdav_url": "https://dav.example.test/dav/library", "webdav_username": "fixture",
            }).raise_for_status()
        verify_tab_reuse(browser, root, url, left, right)
        paper = import_paper(left, original)
        attachment = paper["attachment"]
        document = f"{API}/attachments/{attachment}"
        original_base = left.get(f"{document}/annotations").raise_for_status().json()["base"]
        left.put(f"{document}/reading-position", json={
            "base": original_base, "observed_at": 1, "page": 1, "scale": 1, "top": 110, "left": 0,
        }).raise_for_status()
        sync(left, right)
        replacement_base = replace_pdf(left, attachment, original_base, replacement.read_bytes()).raise_for_status().json()["base"]
        add_note(right, attachment, OFFLINE_NOTE)

        with isolated_page(browser, url) as page:
            open_paper(page, TITLE)
            page.locator("#reader-next").click()
            expect_page(page, 2, REPLACEMENT)
            scroll = page.locator("#reader-scroll")
            note_button = page.locator("#reader-note")
            note_button.click()
            page.locator("#paper-page canvas").click(position={"x": 102, "y": 250})
            dialog = page.get_by_role("dialog")
            draft = dialog.get_by_role("textbox", name="Note")
            draft.fill("Unsaved note positioned on the replacement")
            revision = left.get(f"{document}/annotations").raise_for_status().json()["revision"]

            sync(left, right, left)
            status = left.get(f"{API}/status").raise_for_status().json()
            agreed_revision = left.get(f"{document}/annotations").raise_for_status().json()["revision"]
            wait_for_status(page, status["last_sync"])
            expect(dialog).to_be_visible()
            expect(draft).to_have_value("Unsaved note positioned on the replacement")
            expect_page(page, 2, REPLACEMENT)
            with page.expect_response(lambda response: response.request.method == "POST"
                                      and response.url.endswith(f"{document}/annotations")) as attempted:
                dialog.get_by_role("button", name="Save annotation", exact=True).click()
            response = attempted.value
            assert response.status == 400
            assert response.request.post_data_json["revision"] == revision
            expect(dialog.get_by_role("alert")).to_be_visible()
            expect(draft).to_have_value("Unsaved note positioned on the replacement")
            failures = []

            def interrupted_pdf(route):
                # The next status poll can retry after a stale PDF response.
                failures.append(route.request.url)
                route.fulfill(status=409, content_type="application/json", body='{"detail":"The PDF changed."}')

            page.route(f"{url}{document}/pdf?revision={agreed_revision}", interrupted_pdf, times=1)
            dialog.get_by_role("button", name="Cancel", exact=True).click()

            expect(page.locator("#paper-page")).to_contain_text(ORIGINAL, timeout=19000)
            expect_page(page, 2, ORIGINAL)
            assert len(failures) == 1
            expect(note_button).to_be_disabled()
            assert scroll.evaluate("element => element.scrollTop") == 110
            page.locator('[data-reader-view="notes"]').click()
            expect(page.locator("#reader-notes")).to_contain_text(OFFLINE_NOTE)
            pdf = PdfReader(BytesIO(left.get(f"{document}/pdf").raise_for_status().content))
            assert [item.get_object()["/Contents"] for item in pdf.pages[1].get("/Annots", [])] == [OFFLINE_NOTE]
            row, = status["conflicts"]
            assert {item["value"] for item in row["variants"]} == {original_base, replacement_base}
            left.post(f"{API}/conflicts/resolve", json={
                "entity": "attachment", "key": attachment, "field": "base", "value": original_base,
                "versions": sorted(item["commit"] for item in row["variants"]),
            }).raise_for_status()
            expect(note_button).to_be_enabled(timeout=15000)
            assert scroll.evaluate("element => element.scrollTop") == 110

            sync(left, right)
            scroll.evaluate("element => element.scrollTop = 155")
            page.locator("#paper-page .textLayer span").first.evaluate("""span => {
                const range = document.createRange();
                range.selectNodeContents(span);
                document.getSelection().removeAllRanges();
                document.getSelection().addRange(range);
            }""")
            expect(page.locator("#reader-highlight")).to_be_enabled()
            add_note(right, attachment, LATER_NOTE)
            sync(right, left)
            wait_for_status(page, left.get(f"{API}/status").raise_for_status().json()["last_sync"])
            assert page.evaluate("document.getSelection().toString()") == ORIGINAL
            assert LATER_NOTE not in page.locator("#reader-notes").inner_text()
            page.evaluate("document.getSelection().removeAllRanges()")
            expect(page.locator("#reader-notes")).to_contain_text(LATER_NOTE, timeout=15000)
            expect_page(page, 2, ORIGINAL)
            assert scroll.evaluate("element => element.scrollTop") == 155


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-sync-refresh-") as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify(browser, Path(temporary))
            print(f"Chromium {browser.version} reused unchanged PDF tabs and refreshed real sync changes, preserving drafts and scroll.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

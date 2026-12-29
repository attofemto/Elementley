"""Verify reversible Trash in a browser against disposable Elementley libraries."""

import argparse
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from test_pdf_revisions import pdf_note_text
from test_sync import DavFolder
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


API = "/api/v1"
TITLE = "Quartz lifecycle browser fixture"
BODY = "The optical fixture contains reversible trash evidence."
SUPPLEMENT = b"sample,counts\na,24\n"


@contextmanager
def isolated_page(browser, url):
    page = browser.new_page(viewport={"width": 1440, "height": 890})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
    try:
        page.goto(url, wait_until="domcontentloaded")
        yield page
        assert not errors, errors
    finally:
        page.close()


def import_paper(client, source, collection=None):
    response = client.post(API + "/imports", files={"file": (source.name, source.read_bytes(), "application/pdf")},
                           data={"collection_id": collection} if collection else None)
    return response.raise_for_status().json()


def paper_row(page):
    return page.locator("#article-list").get_by_role("button", name=TITLE, exact=True)


def confirm(page, action):
    page.get_by_role("dialog").get_by_role("button", name=action, exact=True).click()


def verify_trash_restore_and_collection_removal(browser, source, root):
    with isolated_app(root) as (url, client):
        parent = client.post(API + "/collections", json={"name": "Optics"}).raise_for_status().json()["id"]
        child = client.post(API + "/collections", json={"name": "Interferometry", "parent_id": parent})
        child = child.raise_for_status().json()["id"]
        imported = import_paper(client, source, child)
        paper, attachment = imported["id"], imported["attachment"]
        supplement = client.post(f"{API}/articles/{paper}/supplements", files={
            "file": ("values.csv", SUPPLEMENT, "text/csv"),
        }).raise_for_status().json()["id"]

        with isolated_page(browser, url) as page:
            row = paper_row(page)
            collections = page.locator("#collection-tree")
            draft = page.locator("#article-detail .inspector-form input[name=title]")
            remove = page.locator("#article-detail [data-remove-from-collection]")
            trash = page.locator("#toolbar-trash")
            expect(row).to_be_visible(timeout=15000)
            collections.get_by_role("button", name="Optics", exact=True).click()
            row.click()
            expect(remove).to_have_count(0)
            expect(draft).to_have_value(TITLE)
            draft.fill("Unsaved quartz title")
            expect(trash).to_have_text("Move to Trash")
            client.patch(f"{API}/articles/{paper}", json={"publisher": "Independent update"}).raise_for_status()
            with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith("/trash")) as attempted:
                trash.click()
                confirm(page, "Move to Trash")
            assert attempted.value.status == 409
            expect(page.locator("#toast")).to_contain_text("Trash status changed")
            expect(row).to_be_visible()
            expect(draft).to_have_value("Unsaved quartz title")
            trash.click()
            confirm(page, "Move to Trash")
            expect(row).to_have_count(0)

            page.locator("[data-view=trash]").click()
            row.click()
            expect(trash).to_have_text("Restore")
            expect(page.locator("#article-detail .inspector-metadata")).to_be_visible()
            expect(draft).to_have_count(0)
            detail = page.locator("#article-detail")
            detail.locator("[data-inspector=files]").click()
            expect(detail.get_by_role("link", name="Download values.csv", exact=True)).to_be_visible()
            expect(detail.locator("[data-add-supplements], [data-replace-attachment]")).to_have_count(0)
            page.locator("#toolbar-open").click()
            expect(page.locator("#paper-page")).to_contain_text(BODY, timeout=15000)
            expect(page.locator("#reader-area")).to_be_disabled()
            expect(page.locator("#reader-note")).to_be_disabled()
            expect(page.locator("#reader-find-toggle")).to_be_enabled()
            page.locator("#reader-close").click()
            row.click()
            trash.click()
            expect(row).to_have_count(0)

            collections.get_by_role("button", name="Interferometry", exact=True).click()
            row.click()
            detail.locator("[data-inspector=details]").click()
            expect(draft).to_have_value("Unsaved quartz title")
            remove.click()
            confirm(page, "Remove from collection")
            expect(row).to_have_count(0)
            page.locator("[data-view=library]").click()
            expect(row).to_be_visible()

        saved = client.get(f"{API}/articles/{paper}").raise_for_status().json()
        assert saved["title"] == TITLE and not saved["trashed"] and not saved["collection_ids"]
        assert saved["publisher"] == "Independent update"
        assert {file["id"] for file in saved["attachments"]} == {attachment, supplement}
        assert client.get(f"{API}/attachments/{attachment}/pdf").raise_for_status().content == source.read_bytes()
        assert client.get(f"{API}/attachments/{supplement}/download").raise_for_status().content == SUPPLEMENT


def prepare_offline_conflict(left, right, source):
    for client in (left, right):
        client.patch(API + "/settings", json={
            "webdav_url": "https://dav.example.test/dav/library", "webdav_username": "fixture",
        }).raise_for_status()
    imported = import_paper(left, source)
    article_url = f"{API}/articles/{imported['id']}"
    for client in (left, right):
        client.post(API + "/sync").raise_for_status()
    versions = left.get(article_url).raise_for_status().json()["field_versions"]["trashed"]
    left.put(article_url + "/trash", json={"trashed": True, "expected_versions": versions}).raise_for_status()
    annotation_url = f"{API}/attachments/{imported['attachment']}/annotations"
    revision = right.get(annotation_url).raise_for_status().json()["revision"]
    right.post(annotation_url, json={
        "type": "note", "page": 0, "rect": [45, 70, 65, 94], "text": "Offline note to keep", "revision": revision,
    }).raise_for_status()
    for client in (left, right, left):
        client.post(API + "/sync").raise_for_status()
    return imported


def verify_conflict_resolution_refreshes_other_tabs(browser, source, root):
    cloud = DavFolder()
    with (
        patch("paper_library.api.keyring.get_password", return_value="fixture-password"),
        patch("paper_library.api.synchronize", side_effect=lambda store, *_, **options: cloud.sync(store, **options)),
        isolated_app(root / "left") as (url, left), isolated_app(root / "right") as (_, right),
    ):
        paper = prepare_offline_conflict(left, right, source)
        article = f"{API}/articles/{paper['id']}"
        prior = left.get(API + "/status").raise_for_status().json()
        assert prior["trash_readonly_ids"] == [paper["id"]]
        assert left.get(article).raise_for_status().json()["trashed"] is False

        with (
            isolated_page(browser, url) as library, isolated_page(browser, url) as reader,
            isolated_page(browser, url) as resolver,
        ):
            expect(paper_row(library)).to_be_visible(timeout=15000)
            open_paper(reader, TITLE)
            expect(reader.locator("#reader-details")).to_contain_text("Resolve the Trash status")
            expect(reader.locator("#reader-area")).to_be_disabled()
            scroll = reader.locator("#reader-scroll")
            scroll.evaluate("element => element.scrollTop = 90")

            resolver.locator("[data-view=conflicts]").click()
            item = resolver.locator(".conflict-item").filter(has_text=TITLE)
            expect(item.get_by_role("button", name="Keep in Library", exact=True)).to_be_visible()
            item.get_by_role("button", name="Move to Trash", exact=True).click()
            confirm(resolver, "Move to Trash")
            expect(item).to_have_count(0)
            status = left.get(API + "/status").raise_for_status().json()
            assert status["last_sync"] == prior["last_sync"] and status["trash_readonly_ids"] == prior["trash_readonly_ids"]
            assert left.get(article).raise_for_status().json()["trashed"] is True

            expect(paper_row(library)).to_have_count(0, timeout=15000)
            expect(reader.locator("#reader-details")).to_contain_text("In Trash", timeout=15000)
            expect(reader.locator("#reader-area")).to_be_disabled()
            expect(reader.locator("#paper-page")).to_contain_text(BODY)
            assert scroll.evaluate("element => element.scrollTop") == 90
            pdf = left.get(f"{API}/attachments/{paper['attachment']}/pdf").raise_for_status().content
            assert pdf_note_text(pdf) == ["Offline note to keep"]

            resolver.locator("[data-view=trash]").click()
            paper_row(resolver).click()
            resolver.locator("#toolbar-trash").click()
            expect(paper_row(resolver)).to_have_count(0)
            expect(paper_row(library)).to_be_visible(timeout=15000)
            expect(reader.locator("#reader-area")).to_be_enabled(timeout=15000)
            assert scroll.evaluate("element => element.scrollTop") == 90


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-trash-browser-") as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        source = root / "Trash fixture.pdf"
        write_text_pdf(source, TITLE, [[(1000, BODY)]])
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify_trash_restore_and_collection_removal(browser, source, root / "local")
            verify_conflict_resolution_refreshes_other_tabs(browser, source, root / "sync")
            browser_name = args.browser_executable.name if args.browser_executable else args.channel
            print(f"{browser_name} {browser.version} passed Trash, Restore, collections, and cross-tab conflict updates.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

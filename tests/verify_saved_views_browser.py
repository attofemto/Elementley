"""Verify Elementley's saved library views in Edge or Chrome with synthetic papers."""

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from paper_library.api import create_app
from paper_library.store import new_id, operation
from verify_article_trash_browser import import_paper, isolated_page
from verify_literature_browser import row_for
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


API = "/api/v1"
FIRST_PDF = "Synthetic library paper on quartz optics"
SECOND_PDF = "Synthetic library paper on prism calibrations"
PDF_TEXT = {
    FIRST_PDF: "The synthetic library fixture describes quartz optics.",
    SECOND_PDF: "The synthetic library fixture describes prism calibrations.",
}
EARLIER = "Earlier synthetic paper with a known addition date"
OLDER = "Synthetic paper outside Recently Added"
UNKNOWN = "Legacy synthetic paper with an unknown addition date"
OLDER_PDF = "Older diamond optics paper"
OLDER_PDF_TEXT = "The original diamond optics paper remains available."
DUPLICATE_FILENAME = "diamond-optics-copy.pdf"
PARENT = "Optical experiments"
CHILD = "Instrument calibrations"
TITLES = "#article-list tbody .col-title button"


def seed_library(root, client, store):
    parent = client.post(API + "/collections", json={"name": PARENT}).raise_for_status().json()["id"]
    child = client.post(API + "/collections", json={"name": CHILD, "parent_id": parent}).raise_for_status().json()["id"]
    operations = []
    now = datetime.now(timezone.utc)
    for title, days_old in [(EARLIER, 2), (OLDER, 40), (UNKNOWN, None)]:
        article = new_id()
        operations.append(operation("article", article, "title", title))
        if days_old is not None:
            date = (now - timedelta(days=days_old)).isoformat()
            operations.append(operation("article", article, "added_at", date))
    store.commit(operations)
    records = {}
    for title, filename in [(FIRST_PDF, "quartz-optics.pdf"), (SECOND_PDF, "prism-calibrations.pdf")]:
        source = root / filename
        write_text_pdf(source, title, [[(1000, PDF_TEXT[title])]])
        records[title] = import_paper(client, source)
    return records, child


def select_view(page, view, title):
    menu = page.locator(f'[data-view="{view}"]')
    menu.click()
    expect(menu).to_have_attribute("aria-current", "page")
    expect(page.locator("#page-title")).to_have_text(title)


def check_favorites(page):
    star = row_for(page, FIRST_PDF).locator("[data-paper-state=favorite]")
    expect(star).to_have_attribute("aria-pressed", "false")
    star.click()
    expect(star).to_have_attribute("aria-pressed", "true")
    select_view(page, "favorites", "Favorites")
    expect(page.locator(TITLES)).to_have_text([FIRST_PDF])
    star.click()
    message = page.get_by_text("Star a paper to find it here.", exact=True)
    expect(message).to_be_visible()
    expect(page.locator(TITLES)).to_have_count(0)
    page.reload(wait_until="domcontentloaded")
    expect(message).to_be_visible()
    expect(page.locator(TITLES)).to_have_count(0)


def check_unsorted(page, client, record, child_id):
    select_view(page, "unsorted", "Unsorted")
    row_for(page, FIRST_PDF).locator(".paper-link").click()
    page.locator("#article-detail").get_by_role("button", name="Collections", exact=True).click()
    dialog = page.get_by_role("dialog", name="Paper collections")
    parent = dialog.get_by_label(PARENT, exact=True)
    child = dialog.get_by_label(CHILD, exact=True)
    collapse = dialog.get_by_role("button", name=f"Collapse {PARENT}", exact=True)
    expand = dialog.get_by_role("button", name=f"Expand {PARENT}", exact=True)
    tree = dialog.locator(".membership-tree").first
    branch = tree.locator(":scope > li").filter(has=page.get_by_role("button", name=f"Collapse {PARENT}", exact=True))
    expect(branch.locator(":scope > .membership-tree").get_by_label(CHILD, exact=True)).to_be_visible()

    expect(parent).not_to_be_checked()
    collapse.press("Enter")
    expect(expand).to_be_focused()
    expect(child).to_be_hidden()
    expand.press("Space")
    expect(child).to_be_visible()
    child.check()
    expect(parent).not_to_be_checked()
    collapse.click()
    expect(child).to_be_hidden()
    expect(child).to_be_checked()
    dialog.get_by_role("button", name="Save memberships").click()
    expect(page.locator("#toast")).to_have_text("Collection memberships saved.")
    expect(row_for(page, FIRST_PDF)).to_have_count(0)
    expect(row_for(page, SECOND_PDF)).to_be_visible()
    stored = client.get(f"{API}/articles/{record['id']}").raise_for_status().json()
    assert stored["collection_ids"] == [child_id]

    for collection in (CHILD, PARENT):
        page.locator("#collection-tree").get_by_role("button", name=collection, exact=True).click()
        expect(page.locator("#page-title")).to_have_text(collection)
        expect(page.locator(TITLES)).to_have_text([FIRST_PDF])


def check_recently_added(page):
    select_view(page, "recently-added", "Recently Added")
    expect(page.locator("#article-list").get_by_role("columnheader", name="Added", exact=True)).to_have_attribute("aria-sort", "descending")
    expect(page.locator(TITLES)).to_have_text([SECOND_PDF, FIRST_PDF, EARLIER])


def check_recently_read(page, client, records):
    assert client.get(API + "/settings").raise_for_status().json()["auto_mark_read"] is False
    select_view(page, "recently-read", "Recently Read")
    expect(page.get_by_text("Open a PDF to add it to your reading history.", exact=True)).to_be_visible()
    expect(page.locator(TITLES)).to_have_count(0)

    check_recently_added(page)
    opened_at = {}
    for title, record in records.items():
        endpoint = f"{API}/attachments/{record['attachment']}/opened"
        with page.expect_response(lambda response: response.url.endswith(endpoint) and response.request.method == "POST") as opened:
            open_paper(page, title)
            expect(page.locator("#paper-page")).to_contain_text(PDF_TEXT[title])
        assert opened.value.status == 204
        stored = client.get(f"{API}/articles/{record['id']}").raise_for_status().json()
        assert stored["read"] is False and not stored["field_versions"].get("read")
        opened_at[title] = stored["last_read_at"]
        assert opened_at[title]
        page.locator("#reader-close").click()

    assert opened_at[SECOND_PDF] > opened_at[FIRST_PDF]
    select_view(page, "recently-read", "Recently Read")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator(TITLES)).to_have_text([SECOND_PDF, FIRST_PDF])
    header = page.locator("#article-list").get_by_role("columnheader", name="Last Read", exact=True)
    expect(header).to_have_attribute("aria-sort", "descending")
    for title, stamp in opened_at.items():
        row = row_for(page, title)
        expect(row.locator("time")).to_have_attribute("datetime", stamp)
        expect(row.locator("[data-paper-state=read]")).to_have_attribute("aria-pressed", "false")


def check_duplicate_import(page, client, root, library):
    source = root / "diamond-optics.pdf"
    write_text_pdf(source, OLDER_PDF, [[(1000, OLDER_PDF_TEXT)]])
    imported = import_paper(client, source)
    article_path = f"{API}/articles/{imported['id']}"
    old_date = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    library.store.commit([operation("article", imported["id"], "added_at", old_date)])
    original_added = client.get(article_path).raise_for_status().json()["added_at"]

    duplicate = Path(library.settings()["inbox"]) / DUPLICATE_FILENAME
    duplicate.write_bytes(source.read_bytes())
    ticks = iter([1, 4])
    with patch("paper_library.library.time", SimpleNamespace(monotonic=lambda: next(ticks))):
        library.watch()
        library.watch()
    job = library.store.records("jobs")[str(duplicate)]
    assert job["state"] == "imported" and job["commit"] is None
    assert job["id"] == imported["id"] and job["attachment"] == imported["attachment"]

    page.get_by_role("button", name="Activity", exact=True).click()
    activity = page.get_by_role("listitem").filter(has_text=DUPLICATE_FILENAME)
    expect(activity).to_contain_text("Already in library")
    activity.get_by_role("button", name="Open PDF", exact=True).click()
    expect(page.locator("#reader-title")).to_have_text(OLDER_PDF)
    expect(page.locator("#paper-page")).to_contain_text(OLDER_PDF_TEXT)
    assert client.get(article_path).raise_for_status().json()["added_at"] == original_added
    page.locator("#reader-close").click()
    check_recently_added(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    library = None

    def create_fixture_app(root, **settings):
        nonlocal library
        app = create_app(root, **settings)
        library = app.state.library
        return app

    with TemporaryDirectory(prefix="elementley-saved-views-") as temporary, sync_playwright() as playwright:
        root = Path(temporary)
        with patch("verify_pdf_reader_browser.create_app", side_effect=create_fixture_app), isolated_app(root / "library") as (url, client):
            records, child = seed_library(root, client, library.store)
            browser = playwright.chromium.launch(
                channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
            )
            try:
                with isolated_page(browser, url) as page:
                    check_favorites(page)
                    check_unsorted(page, client, records[FIRST_PDF], child)
                    check_recently_read(page, client, records)
                    check_duplicate_import(page, client, root, library)
                name = args.browser_executable.name if args.browser_executable else args.channel
                print(
                    f"{name} {browser.version} passed Favorites, Recently Added, Recently Read, "
                    "nested Unsorted membership, and duplicate inbox checks."
                )
            finally:
                browser.close()


if __name__ == "__main__":
    main()

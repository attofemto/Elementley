"""Verify reversible removal of a nested collection in a disposable browser library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf


PARENT = "Optics"
BRANCH = "Interferometry"
CHILD = "Calibration"
OTHER = "Reference papers"
PAPER = "Calibration measurements"
SHARED = "Shared reference"
BODY = "A retained PDF inside the nested calibration collection."


def collection(client, name, parent=None):
    response = client.post(f"{API}/collections", json={"name": name, "parent_id": parent})
    return response.raise_for_status().json()["id"]


def open_collection(page, name):
    page.locator("#collection-tree").get_by_role("button", name=name, exact=True).click()
    expect(page.locator("#page-title")).to_have_text(name)


def library_paper(page, name):
    return page.locator("#article-list").get_by_role("button", name=name, exact=True)


def confirm_remove(page):
    page.locator("#edit-collection").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="Move collection to Trash", exact=True).click()
    expect(dialog).to_contain_text("Their papers stay in All Documents")
    dialog.get_by_role("button", name="Move collection to Trash", exact=True).click()
    expect(dialog).to_be_hidden()


def check_tree(page, *, visible):
    tree = page.locator("#collection-tree")
    for name in (BRANCH, CHILD):
        button = tree.get_by_role("button", name=name, exact=True)
        if visible:
            expect(button).to_be_visible()
        else:
            expect(button).to_have_count(0)
    for name in (PARENT, OTHER):
        expect(tree.get_by_role("button", name=name, exact=True)).to_be_visible()


def verify(browser, root):
    source = root / "calibration.pdf"
    write_text_pdf(source, PAPER, [[(1000, BODY)]])
    app_root = root / "library"
    with isolated_app(app_root) as (url, client):
        parent = collection(client, PARENT)
        branch = collection(client, BRANCH, parent)
        child = collection(client, CHILD, branch)
        other = collection(client, OTHER)
        paper = import_paper(client, source, child)
        paper_url = f"{API}/articles/{paper['id']}"
        client.patch(paper_url, json={"citation_key": "CalibrationFixture"}).raise_for_status()
        shared = client.post(f"{API}/articles", json={
            "metadata": {"title": SHARED, "citation_key": "SharedFixture"}, "collection_id": child,
        }).raise_for_status().json()["id"]
        shared_url = f"{API}/articles/{shared}"
        client.put(f"{API}/collections/{other}/members/{shared}", json={"present": True}).raise_for_status()
        exports = {item: app_root / "BibTeX" / filename for item, filename in (
            (parent, "Optics.bib"), (branch, "Interferometry.bib"),
            (child, "Calibration.bib"), (other, "Reference-papers.bib"),
        )}
        original = {item: file.read_bytes() for item, file in exports.items()}
        assert all(b"CalibrationFixture," in original[item] for item in (parent, branch, child))
        assert b"SharedFixture," in original[other]

        with isolated_page(browser, url) as page:
            open_collection(page, BRANCH)
            expect(library_paper(page, PAPER)).to_be_visible()
            expect(library_paper(page, SHARED)).to_be_visible()
            confirm_remove(page)
            expect(page.locator("#page-title")).to_have_text(PARENT)
            check_tree(page, visible=False)
            expect(library_paper(page, PAPER)).to_have_count(0)
            expect(library_paper(page, SHARED)).to_have_count(0)
            assert b"CalibrationFixture," not in exports[parent].read_bytes()
            assert b"SharedFixture," not in exports[parent].read_bytes()
            assert all(exports[item].read_bytes() == original[item] for item in (branch, child, other))

            open_collection(page, OTHER)
            expect(library_paper(page, SHARED)).to_be_visible()
            page.locator('[data-view="library"]').click()
            expect(library_paper(page, PAPER)).to_be_visible()
            assert client.get(paper_url).raise_for_status().json()["collection_ids"] == []
            assert client.get(shared_url).raise_for_status().json()["collection_ids"] == [other]
            revised = "Shared reference edited while collection was removed"
            client.patch(shared_url, json={"title": revised}).raise_for_status()
            assert revised.encode() in exports[other].read_bytes()
            assert exports[branch].read_bytes() == original[branch]

            page.locator('[data-view="trash"]').click()
            section = page.get_by_role("region", name="Removed collections")
            restore = section.get_by_role("button", name=f"Restore {BRANCH}", exact=True)
            expect(restore).to_be_visible()
            expect(section).to_contain_text(f"My Library › {PARENT}")
            expect(section.get_by_role("button", name=f"Restore {CHILD}", exact=True)).to_have_count(0)
            expect(library_paper(page, PAPER)).to_have_count(0)
            restore.click()
            expect(restore).to_have_count(0)
            expect(page.locator("#page-title")).to_have_text("Trash")
            check_tree(page, visible=True)
            assert client.get(paper_url).raise_for_status().json()["collection_ids"] == [child]
            assert set(client.get(shared_url).raise_for_status().json()["collection_ids"]) == {child, other}
            for item in (parent, branch, child):
                assert b"CalibrationFixture," in exports[item].read_bytes()
                assert revised.encode() in exports[item].read_bytes()

            open_collection(page, CHILD)
            expect(library_paper(page, revised)).to_be_visible()
            open_paper(page, PAPER)
            versions = next(row for row in client.get(f"{API}/library").raise_for_status().json()["collections"]
                            if row["id"] == branch)["field_versions"]["removed"]
            before = client.get(f"{API}/status").raise_for_status().json()["last_sync"]
            client.put(f"{API}/collections/{branch}/removed", json={
                "removed": True, "expected_versions": versions,
            }).raise_for_status()
            assert client.get(f"{API}/status").raise_for_status().json()["last_sync"] == before
            expect(page).to_have_url(f"{url}/#collection/{parent}", timeout=16000)
            expect(page.get_by_role("tab", name=PAPER, exact=True)).to_have_attribute("aria-selected", "true")
            expect_page(page, 1, BODY)
            assert client.get(f"{API}/attachments/{paper['attachment']}/pdf").raise_for_status().content == source.read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    options = {"executable_path": args.browser_executable} if args.browser_executable else {"channel": args.channel}
    with TemporaryDirectory(prefix="elementley-collection-removal-") as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, **options)
        try:
            verify(browser, Path(temporary))
            print(f"Chromium {browser.version} passed collection removal, restoration, and background navigation.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

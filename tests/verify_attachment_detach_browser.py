"""Verify removing and restoring attachments locally and through offline sync."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from test_pdf_revisions import replace_pdf
from test_sync import DavFolder
from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf
from verify_reader_sync_refresh_browser import add_note, sync


TITLE = "Attachment lifecycle fixture"
MAIN = "main.pdf"
SUPPLEMENT = "appendix.pdf"
TABLE = "results.csv"
MAIN_PAGE = "Measurements on the current main PDF."
SUPPLEMENT_PAGE = "Measurements on the appendix PDF."
NOTE = "Keep this annotation with the restored revision."
CSV = b"sample,counts\r\nA,123\r\n"


def files_in_library(page):
    panel = page.locator("#article-detail")
    panel.get_by_role("button", name="Contents", exact=True).click()
    return panel


def files_in_reader(page):
    page.locator('[data-reader-view="files"]').click()
    return page.locator("#reader-paper-files")


def attach(client, article, name, data):
    response = client.post(f"{API}/articles/{article}/supplements", files={"file": (name, data)})
    return response.raise_for_status().json()["id"]


def unlink_file(page, panel, name):
    panel.get_by_role("button", name=f"Unlink {name} from paper", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("keeps the managed file and its annotations")
    dialog.get_by_role("button", name="Unlink from paper", exact=True).click()
    expect(dialog).to_be_hidden()


def remote_remove(client, article_url, attachment):
    saved = client.get(article_url).raise_for_status().json()
    row = next(item for item in saved["attachments"] if item["id"] == attachment)
    client.put(f"{API}/attachments/{attachment}/detached", json={
        "detached": True, "expected_versions": row["base_versions"],
    }).raise_for_status()


def verify(browser, root):
    main, replacement, appendix = (root / name for name in (MAIN, "replacement.pdf", SUPPLEMENT))
    write_text_pdf(main, TITLE, [[(1000, "The earlier main revision.")]])
    write_text_pdf(replacement, TITLE, [[(1000, "Current main revision.")], [(990, MAIN_PAGE)]])
    write_text_pdf(appendix, SUPPLEMENT, [[(1000, SUPPLEMENT_PAGE)]])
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
        article = import_paper(left, main)
        article_url = f"{API}/articles/{article['id']}"
        main_id = article["attachment"]
        main_url = f"{API}/attachments/{main_id}"
        earlier = left.get(f"{main_url}/annotations").raise_for_status().json()["base"]
        current = replace_pdf(left, main_id, earlier, replacement.read_bytes()).raise_for_status().json()["base"]
        add_note(left, main_id, NOTE)
        supplement = attach(left, article["id"], SUPPLEMENT, appendix.read_bytes())
        table = attach(left, article["id"], TABLE, CSV)
        sync(left, right)

        with isolated_page(browser, url) as page:
            main_tab = page.get_by_role("tab", name=TITLE, exact=True)
            supplement_tab = page.get_by_role("tab", name=SUPPLEMENT, exact=True)
            page.locator("#article-list").get_by_role("button", name=TITLE, exact=True).click()
            panel = files_in_library(page)
            unlink_file(page, panel, TABLE)
            expect(panel.get_by_role("link", name=f"Download {TABLE}", exact=True)).to_have_count(0)
            panel.get_by_role("button", name=f"Restore {TABLE}", exact=True).click()
            expect(panel.get_by_role("link", name=f"Download {TABLE}", exact=True)).to_be_visible()
            assert left.get(f"{API}/attachments/{table}/download").raise_for_status().content == CSV

            open_paper(page, TITLE)
            files_in_reader(page).get_by_role("button", name=SUPPLEMENT, exact=True).click()
            expect_page(page, 1, SUPPLEMENT_PAGE)
            main_tab.click()
            panel = files_in_reader(page)
            # The managed main PDF can have an organized filename distinct from the upload name.
            main_name = left.get(article_url).raise_for_status().json()["attachments"][0]["name"]
            unlink_file(page, panel, main_name)
            expect(main_tab).to_have_count(0)
            expect(supplement_tab).to_have_attribute("aria-selected", "true")
            expect_page(page, 1, SUPPLEMENT_PAGE)
            assert left.get(f"{main_url}/pdf").status_code == 404
            assert left.get(f"{main_url}/revisions/{earlier}/pdf").raise_for_status().content == main.read_bytes()

            panel = files_in_reader(page)
            panel.get_by_role("button", name=f"Restore {main_name}", exact=True).click()
            expect(page.get_by_role("dialog")).to_be_hidden()
            expect(panel.locator(f'[data-attachment="{main_id}"]')).to_be_visible()
            assert left.get(f"{main_url}/annotations").raise_for_status().json()["base"] == current
            expect(supplement_tab).to_have_attribute("aria-selected", "true")
            panel.locator(f'[data-attachment="{main_id}"]').click()
            expect(main_tab).to_have_attribute("aria-selected", "true")
            page.locator("#reader-next").click()
            expect_page(page, 2, MAIN_PAGE)
            page.locator('[data-reader-view="notes"]').click()
            expect(page.locator("#reader-notes")).to_contain_text(NOTE)
            sync(left, right)

            page.get_by_role("tab", name="My Library", exact=True).click()
            page.locator("#search").fill("nonexistent paper for attachment synchronization")
            expect(page.locator("#article-list").get_by_role("button", name=TITLE, exact=True)).to_have_count(0)
            main_tab.click()
            expect_page(page, 2, MAIN_PAGE)
            scroll = page.locator("#reader-scroll")
            scroll.evaluate("element => element.scrollTop = 90")
            remote_remove(right, article_url, supplement)
            sync(right, left)
            expect(supplement_tab).to_have_count(0, timeout=16000)
            expect(main_tab).to_have_attribute("aria-selected", "true")
            expect_page(page, 2, MAIN_PAGE)
            assert scroll.evaluate("element => element.scrollTop") == 90
            panel = files_in_reader(page)
            expect(panel.get_by_role("button", name=SUPPLEMENT, exact=True)).to_have_count(0)
            expect(panel.get_by_role("button", name=f"Restore {SUPPLEMENT}", exact=True)).to_be_visible()


def verify_managed_files(browser, root):
    root.mkdir()
    source, appendix = root / MAIN, root / SUPPLEMENT
    write_text_pdf(source, TITLE, [[(1000, MAIN_PAGE)], [(1000, "Page for saved notes.")]])
    write_text_pdf(appendix, SUPPLEMENT, [[(1000, SUPPLEMENT_PAGE)]])
    recycle_bin = root / "recycle-bin"
    recycle_bin.mkdir()
    recycled = []

    def recycle(path):
        managed = Path(path).resolve()
        assert managed.is_relative_to(root / "library" / "Papers"), managed
        managed.rename(recycle_bin / f"copy-{len(recycled)}.pdf")
        recycled.append(managed)

    with patch("paper_library.library.send2trash", side_effect=recycle), isolated_app(root / "library") as (url, client):
        article = import_paper(client, source)
        main_id = article["attachment"]
        add_note(client, main_id, NOTE)
        supplement = attach(client, article["id"], SUPPLEMENT, appendix.read_bytes())
        article_url = f"{API}/articles/{article['id']}"
        local_url = f"{article_url}/local-files"

        def local_files():
            return client.get(local_url).raise_for_status().json()["files"]

        before = local_files()
        main_path = Path(before[main_id]["path"])
        appendix_path = Path(before[supplement]["path"])
        assert main_path.is_file() and appendix_path.is_file()
        main_name = next(item["name"] for item in client.get(article_url).raise_for_status().json()["attachments"]
                         if item["id"] == main_id)

        def copy_path(page, panel, attachment, name, path):
            location = panel.locator(f'[data-managed-file="{attachment}"]')
            expect(location.locator("[data-managed-file-path]")).to_have_text(str(path))
            location.get_by_role("button", name=f"Copy path for {name}", exact=True).click()
            assert page.evaluate("window.copiedPath") == str(path)

        def recycle_in_panel(page, panel, attachment, name, linked):
            current = local_files()[attachment]
            panel.get_by_role("button", name=f"Move local copy of {name} to Recycle Bin", exact=True).click()
            dialog = page.get_by_role("dialog")
            label = "Unlink and move local copy to Recycle Bin" if linked else "Move local copy to Recycle Bin"
            expect(dialog).to_contain_text(current["path"])
            expect(dialog).to_contain_text("revision and annotations remain available to restore")
            with page.expect_response(lambda response: response.url.endswith(f"/attachments/{attachment}/recycle")
                                      and response.request.method == "POST") as response:
                dialog.get_by_role("button", name=label, exact=True).click()
            assert response.value.ok, response.value.text()
            assert response.value.request.post_data_json == current
            expect(dialog).to_be_hidden()

        with isolated_page(browser, url) as page:
            page.evaluate("""() => {
              Object.defineProperty(navigator, 'clipboard', { value: {
                writeText: async path => { window.copiedPath = path; },
              } });
              document.execCommand = () => { throw new Error('Native clipboard fallback is disabled'); };
            }""")
            page.locator("#article-list").get_by_role("button", name=TITLE, exact=True).click()
            panel = files_in_library(page)
            copy_path(page, panel, main_id, main_name, main_path)
            copy_path(page, panel, supplement, SUPPLEMENT, appendix_path)

            open_paper(page, TITLE)
            panel = files_in_reader(page)
            copy_path(page, panel, main_id, main_name, main_path)
            copy_path(page, panel, supplement, SUPPLEMENT, appendix_path)
            recycle_in_panel(page, panel, supplement, SUPPLEMENT, linked=True)
            assert recycled == [appendix_path] and not appendix_path.exists()
            assert main_path.is_file() and appendix.is_file()
            expect(page.get_by_role("tab", name=TITLE, exact=True)).to_have_attribute("aria-selected", "true")

            page.get_by_role("tab", name="My Library", exact=True).click()
            panel = files_in_library(page)
            unlink_file(page, panel, main_name)
            assert main_path.is_file()
            copy_path(page, panel, main_id, main_name, main_path)
            recycle_in_panel(page, panel, main_id, main_name, linked=False)
            assert recycled == [appendix_path, main_path] and not main_path.exists()
            assert source.is_file() and local_files() == {}
            panel.get_by_role("button", name=f"Restore {main_name}", exact=True).click()
            restored = panel.locator(f'[data-managed-file="{main_id}"] [data-managed-file-path]')
            expect(restored).to_be_visible()
            assert Path(local_files()[main_id]["path"]).is_file()
            notes = client.get(f"{API}/attachments/{main_id}/annotations").raise_for_status().json()["annotations"]
            assert [note["text"] for note in notes] == [NOTE]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    options = {"executable_path": args.browser_executable} if args.browser_executable else {"channel": args.channel}
    with TemporaryDirectory(prefix="elementley-attachment-detach-") as temporary, sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, **options)
        try:
            verify(browser, Path(temporary))
            print(f"Chromium {browser.version} passed file removal, revision restore with annotations, and remote tab retirement.")
            verify_managed_files(browser, Path(temporary) / "file-management")
            print(f"Chromium {browser.version} passed verified managed paths, local-only clipboard, unlink, recycle, and restore.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

"""Check the per-PC download preference and reader in an isolated browser profile."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from test_pdf_revisions import replace_pdf
from test_sync import _URL
from test_sync_on_demand import TrackingFolder
from verify_article_trash_browser import API, import_paper, isolated_page
from verify_attachment_detach_browser import files_in_library
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf
from verify_reader_sync_refresh_browser import add_note, sync, wait_for_status


TITLE = "Interferometry experiment"
TEXT = "Fringe contrast at low intensity."
REPLACEMENT = "Revised fringe contrast measurements."
NOTE = "Remote observation"


def verify_older_settings(browser, root):
    """Simulate both older settings schemas while serving the current web UI."""
    pdf_defaults = {"pdf_default_layout", "pdf_default_zoom_mode", "pdf_default_zoom_percent"}
    for unsupported in ({"mirror_documents"} | pdf_defaults, {"mirror_documents"}):
        def older_settings(route):
            if route.request.method == "PATCH" and unsupported.intersection(route.request.post_data_json):
                route.fulfill(status=400, json={"detail": "Unknown settings"})
                return
            response = route.fetch()
            payload = {key: value for key, value in response.json().items()
                       if key not in unsupported and key != "backend_version"}
            route.fulfill(response=response, json=payload)

        with (
            patch("paper_library.api.keyring.get_password", return_value="fixture"),
            patch("paper_library.api.keyring.set_password") as save_password,
            isolated_app(root / f"older-settings-{len(unsupported)}") as (url, client),
            isolated_page(browser, url) as page,
        ):
            page.route(url + API + "/settings", older_settings)
            with page.expect_response(url + "/openapi.json") as schema:
                page.locator('[data-view="settings"]').click()
            expect(page.locator("#backend-version")).to_have_text(schema.value.json()["info"]["version"])
            expect(page.get_by_role("button", name="Test connection")).to_be_disabled()
            expect(page.locator("#connection-result")).to_contain_text("Restart")
            warning = page.locator("#settings-compatibility")
            expect(warning).to_be_visible()
            expect(warning).to_contain_text("restart the background process")
            for name in unsupported:
                expect(page.locator(f'[name="{name}"]')).to_be_disabled()
            for name in pdf_defaults - unsupported:
                expect(page.locator(f'[name="{name}"]')).to_be_enabled()
            page.locator('[name="webdav_url"]').fill(_URL)
            page.locator('[name="webdav_username"]').fill("user")
            page.locator('[name="webdav_password"]').fill("fixture")
            checkbox = page.locator('[name="auto_mark_read"]')
            for value in (True, False):
                checkbox.set_checked(value)
                with page.expect_response(lambda r: r.request.method == "PATCH" and r.url.endswith("/settings")) as saved:
                    page.get_by_role("button", name="Save settings").click()
                assert saved.value.ok
                body = saved.value.request.post_data_json
                assert unsupported.isdisjoint(body) and body["auto_mark_read"] is value
                assert ("webdav_password" in body) is value
                expect(page.locator('[name="webdav_password"]')).to_have_value("")
                expect(warning).to_be_visible()
                assert client.get(API + "/settings").json()["auto_mark_read"] is value
            save_password.assert_called_once()


def verify(browser, root):
    remote = TrackingFolder()
    source = root / "experiment.pdf"
    write_text_pdf(source, TITLE, [[(980, TEXT)], [(980, "Analysis.")]])
    with (
        patch("paper_library.api.keyring.get_password", return_value="fixture"),
        patch("paper_library.api.synchronize", side_effect=lambda store, *_, **options: remote.sync(store, **options)),
        patch("paper_library.api.fetch_attachment", side_effect=lambda store, url, user, password, digest, **options:
              remote.fetch(store, digest, **options)),
        isolated_app(root / "workstation") as (_, sender), isolated_app(root / "laptop") as (url, laptop),
    ):
        sender.patch(API + "/settings", json={"webdav_url": _URL, "webdav_username": "user"}).raise_for_status()
        paper = import_paper(sender, source)
        article, doc = paper["id"], paper["attachment"]
        sender.post(f"{API}/articles/{article}/supplements", files={"file": ("values.csv", b"sample,value")}).raise_for_status()
        add_note(sender, doc, NOTE)
        sync(sender)
        remote.requests.clear()
        with isolated_page(browser, url) as page:
            page.locator('[data-view="settings"]').click()
            switch = page.get_by_role("checkbox", name="Keep all documents offline on this PC")
            expect(switch).to_be_checked()
            expect(page.locator("#settings-compatibility")).to_be_hidden()
            switch.uncheck()
            page.locator('[name="webdav_url"]').fill(_URL)
            page.locator('[name="webdav_username"]').fill("user")
            with page.expect_response(lambda r: r.request.method == "PATCH" and r.url.endswith("/settings")) as saved:
                page.get_by_role("button", name="Save settings").click()
            assert saved.value.ok and saved.value.json()["mirror_documents"] is False
            sync(laptop)
            page.goto(url)
            page.get_by_role("button", name=TITLE, exact=True).click()
            panel = page.locator("#article-detail")
            expect(panel.locator('[data-storage="cloud"]').first).to_be_visible()
            expect(panel.locator('[data-storage="cloud"]').first).to_have_attribute(
                "title", "Downloads from the server when opened and stays on this PC."
            )
            expect(page.locator("#toolbar-open")).to_have_attribute("title", "Download and open PDF")
            panel.get_by_role("button", name="Notes", exact=True).click()
            expect(panel).to_contain_text(NOTE)
            files_in_library(page)
            expect(panel.locator('[data-storage="cloud"]')).to_have_count(2)
            expect(panel.get_by_role("link", name="Download values.csv from the server")).to_be_visible()
            assert not remote.object_reads()
            panel.get_by_role("button", name="Download and open experiment.pdf").click()
            expect_page(page, 1, TEXT)
            expect(page.locator("#reader-note")).to_be_enabled()
            assert len(remote.object_reads()) == 1
        with isolated_page(browser, url) as page:
            # Even without a usable remote session the saved PDF must open.
            with patch("paper_library.api.keyring.get_password", return_value=None):
                open_paper(page, TITLE)
                expect_page(page, 1, TEXT)
            assert len(remote.object_reads()) == 1
            base = sender.get(f"{API}/attachments/{doc}/annotations").raise_for_status().json()["base"]
            replacement = root / "measurements.pdf"
            write_text_pdf(replacement, TITLE, [[(980, REPLACEMENT)]])
            replace_pdf(sender, doc, base, replacement.read_bytes()).raise_for_status()
            sync(sender)
            remote.requests.clear()
            sync(laptop)
            wait_for_status(page, laptop.get(API + "/status").raise_for_status().json()["last_sync"])
            action = page.locator("#reader-cloud-open")
            expect(action).to_be_visible(timeout=12000)
            expect(page.locator("#reader-state")).to_contain_text("The updated PDF is on the server.")
            expect_page(page, 1, TEXT)
            assert not remote.object_reads()
            action.click()
            expect(page.locator("#paper-page")).to_contain_text(REPLACEMENT, timeout=15000)
            expect(action).to_be_hidden()
            assert len(remote.object_reads()) == 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-on-demand-") as directory, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify_older_settings(browser, Path(directory))
            verify(browser, Path(directory))
            print(f"Chromium {browser.version} verified older settings, on-demand sync, offline reopening and explicit PDF updates.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

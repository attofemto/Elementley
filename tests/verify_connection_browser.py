"""Verify Windows Settings with disposable storage, synthetic credentials and a simulated DAV probe."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app


HOST = "https://dav.example.test"
SHARE = HOST + "/cloud/index.php/s/demo-link_71"
ACCOUNT = HOST + "/cloud/remote.php/dav/files/research/s/library"
AMBIGUOUS = HOST + "/dav/s/library"
PASSWORD = "  fixture password  "


def submit(page, endpoint, label):
    with page.expect_response(lambda r: r.request.method != "GET" and r.url.endswith(API + endpoint)) as response:
        page.get_by_role("button", name=label, exact=True).click()
    return response.value


def verify(browser, root):
    def stored_password(service, account):
        return {f"anonymous@{SHARE}": "saved fixture", f"research@{AMBIGUOUS}": PASSWORD}.get(account)

    with (
        patch("paper_library.api.keyring.get_password", side_effect=stored_password),
        patch("paper_library.api.keyring.set_password") as save_password,
        patch("paper_library.api.probe_webdav") as probe,
        isolated_app(root) as (url, client),
    ):
        client.post(API + "/collections", json={"name": "Fixture"}).raise_for_status()
        status = client.get(API + "/status").raise_for_status().json()
        probe.return_value = status["library_id"]
        saved = client.patch(API + "/settings", json={"webdav_url": SHARE}).raise_for_status().json()
        assert saved["webdav_username"] == "anonymous"
        with isolated_page(browser, url) as page:
            page.locator('[data-view="settings"]').click()
            version = page.locator("#backend-version")
            expect(version).to_have_text(saved["backend_version"])
            expect(version).to_be_in_viewport()
            address = page.locator('[name="webdav_url"]')
            username = page.locator('[name="webdav_username"]')
            password = page.locator('[name="webdav_password"]')
            mode = page.locator("#connection-mode")
            toggle = page.locator("#connection-toggle")
            result = page.locator("#connection-result")
            endpoint = "/settings/test-connection"

            expect(page.get_by_role("heading", name="WebDAV sync", exact=True)).to_be_visible()
            expect(address).to_have_accessible_name("HTTPS WebDAV folder URL")
            expect(page.locator("#webdav-url-hint")).to_contain_text("supported share link")
            expect(mode).to_have_text("Share link")
            expect(toggle).to_be_hidden()
            expect(page.locator("#connection-hint")).to_contain_text("No username is needed")
            expect(username).to_be_hidden()
            expect(username).to_be_disabled()
            expect(username).to_have_value("")
            expect(password).to_have_accessible_name("Share password")
            expect(password).to_have_attribute("placeholder", "Saved on this PC")
            tested = submit(page, endpoint, "Test connection")
            assert tested.ok and tested.json()["mode"] == "share" and tested.json()["library"] == "same"
            assert tested.request.post_data_json == {"webdav_url": SHARE, "webdav_username": ""}
            probe.assert_called_once_with(SHARE, "anonymous", "saved fixture")
            expect(result).to_have_text(tested.json()["message"])
            expect(result).to_have_attribute("data-state", "success")

            # A saved password applies only to its own account. Preserve the username
            # while testing a share, never exposing the generated share login.
            address.fill(ACCOUNT)
            expect(toggle).to_be_hidden()
            expect(username).to_be_enabled()
            expect(username).to_have_value("")
            username.fill("research")
            for path in ("/s/test/", "/cloud/index.php/s/test", "/cloud/public.php/dav/files/test_2/subfolder"):
                address.fill(HOST + path)
                if path == "/s/test/":
                    expect(toggle).to_have_text("Use WebDAV account")
                else:
                    expect(toggle).to_be_hidden()
                expect(username).to_be_hidden()
                expect(username).to_be_disabled()
                expect(password).to_have_attribute("placeholder", "")
                expect(result).to_have_attribute("data-state", "")
                address.fill(ACCOUNT)
                expect(username).to_have_value("research")
            address.fill(HOST + "/cloud/public.php/dav/other/s/test")
            expect(mode).to_have_text("WebDAV account")
            expect(username).to_be_visible()
            address.fill(ACCOUNT)
            expect(password).to_have_accessible_name("Password or app password")
            expect(page.locator("#connection-hint")).to_contain_text("WebDAV username and password")
            failed = submit(page, endpoint, "Test connection")
            assert failed.status == 400
            expect(result).to_have_text(failed.json()["detail"])
            expect(result).to_have_attribute("data-state", "error")
            assert probe.call_count == 1

            username.fill("  research  ")
            password.fill(PASSWORD)
            probe.return_value = "b" * 32
            other = submit(page, endpoint, "Test connection")
            assert other.ok and other.json()["mode"] == "account" and other.json()["library"] == "different"
            assert other.request.post_data_json == {
                "webdav_url": ACCOUNT, "webdav_username": "research", "webdav_password": PASSWORD,
            }
            expect(result).to_have_text(other.json()["message"])
            expect(result).to_have_attribute("data-state", "warning")
            expect(address).to_have_value(ACCOUNT)
            expect(username).to_have_value("  research  ")
            expect(password).to_have_value(PASSWORD)
            save_password.assert_not_called()
            assert client.get(API + "/settings").json() == saved

            # Poll a changed service version without discarding in-progress form edits.
            changed = dict(status, backend_version="fixture-restarted")
            page.route(url + API + "/status", lambda route: route.fulfill(json=changed))
            expect(version).to_have_text(changed["backend_version"], timeout=12000)
            expect(password).to_have_value(PASSWORD)
            expect(username).to_have_value("  research  ")
            address.fill(SHARE)
            updated = submit(page, "/settings", "Save settings")
            assert updated.ok and updated.request.post_data_json["webdav_username"] == ""
            assert updated.request.post_data_json["webdav_password"] == PASSWORD
            save_password.assert_called_once()
            assert save_password.call_args.args[1:] == (f"anonymous@{SHARE}", PASSWORD)
            expect(password).to_have_value("")
            expect(username).to_be_hidden()
            unchanged = submit(page, "/settings", "Save settings")
            assert unchanged.ok and "webdav_password" not in unchanged.request.post_data_json
            save_password.assert_called_once()

            # A literal folder ending in /s/library resembles a short share URL.
            address.fill(AMBIGUOUS)
            expect(mode).to_have_text("Share link")
            expect(username).to_be_hidden()
            page.get_by_role("button", name="Use WebDAV account").click()
            expect(username).to_be_focused()
            expect(username).to_have_value("")
            for invalid in ("", "anonymous"):
                username.fill(invalid)
                page.get_by_role("button", name="Test connection").click()
                expect(result).to_contain_text("Enter your WebDAV username")
                expect(result).to_have_attribute("data-state", "error")
            username.fill(" research ")
            password.fill(PASSWORD)
            direct = submit(page, endpoint, "Test connection")
            assert direct.ok and direct.json()["mode"] == "account"
            assert direct.request.post_data_json["webdav_username"] == "research"
            probe.assert_called_with(AMBIGUOUS, "research", PASSWORD)
            direct_save = submit(page, "/settings", "Save settings")
            assert direct_save.ok and direct_save.json()["webdav_username"] == "research"
            assert save_password.call_args.args[1:] == (f"research@{AMBIGUOUS}", PASSWORD)
            page.reload()
            expect(mode).to_have_text("WebDAV account")
            expect(username).to_be_visible()
            expect(username).to_have_value("research")
            expect(password).to_have_attribute("placeholder", "Saved on this PC")
            page.get_by_role("button", name="Use share link").click()
            expect(mode).to_have_text("Share link")
            expect(username).to_be_disabled()
            expect(password).to_have_attribute("placeholder", "")
            password.fill("share fixture")
            shared = submit(page, endpoint, "Test connection")
            assert shared.ok and shared.json()["mode"] == "share"
            assert shared.request.post_data_json["webdav_username"] == ""
            probe.assert_called_with(AMBIGUOUS, "anonymous", "share fixture")
            toggle.click()
            expect(username).to_have_value("research")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-connection-") as directory, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify(browser, Path(directory))
            print(f"Chromium {browser.version} verified account and share settings, connection tests and version updates.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

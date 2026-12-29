"""Exercise large initial sync progress, responsive updates and editing in a disposable Windows library."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app


def verify(browser, root):
    with isolated_app(root) as (url, client), isolated_page(browser, url) as page:
        expect(page.locator("#library-count")).to_have_text("0", timeout=15000)
        progress = dict(
            phase="downloading", remote=6200, missing=5000, downloaded=231, ingested=210, uploaded=0,
            elapsed_seconds=78, phase_seconds=8, idle_seconds=1, files=0, checked=0,
            timings=dict(connecting=0.25, scanning=4, downloading=53, ingesting=20.75),
        )
        library = client.get(API + "/library").raise_for_status().json()
        status = library["status"]
        status.update(sync_state="syncing", sync_progress=progress)
        loads = []

        def receive(title):
            client.post(API + "/articles", json={"metadata": {"title": title}}).raise_for_status()
            updated = client.get(API + "/library").raise_for_status().json()
            status["library_revision"] = updated["status"]["library_revision"]
            library["articles"] = updated["articles"]

        def serve_library(route):
            loads.append(route.request.url)
            route.fulfill(json=library)

        def poll():
            with page.expect_response(url + API + "/status"):
                page.clock.fast_forward(2100)

        page.route(url + API + "/library*", serve_library)
        page.route(url + API + "/status", lambda route: route.fulfill(json=status))
        page.clock.install()
        page.reload()
        button = page.locator("#sync-button")
        expect(button).to_have_text("Sync 210 / 5,000")
        expect(page.locator("#empty-library-hint")).to_contain_text("Syncing via WebDAV")
        expect(button).to_have_attribute("data-state", "syncing")
        assert "231 changes downloaded" in button.get_attribute("title")
        assert len(loads) == 1, loads

        # Background changes continue at a higher rate than full list refreshes.
        receive("Optics fixture")
        for value in (211, 212):
            progress.update(phase="ingesting", ingested=value)
            poll()
            expect(button).to_have_text(f"Sync {value} / 5,000")
        assert len(loads) == 1, loads
        poll()
        expect(page.locator("#library-count")).to_have_text("1")
        assert len(loads) == 2

        draft = page.locator("#article-detail .inspector-form input[name=title]")
        draft.fill("Unsaved title")
        receive("Second fixture")
        for _ in range(3):
            poll()
        expect(page.locator("#library-count")).to_have_text("2")
        expect(draft).to_be_focused()
        expect(draft).to_have_value("Unsaved title")
        assert len(loads) == 3

        # Clicking active progress opens Activity instead of starting another sync.
        button.click()
        summary = page.locator(".sync-details")
        expect(page.get_by_role("heading", name="WebDAV sync", exact=True)).to_be_visible()
        expect(summary.locator(".sync-timings")).to_contain_text("Scanning sync folder")
        expect(summary).to_contain_text("Receiving changes")
        expect(summary).to_contain_text("1m 18s elapsed")
        expect(summary).to_contain_text("Last progress 1s ago")
        expect(summary.locator("progress")).to_have_attribute("value", "212")
        expect(summary.locator("progress")).to_have_attribute("max", "5000")
        expect(summary.locator(".sync-metrics dd")).to_have_text(["6,200", "5,000", "231", "212", "0"])
        expect(summary.locator(".sync-timings dd")).to_have_text(["<1s", "4s", "53s", "20s"])
        refresh = page.get_by_role("button", name="Refresh", exact=True)
        refresh.focus()
        progress.update(idle_seconds=18)
        poll()
        expect(summary).to_contain_text("Slow response")
        expect(refresh).to_be_focused()
        progress.update(idle_seconds=72)
        poll()
        expect(summary).to_contain_text("Possible stall")
        expect(button).to_have_text("No progress · 1m 12s")
        progress.update(phase="checking_files", checked=1000, files=2200, idle_seconds=0)
        poll()
        expect(button).to_have_text("Sync 212 / 5,000")
        expect(summary.locator("progress")).to_have_attribute("value", "212")
        progress.update(downloaded=0, ingested=0)
        poll()
        expect(button).to_have_text("Checking 1,000 / 2,200")
        expect(summary).to_contain_text("Making progress")
        expect(summary.locator("progress")).to_have_attribute("value", "1000")
        expect(summary.locator("progress")).to_have_attribute("max", "2200")
        for width in (1024, 810, 390):
            page.set_viewport_size({"width": width, "height": 720})
            expect(button).to_be_in_viewport(ratio=1)
            assert page.locator(".topbar").evaluate("bar => bar.scrollWidth <= bar.clientWidth")
        page.set_viewport_size({"width": 1440, "height": 890})
        assert len(loads) == 3

        page.locator("#views [data-view=library]").click()
        expect(draft).to_be_visible()
        receive("Final fixture")
        status.update(sync_state="ok")
        progress.update(phase="complete", downloaded=5000, ingested=5000, uploaded=12)
        poll()
        expect(button).to_have_text("Synced")
        expect(page.locator("#library-count")).to_have_text("3")
        assert len(loads) == 5
        page.locator("[data-view=activity]").click()
        expect(summary).to_contain_text("Sync complete")
        expect(summary.locator("progress")).to_have_count(0)
        expect(summary.locator(".sync-metrics dd")).to_have_text(["6,200", "5,000", "5,000", "5,000", "12", "1,000 / 2,200"])

        status.update(sync_state="error", error="Connection interrupted")
        progress.update(phase="interrupted", ended_during="checking_files")
        refresh.click()
        expect(button).to_have_text("Sync issue")
        expect(summary).to_contain_text("Sync interrupted")
        expect(summary).to_contain_text("Last phase · Checking files")
        expect(summary).to_contain_text("Connection interrupted")
        status.update(sync_state="idle", error=None, sync_progress=None)
        refresh.click()
        expect(button).to_have_text("Sync")
        expect(button).to_have_attribute("title", "Sync via WebDAV")
        expect(summary).to_have_text("idle")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-sync-progress-") as directory, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel=None if args.browser_executable else args.channel, executable_path=args.browser_executable,
        )
        try:
            verify(browser, Path(directory))
            print(f"Chromium {browser.version} verified live sync counts, timings, polling, stalls and editing.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

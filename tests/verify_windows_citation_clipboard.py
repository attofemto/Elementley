"""Verify exact citations in the Windows clipboard using a disposable headed browser."""

import argparse
import ctypes
import sys
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


CF_UNICODETEXT = 13


class WindowsClipboard:
    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.memory = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user.OpenClipboard.argtypes = [wintypes.HWND]
        self.user.GetClipboardData.argtypes = [wintypes.UINT]
        self.user.GetClipboardData.restype = wintypes.HANDLE
        self.user.GetClipboardSequenceNumber.restype = wintypes.DWORD
        self.memory.GlobalSize.argtypes = [wintypes.HGLOBAL]
        self.memory.GlobalSize.restype = ctypes.c_size_t
        self.memory.GlobalLock.argtypes = [wintypes.HGLOBAL]
        self.memory.GlobalLock.restype = ctypes.c_void_p
        self.memory.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

    @contextmanager
    def open(self):
        deadline = monotonic() + 2
        while not self.user.OpenClipboard(None):
            if monotonic() >= deadline:
                raise ctypes.WinError(ctypes.get_last_error())
            sleep(0.05)
        try:
            yield
        finally:
            self.user.CloseClipboard()

    def empty_sequence(self):
        with self.open():
            if self.user.CountClipboardFormats():
                raise RuntimeError("The test requires an empty clipboard before copying.")
            return self.user.GetClipboardSequenceNumber()

    def text(self):
        handle = self.user.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        size = self.memory.GlobalSize(handle)
        if not 0 < size <= 65536:
            return None
        pointer = self.memory.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer, size // ctypes.sizeof(ctypes.c_wchar)).split("\0", 1)[0]
        finally:
            self.memory.GlobalUnlock(handle)

    def verify_and_clear_copy(self, sequence, expected):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with self.open():
                actual = self.text()
                if actual is not None and actual.replace("\r\n", "\n") == expected:
                    assert self.user.GetClipboardSequenceNumber() != sequence, "Clipboard sequence did not advance"
                    if not self.user.EmptyClipboard():
                        raise ctypes.WinError(ctypes.get_last_error())
                    return
            sleep(0.05)
        raise AssertionError("The Windows clipboard did not contain the exact formatted citation")


def verify(browser, root, clipboard):
    title = f"Spectral résumé {uuid4().hex[:12]}"
    source = root / "citation-fixture.pdf"
    write_text_pdf(source, "Citation fixture", [[(1000, "One page for the native clipboard rehearsal.")]])
    with isolated_app(root / "library") as (url, client):
        paper = import_paper(client, source)["id"]
        article = f"{API}/articles/{paper}"
        client.patch(article, json={
            "title": title, "authors": ["Rivera, Ada"], "year": 2024, "publication": "Optical Research",
        }).raise_for_status()
        formatted = {}
        for style in ("apa", "ieee"):
            citation = client.get(f"{article}/citation", params={"style": style}).raise_for_status().json()["text"]
            assert title in citation and "Rivera" in citation, citation
            formatted[style] = citation.replace("\r\n", "\n")
        assert formatted["apa"] != formatted["ieee"] and formatted["ieee"].startswith("[1]")

        with isolated_page(browser, url) as page:
            assert not page.evaluate("navigator.userAgent.includes('HeadlessChrome/')")

            def confirm_copy(action, style, label):
                previous = clipboard.empty_sequence()
                action()
                clipboard.verify_and_clear_copy(previous, formatted[style])
                expect(page.locator("#toast")).to_have_text("Citation copied.")
                print(f"{label} copied exact {style.upper()} text to the Windows clipboard.", flush=True)

            select = page.locator("#article-list").get_by_role("button", name=title, exact=True)
            select.click()
            confirm_copy(page.locator("#toolbar-citation").click, "apa", "Library button")

            page.locator("[data-view=settings]").click()
            page.get_by_label("Citation style").select_option("ieee")
            page.get_by_label("Copy citation shortcut").fill("Ctrl+Alt+Y")
            page.get_by_role("button", name="Save settings").click()
            expect(page.locator("#toast")).to_have_text("Settings saved.")
            page.locator("[data-view=library]").click()
            select.click()
            confirm_copy(lambda: page.keyboard.press("Control+Alt+Y"), "ieee", "Configured shortcut")

            open_paper(page, title)
            confirm_copy(page.locator("#reader-citation").click, "ieee", "Reader button")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("The native clipboard test requires Windows")
    clipboard = WindowsClipboard()
    clipboard.empty_sequence()
    with TemporaryDirectory(prefix="elementley-native-clipboard-") as directory, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False, channel=None if args.browser_executable else args.channel,
            executable_path=args.browser_executable,
        )
        try:
            print(f"Testing browser {browser.version} with the Windows clipboard.", flush=True)
            verify(browser, Path(directory), clipboard)
        finally:
            browser.close()


if __name__ == "__main__":
    main()

"""Verify PDF reader icons, panning, and full screen in a disposable browser library."""

import argparse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, isolated_app, open_paper, write_text_pdf


TITLE = "Reading view control fixture"
TEXT = "Detector alignment for the view control fixture"
PASSWORD = "fixture password"
NOTE = "Saved in full screen"
PANE = "#reader-scroll"
SHEET = "#paper-page"
PAN = "#reader-pan"
FULL_SCREEN = "#reader-fullscreen"
TOOL_ICON = 'svg.reader-tool-icon[aria-hidden="true"]'


def make_documents(root):
    seed = root / "view-tools-seed.pdf"
    write_text_pdf(seed, TITLE, [[(1000, TEXT)]])
    writer = PdfWriter(clone_from=seed)
    writer.pages[0].mediabox = RectangleObject((0, 0, 1280, 1060))
    main = root / "wide-reader-page.pdf"
    writer.write(main)
    writer = PdfWriter(clone_from=main)
    writer.encrypt(PASSWORD)
    locked = root / "wide-reader-page-locked.pdf"
    writer.write(locked)
    return main, locked


def scroll_offsets(page):
    return page.locator(PANE).evaluate("pane => [pane.scrollLeft, pane.scrollTop]")


def drag_page(page, dx, dy):
    pane = page.locator(PANE).bounding_box()
    x, y = pane["x"] + pane["width"] / 2, pane["y"] + pane["height"] / 2
    before = scroll_offsets(page)
    assert page.evaluate("([x, y]) => Boolean(document.elementFromPoint(x, y)?.closest('#paper-page'))", [x, y])
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - dx, y - dy, steps=6)
    page.mouse.up()
    after = scroll_offsets(page)
    assert all(abs(result - initial - delta) <= 1 for result, initial, delta in zip(after, before, (dx, dy))), (before, after)
    assert not page.evaluate("getSelection().toString()")
    page.mouse.move(x - dx / 2, y - dy / 2)
    assert scroll_offsets(page) == after


def verify_reader_icons(page):
    tools = page.get_by_role("complementary", name="PDF tools")
    controls = (
        (PAN, "Pan"),
        (FULL_SCREEN, "Full screen"),
        ("#reader-find-toggle", "Find in PDF"),
        ("#reader-highlight", "Highlight selection"),
        ("#reader-area", "Area highlight"),
        ("#reader-note", "Add note"),
        ("#reader-citation", "Copy citation"),
        ("#reader-copy-as", "Copy as"),
        ("#reader-download", "Download PDF"),
    )
    for selector, name in controls:
        control = tools.locator(selector)
        expect(control).to_have_accessible_name(name)
        expect(control.locator(TOOL_ICON)).to_be_visible()


def verify_pan(page):
    pan = page.locator(PAN)
    area = page.locator("#reader-area")
    note = page.locator("#reader-note")
    expect(pan).to_have_accessible_name("Pan")
    expect(pan).to_have_attribute("aria-pressed", "false")
    pan.click()
    expect(pan).to_have_attribute("aria-pressed", "true")
    drag_page(page, 115, 145)
    drag_page(page, -74, -93)
    expect(page.locator("#reader-page")).to_have_value("1")

    area.click()
    expect(area).to_have_attribute("aria-pressed", "true")
    expect(pan).to_have_attribute("aria-pressed", "false")
    pan.click()
    expect(area).to_have_attribute("aria-pressed", "false")
    note.click()
    expect(note).to_have_attribute("aria-pressed", "true")
    expect(pan).to_have_attribute("aria-pressed", "false")
    pan.click()
    expect(note).to_have_attribute("aria-pressed", "false")
    page.keyboard.press("Escape")
    expect(pan).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#reader")).to_be_visible()

    page.locator(PANE).evaluate("pane => pane.scrollTo(0, 0)")
    text = page.locator(f"{SHEET} .textLayer").get_by_text(TEXT, exact=True).bounding_box()
    x, y = text["x"], text["y"] + text["height"] / 2
    page.mouse.move(x + 1, y)
    page.mouse.down()
    page.mouse.move(x + text["width"] - 1, y, steps=8)
    page.mouse.up()
    expect(page.locator("#reader-selection-action")).to_be_visible()
    assert "alignment" in page.evaluate("getSelection().toString()")
    page.keyboard.press("Escape")
    expect(page.locator("#reader")).to_be_visible()


def expect_full_screen(page, active):
    button = page.locator(FULL_SCREEN)
    expect(button).to_have_accessible_name("Exit full screen" if active else "Full screen")
    icon = button.locator(TOOL_ICON)
    expect(icon).to_be_visible()
    expect(icon.locator("use")).to_have_attribute("href", "#reader-icon-compress" if active else "#reader-icon-expand")
    if active:
        assert page.evaluate("document.fullscreenElement === document.documentElement")
    else:
        assert page.evaluate("document.fullscreenElement === null")


def verify_full_screen(page, client, attachment):
    button = page.locator(FULL_SCREEN)
    expect_full_screen(page, False)
    button.click()
    expect_full_screen(page, True)
    expect(page.locator("#reader-title")).to_have_text(TITLE)

    page.locator("#reader-note").click()
    page.locator(SHEET).click(position={"x": 125, "y": 130})
    dialog = page.get_by_role("dialog", name="Add note", exact=True)
    dialog.get_by_role("textbox", name="Note", exact=True).fill(NOTE)
    dialog.get_by_role("button", name="Save annotation", exact=True).click()
    expect(dialog).to_be_hidden(timeout=12000)
    expect_full_screen(page, True)
    payload = client.get(attachment + "/pdf").raise_for_status().content
    [mark] = [ref.get_object() for ref in PdfReader(BytesIO(payload)).pages[0]["/Annots"]]
    assert mark["/Subtype"] == "/Text" and mark["/Contents"] == NOTE

    page.keyboard.press("Escape")
    expect_full_screen(page, False)
    expect(page.locator("#reader-title")).to_have_text(TITLE)
    button.click()
    expect_full_screen(page, True)
    button.click()
    expect_full_screen(page, False)
    button.click()
    expect_full_screen(page, True)
    page.locator("#reader-close").click()
    page.wait_for_function("document.fullscreenElement === null")
    expect(page.locator("#reader")).to_be_hidden()


def unlock_pdf(page):
    form = page.locator("#reader-password")
    form.get_by_label("PDF password", exact=True).fill(PASSWORD)
    form.get_by_role("button", name="Open read-only", exact=True).click()
    expect(page.locator(f"{SHEET} .textLayer")).to_contain_text(TEXT, timeout=12000)


def verify_shared_pan_and_readonly(page, client, path, locked):
    pan = page.locator(PAN)
    main_tab = page.get_by_role("tab", name=TITLE, exact=True)
    main_tab.click()
    pan.click()
    expect(pan).to_have_attribute("aria-pressed", "true")
    page.get_by_role("tab", name="My Library", exact=True).click()

    source = f"{API}/attachments/{locked['attachment']}"
    title = client.get(f"{API}/articles/{locked['id']}").raise_for_status().json()["title"]
    page.get_by_role("button", name=title, exact=True).click()
    page.locator("#toolbar-open").click()
    unlock_pdf(page)
    expect(page.locator("#reader-note")).to_be_disabled()
    expect(page.locator("#reader-area")).to_be_disabled()
    expect(pan).to_have_attribute("aria-pressed", "true")
    drag_page(page, 115, 145)
    assert client.get(source + "/pdf").raise_for_status().content == path.read_bytes()

    main_tab.click()
    expect(page.locator("#reader-title")).to_have_text(TITLE)
    expect(pan).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    expect(pan).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#reader")).to_be_visible()

    page.get_by_role("tab", name=title, exact=True).click()
    unlock_pdf(page)
    expect(pan).to_have_attribute("aria-pressed", "false")


def verify(root, channel, executable):
    main, locked = make_documents(root)
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
        try:
            paper = import_paper(client, main)
            encrypted = import_paper(client, locked)
            attachment = f"{API}/attachments/{paper['attachment']}"
            with isolated_page(browser, url) as page:
                page.set_viewport_size({"width": 1060, "height": 770})
                open_paper(page, TITLE)
                verify_reader_icons(page)
                verify_pan(page)
                assert client.get(attachment + "/pdf").raise_for_status().content == main.read_bytes()
                verify_full_screen(page, client, attachment)
                verify_shared_pan_and_readonly(page, client, locked, encrypted)
            name = executable.name if executable else channel
            print(f"{name} {browser.version} passed labeled tool icons, shared pan, tool switching, read-only dragging, full screen, and PDF note save.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    arguments = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-view-tools-") as temporary:
        verify(Path(temporary), arguments.channel, arguments.browser_executable)

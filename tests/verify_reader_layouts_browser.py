"""Verify reader panels, reading layouts and the PDF context menu in an isolated browser."""

import argparse
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import OUTLINE_TITLE, add_browser_options, isolated_app, open_paper, write_text_pdf


FIRST = "See the appendix measurement"
SECOND = "Calibration on the middle page"
THIRD = "Independent verification in the appendix"
NUMBER = "#reader-page"
PANE = "#reader-scroll"
SINGLE = "#paper-page"
TOOLS = "#reader-tools-panel"
INSPECTOR = "#reader-inspector-panel"
MODE = "#reader-layout-mode"


def width(page, selector):
    return page.locator(selector).evaluate("element => element.getBoundingClientRect().width")


def verify_panel_order(page, *, narrow=False):
    tools = page.locator(TOOLS).bounding_box()
    pane = page.locator(PANE).bounding_box()
    inspector = page.locator(INSPECTOR).bounding_box()
    assert tools["x"] + tools["width"] <= pane["x"] + 1
    if narrow:
        assert inspector["y"] >= pane["y"] + pane["height"] - 1
    else:
        assert pane["x"] + pane["width"] <= inspector["x"] + 1


def drag_separator(page, name, delta_x):
    handle = page.get_by_role("separator", name=name).bounding_box()
    x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + delta_x, y, steps=4)
    page.mouse.up()


def verify_panels(page):
    assert width(page, "#reader-title") <= 1
    expect(page.locator("#reader-title")).to_have_text(OUTLINE_TITLE)
    expect(page.locator(INSPECTOR).get_by_role("button", name="Details", exact=True)).to_be_visible()
    verify_panel_order(page)

    fullscreen = page.locator("#reader-fullscreen")
    fullscreen.click()
    expect(fullscreen).to_have_accessible_name("Exit full screen")
    verify_panel_order(page)
    fullscreen.click()
    expect(fullscreen).to_have_accessible_name("Full screen")

    tools_width = width(page, TOOLS)
    page.get_by_role("separator", name="Resize PDF tools").press("ArrowRight")
    assert width(page, TOOLS) > tools_width
    tools_width = width(page, TOOLS)
    drag_separator(page, "Resize PDF tools", 24)
    assert width(page, TOOLS) >= tools_width + 23

    inspector_width = width(page, INSPECTOR)
    drag_separator(page, "Resize paper inspector", -30)
    assert width(page, INSPECTOR) >= inspector_width + 29
    tool_width = width(page, TOOLS)
    detail_width = width(page, INSPECTOR)
    pane_width = width(page, PANE)

    page.get_by_role("button", name="Collapse paper inspector").click()
    expect(page.locator(INSPECTOR)).to_be_hidden()
    expect(page.locator(TOOLS)).to_be_visible()
    assert width(page, PANE) >= pane_width + detail_width - 1
    page.get_by_role("button", name="Collapse PDF tools").click()
    expect(page.locator(TOOLS)).to_be_hidden()
    assert width(page, PANE) >= pane_width + detail_width + tool_width - 1
    page.locator(PANE).focus()
    page.keyboard.press("Control+f")
    expect(page.locator(TOOLS)).to_be_visible()
    expect(page.locator("#reader-find-query")).to_be_focused()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Expand paper inspector").click()
    assert width(page, TOOLS) == tool_width and width(page, INSPECTOR) == detail_width
    verify_panel_order(page)
    expect(page.locator(NUMBER)).to_have_value("1")

    page.set_viewport_size({"width": 430, "height": 680})
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    expect(page.locator(TOOLS)).to_be_visible()
    expect(page.locator(INSPECTOR)).to_be_visible()
    verify_panel_order(page, narrow=True)
    page.set_viewport_size({"width": 1260, "height": 850})

    page.get_by_role("button", name="Collapse paper inspector").click()
    page.reload(wait_until="domcontentloaded")
    open_paper(page, OUTLINE_TITLE)
    expect(page.locator(INSPECTOR)).to_be_hidden()
    page.get_by_role("button", name="Expand paper inspector").click()
    assert width(page, TOOLS) == tool_width and width(page, INSPECTOR) == detail_width


def sheet(page, number):
    return page.locator(f'.reader-layout-page[data-page-number="{number}"]')


def verify_modes(page):
    layout = page.get_by_label("Page layout")
    layout.select_option("continuous")
    expect(page.locator(PANE)).to_have_attribute("data-reader-layout", "continuous")
    expect(sheet(page, 1)).to_contain_text(FIRST)
    expect(page.locator(SINGLE)).to_be_hidden()
    expect(page.get_by_role("button", name="Add note", exact=True)).to_be_disabled()
    pane = page.locator(PANE).bounding_box()
    page.mouse.move(pane["x"] + 100, pane["y"] + 200)
    page.mouse.wheel(0, 1150)
    expect(page.locator(NUMBER)).to_have_value("2")
    expect(sheet(page, 2)).to_contain_text(SECOND)

    page.get_by_role("button", name="Previous page", exact=True).click()
    expect(page.locator(NUMBER)).to_have_value("1")
    sheet(page, 1).get_by_role("link", name="PDF link 1").click()
    expect(page.locator(NUMBER)).to_have_value("3")
    expect(sheet(page, 3)).to_contain_text(THIRD)
    top, page_top = page.locator(PANE).evaluate("pane => [pane.scrollTop, pane.querySelector('[data-page-number=\"3\"]').offsetTop]")
    assert top >= page_top - 25
    page.get_by_role("button", name="Back in PDF", exact=True).click()
    expect(page.locator(NUMBER)).to_have_value("1")
    page.get_by_role("button", name="Forward in PDF", exact=True).click()
    expect(page.locator(NUMBER)).to_have_value("3")

    page.locator(PANE).focus()
    page.keyboard.press("Control+f")
    page.locator("#reader-find-query").fill(SECOND)
    expect(page.locator("#reader-find-status")).to_contain_text("1 of 1")
    expect(page.locator(NUMBER)).to_have_value("2")
    page.keyboard.press("Escape")

    layout.select_option("two-page")
    expect(page.locator(PANE)).to_have_attribute("data-reader-layout", "two-page")
    expect(page.get_by_label("PDF zoom mode")).to_have_value("fit-width")
    expect(page.locator(NUMBER)).to_have_value("2")
    expect(sheet(page, 1)).to_contain_text(FIRST)
    expect(sheet(page, 2)).to_contain_text(SECOND)
    first, second = sheet(page, 1).bounding_box(), sheet(page, 2).bounding_box()
    assert abs(first["y"] - second["y"]) < 2 and second["x"] >= first["x"] + first["width"]
    pane = page.locator(PANE).bounding_box()
    assert second["x"] + second["width"] <= pane["x"] + pane["width"] + 1

    page.get_by_role("tab", name="My Library", exact=True).click()
    page.get_by_role("tab", name=OUTLINE_TITLE, exact=True).click()
    expect(page.locator(PANE)).to_have_attribute("data-reader-layout", "two-page")
    expect(page.locator(NUMBER)).to_have_value("2")
    expect(sheet(page, 2)).to_contain_text(SECOND)

    page.get_by_role("button", name="Zoom in", exact=True).click()
    expect(page.get_by_label("PDF zoom mode")).to_have_value("fixed")
    spread_zoom = page.locator("#reader-zoom").inner_text()
    layout.select_option("single")
    expect(page.locator(NUMBER)).to_have_value("2")
    expect(page.locator(SINGLE)).to_contain_text(SECOND)
    expect(page.locator("#reader-zoom")).to_have_text("100%")
    layout.select_option("two-page")
    expect(page.locator(PANE)).to_have_attribute("data-reader-layout", "two-page")
    expect(page.get_by_label("PDF zoom mode")).to_have_value("fixed")
    expect(page.locator("#reader-zoom")).to_have_text(spread_zoom)
    layout.select_option("single")
    expect(page.locator(SINGLE)).to_contain_text(SECOND)


def verify_context_menu(page, client, attachment):
    page.get_by_label("PDF zoom mode").select_option("fit-width")
    page.locator(PANE).evaluate("pane => pane.scrollTo(0, 0)")
    text = page.locator(f"{SINGLE} .textLayer").get_by_text(SECOND, exact=True)
    bounds = text.bounding_box()
    x, y = bounds["x"], bounds["y"] + bounds["height"] / 2
    page.mouse.move(x + 2, y)
    page.mouse.down()
    page.mouse.move(x + bounds["width"] - 2, y, steps=8)
    page.mouse.up()
    expect(page.locator("#reader-selection-action")).to_be_visible()
    page.mouse.click(x + bounds["width"] / 2, y, button="right")
    menu = page.get_by_role("menu", name="PDF actions")
    menu.get_by_role("menuitem", name="Highlight selection").click()
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF", timeout=12000)
    raw = client.get(f"{attachment}/pdf").raise_for_status().content
    assert PdfReader(BytesIO(raw)).pages[1]["/Annots"][0].get_object()["/Subtype"] == "/Highlight"

    page.locator(SINGLE).click(position={"x": 125, "y": 130}, button="right")
    menu.get_by_role("menuitem", name="Add note").click()
    dialog = page.get_by_role("dialog", name="Add note", exact=True)
    dialog.get_by_role("textbox", name="Note", exact=True).fill("Context menu note")
    dialog.get_by_role("button", name="Save annotation", exact=True).click()
    expect(dialog).to_be_hidden(timeout=12000)
    raw = client.get(f"{attachment}/pdf").raise_for_status().content
    marks = [reference.get_object() for reference in PdfReader(BytesIO(raw)).pages[1]["/Annots"]]
    assert any(mark["/Subtype"] == "/Text" and mark["/Contents"] == "Context menu note" for mark in marks)


def verify(root, channel, browser_executable):
    source = root / "reader-layouts.pdf"
    write_text_pdf(source, OUTLINE_TITLE, [[(1000, "Reader layout fixture"), (933, FIRST)], [(1000, SECOND)], [(1000, THIRD)]])
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        imported = import_paper(client, source)
        attachment = f"{API}/attachments/{imported['attachment']}"
        browser = playwright.chromium.launch(channel=None if browser_executable else channel, executable_path=browser_executable)
        try:
            with isolated_page(browser, url) as page:
                page.set_viewport_size({"width": 1260, "height": 850})
                open_paper(page, OUTLINE_TITLE)
                verify_panels(page)
                verify_modes(page)
                verify_context_menu(page, client, attachment)
            print(f"{browser.version} passed reader rail, resize, continuous, spread, PDF history, find, and right-click annotation.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-layouts-") as temporary:
        verify(Path(temporary), args.channel, args.browser_executable)

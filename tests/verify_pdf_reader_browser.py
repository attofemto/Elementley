"""Run the PDF reader workflows in installed Edge or Chrome with a temporary library."""

import argparse
import socket
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import httpx
import uvicorn
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link, Text
from pypdf.generic import DecodedStreamObject, DictionaryObject, Fit, NameObject

from paper_library.api import create_app
from paper_library.pdfs import ocr_command


OUTLINE_TITLE = "Nested-outline reader fixture"
PLAIN_TITLE = "Plain reader fixture"
SCAN_TITLE = "Image-only calibration fixture"
NOTES_TITLE = "Cross-page reader notes fixture"
EMBEDDED_NOTE = "Original note on the alignment page"
MANAGED_NOTE = "Managed note on the results page"
EDITED_NOTE = "Revised managed note from the Notes list"
EMBEDDED_NOTE_RECT = (65, 830, 83, 848)
MANAGED_NOTE_RECT = (90, 770, 108, 788)
MANAGED_NOTE_RGB = (.19, .47, .71)
TERM = "amber resonator"
APPENDIX = "Appendix & data <draft>"
PAGE_NUMBER = "#reader-page"
PAPER_PAGE = "#paper-page"
LINK_TEXT = "See the appendix measurement"
SCROLL = "#reader-scroll"
FIND_QUERY = "#reader-find-query"
FIND_STATUS = "#reader-find-status"
FIND_SNIPPET = "#reader-find-context mark"


def write_text_pdf(path, title, pages, *, annotations=()):
    writer = PdfWriter()
    writer.add_metadata({"/Title": title, "/Author": "Lin, Ada"})
    name = NameObject
    for lines in pages:
        page = writer.add_blank_page(450, 1060)
        font = DictionaryObject({
            name("/Type"): name("/Font"),
            name("/Subtype"): name("/Type1"),
            name("/BaseFont"): name("/Helvetica"),
        })
        page[name("/Resources")] = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
        body = DecodedStreamObject()
        body.set_data("\n".join(f"BT /F1 15 Tf 38 {y} Td ({line}) Tj ET" for y, line in lines).encode("ascii"))
        page.replace_contents(body)

    if title == OUTLINE_TITLE:
        root = writer.add_outline_item(title="Instrument setup", page_number=0, is_open=False)
        alignment = writer.add_outline_item(title="Alignment notes", page_number=1, parent=root)
        writer.add_outline_item(title="Fine alignment", page_number=1, parent=alignment, fit=Fit.xyz(top=400))
        writer.add_outline_item(title=APPENDIX, page_number=2)
        writer.add_annotation(0, Link(rect=(38, 928, 260, 951), target_page_index=2, fit=Fit.xyz(top=760)))
    for page_number, annotation in annotations:
        writer.add_annotation(page_number, annotation)
    writer.write(path)


def fixtures(root):
    outline, plain = root / "nested-outline.pdf", root / "no-outline.pdf"
    write_text_pdf(outline, OUTLINE_TITLE, [
        [(1000, f"The {TERM} is aligned before measurement."), (933, LINK_TEXT), (125, f"The {TERM.upper()} is measured again below.")],
        [(1000, "Alignment overview for the instrument mounting stage."), (370, "Fine alignment uses a separate calibration plate.")],
        [(1000, "The Amber Resonator appears in one appendix record.")],
    ])
    write_text_pdf(plain, PLAIN_TITLE, [[(1000, "This document has no outline or matching phrase.")]])
    paths = [outline, plain]
    if ocr_command()[0]:
        scan = root / "image-only.pdf"
        with Image.new("RGB", (1150, 360), "white") as image:
            font = ImageFont.load_default(size=48)
            draw = ImageDraw.Draw(image)
            draw.text((50, 55), "Research calibration reading", fill="black", font=font)
            draw.text((50, 130), "A repeatable article scan", fill="black", font=font)
            image.save(scan, "PDF", resolution=144.0, title=SCAN_TITLE, author="Lin, Ada")
        assert not PdfReader(scan).pages[0].extract_text().strip()
        paths.append(scan)
    return paths


@contextmanager
def isolated_app(root, *, expect_empty=True):
    app = create_app(root, run_worker=False)
    with socket.socket(socket.AF_INET) as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 15
            while not server.started:
                if not thread.is_alive() or monotonic() >= deadline:
                    raise RuntimeError("The isolated Elementley server did not start")
                sleep(0.05)
            headers = {"X-Paper-Library": "1", "Origin": url}
            with httpx.Client(base_url=url, headers=headers, timeout=30, trust_env=False) as client:
                assert client.get("/api/v1/settings").raise_for_status().json()["webdav_url"] == ""
                if expect_empty:
                    assert not client.get("/api/v1/library").raise_for_status().json()["articles"]
                yield url, client
        finally:
            server.should_exit = True
            thread.join(10)
            app.state.library.store.db.close()
            assert not thread.is_alive(), "The isolated Elementley server did not exit"


def open_paper(page, title):
    page.get_by_role("button", name=title, exact=True).click()
    page.locator("#toolbar-open").click()
    expect(page.locator("#reader-title")).to_have_text(title)
    expect(page.locator(f"{PAPER_PAGE} canvas")).to_be_visible(timeout=15000)


def expect_page(page, number, text):
    expect(page.locator(PAGE_NUMBER)).to_have_value(str(number))
    expect(page.locator(PAPER_PAGE)).to_contain_text(text)


def seed_document_notes(root, client):
    source = root / "cross-page-notes.pdf"
    write_text_pdf(source, NOTES_TITLE, [
        [(1000, "Opening page with no annotations.")],
        [(840, "Alignment page with the original note.")],
        [(780, "Results page with the managed note.")],
    ], annotations=[(1, Text(rect=EMBEDDED_NOTE_RECT, text=EMBEDDED_NOTE))])
    original = source.read_bytes()
    imported = client.post("/api/v1/imports", files={"file": (source.name, original, "application/pdf")})
    attachment = f"/api/v1/attachments/{imported.raise_for_status().json()['attachment']}"
    annotations = client.get(f"{attachment}/annotations").raise_for_status().json()
    client.post(f"{attachment}/annotations", json={
        "revision": annotations["revision"], "page": 2, "type": "note",
        "text": MANAGED_NOTE, "rect": MANAGED_NOTE_RECT, "color": MANAGED_NOTE_RGB,
    }).raise_for_status()
    return attachment, annotations["base"], original


def check_document_notes(page, client, attachment, base, original):
    page.get_by_role("tab", name="My Library", exact=True).click()
    open_paper(page, NOTES_TITLE)
    expect_page(page, 1, "Opening page with no annotations.")
    page.locator("[data-reader-view=notes]").click()
    notes = page.locator("#reader-notes")
    expect(notes.get_by_role("heading", name="Notes", exact=True)).to_be_visible()
    embedded = notes.locator("article").filter(has_text=EMBEDDED_NOTE)
    managed = notes.locator("article").filter(has_text=MANAGED_NOTE)
    expect(embedded).to_be_visible()
    expect(managed).to_be_visible()
    expect(embedded.get_by_role("button", name="Edit", exact=True)).to_have_count(0)

    scroll = page.locator(SCROLL)
    scroll.evaluate("element => element.scrollTop = 90")

    def follow(row, number, text, top):
        row.get_by_role("button", name=f"Go to page {number}", exact=True).click()
        expect_page(page, number, text)
        position, anchor = scroll.evaluate(
            """(element, top) => {
                const paper = element.querySelector('#paper-page');
                const scale = Number(paper.style.getPropertyValue('--scale-factor'));
                const pageOffset = paper.getBoundingClientRect().top - element.getBoundingClientRect().top
                    - element.clientTop;
                return [element.scrollTop, pageOffset + paper.clientHeight - top * scale];
            }""", top,
        )
        assert position > 100 and -2 <= anchor <= 38, (number, position, anchor)
        return position

    embedded_position = follow(embedded, 2, "Alignment page with the original note.", EMBEDDED_NOTE_RECT[-1])
    follow(managed, 3, "Results page with the managed note.", MANAGED_NOTE_RECT[-1])
    back = page.get_by_role("button", name="Back in PDF", exact=True)
    back.click()
    expect_page(page, 2, "Alignment page with the original note.")
    assert scroll.evaluate("element => element.scrollTop") == embedded_position
    back.click()
    expect_page(page, 1, "Opening page with no annotations.")
    assert scroll.evaluate("element => element.scrollTop") == 90
    page.get_by_role("button", name="Forward in PDF", exact=True).click()
    expect_page(page, 2, "Alignment page with the original note.")
    assert scroll.evaluate("element => element.scrollTop") == embedded_position
    back.click()
    expect_page(page, 1, "Opening page with no annotations.")
    assert scroll.evaluate("element => element.scrollTop") == 90

    managed.get_by_role("button", name="Edit", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit note", exact=True)
    expect(editor).to_be_visible()
    expect(editor.get_by_role("combobox", name="Annotation color", exact=True)).to_have_value("original")
    editor.locator('textarea[name="text"]').fill(EDITED_NOTE)
    editor.get_by_role("button", name="Save annotation", exact=True).click()
    expect(notes.get_by_text(EDITED_NOTE, exact=True)).to_be_visible()
    expect_page(page, 1, "Opening page with no annotations.")

    content = client.get(f"{attachment}/pdf").raise_for_status().content
    pdf = PdfReader(BytesIO(content))
    for number, expected in ((1, EMBEDDED_NOTE), (2, EDITED_NOTE)):
        marks = [reference.get_object() for reference in pdf.pages[number]["/Annots"]]
        assert [(mark["/Subtype"], mark["/Contents"]) for mark in marks] == [("/Text", expected)]
        if number == 2:
            assert tuple(map(float, marks[0]["/C"])) == MANAGED_NOTE_RGB
    assert client.get(f"{attachment}/revisions/{base}/pdf").raise_for_status().content == original


def check_outline(page):
    open_paper(page, OUTLINE_TITLE)
    contents = page.locator("[data-reader-view=files]")
    contents.click()
    outline = page.locator("#reader-outline")
    expand = outline.get_by_role("button", name="Expand Instrument setup", exact=True)
    expect(expand).to_have_attribute("aria-expanded", "false")
    fine = outline.get_by_role("button", name="Fine alignment", exact=True)
    expect(fine).to_be_hidden()
    expand.click()
    expect(outline.get_by_role("button", name="Collapse Instrument setup", exact=True)).to_have_attribute("aria-expanded", "true")
    expect(fine).to_be_visible()
    expect(page.locator("#reader-paper-files")).to_contain_text("nested-outline.pdf")

    scroll = page.locator(SCROLL)
    scroll.evaluate("element => element.scrollTop = 90")
    fine.click()
    expect_page(page, 2, "Fine alignment uses a separate calibration plate")
    destination_top = scroll.evaluate("element => element.scrollTop")
    assert destination_top > 220, destination_top
    page.locator("#reader-back").click()
    expect_page(page, 1, TERM)
    assert scroll.evaluate("element => element.scrollTop") == 90
    page.locator("#reader-forward").click()
    expect_page(page, 2, "Fine alignment uses a separate calibration plate")
    assert scroll.evaluate("element => element.scrollTop") == destination_top

    outline.get_by_role("button", name=APPENDIX, exact=True).click()
    expect_page(page, 3, "The Amber Resonator appears")
    page.get_by_role("tab", name="My Library", exact=True).click()
    open_paper(page, PLAIN_TITLE)
    contents.click()
    expect(outline).to_have_text("No embedded outline.")
    expect(page.locator("#reader-paper-files")).to_contain_text("no-outline.pdf")
    page.get_by_role("tab", name=OUTLINE_TITLE, exact=True).click()
    expect_page(page, 3, "The Amber Resonator appears")
    expect(outline.get_by_role("button", name=APPENDIX, exact=True)).to_be_visible()


def check_page_edges(page):
    scroll = page.locator(SCROLL)
    bottom = "node => node.scrollHeight - node.clientHeight - node.scrollTop <= 2"
    page.get_by_role("button", name="Instrument setup", exact=True).click()
    expect_page(page, 1, TERM)
    scroll.evaluate("node => node.scrollTop = node.scrollHeight")
    scroll.hover()
    page.mouse.wheel(0, 380)
    expect_page(page, 2, "Fine alignment")
    assert scroll.evaluate("node => node.scrollTop") == 0
    # Allow the wheel debounce to distinguish intentional direction changes.
    page.wait_for_timeout(225)
    page.mouse.wheel(0, -380)
    expect_page(page, 1, TERM)
    assert scroll.evaluate(bottom)
    scroll.focus()
    page.keyboard.press("PageDown")
    expect_page(page, 2, "Fine alignment")
    page.keyboard.press("PageUp")
    expect_page(page, 1, TERM)
    assert scroll.evaluate(bottom)


def check_find(page):
    panel, query, status = (page.locator(selector) for selector in ("#reader-find", FIND_QUERY, FIND_STATUS))
    scroll = page.locator(SCROLL)

    def match(current, total, number, text):
        expect(status).to_have_text(f"Showing match {current} of {total}")
        expect(page.locator(PAGE_NUMBER)).to_have_value(str(number))
        expect(page.locator(FIND_SNIPPET)).to_have_text(text)
        page.wait_for_function("""text => {
            const ranges = CSS.highlights.get('elementley-find-current');
            return ranges && [...ranges].some(range => range.toString() === text);
        }""", arg=text)

    scroll.focus()
    page.keyboard.press("Control+f")
    expect(query).to_be_focused()
    query.fill("aMBeR reSONator")
    match(1, 3, 1, TERM)
    upper_top = scroll.evaluate("node => node.scrollTop")
    assert page.evaluate("CSS.highlights.get('elementley-find')?.size") == 1
    page.keyboard.press("Control+g")
    match(2, 3, 1, TERM.upper())
    lower_top = scroll.evaluate("node => node.scrollTop")
    assert lower_top > upper_top + 150, (upper_top, lower_top)

    page.get_by_role("tab", name=PLAIN_TITLE, exact=True).click()
    expect(panel).to_be_hidden()
    assert page.evaluate("CSS.highlights.size") == 0
    page.get_by_role("tab", name=OUTLINE_TITLE, exact=True).click()
    expect(query).to_have_value("aMBeR reSONator")
    match(2, 3, 1, TERM.upper())
    restored_top = scroll.evaluate("node => node.scrollTop")
    assert restored_top == lower_top, (lower_top, restored_top)

    page.keyboard.press("Control+g")
    match(3, 3, 3, "Amber Resonator")
    page.keyboard.press("Control+g")
    match(1, 3, 1, TERM)
    page.keyboard.press("Control+Shift+g")
    match(3, 3, 3, "Amber Resonator")
    page.get_by_role("button", name="Previous match", exact=True).click()
    match(2, 3, 1, TERM.upper())

    query.fill("no such material")
    expect(status).to_have_text("No matches")
    assert page.evaluate("CSS.highlights.size") == 0
    query.fill("fine alignment")
    match(1, 1, 2, "Fine alignment")
    query.fill("not the active query")
    query.fill("calibration plate")
    match(1, 1, 2, "calibration plate")
    query.press("Escape")
    expect(panel).to_be_hidden()
    expect(page.locator(f"{PAPER_PAGE} canvas")).to_be_visible()
    assert page.evaluate("CSS.highlights.size") == 0


def check_scan_find(page):
    page.get_by_role("tab", name="My Library", exact=True).click()
    open_paper(page, SCAN_TITLE)
    page.get_by_role("button", name="Find in PDF", exact=True).click()
    page.locator(FIND_QUERY).fill("calibration reading")
    expect(page.locator(FIND_STATUS)).to_have_text("Showing match 1 of 1")
    expect(page.locator("#reader-find-context")).to_contain_text("Page 1 · Indexed text")
    expect(page.locator(FIND_SNIPPET)).to_have_text("calibration reading")
    assert page.evaluate("CSS.highlights.size") == 0


def check_pdf_link(page):
    page.get_by_role("button", name="Instrument setup", exact=True).click()
    expect_page(page, 1, LINK_TEXT)
    scroll = page.locator(SCROLL)
    scroll.evaluate("element => element.scrollTop = 90")
    link = page.get_by_role("link", name="PDF link 1", exact=True)
    expect(link).to_be_visible()
    bounds = link.bounding_box()
    page.mouse.click(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
    expect_page(page, 3, "The Amber Resonator appears")
    destination = scroll.evaluate("element => element.scrollTop")
    assert destination > 220, destination
    page.locator("#reader-back").click()
    expect_page(page, 1, LINK_TEXT)
    assert scroll.evaluate("element => element.scrollTop") == 90
    page.locator("#reader-forward").click()
    expect_page(page, 3, "The Amber Resonator appears")
    assert scroll.evaluate("element => element.scrollTop") == destination
    page.locator("#reader-back").click()
    expect_page(page, 1, LINK_TEXT)
    link.press("Enter")
    expect_page(page, 3, "The Amber Resonator appears")
    assert scroll.evaluate("element => element.scrollTop") == destination


def check_wheel_zoom(page):
    page.get_by_role("tab", name="My Library", exact=True).click()
    open_paper(page, PLAIN_TITLE)
    scroll = page.locator(SCROLL)
    scroll.hover()
    scroll.evaluate("element => element.scrollTop = 90")
    zoom = page.locator("#reader-zoom")
    expect(zoom).to_have_text("100%")
    browser_zoom = "[window.devicePixelRatio, window.innerWidth, window.visualViewport.scale]"
    initial_browser_zoom = page.evaluate(browser_zoom)
    page.evaluate("""() => {
        window.readerWheelEvents = [];
        window.addEventListener("wheel", event => {
            if (event.ctrlKey) window.readerWheelEvents.push(event.defaultPrevented);
        });
    }""")
    packets = 0

    def control_wheel(delta):
        nonlocal packets
        page.mouse.wheel(0, delta)
        packets += 1
        page.wait_for_function("count => window.readerWheelEvents.length >= count", arg=packets)

    page.keyboard.down("Control")
    try:
        for _ in range(4):
            control_wheel(-20)
        expect(zoom).to_have_text("100%")
        control_wheel(-20)
        expect(zoom).to_have_text("115%")
        page.wait_for_function("Math.abs(document.querySelector('#reader-scroll').scrollTop - 103.5) <= 1")
        expect(page.locator(PAGE_NUMBER)).to_have_value("1")

        control_wheel(100)
        expect(zoom).to_have_text("100%")
        page.wait_for_function("Math.abs(document.querySelector('#reader-scroll').scrollTop - 90) <= 1")
        control_wheel(1_000)
        expect(zoom).to_have_text("50%")
        expect(page.get_by_role("button", name="Zoom out")).to_be_disabled()
        control_wheel(-2_000)
        expect(zoom).to_have_text("250%")
        expect(page.get_by_role("button", name="Zoom in")).to_be_disabled()
        expect(page.locator(PAGE_NUMBER)).to_have_value("1")
    finally:
        page.keyboard.up("Control")
    assert page.evaluate("window.readerWheelEvents") == [True] * packets
    assert page.evaluate(browser_zoom) == initial_browser_zoom


def verify(root, channel, headed, executable):
    paths = fixtures(root)
    with isolated_app(root / "library") as (url, client), sync_playwright() as playwright:
        originals = {}
        for path in paths:
            content = path.read_bytes()
            imported = client.post("/api/v1/imports", files={"file": (path.name, content, "application/pdf")})
            originals[imported.raise_for_status().json()["attachment"]] = content
        notes_fixture = seed_document_notes(root, client)

        browser = playwright.chromium.launch(
            channel=None if executable else channel, executable_path=executable, headless=not headed,
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 890})
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url, wait_until="domcontentloaded")
            check_outline(page)
            check_page_edges(page)
            check_find(page)
            check_pdf_link(page)
            if len(paths) == 3:
                check_scan_find(page)
            check_wheel_zoom(page)
            check_document_notes(page, client, *notes_fixture)
            assert not errors, errors
            browser_name = executable.name if executable else channel
            print(f"{browser_name} {browser.version} passed outline, direct PDF links, history, page-edge navigation, "
                  "PDF Find, Ctrl+wheel zoom, and cross-page Notes.")
            print("Indexed scan Find passed." if len(paths) == 3 else "Indexed scan Find skipped (Tesseract unavailable).")
        finally:
            browser.close()

        for attachment, original in originals.items():
            assert client.get(f"/api/v1/attachments/{attachment}/pdf").raise_for_status().content == original


def browser_executable(value):
    executable = Path(value).resolve()
    if not executable.is_file():
        raise argparse.ArgumentTypeError("name an existing browser executable")
    return executable


def add_browser_options(parser):
    browser = parser.add_mutually_exclusive_group()
    browser.add_argument("--channel", "--browser", choices=("msedge", "chrome"), default="msedge")
    browser.add_argument("--browser-executable", type=browser_executable, help="Use the Chromium browser at this path")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    parser.add_argument("--headed", action="store_true", help="Show the test browser window")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-pdf-reader-") as temporary:
        verify(Path(temporary), args.channel, args.headed, args.browser_executable)


if __name__ == "__main__":
    main()

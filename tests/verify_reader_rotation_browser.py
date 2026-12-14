"""Verify view rotation and portable annotations in a disposable browser library."""

import argparse
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link, Text
from pypdf.generic import Fit, RectangleObject
from pypdfium2 import PdfDocument, raw

from verify_article_trash_browser import API, import_paper, isolated_page
from verify_pdf_reader_browser import add_browser_options, expect_page, isolated_app, open_paper, write_text_pdf


TITLE = "Reader rotation fixture"
OPENING = "Opening page geometry"
DESTINATION = "Quarter turn calibration"
SOURCE_NOTE = "Original embedded note"
ADDED_NOTE = "Note viewed upside down"
SUPPLEMENT = "appendix-rotation.pdf"
CROP = (25, 40, 420, 520)
LINK = (38, 350, 230, 372)
SHEET = "#paper-page"
CANVAS = "#paper-page canvas"
TEXT = "#paper-page .textLayer"


def make_documents(root):
    seed = root / "original.pdf"
    write_text_pdf(seed, TITLE, [[(410, OPENING), (355, "Go to worked result")], [(410, DESTINATION)]], annotations=[
        (0, Link(rect=LINK, target_page_index=1, fit=Fit.fit())),
        (1, Text(rect=(265, 300, 287, 322), text=SOURCE_NOTE)),
    ])
    writer = PdfWriter(clone_from=seed)
    for source_page in writer.pages:
        source_page.cropbox = RectangleObject(CROP)
    writer.pages[1].rotate(90)
    main = root / "rotation.pdf"
    writer.write(main)
    supplement = root / SUPPLEMENT
    write_text_pdf(supplement, "Separate rotation fixture", [[(1000, "Supplement orientation")]])
    return main, supplement


def expect_rotation(page, angle, text):
    layer = page.locator(TEXT)
    expect(layer).to_have_attribute("data-main-rotation", str(angle))
    expect(layer.get_by_text(text, exact=True)).to_be_visible()
    return page.locator(CANVAS).bounding_box()


def assert_fits(page, box):
    width, height = page.locator("#reader-scroll").evaluate("""scroll => {
        const style = getComputedStyle(scroll);
        return [scroll.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
                scroll.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)];
    }""")
    assert box["width"] <= width + 2 and box["height"] <= height + 2, (box, width, height)
    assert min(width - box["width"], height - box["height"]) < 2, (box, width, height)


def follow_rotated_link(page, canvas):
    link = page.get_by_role("link", name="PDF link 1", exact=True)
    expect(link).to_be_visible()
    box = link.bounding_box()
    scale = canvas["width"] / (CROP[3] - CROP[1])
    expected = ((LINK[1] - CROP[1]) * scale, (LINK[0] - CROP[0]) * scale,
                (LINK[3] - LINK[1]) * scale, (LINK[2] - LINK[0]) * scale)
    actual = box["x"] - canvas["x"], box["y"] - canvas["y"], box["width"], box["height"]
    assert all(abs(left - right) < 1.5 for left, right in zip(actual, expected)), (actual, expected)
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    expect_page(page, 2, DESTINATION)


def visible_pdf_center(page, angle, *, move=False):
    x, y = page.locator("#reader-scroll").evaluate("""(scroll, move) => {
        const canvas = scroll.querySelector('canvas');
        const pane = scroll.getBoundingClientRect();
        const centerX = pane.left + scroll.clientLeft + scroll.clientWidth / 2;
        const centerY = pane.top + scroll.clientTop + scroll.clientHeight / 2;
        let box = canvas.getBoundingClientRect();
        if (move) {
            scroll.scrollLeft += box.left + 0.57 * box.width - centerX;
            scroll.scrollTop += box.top + 0.54 * box.height - centerY;
            box = canvas.getBoundingClientRect();
        }
        return [(centerX - box.left) / box.width, (centerY - box.top) / box.height];
    }""", move)
    if angle == 90:
        x, y = y, x
    elif angle == 180:
        x = 1 - x
    else:
        y = 1 - y
    left, bottom, right, top = CROP
    return left + x * (right - left), bottom + y * (top - bottom)


def assert_center(page, angle, target):
    actual = visible_pdf_center(page, angle)
    assert all(abs(left - right) < 1.5 for left, right in zip(actual, target)), (actual, target, angle)


def verify_history_after_rotation(page, left, right):
    page.set_viewport_size({"width": 1000, "height": 720})
    canvas = expect_rotation(page, 0, OPENING)
    page.mouse.move(canvas["x"] + 100, canvas["y"] + 100)
    page.keyboard.down("Control")
    try:
        page.mouse.wheel(0, -1000)
    finally:
        page.keyboard.up("Control")
    expect(page.locator("#reader-zoom")).to_have_text("250%")
    right.click()
    expect_rotation(page, 90, OPENING)
    original = visible_pdf_center(page, 90, move=True)
    follow_rotated_link(page, page.locator(CANVAS).bounding_box())
    expect_rotation(page, 180, DESTINATION)
    destination = visible_pdf_center(page, 180, move=True)

    left.click()
    expect_rotation(page, 90, DESTINATION)
    assert_center(page, 90, destination)
    page.get_by_role("button", name="Back in PDF", exact=True).click()
    expect_page(page, 1, OPENING)
    expect_rotation(page, 0, OPENING)
    assert_center(page, 0, original)

    right.click()
    expect_rotation(page, 90, OPENING)
    page.get_by_role("button", name="Forward in PDF", exact=True).click()
    expect_page(page, 2, DESTINATION)
    expect_rotation(page, 180, DESTINATION)
    assert_center(page, 180, destination)


def add_annotations(page):
    span = page.locator(TEXT).get_by_text(DESTINATION, exact=True)
    span.evaluate("""span => {
        const range = document.createRange();
        range.selectNodeContents(span);
        getSelection().removeAllRanges();
        getSelection().addRange(range);
    }""")
    page.locator("#reader-selection-action").click()
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF", timeout=12000)

    canvas = expect_rotation(page, 180, DESTINATION)
    scale = canvas["width"] / (CROP[2] - CROP[0])
    page.locator("#reader-note").click()
    # At effective 180 degrees these offsets start at the crop's right and bottom PDF edges.
    page.locator(SHEET).click(position={"x": 110 * scale, "y": 160 * scale})
    editor = page.get_by_role("dialog", name="Add note", exact=True)
    editor.get_by_role("textbox", name="Note", exact=True).fill(ADDED_NOTE)
    editor.get_by_role("button", name="Save annotation", exact=True).click()
    expect(editor).to_be_hidden(timeout=12000)
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF", timeout=12000)
    return (CROP[2] - 110 - 18 / scale, CROP[1] + 160,
            CROP[2] - 110, CROP[1] + 160 + 18 / scale)


def verify_pdf(payload, note_rect):
    document = PdfReader(BytesIO(payload))
    assert [page.rotation for page in document.pages] == [0, 90]
    assert all(tuple(page.cropbox) == CROP for page in document.pages)
    [original_link] = [ref.get_object() for ref in document.pages[0]["/Annots"]]
    assert original_link["/Subtype"] == "/Link" and tuple(original_link["/Rect"]) == LINK
    marks = [ref.get_object() for ref in document.pages[1]["/Annots"]]
    assert {mark["/Contents"] for mark in marks if mark["/Subtype"] == "/Text"} == {SOURCE_NOTE, ADDED_NOTE}
    [note] = [mark for mark in marks if mark.get("/Contents") == ADDED_NOTE]
    assert all(abs(float(left) - right) < 1.5 for left, right in zip(note["/Rect"], note_rect)), note["/Rect"]
    [highlight] = [mark for mark in marks if mark["/Subtype"] == "/Highlight"]
    left, bottom, right, top = map(float, highlight["/Rect"])
    # The first edge stays across the top of the original encoded 90-degree view.
    x0, y0, x1, y1, x2, y2, x3, y3 = map(float, highlight["/QuadPoints"])
    assert x0 == x1 == left and x2 == x3 == right
    assert y0 == y2 == bottom and y1 == y3 == top
    with PdfDocument(payload) as independent:
        with closing(independent[1]) as page, closing(page.get_textpage()) as text:
            assert text.get_text_range().strip() == DESTINATION
            for index in range(text.count_chars()):
                codepoint = raw.FPDFText_GetUnicode(text.raw, index)
                if codepoint and chr(codepoint).strip():
                    x0, y0, x1, y1 = text.get_charbox(index)
                    assert left <= (x0 + x1) / 2 <= right and bottom <= (y0 + y1) / 2 <= top


def rotate_and_annotate(root, browser, main, supplement):
    with isolated_app(root) as (url, client):
        paper = import_paper(client, main)
        attachment = f"{API}/attachments/{paper['attachment']}"
        client.post(f"{API}/articles/{paper['id']}/supplements", files={
            "file": (SUPPLEMENT, supplement.read_bytes(), "application/pdf"),
        }).raise_for_status()
        with isolated_page(browser, url) as page:
            open_paper(page, TITLE)
            expect_rotation(page, 0, OPENING)
            left = page.get_by_role("button", name="Rotate counterclockwise", exact=True)
            right = page.get_by_role("button", name="Rotate clockwise", exact=True)
            left.click()
            expect_rotation(page, 270, OPENING)
            right.click()
            expect_rotation(page, 0, OPENING)
            verify_history_after_rotation(page, left, right)
            page.get_by_role("button", name="Previous page", exact=True).click()
            expect_page(page, 1, OPENING)
            page.locator("#reader-zoom-mode").select_option("fit-page")
            expect(page.locator("#reader-zoom")).not_to_have_text("250%")
            canvas = expect_rotation(page, 90, OPENING)
            assert canvas["width"] > canvas["height"]
            assert_fits(page, canvas)
            follow_rotated_link(page, canvas)
            canvas = expect_rotation(page, 180, DESTINATION)
            assert canvas["height"] > canvas["width"]
            assert_fits(page, canvas)

            page.get_by_role("button", name="Back in PDF", exact=True).click()
            expect_page(page, 1, OPENING)
            expect_rotation(page, 90, OPENING)
            with page.expect_response(lambda response: response.url.endswith(attachment + "/reading-position") and
                                      response.request.method == "PUT" and
                                      response.request.post_data_json["page"] == 1 and
                                      response.request.post_data_json["rotation"] == 90) as saved:
                page.get_by_role("button", name="Forward in PDF", exact=True).click()
            assert saved.value.status == 204
            expect_page(page, 2, DESTINATION)
            expect_rotation(page, 180, DESTINATION)
            assert client.get(attachment + "/pdf").raise_for_status().content == main.read_bytes()

            note_rect = add_annotations(page)
            payload = client.get(attachment + "/pdf").raise_for_status().content
            verify_pdf(payload, note_rect)
            state = client.get(attachment + "/annotations").raise_for_status().json()
            assert state["base"] == sha256(main.read_bytes()).hexdigest()
            assert state["reading_position"]["rotation"] == 90
            return attachment, state["base"]


def reopen_rotated(root, browser, attachment, base, replacement):
    with isolated_app(root, expect_empty=False) as (url, client), isolated_page(browser, url) as page:
        open_paper(page, TITLE)
        expect_page(page, 2, DESTINATION)
        expect_rotation(page, 180, DESTINATION)
        expect(page.locator("#reader-zoom-mode")).to_have_value("fit-page")
        page.locator("#reader-close").click()
        page.get_by_role("button", name=TITLE, exact=True).click()
        inspector = page.locator("#article-detail")
        inspector.get_by_role("button", name="Contents", exact=True).click()
        inspector.get_by_role("button", name=SUPPLEMENT, exact=True).click()
        expect(page.locator("#reader-title")).to_have_text(SUPPLEMENT)
        expect_rotation(page, 0, "Supplement orientation")
        page.locator("#reader-close").click()
        page.get_by_role("button", name=f"Close {TITLE}", exact=True).click()

        client.post(attachment + "/replace", data={"expected_base": base}, files={
            "file": (replacement.name, replacement.read_bytes(), "application/pdf"),
        }).raise_for_status()
        open_paper(page, TITLE)
        expect_page(page, 1, "Replacement orientation")
        expect_rotation(page, 0, "Replacement orientation")
        expect(page.locator("#reader-zoom-mode")).to_have_value("fixed")


def verify(root, channel, executable):
    main, supplement = make_documents(root)
    replacement = root / "replacement.pdf"
    write_text_pdf(replacement, "Replacement rotation fixture", [[(1000, "Replacement orientation")]])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=None if executable else channel, executable_path=executable)
        try:
            library = root / "library"
            attachment, base = rotate_and_annotate(library, browser, main, supplement)
            reopen_rotated(library, browser, attachment, base, replacement)
            print(f"{executable.name if executable else channel} {browser.version} passed both rotation directions, "
                  "fit and links while rotated, PDF annotation geometry, and per-revision rotation after restart.")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_browser_options(parser)
    arguments = parser.parse_args()
    with TemporaryDirectory(prefix="elementley-reader-rotation-") as temporary:
        verify(Path(temporary), arguments.channel, arguments.browser_executable)

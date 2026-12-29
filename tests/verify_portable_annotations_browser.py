"""Save physical PDF annotations in Edge and reopen them with Poppler and PDFium."""

import argparse
from contextlib import closing
from io import BytesIO
from math import ceil, floor
from pathlib import Path
from shutil import which
from subprocess import run
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw, ImageFont
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from pypdf.generic import ArrayObject, FloatObject, NameObject, RectangleObject
from pypdfium2 import PdfDocument, raw

from paper_library.store import Store, new_id, operation
from test_pdfs import annotation_text, signed_pdf
from test_sync import DavFolder
from verify_article_trash_browser import isolated_page
from verify_pdf_reader_browser import isolated_app, open_paper, write_text_pdf


API = "/api/v1"
VECTOR_TITLE = "Quartz rotated calibration fixture"
VECTOR_TEXT = "Vibrational coherence at 95 K"
SCAN_TITLE = "Quartz scanned calibration fixture"
PASSWORD = "fixture password"
EXISTING_NOTE = "Existing portable note"
VECTOR_NOTE = "Důležitá poznámka"
SCAN_NOTE = "Review the scanned measurement"
BLUE = (106, 174, 255)
GREEN = (120, 207, 137)
EMBEDDED_COLOR = (212, 63, 143)


def make_inputs(root, openssl):
    seed = root / "native-text.pdf"
    write_text_pdf(seed, VECTOR_TITLE, [[(190, VECTOR_TEXT)]])
    writer = PdfWriter(clone_from=str(seed))
    page = writer.pages[0]
    page.cropbox = RectangleObject((25, 40, 420, 520))
    page.rotate(90)
    embedded = Text(rect=(90, 300, 110, 320), text=EXISTING_NOTE)
    embedded[NameObject("/C")] = ArrayObject([FloatObject(channel / 255) for channel in EMBEDDED_COLOR])
    writer.add_annotation(0, embedded)
    vector = root / "rotated-crop.pdf"
    writer.write(vector)

    scanned = root / "image-only.pdf"
    with Image.new("RGB", (900, 400), "white") as image:
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=38)
        draw.text((45, 50), "Synthetic scanned optics", fill="black", font=font)
        draw.text((45, 125), "Second calibration line", fill="black", font=font)
        image.save(scanned, "PDF", resolution=144.0, title=SCAN_TITLE, author="Lin, Ada")
    assert not PdfReader(scanned).pages[0].extract_text().strip()

    locked = root / "locked.pdf"
    writer = PdfWriter(clone_from=str(seed))
    writer.encrypt(PASSWORD)
    writer.write(locked)
    signature = signed_pdf(root, openssl)
    return vector, scanned, locked, signature


def upload(client, source):
    response = client.post(API + "/imports", files={"file": (source.name, source.read_bytes(), "application/pdf")})
    paper = response.raise_for_status().json()
    article = client.get(f"{API}/articles/{paper['id']}").raise_for_status().json()
    return article["title"], f"{API}/attachments/{paper['attachment']}"


def save_note(page, x, y, text):
    page.locator("#reader-note").click()
    page.locator("#paper-page").click(position={"x": x, "y": y})
    modal = page.get_by_role("dialog")
    expect(modal.get_by_role("combobox", name="Annotation color", exact=True)).to_have_value("blue")
    modal.get_by_role("textbox", name="Note", exact=True).fill(text)
    modal.get_by_role("button", name="Save annotation", exact=True).click()
    expect(modal).to_be_hidden(timeout=12000)
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF")


def annotate_rotated(page, title):
    open_paper(page, title)
    expect(page.locator("#reader-area")).to_be_enabled()
    colors = page.locator("#reader").get_by_role("combobox", name="Annotation color", exact=True)
    expect(colors).to_have_value("yellow")
    expect(colors.locator("option")).to_have_text(["Yellow", "Green", "Blue", "Purple", "Pink", "Red", "Orange", "Grey"])
    colors.select_option("blue")
    text = page.locator("#paper-page .textLayer").get_by_text(VECTOR_TEXT, exact=True)
    text.evaluate("""span => {
      const range = document.createRange();
      range.selectNodeContents(span);
      const selected = document.getSelection();
      selected.removeAllRanges();
      selected.addRange(range);
    }""")
    bubble = page.locator("#reader-selection-action")
    expect(bubble).to_be_visible()
    bubble.click()
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF", timeout=12000)
    save_note(page, 330, 260, VECTOR_NOTE)


def annotate_scan(page, title):
    open_paper(page, title)
    expect(page.locator("#reader").get_by_role("combobox", name="Annotation color", exact=True)).to_have_value("blue")
    page.locator("#reader-area").click()
    box = page.locator("#paper-page").bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 50)
    page.mouse.down()
    page.mouse.move(box["x"] + 245, box["y"] + 92, steps=6)
    page.mouse.up()
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF", timeout=12000)
    save_note(page, 270, 110, SCAN_NOTE)


def physical_color(annotation):
    return tuple(round(float(value) * 255) for value in annotation["/C"])


def verify_blue_creations(client, attachment, note):
    with BytesIO(client.get(attachment + "/pdf").raise_for_status().content) as saved:
        marks = [reference.get_object() for reference in PdfReader(saved).pages[0]["/Annots"]]
        colors = {(mark["/Subtype"], mark.get("/Contents", "")): physical_color(mark) for mark in marks}
    assert colors[("/Highlight", "")] == BLUE
    assert colors[("/Text", note)] == BLUE


def recolor_annotation(page, label, title):
    reader = page.locator("#reader")
    reader.get_by_role("button", name="Notes", exact=True).click()
    row = reader.locator(".reader-annotation").filter(has_text=label)
    row.get_by_role("button", name="Edit", exact=True).click()
    modal = page.get_by_role("dialog", name=title, exact=True)
    colors = modal.get_by_role("combobox", name="Annotation color", exact=True)
    expect(colors).to_have_value("blue")
    colors.select_option("green")
    modal.get_by_role("button", name="Save annotation", exact=True).click()
    expect(modal).to_be_hidden(timeout=12000)
    expect(page.locator("#reader-state")).to_have_text("Saved to this PDF")
    expect(reader.get_by_role("combobox", name="Annotation color", exact=True)).to_have_value("blue")


def verify_readonly(page, client, title, attachment, source, password=None):
    if password:
        page.get_by_role("button", name=title, exact=True).click()
        page.locator("#toolbar-open").click()
        form = page.locator("#reader-password")
        expect(form).to_be_visible(timeout=12000)
        form.get_by_label("PDF password", exact=True).fill(password)
        form.get_by_role("button", name="Open read-only", exact=True).click()
        expect(page.locator("#paper-page")).to_contain_text(VECTOR_TEXT, timeout=12000)
    else:
        open_paper(page, title)
    expect(page.locator("#reader-state")).to_have_text("Read-only PDF")
    for action in ("area", "note", "highlight", "annotation-color"):
        expect(page.locator(f"#reader-{action}")).to_be_disabled()
    url = attachment + "/annotations"
    state = client.get(url).raise_for_status().json()
    assert state["readonly"] and state["pdf_readonly"]
    rejected = client.post(url, json={
        "type": "note", "page": 0, "rect": [70, 190, 88, 208], "text": "Must stay unsaved",
        "revision": state["revision"],
    })
    assert rejected.status_code == 400 and "read only" in rejected.json()["detail"]
    assert client.get(attachment + "/pdf").raise_for_status().content == source.read_bytes()
    page.locator("#reader-close").click()


def verify_sync_status(page, client, cloud, physical, attachment, peer_path):
    sync_button = page.locator("#sync-button")
    label = page.locator("#sync-label")
    reader = page.locator("#reader-state")
    local = physical.read_bytes()
    expect(reader).to_have_text("Saved to this PDF")
    assert not cloud.files

    cloud.fail_commit_move = True
    sync_button.click()
    expect(label).to_have_text("Sync issue", timeout=12000)
    expect(reader).to_have_text("Saved to this PDF")
    assert client.get(attachment + "/pdf").raise_for_status().content == local
    sync_button.click()
    expect(label).to_have_text("Synced", timeout=12000)
    expect(sync_button).to_have_attribute("data-state", "ok")
    assert client.get(API + "/status").raise_for_status().json()["last_sync"]
    assert any(b'"entity":"annotation"' in payload for path, payload in cloud.files.items() if "/commits/" in path)

    peer = Store(peer_path)
    with closing(peer.db):
        # A second device publishes a later record whose parent is temporarily missing from DAV.
        assert cloud.sync(peer)["status"] == "ok"
        paper = new_id()
        parent = peer.commit([operation("article", paper, "title", "Dependency fixture")])
        peer.commit([operation("article", paper, "year", 2025)])
        assert cloud.sync(peer)["status"] == "ok"
    parent_path = next(path for path in cloud.files if path.endswith(f"-{parent['id']}.json"))
    detached = cloud.files.pop(parent_path)
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/sync")) as sync:
        sync_button.click()
    assert sync.value.json()["waiting"] == 1
    expect(label).to_have_text("Sync pending", timeout=12000)
    expect(sync_button).to_have_attribute("data-state", "waiting_for_dependencies")
    expect(reader).to_have_text("Saved to this PDF")
    cloud.files[parent_path] = detached
    sync_button.click()
    expect(label).to_have_text("Synced", timeout=12000)
    expect(reader).to_have_text("Saved to this PDF")
    assert client.get(attachment + "/pdf").raise_for_status().content == local


def poppler_render(executable, path, output, *, hide_annotations=False):
    options = ["-hide-annotations"] if hide_annotations else []
    run([executable, "-singlefile", "-png", "-r", "72", "-cropbox", *options, str(path), str(output)],
        capture_output=True, check=True, timeout=20)
    with Image.open(output.with_suffix(".png")) as image:
        return image.convert("RGB")


def image_rect(annotation, crop, rotate, image, padding=0):
    left, bottom, right, top = map(float, annotation["/Rect"])
    if rotate:
        px1, py1, px2, py2 = bottom - crop.bottom, left - crop.left, top - crop.bottom, right - crop.left
    else:
        px1, py1, px2, py2 = left - crop.left, crop.top - top, right - crop.left, crop.top - bottom
    return (max(0, floor(px1) - padding), max(0, floor(py1) - padding),
            min(image.width, ceil(px2) + padding), min(image.height, ceil(py2) + padding))


def verify_rendered_pdf(poppler, original, saved, note, *, rotate):
    source_page, after_page = PdfReader(original).pages[0], PdfReader(saved).pages[0]
    assert int(after_page.rotation) == int(source_page.rotation) == (90 if rotate else 0)
    assert list(after_page.cropbox) == list(source_page.cropbox)
    annotations = [item.get_object() for item in after_page["/Annots"]]
    [mark] = [item for item in annotations if item["/Subtype"] == "/Highlight"]
    [sticky] = [item for item in annotations if item["/Subtype"] == "/Text" and item["/Contents"] == note]
    highlight_color, note_color = (BLUE, GREEN) if rotate else (GREEN, BLUE)
    assert physical_color(mark) == highlight_color and physical_color(sticky) == note_color
    glyph_boxes = []
    with PdfDocument(saved) as independent:
        with closing(independent[0]) as page:
            items = []
            for index in range(raw.FPDFPage_GetAnnotCount(page.raw)):
                annotation = raw.FPDFPage_GetAnnot(page.raw, index)
                try:
                    items.append((raw.FPDFAnnot_GetSubtype(annotation), annotation_text(raw, annotation)))
                finally:
                    raw.FPDFPage_CloseAnnot(annotation)
            if rotate:
                with closing(page.get_textpage()) as text:
                    assert text.get_text_range().strip() == VECTOR_TEXT
                    for index in range(text.count_chars()):
                        codepoint = raw.FPDFText_GetUnicode(text.raw, index)
                        if codepoint and chr(codepoint).strip():
                            glyph_boxes.append(text.get_charbox(index))
    assert (raw.FPDF_ANNOT_HIGHLIGHT, "") in items and (raw.FPDF_ANNOT_TEXT, note) in items
    if rotate:
        assert len(items) == 3 and (raw.FPDF_ANNOT_TEXT, EXISTING_NOTE) in items
        [embedded] = [item for item in annotations if item.get("/Contents") == EXISTING_NOTE]
        assert physical_color(embedded) == EMBEDDED_COLOR
        left, bottom, right, top = mark["/Rect"]
        assert len(glyph_boxes) == len(VECTOR_TEXT.replace(" ", ""))
        missed = [box for box in glyph_boxes if not (
            left <= (box[0] + box[2]) / 2 <= right and bottom <= (box[1] + box[3]) / 2 <= top
        )]
        assert not missed, (mark["/Rect"], missed)
    else:
        assert len(items) == 2 and not after_page.extract_text().strip()

    stem = saved.with_suffix("")
    before = poppler_render(poppler, original, stem.with_name(stem.name + "-source"))
    after = poppler_render(poppler, saved, stem.with_name(stem.name + "-annotated"))
    assert before.size == after.size
    before_plain = poppler_render(poppler, original, stem.with_name(stem.name + "-source-plain"), hide_annotations=True)
    after_plain = poppler_render(poppler, saved, stem.with_name(stem.name + "-managed-plain"), hide_annotations=True)
    assert ImageChops.difference(before_plain, after_plain).getbbox() is None
    difference = ImageChops.difference(before, after)
    bounds = image_rect(mark, after_page.cropbox, rotate, after)
    assert difference.crop(bounds).getbbox()
    channels = after.crop(bounds).split()
    strongest = highlight_color.index(max(highlight_color))
    weakest = highlight_color.index(min(highlight_color))
    assert ImageChops.subtract(channels[strongest], channels[weakest]).getextrema()[1] >= 25
    assert difference.crop(image_rect(sticky, after_page.cropbox, rotate, after, padding=3)).getbbox()
    return before, after


def snapshot_rotation_and_scan(images, output):
    width = max(before.width + after.width for before, after in images) + 32
    height = sum(max(before.height, after.height) + 32 for before, after in images) + 16
    with Image.new("RGB", (width, height), "#eef3f8") as canvas:
        row = 10
        for title, (before, after) in zip(("Rotated and cropped", "Image-only scan"), images, strict=True):
            draw = ImageDraw.Draw(canvas)
            draw.text((10, row), f"{title} · source", fill="black")
            draw.text((before.width + 22, row), "Managed PDF re-opened in Poppler", fill="black")
            canvas.paste(before, (10, row + 18))
            canvas.paste(after, (before.width + 22, row + 18))
            row += max(before.height, after.height) + 32
        canvas.save(output)


def verify(root, poppler, openssl, browser, evidence_png):
    vector, scanned, locked, signed = make_inputs(root, openssl)
    originals = {path: path.read_bytes() for path in (vector, scanned, locked, signed)}
    rotated_saved, scan_saved = root / "rotated-managed.pdf", root / "scan-managed.pdf"
    cloud = DavFolder()
    with (
        patch("paper_library.api.keyring.get_password", return_value="fixture-password"),
        patch("paper_library.api.synchronize", side_effect=lambda store, *_, **options: cloud.sync(store, **options)),
        isolated_app(root / "library") as (url, client),
    ):
        client.patch(API + "/settings", json={
            "webdav_url": "https://dav.example.test/dav/library", "webdav_username": "fixture",
        }).raise_for_status()
        titles_and_attachments = {path: upload(client, path) for path in originals}
        with isolated_page(browser, url) as page:
            title, attachment = titles_and_attachments[vector]
            annotate_rotated(page, title)
            verify_blue_creations(client, attachment, VECTOR_NOTE)
            recolor_annotation(page, VECTOR_NOTE, "Edit note")
            rotated_saved.write_bytes(client.get(attachment + "/pdf").raise_for_status().content)
            page.locator("#reader-close").click()

            title, attachment = titles_and_attachments[scanned]
            annotate_scan(page, title)
            verify_blue_creations(client, attachment, SCAN_NOTE)
            recolor_annotation(page, "Highlight", "Edit highlight")
            scan_saved.write_bytes(client.get(attachment + "/pdf").raise_for_status().content)
            verify_sync_status(page, client, cloud, scan_saved, attachment, root / "peer")
            page.locator("#reader-close").click()

            for path, password in ((locked, PASSWORD), (signed, None)):
                title, attachment = titles_and_attachments[path]
                verify_readonly(page, client, title, attachment, path, password)

        for source, managed in ((vector, rotated_saved), (scanned, scan_saved)):
            _, attachment = titles_and_attachments[source]
            assert client.get(attachment + "/download").raise_for_status().content == managed.read_bytes()
        managed_pdfs = {pdf.read_bytes() for pdf in (root / "library" / "Papers").rglob("*.pdf")}
        assert {rotated_saved.read_bytes(), scan_saved.read_bytes()} <= managed_pdfs
    assert all(path.read_bytes() == original for path, original in originals.items())
    images = [verify_rendered_pdf(poppler, vector, rotated_saved, VECTOR_NOTE, rotate=True),
              verify_rendered_pdf(poppler, scanned, scan_saved, SCAN_NOTE, rotate=False)]
    if evidence_png:
        snapshot_rotation_and_scan(images, evidence_png)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    browser_choice = parser.add_mutually_exclusive_group()
    browser_choice.add_argument("--channel", choices=("msedge", "chrome"), default="msedge")
    browser_choice.add_argument("--browser-executable", type=Path)
    parser.add_argument("--evidence-png", type=Path, help="Save a figure of the two synthetic before/after renderings")
    args = parser.parse_args()
    poppler, openssl = which("pdftoppm"), which("openssl")
    if not poppler or not openssl:
        parser.error("The verification needs pdftoppm (Poppler) and openssl on PATH")
    with TemporaryDirectory(prefix="elementley-portable-annotations-") as temporary, sync_playwright() as playwright:
        executable = args.browser_executable
        browser = playwright.chromium.launch(channel=None if executable else args.channel, executable_path=executable)
        try:
            verify(Path(temporary), poppler, openssl, browser, args.evidence_png)
            print(f"{executable.name if executable else args.channel} {browser.version} saved rotated and scanned marks reopened by Poppler and PDFium.")
            print("Verified Blue creation, Green edits, and the original embedded note's unchanged color.")
            print("Signed and password-locked originals were preserved, with edits refused.")
            print("Verified independent local save, sync failure, pending dependencies, and completed sync indicators.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()

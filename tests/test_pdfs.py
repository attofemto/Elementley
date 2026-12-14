import ctypes
import hashlib
import shutil
import subprocess
from contextlib import ExitStack, closing
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from pypdf.generic import (
    ArrayObject, ByteStringObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject, NumberObject,
    RectangleObject, TextStringObject,
)

from paper_library.api import create_app
from paper_library.library import Library
from paper_library.pdfs import inspect_pdf, ocr_command, render_pdf
from test_sync import DavFolder


HIGHLIGHT_QUAD = [55, 144, 186, 144, 55, 121, 186, 121]
HIGHLIGHT = {"id": "text-selection", "page": 0, "type": "highlight", "quads": HIGHLIGHT_QUAD}
NOTE = {"id": "note", "page": 0, "type": "note", "rect": [212, 150, 232, 170],
        "text": "Důležitá poznámka"}
EMBEDDED_NOTE_COLOR = [0.25, 0.5, 0.75]


@pytest.fixture
def text_pdf(tmp_path):
    path = tmp_path / "cropped-and-rotated.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(450, 600)
    page.cropbox = RectangleObject((20, 30, 400, 510))
    page.rotate(90)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    contents = DecodedStreamObject()
    contents.set_data(b"BT /F1 14 Tf 55 126 Td (Interoperable text) Tj ET")
    page.replace_contents(contents)
    embedded_note = Text(rect=(50, 180, 70, 200), text="Existing PDF note")
    embedded_note[NameObject("/C")] = ArrayObject([FloatObject(channel) for channel in EMBEDDED_NOTE_COLOR])
    writer.add_annotation(0, embedded_note)
    writer.add_metadata({"/Title": "Annotated research paper", "/Author": "A. Author; B. Author",
                         "/DOI": "10.1234/Fixture"})
    writer.write(path)
    return path


@pytest.fixture
def scan_pdf(tmp_path):
    path = tmp_path / "image-only-page.pdf"
    image = Image.new("RGB", (1100, 360), "white")
    for font_name in ("DejaVuSans.ttf", "arial.ttf"):
        try:
            font = ImageFont.truetype(font_name, 48)
            break
        except OSError:
            continue
    else:
        font = ImageFont.load_default(size=48)
    draw = ImageDraw.Draw(image)
    draw.text((50, 55), "Research calibration reading", fill="black", font=font)
    draw.text((50, 130), "A repeatable article scan", fill="black", font=font)
    image.save(path, "PDF", resolution=144.0)
    return path


def test_preserves_original_content_while_embedding_physical_annotations(text_pdf, tmp_path):
    source_bytes = text_pdf.read_bytes()
    target = tmp_path / "annotated.pdf"
    render_pdf(text_pdf, [HIGHLIGHT, NOTE], target)
    assert text_pdf.read_bytes() == source_bytes
    result = PdfReader(target)
    page = result.pages[0]
    assert int(page.rotation) == 90
    assert list(page.cropbox) == [20, 30, 400, 510]
    assert page.extract_text().strip() == "Interoperable text"
    assert result.metadata.title == "Annotated research paper"
    existing, highlight, note = [item.get_object() for item in page["/Annots"]]
    assert existing["/Contents"] == "Existing PDF note"
    assert highlight["/Subtype"] == "/Highlight"
    assert list(highlight["/QuadPoints"]) == HIGHLIGHT_QUAD
    assert note["/Subtype"] == "/Text"
    assert note["/Contents"] == NOTE["text"]
    assert list(note["/Rect"]) == NOTE["rect"]
    assert note["/NM"] == "paper-library:note"


@pytest.mark.parametrize("kind", ["highlight", "note"])
def test_annotation_color_round_trips_to_managed_pdf_and_sync(text_pdf, tmp_path, kind):
    source = text_pdf.read_bytes()
    base = hashlib.sha256(source).hexdigest()
    sender = create_app(tmp_path / "annotation-sender", run_worker=False)
    receiver = create_app(tmp_path / "annotation-receiver", run_worker=False)
    local, peer = sender.state.library, receiver.state.library
    edit_headers = {"X-Paper-Library": "1"}
    original = HIGHLIGHT if kind == "highlight" else NOTE
    geometry = {field: original[field] for field in ("page", "type", "rect", "quads") if field in original}
    text = "Calibration range – Důležitá poznámka"
    first_color = [1, 1, 0]
    # The reader palette uses 8-bit RGB. Pypdf serializes its normalized channels as PDF decimals.
    chosen_color = [channel / 255 for channel in (32, 130, 205)]
    cloud = DavFolder()

    with closing(local.store.db), closing(peer.store.db), TestClient(sender) as client, TestClient(receiver) as other:
        imported = client.post("/api/v1/imports", headers=edit_headers,
                               files={"file": (text_pdf.name, source, "application/pdf")}).raise_for_status().json()
        attachment = imported["attachment"]
        pdf_url = f"/api/v1/attachments/{attachment}"
        annotations_url = pdf_url + "/annotations"
        revision = client.get(annotations_url).raise_for_status().json()["revision"]
        created = client.post(annotations_url, headers=edit_headers, json={
            **geometry, "text": text, "color": first_color, "revision": revision,
        }).raise_for_status().json()
        annotation_id = created["id"]
        assert cloud.sync(local.store)["uploaded"] == 2
        assert cloud.sync(peer.store)["downloaded"] == 2
        peer.reconcile()

        updated = client.patch(f"{annotations_url}/{annotation_id}", headers=edit_headers, json={
            **geometry, "text": text, "color": chosen_color, "revision": created["revision"],
        }).raise_for_status().json()
        before, = created["annotations"]
        assert before["color"] == first_color
        assert updated["revision"] != created["revision"] and updated["base"] == base
        assert cloud.sync(local.store)["uploaded"] == 1
        assert cloud.sync(peer.store)["downloaded"] == 1
        peer.reconcile()

        for app_library, browser in ((local, client), (peer, other)):
            state = browser.get(annotations_url, params={"include_embedded": True}).raise_for_status().json()
            annotation, = state["annotations"]
            assert annotation["color"] == chosen_color and annotation["id"] == annotation_id
            for field in ("page", "type", "rect", "quads", "text"):
                assert annotation[field] == before[field]
            assert state["revision"] == updated["revision"] and state["base"] == base
            assert [item["text"] for item in state["embedded"]] == ["Existing PDF note"]

            path = app_library.projected_path(attachment)
            saved = PdfReader(path).pages[0]
            existing, physical = (ref.get_object() for ref in saved["/Annots"])
            assert existing["/Contents"] == "Existing PDF note"
            assert list(existing["/C"]) == EMBEDDED_NOTE_COLOR
            assert physical["/NM"] == f"paper-library:{annotation_id}"
            assert physical["/Subtype"] == ("/Highlight" if kind == "highlight" else "/Text")
            assert physical["/Contents"] == text
            assert list(physical["/Rect"]) == before["rect"]
            if kind == "highlight":
                assert list(physical["/QuadPoints"]) == before["quads"]
            assert [float(channel) for channel in physical["/C"]] == pytest.approx(chosen_color, abs=1e-8)
            assert app_library.store.blob(base).read_bytes() == source
            assert browser.get(pdf_url + "/pdf").raise_for_status().content == path.read_bytes()


def test_pdfium_can_read_and_render_annotations_on_the_physical_pdf(text_pdf, tmp_path):
    pdfium = pytest.importorskip("pypdfium2")
    from pypdfium2 import raw

    target = tmp_path / "independent-reader.pdf"
    render_pdf(text_pdf, [HIGHLIGHT, NOTE], target)
    with pdfium.PdfDocument(target) as reader:
        page = reader[0]
        assert page.get_size() == (480, 380)
        assert raw.FPDFPage_GetAnnotCount(page.raw) == 3
        highlight = raw.FPDFPage_GetAnnot(page.raw, 1)
        note = raw.FPDFPage_GetAnnot(page.raw, 2)
        try:
            assert raw.FPDFAnnot_GetSubtype(highlight) == raw.FPDF_ANNOT_HIGHLIGHT
            assert raw.FPDFAnnot_GetSubtype(note) == raw.FPDF_ANNOT_TEXT
            points = raw.FS_QUADPOINTSF()
            assert raw.FPDFAnnot_GetAttachmentPoints(highlight, 0, ctypes.byref(points))
            assert [points.x1, points.y1, points.x2, points.y2,
                    points.x3, points.y3, points.x4, points.y4] == HIGHLIGHT_QUAD
            assert annotation_text(raw, note) == NOTE["text"]
        finally:
            raw.FPDFPage_CloseAnnot(note)
            raw.FPDFPage_CloseAnnot(highlight)
        without_annotations = page.render(scale=1, draw_annots=False)
        with_annotations = page.render(scale=1, draw_annots=True)
        try:
            # Sample blank page space inside the text selection, away from glyphs and note icons.
            pixel = with_annotations.get_posconv(page).to_bitmap(176, 138)
            before = without_annotations.to_pil().convert("RGB").getpixel(pixel)
            after = with_annotations.to_pil().convert("RGB").getpixel(pixel)
            assert before == (255, 255, 255)
            assert after[2] < after[0] and after != before
        finally:
            with_annotations.close()
            without_annotations.close()


def test_embedded_metadata_extraction(text_pdf):
    result = inspect_pdf(text_pdf)
    assert result["pages"][0].strip() == "Interoperable text"
    assert result["metadata"]["authors"] == ["A. Author", "B. Author"]
    assert result["metadata"]["doi"] == "10.1234/fixture"
    assert not result["metadata"]["review"]


@pytest.mark.parametrize(("values", "expected"), [
    pytest.param(NumberObject(41), [], id="number"),
    pytest.param(NameObject("/PrintQueue"), [], id="pdf-name"),
    pytest.param(ArrayObject([TextStringObject("Print Queue")]), [], id="array"),
    pytest.param(ByteStringObject(bytes([0x00, 0x81, 0x8d])), [], id="undecodable-bytes"),
    pytest.param(TextStringObject("Müller, Ada; Rivera, Lucía"), ["Müller, Ada", "Rivera, Lucía"], id="text"),
])
def test_author_info_accepts_decoded_pdf_text(tmp_path, values, expected):
    source = tmp_path / "author-info.pdf"
    writer = PdfWriter()
    writer.add_blank_page(450, 600)
    writer.add_metadata({"/Title": "Resonator archive fixture", "/DOI": "10.1234/author-info"})
    writer._info.get_object()[NameObject("/Author")] = writer._add_object(values)
    writer.write(source)

    assert type(PdfReader(source).metadata["/Author"]) is type(values)
    metadata = inspect_pdf(source)["metadata"]
    assert metadata["authors"] == expected
    assert metadata["review"] is (not expected)


@pytest.mark.parametrize(("author_block", "embedded_title", "info_author", "xmp_author", "authors", "review"), [
    (
        ["Aidan REED", "Department of Physics, City University", "and",
         "Dana WONG", "Institute of Optics, London", "Received 13 June 1989"],
        "PII: 0301-0104(89)90013-X",
        None, None,
        ["Aidan REED", "Dana WONG"], True,
    ),
    (
        ["A. Jane Reed,1 Dana I. Wong,2", "Michael O. Lane,3 R. J. Gray1*",
         "Optical feedback controls the phase of a signal in a resonator."],
        "Transient response of an optical resonator",
        None, None,
        ["A. Jane Reed", "Dana I. Wong", "Michael O. Lane", "R. J. Gray"], False,
    ),
    (
        ["School of Physics, City University", "Abstract", "Aidan Reed"],
        "Transient response of an optical resonator",
        None, None,
        [], True,
    ),
    (
        ["Aidan Reed and Dana Wong", "Abstract"],
        "Transient response of an optical resonator",
        "Different Info Name", "Different XMP Name",
        ["Aidan Reed", "Dana Wong"], False,
    ),
    (
        ["By Dana Wong", "Abstract"],
        "Transient response of an optical resonator",
        "Different Info Name", None,
        ["Dana Wong"], False,
    ),
    (
        ["Aidan Reed", "Department of Physics, City University", "Abstract"],
        "Generic PDF title",
        "Different Info Name", None,
        ["Aidan Reed"], False,
    ),
    (
        ["Bandwidth Limits", "Abstract"],
        "Transient response of an optical resonator",
        "Aidan Reed", " ",
        ["Aidan Reed"], False,
    ),
    (
        ["Aidan Reed, Dana Wong,", "Abstract"],
        "Transient response of an optical resonator",
        "Aidan Reed; Dana Wong; Michael Lane", None,
        ["Aidan Reed", "Dana Wong", "Michael Lane"], False,
    ),
    (
        ["Aidan Reed, Dana Wong", "and Michael Lane", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed", "Dana Wong", "Michael Lane"], False,
    ),
    (
        ["Aidan Reed1, Dana Wong2", "Michael Lane3*", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed", "Dana Wong", "Michael Lane"], False,
    ),
    (
        ["Aidan Reed, Dana Wong", "Michael Lane", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed", "Dana Wong", "Michael Lane"], False,
    ),
    (
        ["By Aidan Reed", "Bandwidth Limits", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed"], False,
    ),
    (
        ["Aidan Reed, Dana Wong", "", "Results Summary", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed", "Dana Wong"], False,
    ),
    (
        ["AIDAN REED, Dana Wong", "Abstract"],
        "Transient response of an optical resonator",
        "Reed, Aidan; Wong, Dana; Lane, Michael", None,
        ["Reed, Aidan", "Wong, Dana", "Lane, Michael"], False,
    ),
    (
        ["Aidan Reed, Dana Wong,", "Abstract"],
        "Transient response of an optical resonator",
        None, None,
        ["Aidan Reed", "Dana Wong"], True,
    ),
])
def test_author_sources_follow_opening_page_byline(
    tmp_path, author_block, embedded_title, info_author, xmp_author, authors, review,
):
    source = tmp_path / "paper.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(450, 600)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }),
        }),
    })
    lines = [(9, 565, "Chemical Physics 139 1989 221-228"),
             (16, 520, "Transient response of"),
             (16, 500, "an optical resonator")]
    lines.extend((10, 473 - 13 * index, line) for index, line in enumerate(author_block))
    lines.append((10, 367, "Appendix heading"))
    contents = DecodedStreamObject()
    contents.set_data("\n".join(f"BT /F1 {size} Tf 50 {y} Td ({line}) Tj ET"
                                  for size, y, line in lines).encode("ascii"))
    page.replace_contents(contents)
    metadata = {"/Title": embedded_title, "/DOI": "10.1234/byline"}
    if info_author is not None:
        metadata["/Author"] = info_author
    writer.add_metadata(metadata)
    if xmp_author is not None:
        xmp = DecodedStreamObject()
        xmp.set_data((
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:creator><rdf:Seq><rdf:li>{xmp_author}</rdf:li></rdf:Seq></dc:creator>'
            '</rdf:Description></rdf:RDF>'
        ).encode())
        writer.root_object[NameObject("/Metadata")] = writer._add_object(xmp)
    writer.write(source)

    metadata = inspect_pdf(source, page_limit=1)["metadata"]
    assert metadata["title"] == (
        "Transient response of an optical resonator"
        if embedded_title.startswith("PII") else embedded_title
    )
    assert metadata["authors"] == authors
    assert metadata["review"] is review


def write_opening_pages(path, pages, *, title, embedded=None):
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for lines in pages:
        page = writer.add_blank_page(450, 600)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        contents = DecodedStreamObject()
        contents.set_data("\n".join(f"BT /F1 {size} Tf {x} {y} Td ({line}) Tj ET"
                                     for size, x, y, line in lines).encode("ascii"))
        page.replace_contents(contents)
    metadata = {"/Title": title, "/DOI": "10.1234/cover-sheet"}
    if embedded:
        metadata["/Author"] = embedded
    writer.add_metadata(metadata)
    writer.write(path)


ARTICLE_TITLE = "Carrier dynamics in an optical resonator"
COVER_SHEET = [(15, 55, 550, "Publisher cover sheet"), (10, 55, 500, "Copyright information for subscribers.")]


@pytest.mark.parametrize(("heading_size", "authors_on_page", "embedded", "expected"), [
    pytest.param(18, [(11, 55, 505, "Aidan Reed and Dana Wong")], "Archive Service",
                 ["Aidan Reed", "Dana Wong"], id="article-byline-after-cover"),
    pytest.param(18, [(11, 55, 505, "Aidan Reed and Dana Wong")], "Reed, Aidan; Wong, Dana; Green, Nora",
                 ["Reed, Aidan", "Wong, Dana", "Green, Nora"], id="fuller-embedded-authors"),
    pytest.param(11, [(11, 55, 505, "Aidan Reed and Dana Wong")], None,
                 [], id="running-title-and-name-shaped-body"),
    pytest.param(18, [(11, 55, 505, "Aidan Reed1,"), (11, 300, 505, "Dana Wong2")], None,
                 [], id="column-gutter-in-second-page-byline"),
])
def test_author_fallback_after_publisher_cover(tmp_path, heading_size, authors_on_page, embedded, expected):
    source = tmp_path / "covered-article.pdf"
    article = [(heading_size, 55, 550, ARTICLE_TITLE), *authors_on_page, (10, 55, 450, "Abstract")]
    write_opening_pages(source, [COVER_SHEET, article], title=ARTICLE_TITLE, embedded=embedded)
    expected_pages = [page.extract_text() for page in PdfReader(source).pages]

    parsed = inspect_pdf(source)

    assert parsed["metadata"]["title"] == ARTICLE_TITLE
    assert parsed["metadata"]["authors"] == expected
    assert parsed["metadata"]["review"] is (not expected)
    assert parsed["pages"] == expected_pages
    assert inspect_pdf(source, page_limit=1)["metadata"]["authors"] == (embedded.split("; ") if embedded else [])


@pytest.mark.parametrize(("first", "second", "expected"), [
    pytest.param(
        [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Nora Green and Hui Chen"), (10, 55, 450, "Abstract")],
        [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Aidan Reed and Dana Wong"), (10, 55, 450, "Abstract")],
        ["Nora Green", "Hui Chen"], id="primary-byline-keeps-priority",
    ),
    pytest.param(
        COVER_SHEET,
        [(18, 55, 550, "An unrelated optics article"), (11, 55, 505, "Aidan Reed and Dana Wong"),
         (10, 55, 450, "Abstract")],
        [], id="unrelated-second-page-title",
    ),
    pytest.param(
        [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Aidan Reed,"), (10, 55, 450, "Abstract")],
        [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Nora Green and Hui Chen"), (10, 55, 450, "Abstract")],
        ["Aidan Reed"], id="disagreeing-partial-primary-byline",
    ),
])
def test_author_fallback_stays_with_confirmed_article(tmp_path, first, second, expected):
    source = tmp_path / "article-with-opening-pages.pdf"
    third = [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Other Person and Different Person"),
             (10, 55, 450, "Abstract")]
    write_opening_pages(source, [first, second, third], title=ARTICLE_TITLE)

    parsed = inspect_pdf(source)

    assert parsed["metadata"]["authors"] == expected
    assert parsed["metadata"]["review"] is (len(expected) < 2)
    assert len(parsed["pages"]) == 3 and "Other Person" in parsed["pages"][2]


def test_import_recovers_authors_after_publisher_cover(tmp_path):
    source = tmp_path / "covered-article.pdf"
    article = [(18, 55, 550, ARTICLE_TITLE), (11, 55, 505, "Aidan Reed and Dana Wong"),
               (10, 55, 450, "Abstract")]
    write_opening_pages(source, [COVER_SHEET, article], title=ARTICLE_TITLE, embedded="Archive Service")
    original = source.read_bytes()
    app = create_app(tmp_path / "library", run_worker=False)

    with closing(app.state.library.store.db), TestClient(app) as client:
        imported = client.post("/api/v1/imports", headers={"X-Paper-Library": "1"},
                               files={"file": (source.name, original, "application/pdf")}).raise_for_status().json()
        saved = client.get(f"/api/v1/articles/{imported['id']}").raise_for_status().json()
        assert saved["title"] == ARTICLE_TITLE
        assert saved["authors"] == ["Aidan Reed", "Dana Wong"]
        assert client.get(f"/api/v1/attachments/{imported['attachment']}/pdf").raise_for_status().content == original


@pytest.mark.parametrize(("operators", "embedded", "authors", "review"), [
    pytest.param(
        ["BT /F1 11 Tf 209.1 468 Td (Aidan Reed1, Dana Wong2) Tj ET",
         "BT /F1 11 Tf 238.8 455 Td (Michael Lane3*) Tj ET"],
        None, ["Aidan Reed", "Dana Wong", "Michael Lane"], False, id="centered-wrap",
    ),
    pytest.param(
        ["BT /F1 1 Tf 11 0 0 11 209.1 468 Tm (Aidan Reed1, Dana Wong2) Tj ET",
         "BT /F1 1 Tf 11 0 0 11 238.8 455 Tm (Michael Lane3*) Tj ET"],
        None, ["Aidan Reed", "Dana Wong", "Michael Lane"], False, id="scaled-centered-wrap",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed1, ) Tj ET",
         "BT /F1 11 Tf 135.8 468 Td (Dana Wong2) Tj ET",
         "BT /F1 11 Tf 50 455 Td (Michael Lane3*) Tj ET"],
        None, ["Aidan Reed", "Dana Wong", "Michael Lane"], False, id="separate-spans-in-one-line",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed) Tj ET",
         "BT /F1 11 Tf 358 468 Td (Michael Lane) Tj ET"],
        "Aidan Reed; Michael Lane", ["Aidan Reed", "Michael Lane"], False, id="column-gutter",
    ),
    pytest.param(
        ["BT /F1 11 Tf 1 0 0 1 50 468 Tm (Aidan Reed) Tj "
         "1 0 0 1 358 468 Tm (Michael Lane) Tj ET"],
        "Aidan Reed; Michael Lane", ["Aidan Reed", "Michael Lane"], False, id="gutter-in-one-text-object",
    ),
    pytest.param(
        ["BT /F1 1 Tf 11 0 0 11 50 468 Tm (Aidan Reed) Tj "
         "11 0 0 11 358 468 Tm (Michael Lane) Tj ET"],
        "Aidan Reed; Michael Lane", ["Aidan Reed", "Michael Lane"], False, id="scaled-gutter-in-one-object",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed1, Dana Wong2) Tj ET",
         "BT /F1 11 Tf 350 468 Td (Noise Analysis) Tj ET"],
        None, [], True, id="column-heading-is-not-an-author",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed, Dana Wong,) Tj ET",
         "BT /F1 11 Tf 355 455 Td (Noise Analysis) Tj ET"],
        None, ["Aidan Reed", "Dana Wong"], True, id="trailing-comma-cannot-cross-gutter",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed, Dana Wong) Tj ET",
         "BT /F1 11 Tf 355 455 Td (and Noise Analysis) Tj ET"],
        None, ["Aidan Reed", "Dana Wong"], True, id="leading-conjunction-cannot-cross-gutter",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed, Dana Wong) Tj ET",
         "BT /F1 11 Tf 355 455 Td (and Noise Analysis) Tj ET"],
        "Aidan Reed; Dana Wong; Michael Lane", ["Aidan Reed", "Dana Wong", "Michael Lane"], True,
        id="embedded-authors-retained-with-uncertain-continuation",
    ),
    pytest.param(
        ["BT /F1 11 Tf 209.1 468 Td (Aidan Reed1, Dana Wong2,) Tj ET",
         "BT /F1 11 Tf 238.8 455 Td (and Michael Lane3*) Tj ET"],
        None, ["Aidan Reed", "Dana Wong", "Michael Lane"], False, id="centered-explicit-continuation",
    ),
    pytest.param(
        ["BT /F1 11 Tf 135.8 468 Td (Dana Wong) Tj ET",
         "BT /F1 11 Tf 50 468 Td (Aidan Reed, ) Tj ET"],
        None, ["Aidan Reed", "Dana Wong"], False, id="right-author-painted-first",
    ),
    pytest.param(
        ["BT /F1 11 Tf 1 0 0 1 135.8 468 Tm (Dana Wong) Tj "
         "1 0 0 1 50 468 Tm (Aidan Reed, ) Tj ET"],
        "Different Name", ["Aidan Reed", "Dana Wong"], False, id="right-author-painted-first-in-one-object",
    ),
    pytest.param(
        ["BT /F1 11 Tf 135.8 468 Td (Dana Wong) Tj ET",
         "BT /F1 11 Tf 50 468 Td (Aidan Reed) Tj ET"],
        "Aidan Reed; Dana Wong", ["Aidan Reed", "Dana Wong"], True, id="paint-order-without-separator-keeps-embedded",
    ),
    pytest.param(
        ["BT /F1 11 Tf 355 468 Td (Dana Wong) Tj ET",
         "BT /F1 11 Tf 50 468 Td (Aidan Reed, ) Tj ET"],
        None, [], True, id="paint-order-across-gutter-is-unverified",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed) Tj /F1 7 Tf 4 Ts (a) Tj "
         "0 Ts /F1 11 Tf (, Dana Marc) Tj /F1 7 Tf 4 Ts (b) Tj "
         "0 Ts /F1 11 Tf ( and Michael Lane) Tj /F1 7 Tf 4 Ts (a,b) Tj ET"],
        None, ["Aidan Reed", "Dana Marc", "Michael Lane"], False, id="raised-letter-affiliations",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed ) Tj /F1 7 Tf 4 Ts (1) Tj "
         "0 Ts /F1 11 Tf (, Dana Wong ) Tj /F1 7 Tf 4 Ts (2) Tj "
         "0 Ts /F1 11 Tf ( and Michael Lane) Tj ET"],
        None, ["Aidan Reed", "Dana Wong", "Michael Lane"], False, id="separated-raised-numbers",
    ),
    pytest.param(
        ["BT /F1 11 Tf 50 468 Td (Aidan Reed) Tj /F1 7 Tf (a) Tj "
         "/F1 11 Tf (, Dana Marc) Tj ET"],
        None, ["Aidan Reeda", "Dana Marc"], False, id="small-surname-letter-on-baseline",
    ),
])
def test_author_geometry_preserves_wrapped_names_and_column_boundaries(tmp_path, operators, embedded, authors, review):
    source = tmp_path / "author-layout.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(630, 600)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Courier"),
            }),
        }),
    })
    contents = DecodedStreamObject()
    contents.set_data("\n".join([
        "BT /F1 19 Tf 50 528 Td (Transient response of) Tj ET",
        "BT /F1 19 Tf 50 504 Td (an optical resonator) Tj ET",
        *operators,
        "BT /F1 9 Tf 50 427 Td (Department of Physics, City University) Tj ET",
        "BT /F1 10 Tf 48 395 Td (Abstract) Tj ET",
    ]).encode("ascii"))
    page.replace_contents(contents)
    metadata = {"/Title": "Transient response of an optical resonator", "/DOI": "10.1234/author-layout"}
    if embedded:
        metadata["/Author"] = embedded
    writer.add_metadata(metadata)
    writer.write(source)

    parsed = inspect_pdf(source, page_limit=1)
    assert parsed["pages"][0] == PdfReader(source).pages[0].extract_text()
    assert parsed["metadata"]["authors"] == authors
    assert parsed["metadata"]["review"] is review


def annotation_text(raw, annotation):
    length = raw.FPDFAnnot_GetStringValue(annotation, b"Contents", None, 0)
    characters = (ctypes.c_ushort * (length // 2))()
    raw.FPDFAnnot_GetStringValue(annotation, b"Contents", characters, length)
    return bytes(characters).decode("utf-16-le").rstrip("\0")


def test_image_only_page_supports_area_highlight_and_note_without_ocr(scan_pdf, tmp_path, monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    from pypdfium2 import raw

    monkeypatch.setattr("paper_library.pdfs.ocr_command", lambda: (None, None))
    result = inspect_pdf(scan_pdf, ocr="eng")
    assert result["pages"] == [""]
    assert result["metadata"]["review"]
    assert any("Tesseract" in message for message in result["warnings"])
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        attachment = library.import_pdf(scan_pdf, scan_pdf.name)["attachment"]
        scan_highlight = {**HIGHLIGHT, "quads": [20, 130, 300, 130, 20, 110, 300, 110]}
        scan_note = {**NOTE, "rect": [380, 100, 400, 120]}
        for item in (scan_highlight, scan_note):
            revision = library.attachment_state(attachment)[3]
            library.edit_annotation(attachment, None, item, revision)
        target = library.projected_path(attachment)
        assert target.read_bytes() != scan_pdf.read_bytes()

        with pdfium.PdfDocument(target) as reader:
            page = reader[0]
            assert raw.FPDFPage_GetAnnotCount(page.raw) == 2
            subtypes = set()
            for index in range(2):
                annotation = raw.FPDFPage_GetAnnot(page.raw, index)
                try:
                    subtype = raw.FPDFAnnot_GetSubtype(annotation)
                    subtypes.add(subtype)
                    if subtype == raw.FPDF_ANNOT_TEXT:
                        assert annotation_text(raw, annotation) == scan_note["text"]
                    else:
                        assert subtype == raw.FPDF_ANNOT_HIGHLIGHT
                        points = raw.FS_QUADPOINTSF()
                        assert raw.FPDFAnnot_GetAttachmentPoints(annotation, 0, ctypes.byref(points))
                        assert [points.x1, points.y1, points.x2, points.y2,
                                points.x3, points.y3, points.x4, points.y4] == scan_highlight["quads"]
                finally:
                    raw.FPDFPage_CloseAnnot(annotation)
            assert subtypes == {raw.FPDF_ANNOT_HIGHLIGHT, raw.FPDF_ANNOT_TEXT}
            with closing(page.render(draw_annots=False)) as plain, closing(page.render(draw_annots=True)) as marked:
                pixel = marked.get_posconv(page).to_bitmap(280, 120)
                before = plain.to_pil().convert("RGB").getpixel(pixel)
                after = marked.to_pil().convert("RGB").getpixel(pixel)
                assert before == (255, 255, 255)
                assert after[2] < after[0] and after != before


def test_scanned_page_is_locally_searchable_when_tesseract_is_installed(scan_pdf):
    if not ocr_command()[0]:
        pytest.skip("Tesseract is not installed")
    pytest.importorskip("pypdfium2")
    result = inspect_pdf(scan_pdf, ocr="eng")
    assert "research calibration reading" in result["pages"][0].casefold()


SCAN_ARTICLE_TITLE = "Optical resonance in thin films"
SCAN_ARTICLE_ROWS = [
    (70, 70, 28, "Optics Research Notes"),
    (70, 170, 56, SCAN_ARTICLE_TITLE),
    (70, 270, 36, "Ada Reed, Dana Wong"),
    (70, 325, 29, "Department of Physics, City University"),
    (70, 475, 32, "Abstract"),
    (70, 535, 29, "The calibration sample was measured at room temperature."),
]


def write_scanned_pages(source, pages, *, title=None, doi=None):
    if not ocr_command()[0]:
        pytest.skip("Tesseract is not installed")
    pytest.importorskip("pypdfium2")
    sizes = {size for rows in pages for _, _, size, _ in rows}
    for font_name in ("DejaVuSans.ttf", "arial.ttf"):
        try:
            fonts = {size: ImageFont.truetype(font_name, size) for size in sizes}
            break
        except OSError:
            continue
    else:
        fonts = {size: ImageFont.load_default(size=size) for size in sizes}
    with ExitStack() as stack, BytesIO() as buffer:
        images = []
        for rows in pages:
            image = stack.enter_context(Image.new("RGB", (1240, 1500), "white"))
            draw = ImageDraw.Draw(image)
            for left, top, size, text in rows:
                draw.text((left, top), text, fill="black", font=fonts[size])
            images.append(image)
        metadata = {"title": title} if title else {}
        images[0].save(buffer, "PDF", resolution=144.0, save_all=True, append_images=images[1:], **metadata)
        original = buffer.getvalue()
    if doi:
        writer = PdfWriter(clone_from=BytesIO(original))
        writer.add_metadata({"/DOI": doi})
        with BytesIO() as buffer:
            writer.write(buffer)
            original = buffer.getvalue()
    source.write_bytes(original)
    return original


def test_scanned_opening_page_recovers_printed_title_and_byline(tmp_path):
    source = tmp_path / "scanned-research-paper.pdf"
    original = write_scanned_pages(source, [SCAN_ARTICLE_ROWS])
    reader = PdfReader(source)
    assert not reader.pages[0].extract_text().strip()
    assert not reader.metadata.title and not reader.metadata.author

    app = create_app(tmp_path / "library", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        imported = client.post("/api/v1/imports", headers={"X-Paper-Library": "1"},
                               files={"file": (source.name, original, "application/pdf")}).raise_for_status().json()
        attachment = f"/api/v1/attachments/{imported['attachment']}"
        base = hashlib.sha256(original).hexdigest()
        [page] = client.get(f"{attachment}/text", params={"base": base}).raise_for_status().json()["pages"]
        assert " ".join(page["text"].split()) == " ".join(row[-1] for row in SCAN_ARTICLE_ROWS)
        saved = client.get(f"/api/v1/articles/{imported['id']}").raise_for_status().json()
        assert saved["title"] == SCAN_ARTICLE_TITLE
        assert saved["authors"] == ["Ada Reed", "Dana Wong"]
        assert saved["review"] is True
        matches = client.get("/api/v1/library", params={"query": "calibration"}).raise_for_status().json()["articles"]
        assert [match["id"] for match in matches] == [imported["id"]]
        assert client.get(f"{attachment}/pdf").raise_for_status().content == original
    assert source.read_bytes() == original


def test_scanned_columns_do_not_join_names_across_a_gutter(tmp_path):
    source = tmp_path / "scanned-column-headings.pdf"
    rows = [*SCAN_ARTICLE_ROWS[:2], (70, 270, 36, "Ada Reed,"), (770, 270, 36, "Dana Wong"),
            *SCAN_ARTICLE_ROWS[4:]]
    original = write_scanned_pages(source, [rows])
    result = inspect_pdf(source, ocr="eng")
    assert " ".join(result["pages"][0].split()) == " ".join(row[-1] for row in rows)
    assert result["metadata"]["title"] == SCAN_ARTICLE_TITLE
    assert result["metadata"]["authors"] == []
    assert result["metadata"]["review"] is True
    assert source.read_bytes() == original


def test_scanned_second_page_recovers_byline_after_publisher_cover(tmp_path):
    source = tmp_path / "scanned-article-with-publisher-cover.pdf"
    doi = "10.1234/scan-fixture"
    cover = [
        (70, 95, 34, "Publisher cover sheet"),
        (70, 165, 29, "This page was added with the archived copy."),
    ]
    original = write_scanned_pages(source, [cover, SCAN_ARTICLE_ROWS], title=SCAN_ARTICLE_TITLE, doi=doi)
    assert not PdfReader(source).metadata.author
    app = create_app(tmp_path / "library", run_worker=False)
    with closing(app.state.library.store.db), TestClient(app) as client:
        imported = client.post("/api/v1/imports", headers={"X-Paper-Library": "1"},
                               files={"file": (source.name, original, "application/pdf")}).raise_for_status().json()
        attachment = f"/api/v1/attachments/{imported['attachment']}"
        base = hashlib.sha256(original).hexdigest()
        pages = client.get(f"{attachment}/text", params={"base": base}).raise_for_status().json()["pages"]
        assert [" ".join(page["text"].split()) for page in pages] == [
            " ".join(row[-1] for row in rows) for rows in (cover, SCAN_ARTICLE_ROWS)
        ]
        saved = client.get(f"/api/v1/articles/{imported['id']}").raise_for_status().json()
        assert saved["title"] == SCAN_ARTICLE_TITLE
        assert saved["doi"] == doi
        assert saved["authors"] == ["Ada Reed", "Dana Wong"]
        assert saved["review"] is True
        assert client.get(f"{attachment}/pdf").raise_for_status().content == original
    assert source.read_bytes() == original


def test_encrypted_pdf_is_preserved_and_protected_from_annotation_writes(tmp_path):
    source = tmp_path / "locked.pdf"
    writer = PdfWriter()
    writer.add_blank_page(450, 600)
    writer.encrypt("fixture password")
    writer.write(source)
    assert inspect_pdf(source)["readonly"]
    target = tmp_path / "unchanged-copy.pdf"
    render_pdf(source, [], target)
    original_bytes = source.read_bytes()
    assert target.read_bytes() == original_bytes
    with pytest.raises(ValueError, match="password protected"):
        render_pdf(source, [NOTE], target)
    assert source.read_bytes() == target.read_bytes() == original_bytes


def signed_pdf(tmp_path, openssl):
    writer = PdfWriter()
    writer.add_blank_page(450, 600)
    byte_range = [0, 1000000000, 1000000000, 1000000000]
    signature = DictionaryObject({
        NameObject("/Type"): NameObject("/Sig"),
        NameObject("/Filter"): NameObject("/Adobe.PPKLite"),
        NameObject("/SubFilter"): NameObject("/adbe.pkcs7.detached"),
        NameObject("/ByteRange"): ArrayObject([NumberObject(value) for value in byte_range]),
        NameObject("/Contents"): ByteStringObject(b"\xaa" * 4096),
    })
    widget = writer.add_annotation(0, DictionaryObject({
        NameObject("/Subtype"): NameObject("/Widget"),
        NameObject("/FT"): NameObject("/Sig"),
        NameObject("/T"): TextStringObject("Test signature"),
        NameObject("/Rect"): RectangleObject((0, 0, 0, 0)),
        NameObject("/V"): signature,
    }))
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
        NameObject("/Fields"): ArrayObject([widget.indirect_reference]),
        NameObject("/SigFlags"): NumberObject(3),
    })
    buffer = BytesIO()
    writer.write(buffer)
    template = buffer.getvalue()
    placeholder = b"<" + b"aa" * 4096 + b">"
    start = template.index(placeholder)
    end = start + len(placeholder)
    old = b"/ByteRange [ 0 1000000000 1000000000 1000000000 ]"
    replacement = f"/ByteRange [ 0 {start:010d} {end:010d} {len(template) - end:010d} ]".encode("ascii")
    assert old in template and len(replacement) == len(old)
    unsigned = template.replace(old, replacement, 1)

    covered = tmp_path / "signed-content.bin"
    content = unsigned[:start] + unsigned[end:]
    covered.write_bytes(content)
    config = tmp_path / "openssl.cnf"
    config.write_text("[req]\ndistinguished_name = subject\n[subject]\n", encoding="ascii")
    key, cert, cms = (tmp_path / name for name in ("fixture-key.pem", "fixture-cert.pem", "signature.der"))
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(config), "-subj", "/CN=Elementley fixture", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True, timeout=30)
    subprocess.run([openssl, "cms", "-sign", "-binary", "-in", str(covered), "-signer", str(cert),
                    "-inkey", str(key), "-outform", "DER", "-out", str(cms)],
                   check=True, capture_output=True, timeout=30)
    payload = cms.read_bytes().hex().encode("ascii")
    assert len(payload) <= len(placeholder) - 2
    source = tmp_path / "signed.pdf"
    source.write_bytes(unsigned[:start] + b"<" + payload.ljust(len(placeholder) - 2, b"0") + b">" + unsigned[end:])

    signed = PdfReader(source).get_fields()["Test signature"]["/V"]
    assert list(signed["/ByteRange"]) == [0, start, end, len(template) - end]
    assert bytes(signed["/Contents"]).startswith(cms.read_bytes())
    source_bytes = source.read_bytes()
    assert source_bytes[:start] + source_bytes[end:] == content
    verification = subprocess.run([openssl, "cms", "-verify", "-binary", "-inform", "DER", "-noverify",
                                   "-in", str(cms), "-content", str(covered)],
                                  check=True, capture_output=True, timeout=30)
    assert verification.stdout == content
    return source


def test_signed_pdf_remains_read_only_and_preserves_its_signature(tmp_path):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL is needed for the signed PDF fixture")
    source = signed_pdf(tmp_path, openssl)
    original = source.read_bytes()
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        attachment = library.import_pdf(source, source.name)["attachment"]
        _, _, _, revision, readonly = library.attachment_state(attachment)
        assert readonly
        with pytest.raises(ValueError, match="read only"):
            library.edit_annotation(attachment, None, NOTE, revision)
        assert source.read_bytes() == library.projected_path(attachment).read_bytes() == original

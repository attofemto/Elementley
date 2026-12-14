from io import BytesIO

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from paper_library.api import create_app


def pdf_fixture(text):
    writer = PdfWriter()
    page = writer.add_blank_page(450, 700)
    key = NameObject
    font = DictionaryObject({key("/Type"): key("/Font"), key("/Subtype"): key("/Type1"), key("/BaseFont"): key("/Helvetica")})
    page[key("/Resources")] = DictionaryObject({key("/Font"): DictionaryObject({key("/F1"): font})})
    contents = DecodedStreamObject()
    contents.set_data(f"BT /F1 14 Tf 50 640 Td ({text}) Tj ET".encode("ascii"))
    page.replace_contents(contents)
    writer.add_metadata({"/Title": "Reader indexed text fixture"})
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


def test_reader_indexed_text_tracks_attachment_content(tmp_path):
    app = create_app(tmp_path / "reader-find", run_worker=False)
    headers = {"X-Paper-Library": "1"}
    with TestClient(app) as client:
        imported = client.post("/api/v1/imports", headers=headers, files={
            "file": ("fixture.pdf", pdf_fixture("The original fixture has searchable text."), "application/pdf"),
        })
        assert imported.status_code == 200
        prefix = f"/api/v1/attachments/{imported.json()['attachment']}"
        state = client.get(prefix + "/annotations").json()
        indexed = client.get(prefix + "/text", params={"base": state["base"]})
        assert indexed.status_code == 200
        assert "original fixture" in indexed.json()["pages"][0]["text"]

        replaced = client.post(prefix + "/replace", headers=headers, data={"expected_base": state["base"]}, files={
            "file": ("replacement.pdf", pdf_fixture("The replacement fixture has independent text."), "application/pdf"),
        })
        assert replaced.status_code == 200
        assert client.get(prefix + "/text", params={"base": state["base"]}).status_code == 409
        current = client.get(prefix + "/annotations").json()
        indexed = client.get(prefix + "/text", params={"base": current["base"]})
        assert indexed.status_code == 200
        assert "replacement fixture" in indexed.json()["pages"][0]["text"]

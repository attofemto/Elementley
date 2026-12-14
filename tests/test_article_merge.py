from contextlib import ExitStack, closing

import pytest
from pypdf import PdfReader, PdfWriter

from paper_library.library import Library, MetadataChanged
from test_sync import DavFolder
from verify_latex_collection import collection_bibliography


def pdf_fixture(root, name):
    path = root / f"{name}.pdf"
    writer = PdfWriter()
    writer.add_blank_page(350, 480)
    writer.add_metadata({"/Title": name})
    writer.write(path)
    return path


def reference(library, title, *, collection=None, **metadata):
    return library.create_reference({"title": title, **metadata}, collection)


def attach(library, article, path):
    return library.attach_main_pdf(article, path, path.name)


def add_note(library, attachment, title):
    return library.edit_annotation(attachment, None, {
        "type": "note", "page": 0, "rect": [15, 20, 33, 38], "text": title,
    }, library.attachment_state(attachment)[3])


def physical_notes(library, attachment):
    with library.projected_path(attachment).open("rb") as stream:
        annotations = PdfReader(stream).pages[0].get("/Annots", [])
        return sorted(str(item.get_object()["/Contents"]) for item in annotations)


def sync(cloud, library):
    result = cloud.sync(library.store)
    library.store.mark_published(result["published"])
    if result["downloaded"]:
        library.reconcile()
    return result


def test_merge_preserves_primary_metadata_files_annotations_and_recoverable_sources(tmp_path):
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        first = library.set_collection(None, "Primary collection", None)["id"]
        second = library.set_collection(None, "Child collection", first)["id"]
        third = library.set_collection(None, "Source-only collection", None)["id"]
        primary = reference(library, "Curated primary", collection=first, citation_key="Shi2025", year=2025,
                            authors=["Shi, A."], tags=["curated"], favorite=True)
        source = reference(library, "Uncurated source", collection=second, citation_key="Shi2025", year=2023)
        another = reference(library, "An additional source", collection=third, citation_key="Shi2025")
        shared = pdf_fixture(tmp_path, "same-base")
        unique = pdf_fixture(tmp_path, "excluded-file")
        extra = tmp_path / "experiment.csv"
        extra.write_text("sample,value\noptics,22\n", encoding="utf-8")
        current_main = attach(library, primary, shared)
        reused = attach(library, source, shared)
        separated = attach(library, another, shared)
        excluded = library.add_supplement(source, unique, unique.name)
        supplied = library.add_supplement(another, extra, extra.name)
        for key, text in [(current_main, "Primary mark"), (reused, "First source mark"),
                          (separated, "Second source mark"), (excluded, "Original-only mark")]:
            add_note(library, key, text)

        preview = library.preview_article_merge(primary, [source, another])
        assert preview["primary"] == {"id": primary, "title": "Curated primary", "citation_key": "Shi2025"}
        files = {item["id"]: item for item in preview["attachments"]}
        assert files[reused]["duplicate_of"] == files[separated]["duplicate_of"] == current_main
        assert files[reused]["annotation_count"] == files[separated]["annotation_count"] == 1
        assert files[excluded]["action"] == files[supplied]["action"] == "add"
        assert files[supplied]["is_pdf"] is False
        assert {item["id"] for item in preview["collections"]} == {first, second, third}
        choices = {separated: "keep_separate", excluded: "skip"}
        cursor = len(library.store.commits())
        report = library.merge_articles(primary, [source, another], choices, preview["token"])

        assert report == {"primary": primary, "archived": sorted([source, another]), "attachments_added": 2,
                          "attachments_reused": 1, "attachments_skipped": 1, "annotations_added": 2,
                          "memberships_added": 2, "already_merged": False, "warnings": []}
        assert len(library.store.commits()) == cursor + 1
        record = library.article(primary)
        assert {field: record[field] for field in ("title", "authors", "year", "tags", "citation_key", "favorite")} == {
            "title": "Curated primary", "authors": ["Shi, A."], "year": 2025, "tags": ["curated"],
            "citation_key": "Shi2025", "favorite": True,
        }
        assert record["attachments"][0]["id"] == current_main and record["attachments"][0]["role"] == "main"
        assert physical_notes(library, current_main) == ["First source mark", "Primary mark"]
        copies = {item["is_pdf"]: item for item in record["attachments"][1:]}
        assert copies[True]["base"] == record["attachments"][0]["base"] and copies[True]["role"] == "supplement"
        assert physical_notes(library, copies[True]["id"]) == ["Second source mark"]
        assert library.download_attachment(copies[False]["id"])[0].read_bytes() == extra.read_bytes()
        assert all(primary in library.memberships()[key] for key in (first, second, third))
        assert not library.duplicate_citation_keys(library.store.entities("article"))
        for collection in (first, second, third):
            export = collection_bibliography(library, collection)
            assert "Curated primary" in export.read_text(encoding="utf-8")

        for key, attachment, text in [(source, reused, "First source mark"), (another, separated, "Second source mark")]:
            archived = library.article(key)
            assert archived["trashed"] and archived["merged_into"] == primary
            assert archived["attachments"][0]["id"] == attachment
            assert physical_notes(library, attachment) == [text]
        assert physical_notes(library, excluded) == ["Original-only mark"]
        assert library.merge_articles(primary, [another, source], choices, preview["token"])["already_merged"]
        assert len(library.store.commits()) == cursor + 1
        library.set_trashed(source, False, library.article(source)["field_versions"]["trashed"])
        assert not library.article(source)["trashed"]
        assert physical_notes(library, excluded) == ["Original-only mark"]


def test_merge_uses_a_selected_source_main_and_detects_a_stale_or_missing_file(tmp_path):
    library = Library(tmp_path / "device")
    with closing(library.store.db):
        primary = reference(library, "Metadata-only primary", citation_key="Fixture2026")
        source = reference(library, "Source with a main PDF")
        path = pdf_fixture(tmp_path, "main")
        attachment = attach(library, source, path)
        base = library.article(source)["attachments"][0]["base"]
        supplement = library.add_supplement(primary, path, path.name)
        add_note(library, attachment, "Source note")
        preview = library.preview_article_merge(primary, [source])
        assert preview["attachments"][0]["duplicate_of"] == supplement
        library.patch_article(primary, {"title": "Primary after preview"})
        history = library.store.commits()
        with pytest.raises(MetadataChanged, match="Preview the merge again"):
            library.merge_articles(primary, [source], {}, preview["token"])
        assert library.store.commits() == history and not library.article(source)["trashed"]

        preview = library.preview_article_merge(primary, [source])
        library.store.blob(base).unlink()
        with pytest.raises(ValueError, match="local attachment object is missing"):
            library.merge_articles(primary, [source], {}, preview["token"])
        assert library.store.commits() == history and not library.article(source)["trashed"]
        library.store_file(path, expected=base)
        report = library.merge_articles(primary, [source], {}, preview["token"])
        assert report["attachments_reused"] == 1 and report["attachments_added"] == 0
        only, = library.article(primary)["attachments"]
        assert only["id"] == supplement and only["role"] == "main"
        assert physical_notes(library, supplement) == ["Source note"]


@pytest.mark.parametrize("order", [(0, 1, 0), (1, 0, 1)])
@pytest.mark.parametrize("action", ["competing-primary", "source-annotation"])
def test_concurrent_merge_keeps_competing_targets_and_source_updates(tmp_path, order, action):
    cloud = DavFolder()
    with ExitStack() as stack:
        devices = [Library(tmp_path / role) for role in ("first", "second", "fresh")]
        for library in devices:
            stack.callback(library.store.db.close)
        a, b, fresh = devices
        primary = reference(a, "First primary")
        alternate = reference(a, "Second primary")
        source = reference(a, "Recoverable source")
        attachment = attach(a, source, pdf_fixture(tmp_path, "original"))
        add_note(a, attachment, "Original source annotation")
        assert sync(cloud, a)["uploaded"] == sync(cloud, b)["downloaded"] == 5

        preview = a.preview_article_merge(primary, [source])
        a.merge_articles(primary, [source], {}, preview["token"])
        if action == "competing-primary":
            preview = b.preview_article_merge(alternate, [source])
            b.merge_articles(alternate, [source], {}, preview["token"])
        else:
            add_note(b, attachment, "Peer note written offline")
        for index in order:
            assert sync(cloud, devices[index])["status"] == "ok"
        assert sync(cloud, fresh)["downloaded"] == 7

        for library in devices:
            kept, = library.article(primary)["attachments"]
            archived = library.article(source)
            assert kept["role"] == "main"
            assert physical_notes(library, kept["id"]) == ["Original source annotation"]
            if action == "competing-primary":
                assert {item["value"] for item in archived["conflicts"]["merged_into"]} == {primary, alternate}
                assert archived["trashed"] and archived["merged_into"] is None
                other, = library.article(alternate)["attachments"]
                assert physical_notes(library, other["id"]) == ["Original source annotation"]
            else:
                assert {item["value"] for item in archived["conflicts"]["trashed"]} == {False, True}
                assert not archived["trashed"] and archived["merged_into"] == primary
                assert physical_notes(library, attachment) == ["Original source annotation", "Peer note written offline"]

import hashlib
from contextlib import closing
from pathlib import Path

import pytest

from paper_library import library as implementation
from paper_library.library import Library
from paper_library.store import new_id, operation


def export_root(library):
    return Path(library.settings()["bibtex"])


def projection(library, collection):
    return library.store.get_record("projections", f"bib:{collection}")


def legacy_export(library, collection):
    root = export_root(library)
    current = root / projection(library, collection)["relative"]
    previous = root / f"collection-{collection}.bib"
    data = current.read_bytes()
    current.rename(previous)
    library.store.record("projections", f"bib:{collection}", {
        "kind": "bibtex", "relative": previous.name, "digest": hashlib.sha256(data).hexdigest(),
    })
    return previous, data


def add_reference(library, collection, title="First paper", key="Shared2026"):
    library.create_reference({"title": title, "authors": ["Author, Anna"], "year": 2026,
                              "citation_key": key}, collection)


def test_readable_bibtex_names_are_unique_portable_and_pinned(tmp_path):
    library = Library(tmp_path / "library")
    with closing(library.store.db):
        root = export_root(library)
        external = root / "pulse-characterization.bib"
        external.write_bytes(b"my bibliography")

        pulse = library.set_collection(None, "Pulse characterization", None)["id"]
        winter = library.set_collection(None, "Expériments: winter 17/18", None)["id"]
        materials = library.set_collection(None, "Materials", None)["id"]
        duplicate = library.set_collection(None, "materials", None)["id"]
        reserved = library.set_collection(None, "NUL", None)["id"]
        expected = {
            pulse: f"Pulse-characterization-{pulse[:8]}.bib",
            winter: "Experiments-winter-17-18.bib",
            materials: "Materials.bib",
            duplicate: f"materials-{duplicate[:8]}.bib",
            reserved: "Collection-NUL.bib",
        }
        assert {collection: projection(library, collection)["relative"] for collection in expected} == expected
        assert {path.name for path in root.glob("*.bib")} == {*expected.values(), external.name}
        library.set_collection(winter, "Renamed collection", None)
        add_reference(library, winter, key="Pinned2026")
        assert b"{Pinned2026," in (root / expected[winter]).read_bytes()
        assert not (root / "Renamed-collection.bib").exists()
        assert external.read_bytes() == b"my bibliography"


def test_migration_preserves_frozen_and_stale_exports(tmp_path):
    library = Library(tmp_path / "library")
    with closing(library.store.db):
        stale = library.set_collection(None, "Review keys", None)["id"]
        archived = library.set_collection(None, "Frozen branch", None)["id"]
        child = library.set_collection(None, "Frozen child", archived)["id"]
        add_reference(library, stale)
        add_reference(library, child, key="Frozen2026")
        removed = library.store.entity("collection", archived, include_versions=True)
        library.set_collection_removed(archived, True, removed["field_versions"]["removed"])
        previous = {collection: legacy_export(library, collection) for collection in (stale, archived, child)}
        library.store.commit(library.reference_operations(new_id(), {
            "title": "Conflicting citation key", "authors": ["Author, Bob"], "year": 2026,
            "citation_key": "Shared2026",
        }, stale))

        library.refresh_bibtex()

        root = export_root(library)
        for collection, name in [(stale, "Review-keys.bib"), (archived, "Frozen-branch.bib"),
                                 (child, "Frozen-child.bib")]:
            original, data = previous[collection]
            assert (root / name).read_bytes() == data
            assert not original.exists()
            assert projection(library, collection)["previous_relative"] == original.name
        assert "duplicate or invalid citation keys" in library.warnings[f"bib:{stale}"]


def test_edited_and_unmanaged_legacy_exports_are_preserved(tmp_path):
    library = Library(tmp_path / "library")
    with closing(library.store.db):
        root = export_root(library)
        edited = library.set_collection(None, "Edited export", None)["id"]
        old_path, _ = legacy_export(library, edited)
        old_path.write_bytes(b"locally edited")
        untracked = new_id()
        unmanaged = root / f"collection-{untracked}.bib"
        unmanaged.write_bytes(b"unmanaged export")
        library.store.commit([operation("collection", untracked, "name", "Unmanaged export")])

        library.refresh_bibtex()

        assert old_path.read_bytes() == b"locally edited"
        assert unmanaged.read_bytes() == b"unmanaged export"
        assert (root / "Edited-export.bib").is_file()
        assert (root / "Unmanaged-export.bib").is_file()


@pytest.mark.parametrize("phase", ["publish", "record", "remove"])
def test_legacy_migration_resumes_after_interruption(tmp_path, monkeypatch, phase):
    home = tmp_path / "library"
    library = Library(home)
    with closing(library.store.db):
        root = export_root(library)
        collection = library.set_collection(None, "Resume test", None)["id"]
        add_reference(library, collection)
        source, data = legacy_export(library, collection)
        target = root / "Resume-test.bib"
        key = f"bib:{collection}"
        original_record = library.store.record
        original_unlink = Path.unlink

        def interrupted_publish(*args):
            raise OSError("interrupted before link")

        def interrupted_record(table, record_key, value):
            if record_key == key and value.get("remove_previous"):
                raise OSError("interrupted before recording the new filename")
            original_record(table, record_key, value)

        def interrupted_unlink(path, *args, **kwargs):
            if path == source:
                raise OSError("interrupted before removing the old filename")
            return original_unlink(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            if phase == "publish":
                patch.setattr(implementation, "publish_new", interrupted_publish)
            elif phase == "record":
                patch.setattr(library.store, "record", interrupted_record)
            else:
                patch.setattr(Path, "unlink", interrupted_unlink)
            library.refresh_bibtex()
        assert source.read_bytes() == data
        assert key in library.warnings
        pending = projection(library, collection)
        if phase == "remove":
            assert pending["remove_previous"] and pending["relative"] == target.name
        else:
            assert pending["pending_relative"] == target.name
        if phase == "publish":
            assert not target.exists()
            target.write_bytes(data)
        else:
            assert target.samefile(source)

    reopened = Library(home)
    with closing(reopened.store.db):
        reopened.refresh_bibtex()
        saved = projection(reopened, collection)
        expected = f"Resume-test-{collection[:8]}.bib" if phase == "publish" else target.name
        assert saved["relative"] == expected
        assert saved["previous_relative"] == source.name
        assert "pending_relative" not in saved and "remove_previous" not in saved
        assert not source.exists()
        assert (root / expected).read_bytes() == data
        assert target.read_bytes() == data
        assert {path.name for path in root.glob("*.bib")} == {expected, target.name}


def test_migration_leaves_existing_symlinks_untouched(tmp_path):
    library = Library(tmp_path / "library")
    with closing(library.store.db):
        root = export_root(library)
        collection = library.set_collection(None, "Linked target", None)["id"]
        source, data = legacy_export(library, collection)
        outside = tmp_path / "outside.bib"
        outside.write_bytes(b"outside export")
        link = root / "Linked-target.bib"
        try:
            link.symlink_to(outside)
        except (NotImplementedError, OSError):
            pytest.skip("This Windows session cannot create file symlinks")

        library.refresh_bibtex()

        assert link.is_symlink() and outside.read_bytes() == b"outside export"
        assert not source.exists()
        assert (root / f"Linked-target-{collection[:8]}.bib").read_bytes() == data

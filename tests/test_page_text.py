import sqlite3
from contextlib import closing

import pytest

from paper_library.store import Store


FIRST = "1" * 64
SECOND = "2" * 64
UNINDEXED = "3" * 64
PROFILE = "legacy OCR profile"


def write_legacy_pages(db, digest, body, profile=PROFILE):
    with db:
        db.execute("DELETE FROM pages WHERE digest=?", (digest,))
        db.executemany("INSERT INTO pages VALUES(?, ?, ?)",
                       [(digest, page, text) for page, text in enumerate(body)])
        db.execute("INSERT OR REPLACE INTO indexed VALUES(?, ?)", (digest, profile))


def legacy_database(root):
    root.mkdir()
    path = root / "library.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE indexed(digest TEXT PRIMARY KEY, ocr TEXT NOT NULL)")
        db.execute("""
            CREATE VIRTUAL TABLE pages USING fts5(
                digest UNINDEXED, page UNINDEXED, body, tokenize='unicode61 remove_diacritics 2'
            )
        """)
        write_legacy_pages(db, FIRST, ["Cavity résumé", "", "Interferometer notes"])
        write_legacy_pages(db, SECOND, ["A shared interferometer measurement"])
    return path


def test_legacy_pages_upgrade_preserves_order_and_search_uses_indexed_lookup(tmp_path):
    root = tmp_path / "library"
    path = legacy_database(root)
    with closing(sqlite3.connect(path)) as db:
        baseline = db.execute("""
            SELECT digest, page, snippet(pages, 2, '', '', ' … ', 18)
            FROM pages WHERE pages MATCH 'interferometer' ORDER BY rank
        """).fetchall()
    store = Store(root)
    with closing(store.db):
        statements = []
        store.db.set_trace_callback(statements.append)
        try:
            assert store.page_text(FIRST) == [(0, "Cavity résumé"), (1, ""), (2, "Interferometer notes")]
            assert store.page_text(UNINDEXED) == []
        finally:
            store.db.set_trace_callback(None)
        assert store.indexed(FIRST, PROFILE)
        reads = [sql for sql in statements if "FROM page_lookup CROSS JOIN pages" in sql]
        assert len(reads) == 2
        for read in reads:
            plan = [detail for *_, detail in store.db.execute("EXPLAIN QUERY PLAN " + read)]
            assert any("SEARCH page_lookup USING PRIMARY KEY" in detail for detail in plan)
            assert any("SCAN pages VIRTUAL TABLE INDEX" in detail and detail.endswith(":=") for detail in plan)
        assert store.snippets("interferometer") == {
            digest: [{"page": page, "text": text}] for digest, page, text in baseline
        }
        assert list(store.snippets("interferometer")) == [row[0] for row in baseline]
        assert store.snippets("resume", digests={FIRST})[FIRST][0]["page"] == 0


def test_index_replacement_and_interrupted_retry_keep_both_page_views_consistent(tmp_path):
    root = tmp_path / "library"
    store = Store(root)
    with closing(store.db):
        store.index(FIRST, ["Original optics", "Elsewhere"], PROFILE)
        store.index(SECOND, ["Unchanged microscopy"], PROFILE)
        revision = store.search_revision

        def partial_source():
            yield "Partially written indexing attempt"
            raise RuntimeError("Interrupted page indexing")

        with pytest.raises(RuntimeError, match="Interrupted page indexing"):
            store.index(FIRST, partial_source(), "changed")
        assert store.search_revision == revision and store.indexed(FIRST, PROFILE)
        assert store.page_text(FIRST) == [(0, "Original optics"), (1, "Elsewhere")]
        assert not store.snippets("partially")

        store.index(FIRST, ["Verified replacement spectroscopy", ""], "changed")
        assert store.indexed(FIRST, "changed") and store.search_revision == revision + 1
        assert store.page_text(FIRST) == [(0, "Verified replacement spectroscopy"), (1, "")]
        assert store.page_text(SECOND) == [(0, "Unchanged microscopy")]
        assert not store.snippets("original") and store.snippets("spectroscopy")[FIRST][0]["page"] == 0

        store.index(FIRST, [], "empty result")
        assert store.page_text(FIRST) == [] and store.indexed(FIRST, "empty result")
        assert not store.snippets("spectroscopy") and not store.db.execute("SELECT 1 FROM page_lookup_dirty").fetchall()
    reopened = Store(root)
    with closing(reopened.db):
        assert reopened.page_text(FIRST) == []
        assert reopened.page_text(SECOND) == [(0, "Unchanged microscopy")]


def test_legacy_writer_remains_readable_and_restart_repairs_only_dirty_mappings(tmp_path):
    root = tmp_path / "library"
    path = legacy_database(root)
    store = Store(root)
    with closing(store.db), closing(sqlite3.connect(path)) as legacy:
        original_other = store.db.execute("SELECT page_rowid FROM page_lookup WHERE digest=?", (SECOND,)).fetchall()
        write_legacy_pages(legacy, FIRST, ["Previous version wrote new comments"], "revised")
        write_legacy_pages(legacy, UNINDEXED, ["Another legacy indexed paper"], "revised")
        assert store.page_text(FIRST) == [(0, "Previous version wrote new comments")]
        assert store.page_text(UNINDEXED) == [(0, "Another legacy indexed paper")]
        assert store.indexed(FIRST, "revised")
        assert {row[0] for row in store.db.execute("SELECT digest FROM page_lookup_dirty")} == {FIRST, UNINDEXED}

    reopened = Store(root)
    with closing(reopened.db):
        assert not reopened.db.execute("SELECT 1 FROM page_lookup_dirty").fetchall()
        assert reopened.page_text(FIRST) == [(0, "Previous version wrote new comments")]
        assert reopened.page_text(UNINDEXED) == [(0, "Another legacy indexed paper")]
        assert reopened.db.execute("SELECT page_rowid FROM page_lookup WHERE digest=?", (SECOND,)).fetchall() == original_other


def test_interrupted_legacy_backfill_rolls_back_and_can_retry(tmp_path, monkeypatch):
    root = tmp_path / "library"
    path = legacy_database(root)
    connect = sqlite3.connect
    connections = []

    class InterruptedConnection(sqlite3.Connection):
        def execute(self, statement, *args):
            cursor = super().execute(statement, *args)
            if statement.startswith("INSERT INTO page_lookup SELECT"):
                raise sqlite3.OperationalError("Interrupted page lookup migration")
            return cursor

    def open_interrupted(*args, **kwargs):
        db = connect(*args, **kwargs, factory=InterruptedConnection)
        connections.append(db)
        return db

    with monkeypatch.context() as fault:
        fault.setattr(sqlite3, "connect", open_interrupted)
        with pytest.raises(sqlite3.OperationalError, match="Interrupted page lookup migration"):
            Store(root)
    for db in connections:
        db.close()
    with closing(connect(path)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='page_lookup'").fetchone()
        assert db.execute("SELECT count(*) FROM pages").fetchone() == (4,)

    store = Store(root)
    with closing(store.db):
        assert store.page_text(FIRST) == [(0, "Cavity résumé"), (1, ""), (2, "Interferometer notes")]
        assert store.db.execute("SELECT count(*) FROM page_lookup").fetchone() == (4,)

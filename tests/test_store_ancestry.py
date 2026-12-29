"""Causal history must survive long device runs, concurrent work and restarts."""

from contextlib import closing

import pytest

from paper_library.store import Store, commit_id, new_id, operation


def incoming(store, actor, seq, parents, *ops):
    body = {"library": store.library_id, "actor": actor, "seq": seq, "parents": sorted(parents), "ops": list(ops)}
    digest = commit_id(body)
    assert store.ingest(dict(body, id=digest))
    return digest


def ancestors(history, starts):
    """Reference traversal following every parent without the device shortcuts."""
    seen = set()
    todo = list(starts)
    while todo:
        key = todo.pop()
        if key not in seen:
            seen.add(key)
            todo.extend(history[key]["parents"])
    return seen


def check_reachability(store, article):
    history = store.history
    before = {key: ancestors(history, change["parents"]) for key, change in history.items()}
    writes = dict(store.values[("article", article)]["title"])
    samples = [{key} for key in history] + [set(change["parents"]) for change in history.values()]
    for starts in samples:
        reachable = ancestors(history, starts)
        assert {key for key in history if store._in_ancestry(key, starts)} == reachable
        visible = writes.keys() & reachable
        latest = {key: writes[key] for key in visible if all(key not in before[other] for other in visible)}
        assert dict(store._causal_versions("article", article, "title", starts)) == latest


def test_linear_runs_stop_at_merges_and_device_boundaries_even_on_replay(tmp_path):
    article, a, b, c = new_id(), new_id(), new_id(), new_id()
    store = Store(tmp_path)
    with closing(store.db):
        store.set_library_id(new_id())

        def write(actor, seq, *parents, field="title"):
            return incoming(store, actor, seq, parents, operation("article", article, field, f"{actor}-{seq}"))

        base = write(a, 1)
        b1 = write(b, 1, base)
        a2 = write(a, 2, base)
        c1 = write(c, 1, b1)
        b2 = write(b, 2, b1)
        a3 = write(a, 3, a2, field="publication")
        # A merge may leave the conflict intact until a descendant writes that field.
        b3 = write(b, 3, b2, a3, field="publication")
        b4 = write(b, 4, b3, field="publication")
        assert store.entity("article", article)["title"] == f"{a}-1"
        c2 = write(c, 2, c1)
        a4 = write(a, 4, b4)
        a5 = write(a, 5, a4)
        c3 = write(c, 3, c2, a4)
        write(a, 6, c3, a5, field="publication")
        check_reachability(store, article)
        expected = store.entity("article", article, include_versions=True)
        assert expected["title"] == f"{a}-4"
        assert len(expected["conflicts"]["title"]) == 2
        with pytest.raises(ValueError, match="forked"):
            write(a, 7, a3)

    reopened = Store(tmp_path)
    with closing(reopened.db):
        check_reachability(reopened, article)
        assert reopened.entity("article", article, include_versions=True) == expected


def test_divergent_collection_import_does_not_rescan_every_prior_write(tmp_path, monkeypatch):
    collection, remote = new_id(), new_id()
    store = Store(tmp_path)
    with closing(store.db):
        store.set_library_id(new_id())
        parent = incoming(store, remote, 1, [], operation("collection", collection, "name", "Physics"))
        store.commit([operation("collection", collection, "name", "Renamed offline")])
        ancestry = store._in_ancestry
        checks = 0

        def counted(target, starts):
            nonlocal checks
            checks += 1
            return ancestry(target, starts)

        monkeypatch.setattr(store, "_in_ancestry", counted)
        size = 100
        for seq in range(2, size + 2):
            paper = new_id()
            parent = incoming(store, remote, seq, [parent],
                              operation("article", paper, "title", f"Paper {seq}"),
                              operation("membership", f"{collection}:{paper}", "present", True))
        assert checks < 12 * size
        assert len(store.entities("membership")) == size
        assert store.entity("collection", collection)["name"] == "Renamed offline"

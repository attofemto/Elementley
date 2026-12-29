"""Durable causal history and the local library's read model."""

import hashlib
import json
import re
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock


COLLECTION_ICONS = frozenset({
    "atom", "microscope", "telescope", "flask-conical", "flask-round", "beaker", "dna",
    "circuit-board", "aperture", "magnet", "orbit", "waves", "chart-no-axes-combined", "lightbulb",
})

FIELDS = {
    "article": set(("title authors year publication publication_short type doi tags abstract citation_key review "
                    "volume issue pages publisher legacy_id trashed favorite read added_at merged_into").split()),
    "attachment": {"article", "base", "name", "role", "format", "last_read_at"},
    "annotation": {"data"},
    "collection": {"name", "parent_id", "removed", "icon"},
    "membership": {"present"},
}
BOOLEAN_FIELDS = {"review", "present", "trashed", "favorite", "read", "removed"}
ID = re.compile(r"[0-9a-f]{32}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
MAX_SYNC_RECORD_BYTES = 64 * 1024 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def commit_id(body):
    return hashlib.sha256(canonical(body)).hexdigest()


def operation(entity, key, field, value):
    return {"entity": entity, "key": key, "field": field, "value": value}


def new_id():
    return uuid.uuid4().hex


def stable_id(namespace, value):
    return uuid.uuid5(uuid.NAMESPACE_URL, f"paper-library:{namespace}:{value}").hex


def normalize_library_timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (OverflowError, ValueError):
        pass
    return None


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "objects").mkdir(exist_ok=True)
        self.lock = RLock()
        self.db = sqlite3.connect(root / "library.sqlite", check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = FULL;
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS changes(
                id TEXT PRIMARY KEY, actor TEXT NOT NULL, seq INTEGER NOT NULL,
                body TEXT NOT NULL, UNIQUE(actor, seq)
            );
            CREATE TABLE IF NOT EXISTS published(id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS deferred_objects(digest TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS projections(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reader_positions(
                attachment TEXT NOT NULL, base TEXT NOT NULL, observed_at INTEGER NOT NULL,
                page INTEGER NOT NULL, top REAL NOT NULL, left REAL NOT NULL, scale REAL NOT NULL,
                zoom_mode TEXT NOT NULL DEFAULT 'fixed',
                rotation INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (attachment, base)
            );
            CREATE TABLE IF NOT EXISTS indexed(digest TEXT PRIMARY KEY, ocr TEXT NOT NULL);
            CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(
                digest UNINDEXED, page UNINDEXED, body, tokenize='unicode61 remove_diacritics 2'
            );
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(reader_positions)")}
            if "zoom_mode" not in columns:
                self.db.execute("ALTER TABLE reader_positions ADD COLUMN zoom_mode TEXT NOT NULL DEFAULT 'fixed'")
            if "rotation" not in columns:
                self.db.execute("ALTER TABLE reader_positions ADD COLUMN rotation INTEGER NOT NULL DEFAULT 0")
            self._prepare_page_lookup()
        self.actor = self.setting("actor")
        if self.actor is None:
            self.actor = new_id()
            self.set_settings({"actor": self.actor})
        self.history = {}
        self._branch_roots = {}
        self.pdf_revision = 0
        self.download_revision = 0
        self.search_revision = 0
        self.heads = set()
        self.versions = defaultdict(list)
        self.values = defaultdict(dict)
        for (body,) in self.db.execute("SELECT body FROM changes ORDER BY rowid"):
            self._apply(json.loads(body))

    def _prepare_page_lookup(self):
        existing = self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='page_lookup' AND type='table'").fetchone()
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS page_lookup(
                digest TEXT NOT NULL, page_rowid INTEGER NOT NULL,
                PRIMARY KEY (digest, page_rowid)
            ) WITHOUT ROWID
        """)
        self.db.execute("CREATE TABLE IF NOT EXISTS page_lookup_dirty(digest TEXT PRIMARY KEY) WITHOUT ROWID")
        # Older builds still update indexed after remodeling a PDF's FTS rows.
        self.db.execute("""
            CREATE TRIGGER IF NOT EXISTS mark_page_lookup_dirty AFTER INSERT ON indexed BEGIN
                INSERT OR IGNORE INTO page_lookup_dirty(digest) VALUES (NEW.digest);
            END
        """)
        if not existing:
            self.db.execute("INSERT INTO page_lookup SELECT digest, rowid FROM pages WHERE digest IS NOT NULL")
            self.db.execute("DELETE FROM page_lookup_dirty")
        elif self.db.execute("SELECT 1 FROM page_lookup_dirty LIMIT 1").fetchone():
            dirty = "SELECT digest FROM page_lookup_dirty"
            self.db.execute(f"DELETE FROM page_lookup WHERE digest IN ({dirty})")
            self.db.execute(f"INSERT INTO page_lookup SELECT digest, rowid FROM pages WHERE digest IN ({dirty})")
            self.db.execute("DELETE FROM page_lookup_dirty")

    @property
    def library_id(self):
        return self.setting("library")

    def set_library_id(self, value):
        if not isinstance(value, str) or not ID.fullmatch(value):
            raise ValueError("Invalid library ID")
        with self.lock:
            if self.history and self.library_id != value:
                raise ValueError("This device already belongs to a different library")
            self.set_settings({"library": value})

    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_settings(self, values):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO settings VALUES(?, ?)",
                                [(key, canonical(value).decode()) for key, value in values.items()])

    def blob(self, digest):
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("Invalid PDF digest")
        return self.root / "objects" / f"{digest}.pdf"

    @staticmethod
    def object_refs(commit):
        return {op["value"] for op in commit["ops"]
                if op["entity"] == "attachment" and op["field"] == "base" and op["value"]}

    def deferred_objects(self):
        """Device-local references intentionally left on DAV, distinct from lost local files."""
        with self.lock:
            return {row[0] for row in self.db.execute("SELECT digest FROM deferred_objects")}

    def is_deferred(self, digest):
        with self.lock:
            return self.db.execute("SELECT 1 FROM deferred_objects WHERE digest=?", (digest,)).fetchone() is not None

    def complete_downloads(self, digests, *, backfill=False):
        with self.lock:
            with self.db:
                removed = self.db.executemany(
                    "DELETE FROM deferred_objects WHERE digest=?", ((d,) for d in digests)
                ).rowcount
                if removed and backfill:
                    # Keep verified files available even if a later GET fails. The next
                    # successful sync still needs to project and index this batch.
                    self.db.execute(
                        "INSERT INTO settings (key, value) VALUES ('pending_backfill', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value", (removed,)
                    )
            if removed:
                self.download_revision += 1

    def take_completed_backfill(self):
        with self.lock:
            count = self.setting("pending_backfill", 0)
            if count:
                with self.db:
                    self.db.execute("DELETE FROM settings WHERE key='pending_backfill'")
            return count

    def commits(self):
        with self.lock:
            return list(self.history.values())

    def commit(self, ops, *, max_bytes=None):
        if not ops:
            return None
        with self.lock:
            library = self.library_id or new_id()
            seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM changes WHERE actor=?", (self.actor,)).fetchone()[0]
            body = {"library": library, "actor": self.actor, "seq": seq + 1,
                    "parents": sorted(self.heads), "ops": ops}
            change = dict(body, id=commit_id(body))
            if max_bytes is not None and len(canonical(change)) > max_bytes:
                raise ValueError("This change is too large to synchronize in one record. Split the import and preview each part.")
            if self.library_id is None:
                self.set_library_id(library)
            self.ingest(change)
            return change

    def ingest(self, change, *, remote_objects=frozenset()):
        with self.lock:
            self._validate(change, remote_objects=remote_objects)
            if change["id"] in self.history:
                return False
            with self.db:
                self.db.execute("INSERT INTO changes VALUES (?, ?, ?, ?)",
                                (change["id"], change["actor"], change["seq"], canonical(change).decode()))
                # Persist the reason for an absent object atomically with its change.
                # Importing the same bytes locally also makes a deferred revision available.
                for digest in self.object_refs(change):
                    if digest in remote_objects and not self.blob(digest).is_file():
                        self.db.execute("INSERT OR IGNORE INTO deferred_objects VALUES (?)", (digest,))
                    else:
                        self.db.execute("DELETE FROM deferred_objects WHERE digest=?", (digest,))
            self._apply(change)
            return True

    def _validate(self, change, *, remote_objects=frozenset()):
        if not isinstance(change, dict) or set(change) != {"id", "library", "actor", "seq", "parents", "ops"}:
            raise ValueError("Invalid change record")
        cid, library, actor, seq = (change[key] for key in ("id", "library", "actor", "seq"))
        if not isinstance(cid, str) or cid != commit_id({k: v for k, v in change.items() if k != "id"}):
            raise ValueError("Change digest mismatch")
        if library is None or library != self.library_id or not isinstance(actor, str) or not ID.fullmatch(actor):
            raise ValueError("Change belongs to a different library or has an invalid device ID")
        if type(seq) is not int or seq < 1:
            raise ValueError("Invalid device sequence")
        if cid in self.history:
            return
        parents = change["parents"]
        if (not isinstance(parents, list) or not all(isinstance(p, str) and p in self.history for p in parents)
                or sorted(set(parents)) != parents):
            raise ValueError("Missing or invalid change parents")
        latest = self.db.execute("SELECT seq, id FROM changes WHERE actor=? ORDER BY seq DESC LIMIT 1", (actor,)).fetchone()
        if (latest and (seq != latest[0] + 1 or not self._in_ancestry(latest[1], parents))) or (not latest and seq != 1):
            raise ValueError("Missing prior device change or forked device history")
        if not isinstance(change["ops"], list) or not change["ops"]:
            raise ValueError("Empty or invalid change")
        causal_parents = set(parents)
        coordinates = set()
        for op in change["ops"]:
            coordinate = self._validate_op(op, remote_objects=remote_objects)
            if coordinate in coordinates:
                raise ValueError("Change repeats an entity field")
            coordinates.add(coordinate)
            kind, key, field = coordinate
            if kind == "attachment" and field == "base" and op["value"] is None:
                if (not any(self._causal_values("attachment", key, "article", causal_parents))
                        or not any(self._causal_values("attachment", key, "base", causal_parents))):
                    raise ValueError("Detaching requires an existing attached file")
            if kind == "collection" and field == "removed" and not any(
                self._causal_values("collection", key, "name", causal_parents)
            ):
                raise ValueError("Removal status requires an existing collection")
            if kind == "article" and field == "merged_into" and op["value"] is not None:
                target = op["value"]
                if key == target or not self._causal_values("article", target, "trashed", causal_parents):
                    raise ValueError("A merge requires an existing, different primary article")
        lifecycle_papers = {key for kind, key, field in coordinates if kind == "article" and field == "trashed"}
        if lifecycle_papers:
            metadata_papers = {key for kind, key, field in coordinates if kind == "article" and field != "trashed"}
            if any(not self._causal_values("article", key, "trashed", causal_parents)
                   for key in lifecycle_papers - metadata_papers):
                raise ValueError("Trash status requires an existing article")
        for kind, key, field in coordinates:
            if (field == "last_read_at" and (kind, key, "article") not in coordinates
                    and not self._causal_values("attachment", key, "article", causal_parents)):
                raise ValueError("Reading activity requires an existing attachment")

    def _validate_op(self, op, *, remote_objects=frozenset()):
        if not isinstance(op, dict) or set(op) != {"entity", "key", "field", "value"}:
            raise ValueError("Invalid change operation")
        kind, key, field, value = (op[k] for k in ("entity", "key", "field", "value"))
        needed = 2 if kind == "membership" else 1
        if (not all(isinstance(item, str) for item in (kind, key, field)) or field not in FIELDS.get(kind, set())
                or len(key.split(":")) != needed or not all(ID.fullmatch(part) for part in key.split(":"))):
            raise ValueError("Invalid entity field or ID")
        if (kind == "attachment" and field == "base" and value is not None
                and not self.blob(value).is_file() and value not in remote_objects):
            raise ValueError("Referenced attachment object has not arrived")
        if kind == "attachment" and field == "role" and value not in ("main", "supplement"):
            raise ValueError("Invalid attachment role")
        if kind == "attachment" and field == "format" and value not in ("pdf", "file"):
            raise ValueError("Invalid attachment format")
        if kind == "collection" and field == "icon" and value is not None and (
            not isinstance(value, str) or value not in COLLECTION_ICONS
        ):
            raise ValueError("Choose a collection icon from the catalog")
        if field in {"article", "parent_id", "merged_into"} and value is not None and (not isinstance(value, str) or not ID.fullmatch(value)):
            raise ValueError("Invalid linked entity")
        if field in {"authors", "tags"} and (not isinstance(value, list) or not all(isinstance(i, str) for i in value)):
            raise ValueError("Invalid author or tag list")
        if field == "year" and value is not None and (type(value) is not int or not 1 <= value <= 9999):
            raise ValueError("Invalid year")
        if field in BOOLEAN_FIELDS and type(value) is not bool:
            raise ValueError("Invalid boolean field")
        if field == "added_at" and value is not None and normalize_library_timestamp(value) is None:
            raise ValueError("Invalid article addition timestamp")
        if field == "last_read_at" and normalize_library_timestamp(value) is None:
            raise ValueError("Invalid reading timestamp")
        if field == "data" and value is not None:
            if not isinstance(value, dict) or not isinstance(value.get("attachment"), str) or not ID.fullmatch(value["attachment"]):
                raise ValueError("Invalid annotation attachment")
            if not isinstance(value.get("base"), str) or not DIGEST.fullmatch(value["base"]):
                raise ValueError("Invalid annotation base")
        if field not in {"authors", "tags", "year", "data"} | BOOLEAN_FIELDS and value is not None and not isinstance(value, str):
            raise ValueError("Invalid text field")
        return kind, key, field

    def _in_ancestry(self, target, starts):
        pending = list(starts)
        seen = set()
        target_change = self.history[target]
        while pending:
            cid = pending.pop()
            if cid == target:
                return True
            if cid not in seen:
                seen.add(cid)
                change = self.history[cid]
                if change["actor"] == target_change["actor"]:
                    # Validation requires all earlier changes by a device to be its ancestors.
                    if change["seq"] >= target_change["seq"]:
                        return True
                    continue
                # This uninterrupted run contains no writes by the target device.
                pending.extend(self.history[self._branch_roots[cid]]["parents"])
        return False

    def _causal_versions(self, kind, key, field, parents):
        if parents == self.heads:
            return self.versions.get((kind, key, field), ())
        writes = self.values.get((kind, key), {}).get(field, ())
        frontier = []
        branch = self._branch_roots[next(iter(parents))] if len(parents) == 1 else None
        # Reverse ingest order visits descendants before ancestors.
        for cid, value in reversed(writes):
            if self._in_ancestry(cid, parents) and not any(
                self._in_ancestry(cid, self.history[other]["parents"]) for other, _ in frontier
            ):
                frontier.append((cid, value))
                # All paths from the sole parent go through an earlier write on
                # its own linear branch. No older write can also be current.
                if self._branch_roots[cid] == branch:
                    break
        return frontier

    def _causal_values(self, kind, key, field, parents):
        return [value for _, value in self._causal_versions(kind, key, field, parents)]

    def _last_agreed_value(self, writes, active, default=None):
        common = [(cid, value) for cid, value in writes
                  if all(self._in_ancestry(cid, self.history[head]["parents"]) for head, _ in active)]
        maxima = [version for version in common if not any(version[0] != other[0] and
                  self._in_ancestry(version[0], self.history[other[0]]["parents"]) for other in common)]
        if maxima and len({canonical(value) for _, value in maxima}) == 1:
            return maxima[0][1]
        return default

    def _collection_activity(self, writes, parents):
        explicit = {key: value for kind, key, field, value in writes if kind == "collection" and field == "removed"}
        named = {key for kind, key, field, value in writes if kind == "collection" and field == "name" and value}
        changed = set()
        new_parents = {}
        for kind, key, field, value in writes:
            if kind not in {"collection", "membership"} or (field == "removed" and value):
                continue
            previous = self._causal_values(kind, key, field, parents)
            if previous and all(old == value for old in previous):
                continue
            if kind == "collection":
                changed.add(key)
                if field == "parent_id":
                    new_parents[key] = value
            elif previous or value:
                changed.add(key.split(":")[0])

        active = set()
        seen = set()
        while changed:
            key = changed.pop()
            if key in seen:
                continue
            seen.add(key)
            if key not in named and not any(self._causal_values("collection", key, "name", parents)):
                continue
            before = self._causal_values("collection", key, "removed", parents)
            # Activity on an already removed branch cannot restore it implicitly.
            if explicit.get(key) is True or (any(before) and explicit.get(key) is not False):
                continue
            active.add(key)
            versions = self._causal_versions("collection", key, "parent_id", parents)
            prior_parents = {parent for _, parent in versions}
            if len(prior_parents) > 1:
                prior_parents = {self._last_agreed_value(self.values[("collection", key)]["parent_id"], versions)}
            # Reparenting affects both the branch it leaves and the one it joins.
            changed.update((prior_parents | {new_parents.get(key)}) - {None})

        for key in sorted(active - explicit.keys()):
            yield "collection", key, "removed", False

    def _paper_activity(self, writes, parents):
        article_changes = set()
        explicit = set()
        explicit_bases = set()
        affected = set()
        attachments = set()
        annotated_bases = defaultdict(set)
        new_owners = {}
        for kind, key, field, value in writes:
            if kind == "collection" or field == "last_read_at":
                continue
            if kind == "article" and field == "trashed":
                explicit.add(key)
                continue
            if kind == "attachment" and field == "article":
                new_owners[key] = value
            if kind == "attachment" and field == "base":
                explicit_bases.add(key)
            previous = self._causal_values(kind, key, field, parents)
            if previous and all(canonical(old) == canonical(value) for old in previous):
                continue
            if kind == "article":
                article_changes.add(key)
                affected.add(key)
            elif kind == "attachment":
                attachments.add(key)
            elif kind == "membership" and (previous or value):
                affected.add(key.split(":")[1])
            elif kind == "annotation":
                # Deleting an annotation keeps its ID but replaces its payload with None.
                for note in previous + [value]:
                    if note:
                        attachments.add(note["attachment"])
                        annotated_bases[note["attachment"]].add(note.get("base"))

        for attachment, bases in annotated_bases.items():
            if attachment in explicit_bases or len(bases) != 1:
                continue
            known_bases = set(self._causal_values("attachment", attachment, "base", parents))
            # An offline mark keeps its PDF in review against a concurrent replacement or detach.
            # A mark on a historical PDF or a known split cannot choose a revision.
            if bases == known_bases:
                yield "attachment", attachment, "base", next(iter(bases))

        for attachment in attachments:
            affected.update(self._causal_values("attachment", attachment, "article", parents))
            affected.add(new_owners.get(attachment))
        for article in sorted(affected - explicit - {None}):
            before = self._causal_values("article", article, "trashed", parents)
            # Only a paper established in this causal history can receive activity.
            # An edit made after observing trash cannot restore or resolve it implicitly.
            if (before or article in article_changes) and not any(before):
                yield "article", article, "trashed", False

    def _apply(self, change):
        cid = change["id"]
        parents = set(change["parents"])
        writes = [(op["entity"], op["key"], op["field"], op["value"]) for op in change["ops"]]
        # Project activity without changing stored commits or their IDs.
        activity = list(self._paper_activity(writes, parents))
        activity.extend(self._collection_activity(writes, parents))
        self.history[cid] = change
        # Index a single pointer per change, rebuilt on replay. A merge or
        # change of device ends a run, so no alternate ancestry path is lost.
        root = cid
        if len(parents) == 1:
            parent = change["parents"][0]
            if self.history[parent]["actor"] == change["actor"]:
                root = self._branch_roots[parent]
        self._branch_roots[cid] = root
        if any(kind == "annotation" or (kind == "attachment" and field in {"article", "base", "format", "role"})
               for kind, _, field, _ in writes):
            self.pdf_revision += 1
        self.heads.difference_update(parents)
        self.heads.add(cid)
        for kind, key, field, val in writes + activity:
            if field in {"added_at", "last_read_at"}:
                val = normalize_library_timestamp(val)
            history = self.values[(kind, key)].setdefault(field, [])
            active = self.versions[(kind, key, field)]
            self.versions[(kind, key, field)] = [v for v in active if not self._in_ancestry(v[0], parents)] + [(cid, val)]
            history.append((cid, val))

    def entity(self, kind, key, *, include_versions=False):
        with self.lock:
            history = self.values.get((kind, key))
            if history is None:
                return None
            item = {"id": key, "conflicts": {}}
            if kind == "article":
                item.update(favorite=False, read=False, added_at=None)
            elif kind == "collection":
                item.update(removed=False, icon=None)
            if include_versions:
                item["field_versions"] = {}
                if kind == "article":
                    item["field_versions"].update(favorite=[], read=[], added_at=[])
                elif kind == "collection":
                    item["field_versions"].update(removed=[], icon=[])
            for field, writes in history.items():
                active = self.versions[(kind, key, field)]
                if len(active) > 1:
                    active = sorted(active)
                if include_versions:
                    item["field_versions"][field] = [cid for cid, _ in active]
                if field == "added_at":
                    # The earliest recorded addition remains authoritative across duplicate imports.
                    item[field] = min((value for _, value in writes if value is not None), default=None)
                elif field == "last_read_at":
                    item[field] = max((value for _, value in writes if value is not None), default=None)
                elif len(active) == 1 or len({canonical(value) for _, value in active}) == 1:
                    item[field] = active[0][1]
                elif kind == "membership":
                    item[field] = any(value for _, value in active)
                else:
                    item["conflicts"][field] = [{"commit": cid, "value": value} for cid, value in active]
                    default = False if field in {"trashed", "favorite", "read", "removed"} else None
                    item[field] = self._last_agreed_value(writes, active, default)
            return item

    def entities(self, kind, *, include_versions=False):
        with self.lock:
            return [self.entity(k, key, include_versions=include_versions) for k, key in self.values if k == kind]

    def attachment_restore_bases(self, attachment):
        with self.lock:
            active = self.versions.get(("attachment", attachment, "base"), ())
            if not active or any(digest is not None for _, digest in active):
                return []
            pending = [cid for cid, _ in active]
            seen = set()
            bases = set()
            while pending:
                cid = pending.pop()
                if cid in seen:
                    continue
                seen.add(cid)
                parents = set(self.history[cid]["parents"])
                # Each branch stops when it reaches the PDF or file present before detachment.
                for prior, digest in self._causal_versions("attachment", attachment, "base", parents):
                    if digest is None:
                        pending.append(prior)
                    else:
                        bases.add(digest)
            return sorted(bases)

    def mark_published(self, ids):
        with self.lock, self.db:
            self.db.executemany("INSERT OR IGNORE INTO published VALUES (?)", [(i,) for i in ids])

    def published(self, cid):
        with self.lock:
            return bool(self.db.execute("SELECT 1 FROM published WHERE id=?", (cid,)).fetchone())

    def record(self, table, key, value):
        if table not in {"jobs", "projections"}:
            raise ValueError("Unknown record table")
        with self.lock, self.db:
            self.db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?)", (key, canonical(value).decode()))

    def records(self, table):
        if table not in {"jobs", "projections"}:
            raise ValueError("Unknown record table")
        with self.lock:
            return {key: json.loads(value) for key, value in self.db.execute(f"SELECT key, value FROM {table}")}

    def get_record(self, table, key):
        if table not in {"jobs", "projections"}:
            raise ValueError("Unknown record table")
        with self.lock:
            row = self.db.execute(f"SELECT value FROM {table} WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row is not None else None

    def reader_position(self, attachment, base):
        with self.lock:
            row = self.db.execute(
                "SELECT observed_at, page, top, left, scale, zoom_mode, rotation "
                "FROM reader_positions WHERE attachment=? AND base=?",
                (attachment, base),
            ).fetchone()
        if row is None:
            return None
        observed_at, page, top, left, scale, zoom_mode, rotation = row
        return {"base": base, "observed_at": observed_at, "page": page, "top": top, "left": left,
                "scale": scale, "zoom_mode": zoom_mode, "rotation": rotation}

    def save_reader_position(self, attachment, base, *, observed_at, page, top, left, scale, zoom_mode="fixed", rotation=0):
        with self.lock, self.db:
            self.db.execute("""
                INSERT INTO reader_positions(attachment, base, observed_at, page, top, left, scale, zoom_mode, rotation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attachment, base) DO UPDATE SET
                    observed_at = excluded.observed_at, page = excluded.page, top = excluded.top,
                    left = excluded.left, scale = excluded.scale, zoom_mode = excluded.zoom_mode,
                    rotation = excluded.rotation
                WHERE excluded.observed_at >= reader_positions.observed_at
            """, (attachment, base, observed_at, page, top, left, scale, zoom_mode, rotation))

    def index_profile(self, digest):
        with self.lock:
            row = self.db.execute("SELECT ocr FROM indexed WHERE digest=?", (digest,)).fetchone()
        return row[0] if row is not None else None

    def indexed(self, digest, ocr):
        return ocr is not None and self.index_profile(digest) == ocr

    def index(self, digest, pages, ocr):
        with self.lock:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.db.execute("SELECT 1 FROM page_lookup_dirty WHERE digest=?", (digest,)).fetchone():
                    self.db.execute("DELETE FROM pages WHERE digest=?", (digest,))
                else:
                    self.db.execute("""
                        DELETE FROM pages WHERE digest=?
                        AND rowid IN (SELECT page_rowid FROM page_lookup WHERE digest=?)
                    """, (digest, digest))
                self.db.execute("DELETE FROM page_lookup WHERE digest=?", (digest,))
                rowids = []
                for page, body in enumerate(pages):
                    row = self.db.execute("INSERT INTO pages VALUES(?, ?, ?)", (digest, page, body))
                    rowids.append((digest, row.lastrowid))
                self.db.executemany("INSERT INTO page_lookup(digest, page_rowid) VALUES (?, ?)", rowids)
                self.db.execute("INSERT OR REPLACE INTO indexed VALUES(?, ?)", (digest, ocr))
                self.db.execute("DELETE FROM page_lookup_dirty WHERE digest=?", (digest,))
            self.search_revision += 1

    def page_text(self, digest):
        with self.lock:
            if self.db.execute("SELECT 1 FROM page_lookup_dirty WHERE digest=?", (digest,)).fetchone():
                return self.db.execute("SELECT page, body FROM pages WHERE digest=? ORDER BY page", (digest,)).fetchall()
            return self.db.execute("""
                SELECT pages.page, pages.body
                FROM page_lookup CROSS JOIN pages ON pages.rowid=page_lookup.page_rowid
                WHERE page_lookup.digest=? AND pages.digest=page_lookup.digest
                ORDER BY pages.page
            """, (digest,)).fetchall()

    def snippets(self, query, *, digests=None):
        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)[:24]
        if not terms:
            return {}
        scope = ""
        parameters = [" AND ".join(f'"{term}"' for term in terms)]
        if digests is not None:
            allowed = sorted(set(digests) - {None})
            if not allowed:
                return {}
            scope = " AND digest IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(allowed))
        with self.lock:
            rows = self.db.execute(
                "SELECT digest, page, snippet(pages, 2, '', '', ' … ', 18) FROM pages WHERE pages MATCH ?"
                + scope + " ORDER BY rank LIMIT 1000", parameters)
            out = defaultdict(list)
            for digest, page, snippet in rows:
                if len(out[digest]) < 4:
                    out[digest].append({"page": int(page), "text": snippet})
            return dict(out)

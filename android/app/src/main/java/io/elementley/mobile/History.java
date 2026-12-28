package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.json.JSONTokener;

import java.nio.charset.StandardCharsets;
import java.time.OffsetDateTime;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeFormatterBuilder;
import java.time.format.DateTimeParseException;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Predicate;
import java.util.regex.Pattern;

/** Replays format 1 commits using the same per-field causal rules as paper_library/store.py. */
final class History {
    private static final Pattern ID = Pattern.compile("[0-9a-f]{32}");
    private static final Pattern MEMBERSHIP = Pattern.compile("[0-9a-f]{32}:[0-9a-f]{32}");
    private static final Pattern DIGEST = Pattern.compile("[0-9a-f]{64}");
    private static final DateTimeFormatter UTC = new DateTimeFormatterBuilder().appendInstant(6).toFormatter();
    private final Map<String, Map<String, Entity>> entities = new HashMap<>();

    // Internal representation only. DAV hashes and caches the original canonical bytes.
    // A single desktop import can contain tens of thousands of four-field operations.
    // Share their repeated names and keys instead of retaining a JSON map per field.
    private static final class Op {
        final String kind, key, field;
        final Object value;

        Op(JSONObject op, Map<String, String> strings) throws JSONException {
            kind = strings.computeIfAbsent(op.getString("entity"), text -> text);
            key = strings.computeIfAbsent(op.getString("key"), text -> text);
            field = strings.computeIfAbsent(op.getString("field"), text -> text);
            value = op.get("value");
        }
    }

    static JSONObject parse(byte[] encoded) throws JSONException {
        JSONTokener input = new JSONTokener(new String(encoded, StandardCharsets.UTF_8));
        JSONObject commit = new JSONObject();
        if (input.nextClean() != '{') throw new JSONException("Invalid library change.");
        while (true) {
            Object name = input.nextValue();
            if (!(name instanceof String key) || commit.has(key) || input.nextClean() != ':') {
                throw new JSONException("Invalid library change field.");
            }
            if ("ops".equals(key)) {
                if (input.nextClean() != '[') throw new JSONException("Invalid operations.");
                JSONArray ops = new JSONArray();
                Map<String, String> strings = new HashMap<>();
                char delimiter = input.nextClean();
                if (delimiter != ']') {
                    input.back();
                    do {
                        Object raw = input.nextValue();
                        if (!(raw instanceof JSONObject op)) throw new JSONException("Invalid operation.");
                        ops.put(new Op(op, strings));
                        delimiter = input.nextClean();
                    } while (delimiter == ',');
                    if (delimiter != ']') throw new JSONException("Invalid operations.");
                }
                commit.put(key, ops);
            } else {
                commit.put(key, input.nextValue());
            }
            char delimiter = input.nextClean();
            if (delimiter == '}') break;
            if (delimiter != ',') throw new JSONException("Invalid library change.");
        }
        if (input.nextClean() != 0) throw new JSONException("Unexpected data after library change.");
        return commit;
    }

    static final class Row {
        final String id;
        final JSONObject data = new JSONObject();
        final Set<String> conflicts = new HashSet<>();

        Row(String id) { this.id = id; }

        String text(String field) {
            return data.isNull(field) ? "" : data.optString(field);
        }
    }

    // Each actor has a contiguous history. Its highest observed sequence summarizes all
    // earlier changes without keeping a quadratic set of ancestor IDs on a phone.
    static final class Change {
        final String actor;
        final long sequence;
        final Map<String, Long> seen = new HashMap<>();
        final List<Change> children = new ArrayList<>(1);
        private JSONArray operations;
        int waiting;

        Change(JSONObject commit) throws JSONException {
            actor = commit.getString("actor");
            sequence = commit.getLong("seq");
            operations = commit.getJSONArray("ops");
            waiting = commit.getJSONArray("parents").length();
        }

        boolean sees(Change other) {
            return seen.getOrDefault(other.actor, 0L) >= other.sequence;
        }

        void observe(Change parent) {
            parent.seen.forEach((actor, seq) -> seen.merge(actor, seq, Math::max));
            seen.merge(parent.actor, parent.sequence, Math::max);
            waiting--;
        }
    }

    static History replay(List<JSONObject> commits) throws JSONException {
        History result = new History();
        Map<String, Change> changes = new HashMap<>();
        ArrayDeque<Change> ready = new ArrayDeque<>();
        Set<String> sequences = new HashSet<>();
        for (JSONObject commit : commits) {
            Change change = new Change(commit);
            if (changes.put(commit.getString("id"), change) != null
                    || !sequences.add(change.actor + ":" + change.sequence)) {
                throw new JSONException("Repeated Elementley change or device sequence.");
            }
            if (change.waiting == 0) ready.add(change);
        }
        for (JSONObject commit : commits) {
            Change child = changes.get(commit.getString("id"));
            JSONArray parents = commit.getJSONArray("parents");
            for (int i = 0; i < parents.length(); i++) {
                Change parent = changes.get(parents.getString(i));
                if (parent == null) throw new JSONException("Incomplete library history. Try refreshing again.");
                parent.children.add(child);
            }
        }
        int applied = 0;
        while (!ready.isEmpty()) {
            Change change = ready.remove();
            result.apply(change);
            applied++;
            for (Change child : change.children) {
                child.observe(change);
                if (child.waiting == 0) ready.add(child);
            }
            change.children.clear();
        }
        if (applied != commits.size()) throw new JSONException("Circular history in the Elementley library.");
        return result;
    }

    private static final class Write {
        final Change change;
        final Object value;
        final Write previous;
        // All older writes are ancestors, so a causal query can stop here.
        final boolean coversEarlier;

        Write(Change change, Object value, Write previous) {
            this.change = change;
            this.value = value;
            this.previous = previous;
            this.coversEarlier = covers(change, previous);
        }

        private static boolean covers(Change change, Write previous) {
            for (Write write = previous; write != null; write = write.previous) {
                if (!change.sees(write.change)) return false;
                if (write.coversEarlier) break;
            }
            return true;
        }
    }

    private static boolean same(Object left, Object right) {
        // Android's JSONObject and JSONArray compare identity. Desktop serializes nested keys in sorted order.
        if (left instanceof JSONObject || left instanceof JSONArray) {
            return left.getClass() == right.getClass() && left.toString().equals(right.toString());
        }
        return left.equals(right);
    }

    private static List<Write> frontier(Write latest, Predicate<Change> include) {
        if (latest == null) return Collections.emptyList();
        if (latest.coversEarlier && include.test(latest.change)) return Collections.singletonList(latest);
        List<Write> active = new ArrayList<>(2);
        for (Write candidate = latest; candidate != null; candidate = candidate.previous) {
            if (!include.test(candidate.change)) continue;
            boolean replaced = false;
            for (Write other : active) {
                if (other.change.sees(candidate.change)) {
                    replaced = true;
                    break;
                }
            }
            if (!replaced) active.add(candidate);
            if (candidate.coversEarlier) break;
        }
        return active;
    }

    private static boolean agreed(List<Write> versions, Object value) {
        if (versions.isEmpty()) return false;
        for (Write version : versions) if (!same(version.value, value)) return false;
        return true;
    }

    private static Object resolve(Write latest, List<Write> active, Row row, String field) {
        if (active.isEmpty()) return JSONObject.NULL;
        Object value = active.get(0).value;
        if (active.size() == 1 || agreed(active, value)) return value;
        if (field.equals("present")) return true; // A concurrent membership add wins.
        if (row != null) row.conflicts.add(field);
        List<Write> common = frontier(latest, candidate -> {
            for (Write head : active) if (!head.change.sees(candidate)) return false;
            return true;
        });
        if (!common.isEmpty() && agreed(common, common.get(0).value)) return common.get(0).value;
        return JSONObject.NULL;
    }

    private static final class Entity {
        final String id;
        // Most fields are written once. A linked history avoids a list and a backing
        // array per field while preserving ancestors needed for concurrent edits.
        final Map<String, Write> fields = new HashMap<>();

        Entity(String id) { this.id = id; }

        List<Write> before(String field, Change change) {
            return frontier(fields.get(field), change::sees);
        }

        void add(String field, Change change, Object value) throws JSONException {
            Write previous = fields.get(field);
            if (previous != null && previous.change == change) {
                throw new JSONException("A library change repeats an entity field.");
            }
            fields.put(field, new Write(change, value, previous));
        }

        Row resolveRow() throws JSONException {
            Row row = new Row(id);
            for (Map.Entry<String, Write> field : fields.entrySet()) {
                String name = field.getKey();
                Write latest = field.getValue();
                if (name.equals("added_at")) {
                    String earliest = null;
                    for (Write write = latest; write != null; write = write.previous) {
                        if (write.value == JSONObject.NULL) continue;
                        try {
                            String date = UTC.format(OffsetDateTime.parse(write.value.toString()).toInstant());
                            if (earliest == null || date.compareTo(earliest) < 0) earliest = date;
                        } catch (DateTimeParseException invalid) {
                            throw new JSONException("Invalid date in Elementley metadata.");
                        }
                    }
                    row.data.put(name, earliest);
                } else if (latest.coversEarlier) {
                    row.data.put(name, latest.value);
                } else {
                    row.data.put(name, resolve(latest, frontier(latest, change -> true), row, name));
                }
            }
            return row;
        }
    }

    private Entity entity(String kind, String key) {
        return entities.computeIfAbsent(kind, name -> new HashMap<>()).computeIfAbsent(key, Entity::new);
    }

    List<Row> rows(String kind) throws JSONException {
        List<Row> rows = new ArrayList<>();
        for (Entity item : entities.getOrDefault(kind, Collections.emptyMap()).values()) {
            if (!item.fields.isEmpty()) rows.add(item.resolveRow());
        }
        return rows;
    }

    // Desktop projects edits as activity on a live paper, file, and collection hierarchy.
    // Thus an offline edit concurrent with a deletion keeps the agreed version visible.
    void apply(Change change) throws JSONException {
        if (change.waiting != 0 || change.seen.getOrDefault(change.actor, 0L) != change.sequence - 1) {
            throw new JSONException("Missing or divergent change on a library device.");
        }
        JSONArray operations = change.operations;
        change.operations = null;
        Set<Entity> articles = new HashSet<>(), editedPapers = new HashSet<>(), explicitTrash = new HashSet<>();
        Set<Entity> files = new HashSet<>(), explicitBases = new HashSet<>();
        Map<Entity, Set<String>> marks = new HashMap<>();
        Set<Entity> folders = new HashSet<>(), named = new HashSet<>();
        Map<Entity, Boolean> explicitRemoval = new HashMap<>();
        for (int i = 0; i < operations.length(); i++) {
            Object raw = operations.get(i);
            String kind, key, field;
            Object value;
            if (raw instanceof Op op) {
                kind = op.kind;
                key = op.key;
                field = op.field;
                value = op.value;
            } else {
                JSONObject op = operations.getJSONObject(i);
                kind = op.getString("entity");
                key = op.getString("key");
                field = op.getString("field");
                value = op.get("value");
            }
            Pattern keyPattern = kind.equals("membership") ? MEMBERSHIP : ID;
            if (!keyPattern.matcher(key).matches()
                    || (field.equals("base") && value != JSONObject.NULL && !DIGEST.matcher(value.toString()).matches())) {
                throw new JSONException("Invalid Elementley identifier.");
            }
            if (field.equals("last_read_at")) continue;
            Entity item = entity(kind, key);
            List<Write> previous = item.before(field, change);
            item.add(field, change, value);
            if (field.equals("trashed")) explicitTrash.add(item);
            if (field.equals("removed")) explicitRemoval.put(item, Boolean.TRUE.equals(value));
            if (field.equals("base")) explicitBases.add(item);
            if (field.equals("name") && kind.equals("collection")) named.add(item);
            if (agreed(previous, value)) continue;
            switch (kind) {
                case "article":
                    if (!field.equals("trashed")) editedPapers.add(item);
                    break;
                case "membership":
                    if (!previous.isEmpty() || Boolean.TRUE.equals(value)) {
                        String[] parts = key.split(":");
                        folders.add(entity("collection", parts[0]));
                        articles.add(entity("article", parts[1]));
                    }
                    break;
                case "collection":
                    folders.add(item);
                    if (field.equals("parent_id") && value instanceof String) {
                        folders.add(entity("collection", (String) value));
                    }
                    break;
                case "attachment":
                    files.add(item);
                    if (field.equals("article") && value instanceof String) articles.add(entity("article", (String) value));
                    break;
                case "annotation":
                    for (Write old : previous) addMark(marks, old.value);
                    addMark(marks, value);
                    break;
                default:
                    throw new JSONException("Unsupported Elementley record type.");
            }
        }
        for (Map.Entry<Entity, Set<String>> entry : marks.entrySet()) {
            Entity file = entry.getKey();
            files.add(file);
            if (explicitBases.contains(file) || entry.getValue().size() != 1) continue;
            String base = entry.getValue().iterator().next();
            if (agreed(file.before("base", change), base)) file.add("base", change, base);
        }
        for (Entity file : files) {
            for (Write owner : file.before("article", change)) {
                if (owner.value instanceof String) articles.add(entity("article", (String) owner.value));
            }
        }
        articles.addAll(editedPapers);
        articles.removeAll(explicitTrash);
        for (Entity paper : articles) {
            List<Write> before = paper.before("trashed", change);
            if ((before.isEmpty() && editedPapers.contains(paper)) || agreed(before, false)) {
                paper.add("trashed", change, false);
            }
        }
        ArrayDeque<Entity> pending = new ArrayDeque<>(folders);
        while (!pending.isEmpty()) {
            Entity folder = pending.remove();
            if (!named.contains(folder) && folder.before("name", change).isEmpty()) continue;
            if (Boolean.TRUE.equals(explicitRemoval.get(folder))) continue;
            if (!explicitRemoval.containsKey(folder)) {
                List<Write> before = folder.before("removed", change);
                if (!before.isEmpty() && !agreed(before, false)) continue;
                folder.add("removed", change, false);
            }
            Object parent = resolve(folder.fields.get("parent_id"), folder.before("parent_id", change), null, "parent_id");
            if (parent instanceof String) {
                Entity ancestor = entity("collection", (String) parent);
                if (folders.add(ancestor)) pending.add(ancestor);
            }
        }
    }

    private void addMark(Map<Entity, Set<String>> marks, Object value) throws JSONException {
        if (value == JSONObject.NULL) return;
        if (!(value instanceof JSONObject)) throw new JSONException("Invalid Elementley annotation.");
        JSONObject data = (JSONObject) value;
        Entity file = entity("attachment", data.getString("attachment"));
        marks.computeIfAbsent(file, key -> new HashSet<>()).add(data.getString("base"));
    }
}

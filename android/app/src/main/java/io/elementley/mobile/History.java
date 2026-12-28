package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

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
    private static final class Change {
        final String actor;
        final long sequence;
        final Map<String, Long> seen = new HashMap<>();
        final List<Change> children = new ArrayList<>();
        final JSONArray operations;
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
            if (change.seen.getOrDefault(change.actor, 0L) != change.sequence - 1) {
                throw new JSONException("Missing or divergent change on a library device.");
            }
            result.apply(change);
            applied++;
            for (Change child : change.children) {
                change.seen.forEach((actor, seq) -> child.seen.merge(actor, seq, Math::max));
                child.seen.merge(change.actor, change.sequence, Math::max);
                if (--child.waiting == 0) ready.add(child);
            }
        }
        if (applied != commits.size()) throw new JSONException("Circular history in the Elementley library.");
        return result;
    }

    private static final class Write {
        final Change change;
        final Object value;

        Write(Change change, Object value) {
            this.change = change;
            this.value = value;
        }
    }

    private static boolean same(Object left, Object right) {
        // Android's JSONObject and JSONArray compare identity. Desktop serializes nested keys in sorted order.
        if (left instanceof JSONObject || left instanceof JSONArray) {
            return left.getClass() == right.getClass() && left.toString().equals(right.toString());
        }
        return left.equals(right);
    }

    private static List<Write> frontier(List<Write> writes, Predicate<Change> include) {
        List<Write> active = new ArrayList<>();
        for (int i = writes.size() - 1; i >= 0; i--) {
            Write candidate = writes.get(i);
            if (!include.test(candidate.change)) continue;
            boolean replaced = false;
            for (Write other : active) {
                if (other.change.sees(candidate.change)) {
                    replaced = true;
                    break;
                }
            }
            if (!replaced) active.add(candidate);
        }
        return active;
    }

    private static boolean agreed(List<Write> versions, Object value) {
        if (versions.isEmpty()) return false;
        for (Write version : versions) if (!same(version.value, value)) return false;
        return true;
    }

    private static Object resolve(List<Write> writes, List<Write> active, Row row, String field) {
        if (active.isEmpty()) return JSONObject.NULL;
        Object value = active.get(0).value;
        if (active.size() == 1 || agreed(active, value)) return value;
        if (field.equals("present")) return true; // A concurrent membership add wins.
        if (row != null) row.conflicts.add(field);
        List<Write> common = frontier(writes, candidate -> {
            for (Write head : active) if (!head.change.sees(candidate)) return false;
            return true;
        });
        if (!common.isEmpty() && agreed(common, common.get(0).value)) return common.get(0).value;
        return JSONObject.NULL;
    }

    private static final class Entity {
        final String id;
        final Map<String, List<Write>> fields = new HashMap<>();

        Entity(String id) { this.id = id; }

        List<Write> before(String field, Change change) {
            List<Write> writes = fields.get(field);
            return writes == null ? Collections.emptyList() : frontier(writes, change::sees);
        }

        void add(String field, Change change, Object value) throws JSONException {
            List<Write> writes = fields.computeIfAbsent(field, key -> new ArrayList<>());
            if (!writes.isEmpty() && writes.get(writes.size() - 1).change == change) {
                throw new JSONException("A library change repeats an entity field.");
            }
            writes.add(new Write(change, value));
        }

        Row resolveRow() throws JSONException {
            Row row = new Row(id);
            for (Map.Entry<String, List<Write>> field : fields.entrySet()) {
                String name = field.getKey();
                List<Write> writes = field.getValue();
                if (name.equals("added_at")) {
                    String earliest = null;
                    for (Write write : writes) {
                        if (write.value == JSONObject.NULL) continue;
                        try {
                            String date = UTC.format(OffsetDateTime.parse(write.value.toString()).toInstant());
                            if (earliest == null || date.compareTo(earliest) < 0) earliest = date;
                        } catch (DateTimeParseException invalid) {
                            throw new JSONException("Invalid date in Elementley metadata.");
                        }
                    }
                    row.data.put(name, earliest);
                } else {
                    List<Write> active = writes.size() == 1 ? writes : frontier(writes, change -> true);
                    row.data.put(name, resolve(writes, active, row, name));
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
    private void apply(Change change) throws JSONException {
        Set<Entity> articles = new HashSet<>(), editedPapers = new HashSet<>(), explicitTrash = new HashSet<>();
        Set<Entity> files = new HashSet<>(), explicitBases = new HashSet<>();
        Map<Entity, Set<String>> marks = new HashMap<>();
        Set<Entity> folders = new HashSet<>(), named = new HashSet<>();
        Map<Entity, Boolean> explicitRemoval = new HashMap<>();
        for (int i = 0; i < change.operations.length(); i++) {
            JSONObject op = change.operations.getJSONObject(i);
            String kind = op.getString("entity"), key = op.getString("key"), field = op.getString("field");
            Object value = op.get("value");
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

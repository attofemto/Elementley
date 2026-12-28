package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.text.Normalizer;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.EnumMap;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.regex.Pattern;

/** Read model of the desktop library. Building this catalog never opens an attachment. */
final class Catalog {
    private static final Pattern MARKS = Pattern.compile("\\p{M}+");
    final List<Paper> papers = new ArrayList<>();
    final List<Folder> folders = new ArrayList<>();
    AnnotationOutbox.State state;

    static String normalize(String value) {
        int i = 0;
        while (i < value.length() && value.charAt(i) < 128) i++;
        if (i == value.length()) return value.toLowerCase(Locale.ROOT);
        return MARKS.matcher(Normalizer.normalize(value, Normalizer.Form.NFD))
                .replaceAll("").toLowerCase(Locale.ROOT);
    }

    static final class Paper {
        final String searchText;
        final String id, title, authors, year, publication, doi, tags, abstractText, citationKey, addedAt;
        final boolean favorite, read, trashConflict;
        final Set<String> folderIds = new HashSet<>();
        final List<Attachment> attachments = new ArrayList<>();
        Attachment main;
        boolean conflict;

        Paper(History.Row row) throws JSONException {
            id = row.id;
            title = row.text("title");
            authors = join(row.data.optJSONArray("authors"), "; ");
            year = row.text("year");
            publication = row.text("publication");
            doi = row.text("doi");
            tags = join(row.data.optJSONArray("tags"), ", ");
            abstractText = row.text("abstract");
            citationKey = row.text("citation_key");
            searchText = normalize(String.join(" ", title, authors, year, publication, doi, tags, citationKey));
            addedAt = row.text("added_at");
            favorite = row.data.optBoolean("favorite");
            read = row.data.optBoolean("read");
            trashConflict = row.conflicts.contains("trashed");
            conflict = !row.conflicts.isEmpty();
        }

        // Cache only fields the reader searches. A fresh catalog gets fresh paper models.
        private final EnumMap<PaperFilter.Field, String> normalized = new EnumMap<>(PaperFilter.Field.class);

        String filterText(PaperFilter.Field field) {
            if (field == PaperFilter.Field.ALL) return searchText;
            return normalized.computeIfAbsent(field, key -> normalize(switch (key) {
                case AUTHOR -> authors;
                case TITLE -> title;
                case YEAR -> year;
                case PUBLICATION -> publication;
                case DOI -> doi;
                case TAG -> tags;
                case CITATION_KEY -> citationKey;
                case ALL -> searchText;
            }));
        }

        private static String join(JSONArray items, String separator) throws JSONException {
            if (items == null) return "";
            StringBuilder result = new StringBuilder();
            for (int i = 0; i < items.length(); i++) {
                if (i > 0) result.append(separator);
                result.append(items.getString(i));
            }
            return result.toString();
        }
    }

    static final class Attachment {
        final String id, name, digest;
        final boolean conflict;
        final List<JSONObject> annotations = new CopyOnWriteArrayList<>();
        private final int priority;

        Attachment(History.Row row) {
            id = row.id;
            name = row.text("name");
            digest = row.text("base");
            conflict = !row.conflicts.isEmpty();
            String role = row.text("role");
            // Legacy PDFs predate both role and format. Prefer an explicitly assigned main PDF.
            if (row.conflicts.contains("role") || role.equals("supplement")) priority = 2;
            else priority = role.equals("main") ? 0 : 1;
        }
    }

    static final class Folder {
        final String id, name, parentId, icon;
        final int depth;

        Folder(History.Row row, String parentId, int depth) {
            id = row.id;
            name = row.text("name");
            icon = row.text("icon");
            this.parentId = parentId;
            this.depth = depth;
        }
    }

    static Catalog from(List<JSONObject> verifiedCommits) throws JSONException {
        return from(History.replay(verifiedCommits));
    }

    static Catalog from(History history) throws JSONException {
        Catalog catalog = new Catalog();
        Map<String, Paper> byId = new HashMap<>();
        for (History.Row row : history.rows("article")) {
            if (row.data.optBoolean("trashed")) continue;
            Paper paper = new Paper(row);
            byId.put(paper.id, paper);
            catalog.papers.add(paper);
        }
        catalog.papers.sort(Comparator.comparing((Paper paper) -> paper.addedAt).reversed()
                .thenComparing(paper -> paper.title, String.CASE_INSENSITIVE_ORDER)
                .thenComparing(paper -> paper.id));
        catalog.linkFolders(history, byId);
        catalog.linkPdfs(history, byId);
        return catalog;
    }

    private void linkFolders(History history, Map<String, Paper> byId) throws JSONException {
        Map<String, History.Row> all = new HashMap<>();
        for (History.Row row : history.rows("collection")) all.put(row.id, row);
        Map<String, Folder> active = new HashMap<>();
        Map<String, List<Folder>> children = new HashMap<>();
        for (History.Row row : all.values()) {
            if (row.data.optBoolean("removed")) continue;
            String parent = row.text("parent_id");
            Set<String> path = new HashSet<>();
            path.add(row.id);
            String cursor = parent;
            boolean hidden = false;
            while (!cursor.isEmpty()) {
                History.Row ancestor = all.get(cursor);
                if (ancestor == null || !path.add(cursor)) {
                    // A concurrent move can leave an orphan or a cycle. Show it at the root.
                    parent = "";
                    break;
                }
                hidden |= ancestor.data.optBoolean("removed");
                cursor = ancestor.text("parent_id");
            }
            if (hidden && !parent.isEmpty()) continue;
            Folder folder = new Folder(row, parent, parent.isEmpty() ? 0 : path.size() - 1);
            active.put(folder.id, folder);
            children.computeIfAbsent(parent, key -> new ArrayList<>()).add(folder);
        }
        ArrayDeque<String> pending = new ArrayDeque<>();
        pending.push("");
        while (!pending.isEmpty()) {
            String id = pending.pop();
            if (!id.isEmpty()) folders.add(active.get(id));
            List<Folder> branch = children.get(id);
            if (branch == null) continue;
            branch.sort(Comparator.comparing((Folder f) -> f.name, String.CASE_INSENSITIVE_ORDER)
                    .thenComparing(f -> f.id));
            for (int i = branch.size() - 1; i >= 0; i--) pending.push(branch.get(i).id);
        }
        for (History.Row row : history.rows("membership")) {
            if (!row.data.optBoolean("present")) continue;
            String[] ids = row.id.split(":");
            Paper paper = byId.get(ids[1]);
            if (paper == null) continue;
            Folder folder = active.get(ids[0]);
            while (folder != null && paper.folderIds.add(folder.id)) folder = active.get(folder.parentId);
        }
    }

    private void linkPdfs(History history, Map<String, Paper> byId) throws JSONException {
        Map<String, Attachment> files = new HashMap<>();
        for (History.Row row : history.rows("attachment")) {
            Paper paper = byId.get(row.text("article"));
            if (paper == null) continue;
            paper.conflict |= !row.conflicts.isEmpty();
            if (row.text("base").isEmpty() || row.text("format").equals("file")) continue;
            Attachment file = new Attachment(row);
            files.put(file.id, file);
            paper.attachments.add(file);
        }
        // The published lists support concurrent reads. Populate each in a single
        // copy, even when an imported paper has thousands of highlights.
        Map<Attachment, List<JSONObject>> annotations = new HashMap<>();
        for (History.Row row : history.rows("annotation")) {
            JSONObject data = row.data.optJSONObject("data");
            if (data == null) continue;
            Attachment file = files.get(data.optString("attachment"));
            if (file == null || !file.digest.equals(data.optString("base"))) continue;
            JSONObject mark = new JSONObject();
            for (java.util.Iterator<String> keys = data.keys(); keys.hasNext();) {
                String key = keys.next();
                mark.put(key, data.get(key));
            }
            annotations.computeIfAbsent(file, key -> new ArrayList<>()).add(mark.put("id", row.id));
        }
        annotations.forEach((file, marks) -> file.annotations.addAll(marks));
        for (Paper paper : papers) {
            for (Attachment file : paper.attachments) {
                if (file.priority == 2) continue;
                if (paper.main == null || file.priority < paper.main.priority
                        || (file.priority == paper.main.priority && file.id.compareTo(paper.main.id) < 0)) {
                    paper.main = file;
                }
            }
            paper.attachments.sort(Comparator.comparing((Attachment file) -> file != paper.main)
                    .thenComparing(file -> file.name, String.CASE_INSENSITIVE_ORDER)
                    .thenComparing(file -> file.id));
        }
    }
}

package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Read-only view for a first sync. Never expose a change ahead of its parents. */
final class ImportPreview {
    private static final class Item {
        final String id, path;
        final History.Change change;

        Item(String path, JSONObject record) throws JSONException {
            this.path = path;
            id = record.getString("id");
            change = new History.Change(record);
        }
    }

    private final History history = new History();
    private final Map<String, History.Change> applied = new HashMap<>();
    private final Map<String, List<Item>> waiting = new HashMap<>();
    private final StringBuilder paths;
    private int displayed;
    private long lastDisplay;

    ImportPreview(String library, int previousSize) {
        paths = new StringBuilder(library).append('\n');
        displayed = previousSize;
    }

    void accept(String path, JSONObject record) throws IOException {
        try {
            Item item = new Item(path, record);
            JSONArray parents = record.getJSONArray("parents");
            for (int i = 0; i < parents.length(); i++) {
                String id = parents.getString(i);
                History.Change parent = applied.get(id);
                if (parent == null) waiting.computeIfAbsent(id, k -> new ArrayList<>()).add(item);
                else item.change.observe(parent);
            }
            if (item.change.waiting != 0) return;
            ArrayDeque<Item> ready = new ArrayDeque<>();
            ready.add(item);
            while (!ready.isEmpty()) {
                Item next = ready.remove();
                history.apply(next.change);
                applied.put(next.id, next.change);
                paths.append(next.path).append('\n');
                List<Item> children = waiting.remove(next.id);
                if (children == null) continue;
                for (Item child : children) {
                    child.change.observe(next.change);
                    if (child.change.waiting == 0) ready.add(child);
                }
            }
        } catch (JSONException bad) {
            throw new IOException("Invalid changes in the library. Sync from the desktop and retry.", bad);
        }
    }

    int size() { return displayed; }

    // Grow the batch size so a long import doesn't rebuild the full list for every response.
    boolean due(long now) {
        int added = applied.size() - displayed;
        if (added <= 0) return false;
        return displayed == 0 || (now - lastDisplay >= 1500 &&
                (added >= Math.max(12, displayed / 10) || now - lastDisplay >= 8000));
    }

    Catalog snapshot(File index, long now) throws IOException {
        if (applied.size() <= displayed) return null;
        Catalog view;
        try {
            view = Catalog.from(history);
        } catch (JSONException bad) {
            throw new IOException("Cannot display this library yet.", bad);
        }
        // Keep a separate checkpoint. Only Dav can publish the complete writable catalog.
        File part = File.createTempFile("preview-", ".part", index.getParentFile());
        try {
            Files.write(part.toPath(), paths.toString().getBytes(UTF_8));
            Files.move(part.toPath(), index.toPath(), StandardCopyOption.ATOMIC_MOVE,
                    StandardCopyOption.REPLACE_EXISTING);
        } finally {
            part.delete();
        }
        lastDisplay = now;
        displayed = applied.size();
        return view;
    }
}

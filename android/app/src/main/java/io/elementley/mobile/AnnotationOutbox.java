package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.TreeSet;
import java.util.UUID;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Owned by the library worker. Every saved mark is already an immutable desktop change. */
final class AnnotationOutbox {
    private static final String ACTOR = "annotation-actor";

    static final class State {
        final String actor, library;
        final Set<String> heads = new TreeSet<>();
        long sequence;

        State(String actor, List<JSONObject> changes) throws JSONException, IOException {
            this.actor = actor;
            library = changes.get(0).getString("library");
            for (JSONObject change : changes) {
                if (!library.equals(change.getString("library"))) {
                    throw new IOException("Pending notes belong to a different library.");
                }
                heads.add(change.getString("id"));
                if (actor.equals(change.getString("actor"))) {
                    sequence = Math.max(sequence, change.getLong("seq"));
                }
            }
            // DAV listings are unordered. Remove parents only after collecting every ID.
            for (JSONObject change : changes) {
                JSONArray parents = change.getJSONArray("parents");
                for (int i = 0; i < parents.length(); i++) heads.remove(parents.getString(i));
            }
        }
    }

    static final class Pending {
        final String actor, library, id;
        final long seq;
        final byte[] bytes;
        private final JSONObject change;
        private final File path;

        Pending(File path) throws IOException, JSONException {
            this.path = path;
            bytes = Files.readAllBytes(path.toPath());
            change = new JSONObject(new String(bytes, UTF_8));
            actor = change.getString("actor");
            library = change.getString("library");
            seq = change.getLong("seq");
            id = change.getString("id");
            change.remove("id");
            boolean intact = id.equals(digest(AnnotationJson.encode(change)));
            change.put("id", id);
            if (!intact || !Arrays.equals(bytes, AnnotationJson.encode(change))
                    || !path.getName().equals(filename(actor, seq))) {
                throw new IOException("A saved annotation failed its integrity check.");
            }
        }
    }

    private static String filename(String actor, long sequence) {
        return "annotation-" + actor + "-" + sequence + ".pending";
    }

    private static void write(File target, byte[] contents) throws IOException {
        if (target.exists()) throw new IOException("The library changed. Reopen this PDF before saving.");
        File temporary = File.createTempFile("annotation-", ".part", target.getParentFile());
        try {
            try (FileOutputStream stream = new FileOutputStream(temporary)) {
                stream.write(contents);
                stream.getFD().sync();
            }
            Files.move(temporary.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE);
        } finally {
            temporary.delete();
        }
    }

    private static String key() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    private static String digest(byte[] raw) {
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(raw);
            StringBuilder output = new StringBuilder(64);
            for (byte b : hash) {
                output.append(Character.forDigit((b >>> 4) & 15, 16));
                output.append(Character.forDigit(b & 15, 16));
            }
            return output.toString();
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    static List<Pending> pending(File directory) throws IOException {
        List<Pending> queue = new ArrayList<>();
        if (!directory.exists()) return queue;
        File[] paths = directory.listFiles((dir, name) -> name.startsWith("annotation-") && name.endsWith(".pending"));
        if (paths == null) throw new IOException("Cannot read pending annotations.");
        try {
            for (File path : paths) queue.add(new Pending(path));
        } catch (JSONException e) {
            throw new IOException("A saved annotation is damaged.", e);
        }
        queue.sort(Comparator.comparingLong(record -> record.seq));
        return queue;
    }

    /** Replay pending edits alongside remote history, including after a lost publication response. */
    static Catalog project(File directory, List<JSONObject> verified) throws IOException {
        List<Pending> queue = pending(directory);
        if (verified.isEmpty() && queue.isEmpty()) return new Catalog();
        File identity = new File(directory, ACTOR);
        if (!identity.exists() && queue.isEmpty()) write(identity, key().getBytes(UTF_8));
        String actor = new String(Files.readAllBytes(identity.toPath()), UTF_8);
        if (!actor.matches("[0-9a-f]{32}")) throw new IOException("Invalid annotation device ID.");
        try {
            List<JSONObject> changes = new ArrayList<>(verified);
            Set<String> known = new HashSet<>();
            for (JSONObject change : verified) known.add(change.getString("id"));
            for (Pending record : queue) {
                if (!actor.equals(record.actor)) throw new IOException("Pending notes belong to another device.");
                if (known.add(record.id)) changes.add(record.change);
            }
            State state = new State(actor, changes);
            Catalog catalog = Catalog.from(changes);
            catalog.state = state;
            return catalog;
        } catch (JSONException e) {
            throw new IOException("Incomplete or invalid Elementley library. Refresh after desktop sync finishes.", e);
        }
    }

    // Only the DAV client that has durably published the verified local index may acknowledge records.
    static void acknowledge(File directory, Set<String> remoteIds) throws IOException {
        for (Pending record : pending(directory)) {
            if (remoteIds.contains(record.id)) Files.deleteIfExists(record.path.toPath());
        }
    }

    static JSONObject enqueue(File directory, Catalog catalog, String attachmentId, String expectedDigest,
                              JSONObject mark) throws IOException {
        State state = catalog.state;
        if (state == null || state.heads.isEmpty() || state.sequence == Long.MAX_VALUE) {
            throw new IOException("Refresh the library before adding notes.");
        }
        Catalog.Attachment file = findFile(catalog, attachmentId, expectedDigest);
        try {
            JSONObject data = AnnotationJson.normalize(mark, file.id, file.digest);
            String annotation = key();
            JSONObject operation = new JSONObject().put("entity", "annotation").put("key", annotation)
                    .put("field", "data").put("value", data);
            long sequence = state.sequence + 1;
            JSONObject change = new JSONObject().put("library", state.library).put("actor", state.actor)
                    .put("seq", sequence).put("parents", new JSONArray(state.heads))
                    .put("ops", new JSONArray().put(operation));
            String id = digest(AnnotationJson.encode(change));
            byte[] bytes = AnnotationJson.encode(change.put("id", id));
            write(new File(directory, filename(state.actor, sequence)), bytes);
            state.sequence = sequence;
            state.heads.clear();
            state.heads.add(id);
            data.put("id", annotation);
            file.annotations.add(data);
            return data;
        } catch (JSONException e) {
            throw new IOException("Invalid PDF annotation.", e);
        }
    }

    private static Catalog.Attachment findFile(Catalog catalog, String id, String expectedDigest) throws IOException {
        for (Catalog.Paper paper : catalog.papers) {
            for (Catalog.Attachment file : paper.attachments) {
                if (file.id.equals(id) && file.digest.equals(expectedDigest)) {
                    if (paper.trashConflict || file.conflict) {
                        throw new IOException("Resolve this PDF’s conflicts on your PC first.");
                    }
                    return file;
                }
            }
        }
        throw new IOException("This PDF revision is no longer attached. Reopen the paper from Library.");
    }
}

package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.junit.Assert.*;

public class AnnotationOutboxTest {
    @Rule public TemporaryFolder temp = new TemporaryFolder();
    private static final String ACTOR = "00112233445566778899001122334455";
    private static final String PAPER = "00112233445566778899001122334456";
    private static final String FILE = "00112233445566778899001122334457";
    private static final String BASE = ACTOR + FILE;
    private static final String HEAD = ACTOR + PAPER;

    private static JSONObject operation(String kind, String key, String field, Object value) throws JSONException {
        return new JSONObject().put("entity", kind).put("key", key).put("field", field).put("value", value);
    }

    private static JSONObject imported() throws JSONException {
        JSONArray ops = new JSONArray()
                .put(operation("article", PAPER, "title", "Test"))
                .put(operation("attachment", FILE, "article", PAPER))
                .put(operation("attachment", FILE, "base", BASE));
        return new JSONObject().put("actor", ACTOR).put("library", PAPER).put("id", HEAD)
                .put("seq", 1).put("parents", new JSONArray()).put("ops", ops);
    }

    private static JSONObject note() throws JSONException {
        return new JSONObject().put("type", "note").put("page", 0).put("rect", new JSONArray("[8,2,20,14]"))
                .put("text", "Žluté světlo / 🧪 \"test\"\n\t\\");
    }

    private static JSONObject read(AnnotationOutbox.Pending pending) throws JSONException {
        return new JSONObject(new String(pending.bytes, UTF_8));
    }

    @Test public void stableCommitsSurviveRestartAndPartialAck() throws Exception {
        File dir = temp.newFolder();
        List<JSONObject> source = Collections.singletonList(imported());
        Catalog original = AnnotationOutbox.project(dir, source);
        JSONObject saved = AnnotationOutbox.enqueue(dir, original, FILE, BASE, note());
        assertEquals(saved.getString("id"), original.papers.get(0).main.annotations.get(0).getString("id"));
        AnnotationOutbox.Pending first = AnnotationOutbox.pending(dir).get(0);
        assertEquals(1, first.seq);
        assertEquals(HEAD, read(first).getJSONArray("parents").getString(0));
        JSONObject op = read(first).getJSONArray("ops").getJSONObject(0);
        assertEquals("annotation", op.getString("entity"));
        assertEquals("data", op.getString("field"));
        assertEquals(saved.getString("id"), op.getString("key"));
        assertFalse(op.getJSONObject("value").has("id"));
        assertEquals(note().getString("text"), op.getJSONObject("value").getString("text"));

        Catalog restart = AnnotationOutbox.project(dir, source);
        assertEquals(1, restart.papers.get(0).main.annotations.size());
        JSONObject highlight = new JSONObject().put("page", 1).put("type", "highlight")
                .put("quads", new JSONArray("[1.234567,45,77,45,1.234567,20,77,20]"));
        JSONObject added = AnnotationOutbox.enqueue(dir, restart, FILE, BASE, highlight);
        assertEquals("[1.235,20,77,45]", added.getJSONArray("rect").toString());
        List<AnnotationOutbox.Pending> records = AnnotationOutbox.pending(dir);
        assertArrayEquals(first.bytes, records.get(0).bytes);
        AnnotationOutbox.Pending second = records.get(1);
        assertEquals(first.actor, second.actor);
        assertEquals(2, second.seq);
        assertEquals(first.id, read(second).getJSONArray("parents").getString(0));

        List<JSONObject> partial = Arrays.asList(read(first), imported());
        Catalog retry = AnnotationOutbox.project(dir, partial);
        assertEquals(2, retry.papers.get(0).main.annotations.size());
        AnnotationOutbox.acknowledge(dir, Collections.singleton(first.id));
        assertEquals(1, AnnotationOutbox.pending(dir).size());
        assertArrayEquals(second.bytes, AnnotationOutbox.pending(dir).get(0).bytes);
        List<JSONObject> published = Arrays.asList(read(second), imported(), read(first));
        AnnotationOutbox.acknowledge(dir, Collections.singleton(second.id));
        assertTrue(AnnotationOutbox.pending(dir).isEmpty());
        Catalog synced = AnnotationOutbox.project(dir, published);
        assertEquals(2, synced.papers.get(0).main.annotations.size());
        AnnotationOutbox.enqueue(dir, synced, FILE, BASE, note());
        AnnotationOutbox.Pending third = AnnotationOutbox.pending(dir).get(0);
        assertEquals(3, third.seq);
        assertEquals(second.actor, third.actor);
        assertEquals(second.id, read(third).getJSONArray("parents").getString(0));
    }

    @Test public void concurrentDesktopRemovalIsNotSilentlyAppliedToAnOfflineEdit() throws Exception {
        File dir = temp.newFolder();
        Catalog original = AnnotationOutbox.project(dir, Collections.singletonList(imported()));
        AnnotationOutbox.enqueue(dir, original, FILE, BASE, note());
        JSONObject detach = new JSONObject().put("actor", ACTOR).put("library", PAPER).put("id", PAPER + FILE)
                .put("seq", 2).put("parents", new JSONArray().put(HEAD))
                .put("ops", new JSONArray().put(operation("attachment", FILE, "base", JSONObject.NULL)));
        Catalog conflict = AnnotationOutbox.project(dir, Arrays.asList(imported(), detach));
        assertTrue(conflict.papers.get(0).conflict);
        assertEquals(1, conflict.papers.get(0).main.annotations.size());
        assertThrows(IOException.class, () -> AnnotationOutbox.enqueue(dir, conflict, FILE, BASE, note()));
        assertEquals(1, AnnotationOutbox.pending(dir).size());
    }

    @Test public void unrelatedTitleConflictAllowsNotesWithBothObservedParents() throws Exception {
        File dir = temp.newFolder();
        JSONObject left = new JSONObject().put("actor", ACTOR).put("library", PAPER).put("id", PAPER + FILE)
                .put("seq", 2).put("parents", new JSONArray().put(HEAD))
                .put("ops", new JSONArray().put(operation("article", PAPER, "title", "Left")));
        JSONObject right = new JSONObject().put("actor", FILE).put("library", PAPER).put("id", FILE + PAPER)
                .put("seq", 1).put("parents", new JSONArray().put(HEAD))
                .put("ops", new JSONArray().put(operation("article", PAPER, "title", "Right")));
        Catalog catalog = AnnotationOutbox.project(dir, Arrays.asList(right, imported(), left));
        assertTrue(catalog.papers.get(0).conflict);
        AnnotationOutbox.enqueue(dir, catalog, FILE, BASE, note());
        JSONArray parents = read(AnnotationOutbox.pending(dir).get(0)).getJSONArray("parents");
        assertEquals(2, parents.length());
        assertEquals(left.getString("id"), parents.getString(0));
        assertEquals(right.getString("id"), parents.getString(1));
    }

    @Test public void invalidGeometryWrongRevisionOrCorruptQueueCannotPublish() throws Exception {
        File dir = temp.newFolder();
        Catalog catalog = AnnotationOutbox.project(dir, Collections.singletonList(imported()));
        assertThrows(IOException.class, () -> AnnotationOutbox.enqueue(dir, catalog, FILE, HEAD, note()));
        assertThrows(IOException.class, () -> AnnotationOutbox.enqueue(dir, catalog, FILE, BASE,
                note().put("rect", new JSONArray("[0,0,0,0]"))));
        assertTrue(AnnotationOutbox.pending(dir).isEmpty());
        assertTrue(catalog.papers.get(0).main.annotations.isEmpty());
        AnnotationOutbox.enqueue(dir, catalog, FILE, BASE, note());
        File queued = dir.listFiles((d, name) -> name.endsWith(".pending"))[0];
        Files.write(queued.toPath(), new byte[]{1, 2});
        assertThrows(IOException.class, () -> AnnotationOutbox.pending(dir));
        assertTrue(queued.isFile());
    }

    @Test public void encodingUsesCompactUnicodeAndSortedKeysWithDesktopEscaping() throws Exception {
        JSONObject value = new JSONObject().put("z", new JSONArray("[1,0.2,0.001]"))
                .put("a", "β</a>\b\r\n\u001f\t𐐷");
        assertEquals("{\"a\":\"β</a>\\b\\r\\n\\u001f\\t𐐷\",\"z\":[1,0.2,0.001]}",
                new String(AnnotationJson.encode(value), UTF_8));
    }
}

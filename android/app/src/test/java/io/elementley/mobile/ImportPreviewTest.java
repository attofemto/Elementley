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

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.junit.Assert.*;

/** The DAV reader delivers verified changes in completion order, including cached changes. */
public class ImportPreviewTest {
    private static final String LIBRARY = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    private static final String PAPER = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    private static final String FILE = "cccccccccccccccccccccccccccccccc";
    private static final String BASE = FILE + FILE;

    @Rule public TemporaryFolder cache = new TemporaryFolder();

    private static String contents(File index) throws IOException {
        return new String(Files.readAllBytes(index.toPath()), UTF_8);
    }

    private static JSONObject op(String kind, String key, String field, String value) throws JSONException {
        return new JSONObject().put("entity", kind).put("key", key).put("field", field).put("value", value);
    }

    private static JSONObject edit(int id, int actor, int sequence, int... parents) throws JSONException {
        JSONArray dependencies = new JSONArray();
        for (int parent : parents) dependencies.put(String.valueOf(parent));
        JSONArray operations = new JSONArray().put(op("article", PAPER, "title", "Revision " + id));
        if (id == 1) {
            operations.put(op("attachment", FILE, "article", PAPER));
            operations.put(op("attachment", FILE, "base", BASE));
        }
        JSONObject change = new JSONObject().put("id", String.valueOf(id)).put("actor", String.valueOf(actor))
                .put("seq", sequence).put("library", LIBRARY).put("parents", dependencies).put("ops", operations);
        return History.parse(change.toString().getBytes(UTF_8));
    }

    @Test public void outOfOrderMergeWaitsForBothParentsAndPublishesIndependentReadOnlySnapshots()
            throws Exception {
        File index = new File(cache.getRoot(), "preview.index");
        ImportPreview preview = new ImportPreview(LIBRARY, 0);
        preview.accept("merge", edit(4, 1, 3, 2, 3));
        preview.accept("left", edit(2, 1, 2, 1));
        assertFalse(preview.due(10000));
        assertNull(preview.snapshot(index, 10000));
        assertFalse(index.exists());

        preview.accept("root", edit(1, 1, 1));
        assertTrue(preview.due(10001));
        Catalog partial = preview.snapshot(index, 10001);
        assertEquals(LIBRARY + "\nroot\nleft\n", contents(index));
        assertEquals("Revision 2", partial.papers.get(0).title);
        assertEquals(BASE, partial.papers.get(0).main.digest);
        assertNull(partial.state);
        assertThrows(IOException.class, () -> AnnotationOutbox.enqueue(
                cache.getRoot(), partial, FILE, BASE, new JSONObject()));
        assertTrue(AnnotationOutbox.pending(cache.getRoot()).isEmpty());

        preview.accept("right", edit(3, 2, 1, 1));
        Catalog merged = preview.snapshot(index, 10002);
        assertNull(merged.state);
        assertEquals("Revision 4", merged.papers.get(0).title);
        assertFalse(merged.papers.get(0).conflict);
        assertEquals("Revision 2", partial.papers.get(0).title);
        assertNotSame(partial.papers.get(0).main, merged.papers.get(0).main);
        assertEquals(LIBRARY + "\nroot\nleft\nright\nmerge\n", contents(index));
    }

    @Test public void resumeKeepsCheckpointUntilMoreChangesArriveAndThrottlesRebuilds() throws Exception {
        File index = cache.newFile("preview.index");
        Files.write(index.toPath(), "saved preview".getBytes(UTF_8));
        ImportPreview preview = new ImportPreview(LIBRARY, 120);
        preview.accept("1", edit(1, 1, 1));
        for (int i = 2; i <= 120; i++) preview.accept(String.valueOf(i), edit(i, 1, i, i - 1));
        assertFalse(preview.due(1000));
        assertNull(preview.snapshot(index, 1000));
        assertEquals("saved preview", contents(index));

        for (int i = 121; i <= 132; i++) preview.accept(String.valueOf(i), edit(i, 1, i, i - 1));
        assertFalse(preview.due(1499));
        assertTrue(preview.due(1500));
        assertEquals("Revision 132", preview.snapshot(index, 1500).papers.get(0).title);
        assertEquals(133, Files.readAllLines(index.toPath()).size());
        assertFalse(preview.due(3000));

        // After 132 changes the threshold grows to 13. A smaller batch still appears after 8 s.
        for (int i = 133; i <= 144; i++) preview.accept(String.valueOf(i), edit(i, 1, i, i - 1));
        assertFalse(preview.due(9499));
        assertTrue(preview.due(9500));
        assertEquals("Revision 144", preview.snapshot(index, 9500).papers.get(0).title);
        assertFalse(preview.due(20000));
    }

    @Test public void invalidProjectionLeavesBothIndexesIntact() throws Exception {
        File index = cache.newFile("preview.index");
        File complete = cache.newFile("catalog.index");
        Files.write(complete.toPath(), "complete catalog".getBytes(UTF_8));
        ImportPreview preview = new ImportPreview(LIBRARY, 0);
        preview.accept("root", edit(1, 1, 1));
        preview.snapshot(index, 100);
        JSONObject invalid = edit(2, 1, 2, 1);
        invalid.getJSONArray("ops").put(op("article", PAPER, "added_at", "invalid date"));
        preview.accept("broken", invalid);
        assertThrows(IOException.class, () -> preview.snapshot(index, 200));
        assertEquals(LIBRARY + "\nroot\n", contents(index));
        assertEquals("complete catalog", contents(complete));
    }
}

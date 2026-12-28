package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

import static org.junit.Assert.*;

/** Large synthetic inputs exercise the same compact parser used by the DAV cache. */
public class HistoryScaleTest {
    private static String key(int number) {
        return String.format(Locale.ROOT, "%032x", number);
    }

    private static JSONObject change(int id, int actor, int sequence, JSONArray parents, JSONArray ops)
            throws JSONException {
        return new JSONObject().put("id", String.valueOf(id)).put("actor", key(actor))
                .put("library", key(123)).put("seq", sequence).put("parents", parents).put("ops", ops);
    }

    private static JSONObject title(int paper, String value) throws JSONException {
        return new JSONObject().put("entity", "article").put("field", "title")
                .put("key", key(paper)).put("value", value);
    }

    private static JSONObject compact(JSONObject change) throws JSONException {
        return History.parse(change.toString().getBytes(StandardCharsets.UTF_8));
    }

    @Test public void compactImportSupportsPreviewAndIndependentReplay() throws JSONException {
        int papers = 2000;
        JSONArray ops = new JSONArray();
        for (int i = 0; i < papers; i++) {
            ops.put(title(i, "Paper " + i + " featuring \"ops\": [], []"));
            ops.put(title(i, "").put("field", "authors").put("value", new JSONArray().put("Černý, Kai")));
            ops.put(title(i, "").put("field", "doi").put("value", JSONObject.NULL));
        }
        JSONObject imported = compact(change(1, 1, 1, new JSONArray(), ops));
        JSONObject edited = compact(change(2, 1, 2, new JSONArray().put("1"),
                new JSONArray().put(title(0, "A revised title"))));
        History history = new History();
        History.Change first = new History.Change(imported);
        History.Change second = new History.Change(edited);
        history.apply(first);
        Catalog preview = Catalog.from(history);
        assertEquals(papers, preview.papers.size());
        assertEquals("Paper 0 featuring \"ops\": [], []", preview.papers.get(0).title);
        assertEquals("", preview.papers.get(0).doi);
        assertTrue(preview.papers.get(0).searchText.contains("cerny"));
        second.observe(first);
        history.apply(second);
        assertEquals("A revised title", Catalog.from(history).papers.get(0).title);
        assertTrue(preview.papers.get(0).title.startsWith("Paper 0"));
        Catalog replayed = Catalog.from(java.util.Arrays.asList(edited, imported));
        assertEquals(papers, replayed.papers.size());
        assertEquals("A revised title", replayed.papers.get(0).title);
    }

    @Test public void longHistoryRetainsCommonAncestorAcrossConflicts() throws JSONException {
        int length = 4000;
        List<JSONObject> changes = new ArrayList<>();
        for (int i = 1; i <= length; i++) {
            JSONArray parents = new JSONArray();
            if (i > 1) parents.put(String.valueOf(i - 1));
            changes.add(change(i, 1, i, parents, new JSONArray().put(title(42, "Revision " + i))));
        }
        changes.add(change(length + 1, 2, 1, new JSONArray().put("1000"),
                new JSONArray().put(title(42, "Other device"))));
        Collections.reverse(changes);
        Catalog.Paper conflicted = Catalog.from(changes).papers.get(0);
        assertTrue(conflicted.conflict);
        assertEquals("Revision 1000", conflicted.title);
        changes.add(change(length + 2, 1, length + 1,
                new JSONArray().put(String.valueOf(length)).put(String.valueOf(length + 1)),
                new JSONArray().put(title(42, "Merged"))));
        Catalog.Paper merged = Catalog.from(changes).papers.get(0);
        assertFalse(merged.conflict);
        assertEquals("Merged", merged.title);
    }

    @Test public void malformedCompactInputsFailClosed() throws JSONException {
        for (String invalid : new String[]{"{\"ops\":[1]}", "{\"ops\":[],\"ops\":[]}",
                "{\"ops\":[{}]}", "{\"ops\":[]", "{\"ops\":[]} trailing"}) {
            assertThrows(JSONException.class,
                    () -> History.parse(invalid.getBytes(StandardCharsets.UTF_8)));
        }
        History.Change child = new History.Change(change(2, 2, 1, new JSONArray().put("1"),
                new JSONArray().put(title(42, "Incomplete"))));
        assertThrows(JSONException.class, () -> new History().apply(child));
    }
}

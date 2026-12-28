package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;

import java.util.Arrays;
import java.util.Collections;
import java.util.Locale;

import static org.junit.Assert.*;

/** Synthetic desktop operations after DAV has verified each record's identity and bytes. */
public class CatalogTest {
    private static final String PAPER = key(1), MAIN = key(2), SUPPLEMENT = key(3);
    private static final String ROOT = key(4), CHILD = key(5), ANNOTATION = key(6);
    private static final String BASE = digest(100);

    private static String key(int number) {
        return String.format(Locale.ROOT, "%032x", number);
    }

    private static String digest(int number) {
        return String.format(Locale.ROOT, "%064x", number);
    }

    private static JSONObject op(String kind, String id, String field, Object value) throws JSONException {
        return new JSONObject().put("entity", kind).put("key", id).put("field", field)
                .put("value", value == null ? JSONObject.NULL : value);
    }

    private static JSONObject commit(int id, int actor, int sequence, int[] parents, JSONObject... operations) throws JSONException {
        JSONArray dependencies = new JSONArray();
        for (int parent : parents) dependencies.put(digest(parent));
        return new JSONObject().put("library", key(90)).put("actor", key(actor)).put("seq", sequence)
                .put("id", digest(id)).put("parents", dependencies).put("ops", new JSONArray(operations));
    }

    private static JSONObject importedPaper() throws JSONException {
        return commit(1, 10, 1, new int[0],
                op("article", PAPER, "title", "An optical example"),
                op("article", PAPER, "authors", new JSONArray().put("Chen, Kai").put("Franco, Ángela")),
                op("article", PAPER, "tags", new JSONArray().put("optics").put("example")),
                op("article", PAPER, "year", 2024),
                op("article", PAPER, "doi", "10.0000/example"),
                op("article", PAPER, "added_at", "2024-06-03T11:00:00+02:00"),
                op("article", PAPER, "favorite", true),
                op("attachment", MAIN, "article", PAPER),
                op("attachment", MAIN, "name", "Paper.pdf"),
                op("attachment", MAIN, "base", BASE),
                op("collection", ROOT, "name", "Light"),
                op("collection", CHILD, "name", "Interference"),
                op("collection", CHILD, "parent_id", ROOT),
                op("membership", CHILD + ":" + PAPER, "present", true));
    }

    @Test public void nestedCollectionIconsFollowDesktopEditsAndResets() throws JSONException {
        JSONObject original = importedPaper();
        Catalog initial = Catalog.from(Collections.singletonList(original));
        assertEquals("", initial.folders.get(0).icon);
        JSONObject chosen = commit(2, 10, 2, new int[]{1},
                op("collection", ROOT, "icon", "atom"),
                op("collection", CHILD, "icon", "flask-round"));
        Catalog updated = Catalog.from(Arrays.asList(chosen, original));
        assertEquals("atom", updated.folders.get(0).icon);
        assertEquals("flask-round", updated.folders.get(1).icon);
        JSONObject reset = commit(3, 10, 3, new int[]{2},
                op("collection", ROOT, "icon", null),
                op("collection", CHILD, "name", "Apparatus"));
        Catalog changed = Catalog.from(Arrays.asList(reset, original, chosen));
        assertEquals("", changed.folders.get(0).icon);
        assertEquals("flask-round", changed.folders.get(1).icon);
    }

    @Test public void collectionIconsUseOnlyBundledResources() {
        assertEquals(R.drawable.ic_collection_atom, CollectionIcons.drawable("atom"));
        assertEquals(R.drawable.ic_collection_chart_no_axes_combined, CollectionIcons.drawable("chart-no-axes-combined"));
        assertNotEquals(CollectionIcons.drawable("microscope"), CollectionIcons.drawable("atom"));
        assertEquals(R.drawable.ic_folder, CollectionIcons.drawable("unrecognized"));
        assertEquals(R.drawable.ic_folder, CollectionIcons.drawable(null));
        assertEquals(R.drawable.ic_folder, CollectionIcons.drawable(""));
    }

    @Test public void metadataAndNestedFoldersIncludeLegacyPdfAndPdfSupplements() throws JSONException {
        JSONObject supplements = commit(2, 10, 2, new int[]{1},
                op("attachment", SUPPLEMENT, "article", PAPER),
                op("attachment", SUPPLEMENT, "name", "Appendix.pdf"),
                op("attachment", SUPPLEMENT, "role", "supplement"),
                op("attachment", SUPPLEMENT, "format", "pdf"),
                op("attachment", SUPPLEMENT, "base", digest(101)),
                op("attachment", key(7), "article", PAPER),
                op("attachment", key(7), "format", "file"),
                op("attachment", key(7), "base", digest(102)),
                op("article", key(8), "title", "Metadata only"));
        Catalog catalog = Catalog.from(Arrays.asList(supplements, importedPaper()));
        assertEquals(2, catalog.papers.size());
        assertNull(catalog.papers.get(1).main);
        Catalog.Paper paper = catalog.papers.get(0);
        assertEquals("Chen, Kai; Franco, Ángela", paper.authors);
        assertEquals("optics, example", paper.tags);
        assertEquals("2024", paper.year);
        assertEquals("2024-06-03T09:00:00.000000Z", paper.addedAt);
        assertTrue(paper.favorite);
        assertEquals(2, paper.attachments.size());
        assertEquals(BASE, paper.main.digest);
        assertSame(paper.main, paper.attachments.get(0));
        assertEquals("Appendix.pdf", paper.attachments.get(1).name);
        assertEquals(ROOT, catalog.folders.get(0).id);
        assertEquals(1, catalog.folders.get(1).depth);
        assertTrue(paper.folderIds.containsAll(Arrays.asList(ROOT, CHILD)));
        JSONObject removed = commit(3, 10, 3, new int[]{2}, op("collection", ROOT, "removed", true));
        catalog = Catalog.from(Arrays.asList(removed, supplements, importedPaper()));
        assertTrue(catalog.folders.isEmpty());
        assertTrue(catalog.papers.get(0).folderIds.isEmpty());
    }

    @Test public void conflictingFieldsKeepAgreementUntilResolutionAndMergeIndependentEdits() throws JSONException {
        JSONObject left = commit(2, 10, 2, new int[]{1},
                op("article", PAPER, "title", "Left"), op("article", PAPER, "read", true));
        JSONObject right = commit(3, 11, 1, new int[]{1},
                op("article", PAPER, "title", "Right"), op("article", PAPER, "favorite", false));
        Catalog.Paper paper = Catalog.from(Arrays.asList(right, importedPaper(), left)).papers.get(0);
        assertEquals("An optical example", paper.title);
        assertTrue(paper.conflict);
        assertTrue(paper.read);
        assertFalse(paper.favorite);
        JSONObject resolved = commit(4, 10, 3, new int[]{2, 3}, op("article", PAPER, "title", "Resolved"));
        paper = Catalog.from(Arrays.asList(resolved, left, importedPaper(), right)).papers.get(0);
        assertEquals("Resolved", paper.title);
        assertFalse(paper.conflict);
    }

    @Test public void offlineMarkConflictsWithRemovalAndFollowsItsExactBaseOnly() throws JSONException {
        JSONObject note = new JSONObject().put("attachment", MAIN).put("base", BASE)
                .put("page", 0).put("type", "note").put("text", "Review");
        JSONObject mark = commit(2, 11, 1, new int[]{1}, op("annotation", ANNOTATION, "data", note));
        JSONObject removed = commit(3, 10, 2, new int[]{1},
                op("article", PAPER, "trashed", true), op("attachment", MAIN, "base", null));
        assertTrue(Catalog.from(Arrays.asList(importedPaper(), removed)).papers.isEmpty());
        Catalog.Paper paper = Catalog.from(Arrays.asList(importedPaper(), removed, mark)).papers.get(0);
        assertTrue(paper.conflict);
        assertEquals(BASE, paper.main.digest);
        assertEquals("Review", paper.main.annotations.get(0).getString("text"));
        JSONObject replaced = commit(4, 10, 3, new int[]{2, 3},
                op("article", PAPER, "trashed", false), op("attachment", MAIN, "base", digest(103)));
        paper = Catalog.from(Arrays.asList(replaced, mark, removed, importedPaper())).papers.get(0);
        assertTrue(paper.main.annotations.isEmpty());
        assertFalse(paper.conflict);
    }

    @Test public void incompleteOrForkedHistoryFailsClosed() throws JSONException {
        JSONObject missing = commit(2, 10, 2, new int[]{1}, op("article", PAPER, "read", true));
        assertThrows(JSONException.class, () -> Catalog.from(Collections.singletonList(missing)));
        JSONObject fork = commit(2, 10, 2, new int[0], op("article", PAPER, "read", true));
        assertThrows(JSONException.class, () -> Catalog.from(Arrays.asList(importedPaper(), fork)));
        JSONObject cycle = commit(3, 11, 1, new int[]{3}, op("article", PAPER, "read", true));
        assertThrows(JSONException.class, () -> Catalog.from(Collections.singletonList(cycle)));
    }
}

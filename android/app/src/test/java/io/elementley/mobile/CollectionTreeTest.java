package io.elementley.mobile;

import org.json.JSONException;
import org.junit.Test;

import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;

import static org.junit.Assert.*;

public class CollectionTreeTest {
    private static Catalog.Folder folder(String id, String parent, int depth) throws JSONException {
        History.Row row = new History.Row(id);
        row.data.put("name", id);
        return new Catalog.Folder(row, parent, depth);
    }

    private static Catalog.Paper paper(String title, boolean favorite, String... ids) throws JSONException {
        History.Row row = new History.Row(title);
        row.data.put("title", title).put("favorite", favorite);
        Catalog.Paper paper = new Catalog.Paper(row);
        paper.folderIds.addAll(Arrays.asList(ids));
        return paper;
    }

    private static Catalog catalog() throws JSONException {
        Catalog catalog = new Catalog();
        catalog.folders.add(folder("Optics", "", 0));
        catalog.folders.add(folder("Fibers", "Optics", 1));
        catalog.folders.add(folder("Guides", "Fibers", 2));
        catalog.folders.add(folder("Lenses", "Optics", 1));
        catalog.folders.add(folder("Sensors", "", 0));
        catalog.papers.add(paper("Laser pulses", true, "Guides", "Fibers", "Lenses", "Optics"));
        catalog.papers.add(paper("Pulses from a laser", false, "Fibers", "Optics"));
        catalog.papers.add(paper("Laser linewidth", true, "Sensors"));
        catalog.papers.add(paper("Laser pulses in air", true));
        return catalog;
    }

    @Test public void totalsIncludeUnfiledPapersAndCountSharedAncestorsOnce() throws JSONException {
        CollectionTree tree = new CollectionTree(catalog(), false, new PaperFilter(Collections.emptyMap()));
        assertEquals(4, tree.count(""));
        assertEquals(2, tree.count("Optics"));
        assertEquals(2, tree.count("Fibers"));
        assertEquals(1, tree.count("Guides"));
        assertEquals(1, tree.count("Lenses"));
        assertEquals(0, tree.count("unknown"));
    }

    @Test public void paperMatchesAndFolderCountsUseTheSameSearchAndFavorites() throws JSONException {
        Catalog catalog = catalog();
        PaperFilter terms = new PaperFilter(Collections.singletonMap(PaperFilter.Field.ALL, "pulses laser"));
        CollectionTree search = new CollectionTree(catalog, false, terms);
        assertEquals(3, search.count(""));
        assertEquals(2, search.count("Optics"));
        assertEquals(0, search.count("Sensors"));
        CollectionTree starred = new CollectionTree(catalog, true, terms);
        assertTrue(starred.matches(catalog.papers.get(0)));
        assertFalse(starred.matches(catalog.papers.get(1)));
        assertFalse(starred.matches(catalog.papers.get(2)));
        assertTrue(starred.matches(catalog.papers.get(3)));
        assertEquals(2, starred.count(""));
        assertEquals(1, starred.count("Optics"));
        assertEquals(1, starred.count("Guides"));
    }

    @Test public void openingAParentPreservesCollapsedChildrenAndSiblingOrder() throws JSONException {
        Catalog catalog = catalog();
        CollectionTree tree = new CollectionTree(catalog, false, new PaperFilter(Collections.emptyMap()));
        assertTrue(tree.hasChildren("Optics"));
        assertTrue(tree.hasChildren("Fibers"));
        assertFalse(tree.hasChildren("Guides"));
        Set<String> collapsed = new HashSet<>(Arrays.asList("Optics", "Fibers"));
        assertEquals(Arrays.asList(catalog.folders.get(0), catalog.folders.get(4)), tree.visible(collapsed));
        collapsed.remove("Optics");
        assertEquals(Arrays.asList(catalog.folders.get(0), catalog.folders.get(1),
                catalog.folders.get(3), catalog.folders.get(4)), tree.visible(collapsed));
        collapsed.clear();
        assertEquals(catalog.folders, tree.visible(collapsed));
    }
}

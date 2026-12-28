package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.junit.Test;

import java.util.Arrays;
import java.util.Collections;
import java.util.EnumMap;

import io.elementley.mobile.PaperFilter.Field;

import static org.junit.Assert.*;

public class PaperFilterTest {
    private static Catalog.Paper paper() throws JSONException {
        History.Row row = new History.Row("article");
        row.data.put("authors", new JSONArray().put("Franco, Ángela").put("Chen, Kai"))
                .put("title", "Coherent pulses")
                .put("year", 2024)
                .put("publication", "Journál of Photonics")
                .put("doi", "10.0000/abc123")
                .put("tags", new JSONArray().put("Fócus").put("Ultrafast"))
                .put("citation_key", "PulseRef");
        return new Catalog.Paper(row);
    }

    private static PaperFilter query(Field field, String value) {
        return new PaperFilter(Collections.singletonMap(field, value));
    }

    @Test public void eachFieldMatchesOnlyItsOwnMetadata() throws JSONException {
        Catalog.Paper paper = paper();
        EnumMap<Field, String> unique = new EnumMap<>(Field.class);
        unique.put(Field.AUTHOR, "franco");
        unique.put(Field.TITLE, "coherent");
        unique.put(Field.YEAR, "2024");
        unique.put(Field.PUBLICATION, "photonics");
        unique.put(Field.DOI, "10.0000/ABC123");
        unique.put(Field.TAG, "FOCUS");
        unique.put(Field.CITATION_KEY, "pulseref");
        for (Field source : unique.keySet()) {
            String term = unique.get(source);
            assertTrue(source.name(), query(Field.ALL, term).matches(paper));
            for (Field target : unique.keySet()) {
                assertEquals(source + " term searched in " + target, source == target,
                        query(target, term).matches(paper));
            }
        }
    }

    @Test public void authorTermsCanMatchDifferentCoauthorsInAnyOrder() throws JSONException {
        Catalog.Paper paper = paper();
        assertTrue(query(Field.AUTHOR, "franco chen").matches(paper));
        assertTrue(query(Field.AUTHOR, "  CHÉN \t  angela\nfranc ").matches(paper));
        assertFalse(query(Field.AUTHOR, "franco garcia").matches(paper));
        assertFalse(query(Field.AUTHOR, "franco coherent").matches(paper));
        assertTrue(query(Field.ALL, "franco coherent").matches(paper));
    }

    @Test public void allTermsAndEverySpecifiedFieldMustMatch() throws JSONException {
        Catalog.Paper paper = paper();
        EnumMap<Field, String> fields = new EnumMap<>(Field.class);
        fields.put(Field.ALL, "pulses CHEN 2024");
        fields.put(Field.AUTHOR, "angel");
        fields.put(Field.PUBLICATION, "photo JOURNAL");
        fields.put(Field.TAG, "ultra foc");
        fields.put(Field.YEAR, "202");
        fields.put(Field.DOI, "ABC1");
        fields.put(Field.CITATION_KEY, "eref");
        fields.put(Field.TITLE, "   ");
        PaperFilter combined = new PaperFilter(fields);
        assertFalse(combined.isEmpty());
        assertTrue(combined.matches(paper));
        fields.put(Field.YEAR, "2026");
        assertFalse(new PaperFilter(fields).matches(paper));
        fields.put(Field.YEAR, "");
        fields.put(Field.ALL, "chen missingterm");
        assertFalse(new PaperFilter(fields).matches(paper));
    }

    @Test public void blankFiltersIncludeRecordsWithMissingMetadata() throws JSONException {
        Catalog.Paper empty = new Catalog.Paper(new History.Row("empty"));
        assertTrue(new PaperFilter(Collections.emptyMap()).isEmpty());
        EnumMap<Field, String> fields = new EnumMap<>(Field.class);
        for (Field field : Field.values()) fields.put(field, "  \t\n  ");
        PaperFilter blank = new PaperFilter(fields);
        assertTrue(blank.isEmpty());
        assertTrue(blank.matches(empty));
        assertTrue(blank.matches(paper()));
        assertFalse(query(Field.AUTHOR, "chen").matches(empty));
    }

    private static Catalog.Paper item(String id, String author, boolean starred, String... folders)
            throws JSONException {
        History.Row row = new History.Row(id);
        row.data.put("title", "Chen model").put("authors", new JSONArray().put(author))
                .put("favorite", starred);
        Catalog.Paper paper = new Catalog.Paper(row);
        paper.folderIds.addAll(Arrays.asList(folders));
        return paper;
    }

    @Test public void nestedCountsUseTheSameFieldConstraintsAsThePaperList() throws JSONException {
        Catalog catalog = new Catalog();
        catalog.folders.add(new Catalog.Folder(new History.Row("root"), "", 0));
        catalog.folders.add(new Catalog.Folder(new History.Row("left"), "root", 1));
        catalog.folders.add(new Catalog.Folder(new History.Row("right"), "root", 1));
        // Catalog propagates child memberships to each ancestor before filtering.
        catalog.papers.add(item("shared", "Chén", true, "left", "right", "root"));
        catalog.papers.add(item("single", "Chen", false, "left", "root"));
        catalog.papers.add(item("titleOnly", "Jones", true, "right", "root"));
        catalog.papers.add(item("unfiled", "Chen", true));
        PaperFilter filter = query(Field.AUTHOR, "chen");
        CollectionTree tree = new CollectionTree(catalog, false, filter);
        assertFalse(tree.matches(catalog.papers.get(2)));
        assertEquals(3, tree.count(""));
        assertEquals(2, tree.count("root"));
        assertEquals(2, tree.count("left"));
        assertEquals(1, tree.count("right"));
        CollectionTree starred = new CollectionTree(catalog, true, filter);
        assertEquals(2, starred.count(""));
        assertEquals(1, starred.count("root"));
        assertEquals(1, starred.count("left"));
        assertEquals(1, starred.count("right"));
    }
}

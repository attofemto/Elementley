package io.elementley.mobile;

import org.junit.Test;

import java.util.Arrays;
import java.util.Collections;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

public class LetterIndexTest {
    @Test public void cachedSortKeysUseFilteredRowPositions() {
        LetterIndex index = new LetterIndex(Arrays.asList(9, 4, 8),
                item -> item == 8 ? "zinc" : "optics");
        assertEquals("O", index.letter(0));
        assertEquals("Z", index.letter(1));
        assertEquals(2, index.position(1));
    }

    @Test public void keysFoldAccentsCaseAndLeadingPunctuation() {
        assertEquals("cerny, jan", LetterIndex.key("  “ ČERNÝ, Jan  "));
        assertEquals("C", LetterIndex.initial(LetterIndex.key("\u00a0(Černý)")));
        assertEquals(LetterIndex.key("Ångström"), LetterIndex.key("A\u030angstro\u0308m"));
        assertTrue(LetterIndex.key("‘Ábel’").compareTo(LetterIndex.key("Baker")) < 0);
    }

    @Test public void numbersSymbolsAndEmptyLabelsShareTheFirstSection() {
        LetterIndex index = new LetterIndex(Arrays.asList("Alpha", "[2025] Light", "∞", " … ", "", null));
        assertEquals(2, index.size());
        assertEquals("#", index.letter(0));
        assertEquals(1, index.position(0));
        for (int row = 1; row < 6; row++) assertEquals(0, index.sectionForPosition(row));
        assertTrue(LetterIndex.key("2025").compareTo(LetterIndex.key("Alpha")) < 0);
    }

    @Test public void initialsUseOneUnicodeCodePoint() {
        assertEquals("Δ", LetterIndex.initial(LetterIndex.key("δράση")));
        assertEquals("林", LetterIndex.initial(LetterIndex.key("林光")));
        assertEquals("\ud801\udc00", LetterIndex.initial(LetterIndex.key("\ud801\udc28")));
    }

    @Test public void treeUsesFirstOccurrenceAndTracksNoncontiguousChildren() {
        LetterIndex index = new LetterIndex(Arrays.asList("Zoom", "  Átom", "Beam", "  Zenith", "  Atom"));
        assertEquals(3, index.size());
        assertEquals("A", index.letter(0));
        assertEquals("B", index.letter(1));
        assertEquals("Z", index.letter(2));
        assertEquals(1, index.position(0));
        assertEquals(2, index.position(1));
        assertEquals(0, index.position(2));
        assertEquals(2, index.sectionForPosition(3));
        assertEquals(0, index.sectionForPosition(4));
        assertEquals(-1, index.sectionForPosition(-1));
        assertEquals(-1, index.sectionForPosition(5));
    }

    @Test public void touchBandsAreEqualEvenForUnevenGroupsAndClampAtBothEnds() {
        LetterIndex index = new LetterIndex(Arrays.asList("A", "A", "A", "B", "C", "D"));
        assertEquals(0, index.sectionAt(-1));
        assertEquals(0, index.sectionAt(0));
        assertEquals(0, index.sectionAt(.249f));
        assertEquals(1, index.sectionAt(.25f));
        assertEquals(2, index.sectionAt(.5f));
        assertEquals(3, index.sectionAt(.75f));
        assertEquals(3, index.sectionAt(1));
        assertEquals(3, index.sectionAt(2));
    }

    @Test public void emptyAdapterHasNoJumpTarget() {
        LetterIndex index = new LetterIndex(Collections.emptyList());
        assertEquals(0, index.size());
        assertEquals(-1, index.sectionAt(.5f));
        assertEquals(-1, index.sectionForPosition(0));
    }
}

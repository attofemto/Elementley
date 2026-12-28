package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

import java.util.Collections;

import static org.junit.Assert.*;

public class PaperShortcutTest {
    private static AnnotationOutbox.State identity(String library, String actor) throws Exception {
        JSONObject change = new JSONObject().put("library", library).put("actor", "desktop")
                .put("id", "change").put("parents", new JSONArray());
        return new AnnotationOutbox.State(actor, Collections.singletonList(change));
    }

    private static Catalog.Paper paper(String paperId, String title, String fileId) throws Exception {
        History.Row row = new History.Row(paperId);
        row.data.put("title", title);
        Catalog.Paper paper = new Catalog.Paper(row);
        if (fileId != null) {
            History.Row attachment = new History.Row(fileId);
            attachment.data.put("base", "shared-content");
            paper.main = new Catalog.Attachment(attachment);
        }
        return paper;
    }

    @Test public void shortcutFollowsTheRecordAcrossRenamesAndSharedFiles() throws Exception {
        Catalog catalog = new Catalog();
        catalog.state = identity("library", "device");
        String id = PaperShortcut.token(catalog.state, "paper-b");
        catalog.papers.add(paper("paper-a", "Same title", "file-a"));
        catalog.papers.add(paper("paper-b", "Same title", "file-b"));
        assertEquals("file-b", PaperShortcut.resolve(catalog, id).main.id);
        catalog.papers.set(1, paper("paper-b", "Renamed", "file-c"));
        assertEquals("file-c", PaperShortcut.resolve(catalog, id).main.id);
        catalog.papers.set(1, paper("paper-b", "Metadata only", null));
        assertEquals("Metadata only", PaperShortcut.resolve(catalog, id).title);
        catalog.papers.remove(1);
        assertNull(PaperShortcut.resolve(catalog, id));
    }

    @Test public void shortcutCannotResolveInAPreviewOrAnotherAccount() throws Exception {
        Catalog catalog = new Catalog();
        catalog.papers.add(paper("paper", "Title", "file"));
        String id = PaperShortcut.token(identity("library", "device"), "paper");
        assertNull(PaperShortcut.resolve(catalog, id));
        catalog.state = identity("other-library", "device");
        assertNull(PaperShortcut.resolve(catalog, id));
        catalog.state = identity("library", "other-device");
        assertNull(PaperShortcut.resolve(catalog, id));
        assertNull(PaperShortcut.resolve(catalog, "paper"));
        assertNull(PaperShortcut.resolve(catalog, null));
    }

    @Test public void labelsFitWithoutSplittingUnicodeCharacters() {
        assertEquals("Untitled paper", PaperShortcut.label("  \n ", 40));
        assertEquals("Alpha Beta", PaperShortcut.label(" Alpha \t \nBeta   ", 40));
        assertEquals("A🔬…", PaperShortcut.label("A🔬BC", 3));
    }
}

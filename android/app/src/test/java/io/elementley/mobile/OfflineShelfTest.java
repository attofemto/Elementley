package io.elementley.mobile;

import org.json.JSONObject;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.List;

import static org.junit.Assert.*;

public class OfflineShelfTest {
    @Rule public TemporaryFolder temp = new TemporaryFolder();

    @Test public void onlyChosenRevisionSurvivesRestartAndRemovingItLeavesTheOtherPdf() throws Exception {
        File root = temp.newFolder();
        OfflineShelf shelf = new OfflineShelf(root);
        History.Row article = new History.Row("article");
        article.data.put("title", "Pulsów").put("doi", "10.0000/sample");
        Catalog.Paper paper = new Catalog.Paper(article);
        History.Row row = new History.Row("attachment");
        File main = temp.newFile();
        Files.write(main.toPath(), new byte[]{1, 2, 3});
        String digest = Dav.sha256(main);
        row.data.put("base", digest).put("name", "Main.pdf");
        shelf.save(main, paper, new Catalog.Attachment(row));

        OfflineShelf reopened = new OfflineShelf(root);
        List<OfflineShelf.Copy> copies = reopened.list();
        assertEquals(1, copies.size());
        OfflineShelf.Copy saved = copies.get(0);
        assertEquals(digest, Dav.sha256(saved.pdf));
        assertTrue(saved.searchText.contains("pulsow"));
        assertTrue(saved.searchText.contains("10.0000/sample"));

        File replacement = temp.newFile();
        Files.write(replacement.toPath(), new byte[]{4, 5, 6});
        String second = Dav.sha256(replacement);
        row.data.put("base", second);
        reopened.save(replacement, paper, new Catalog.Attachment(row));
        assertEquals(2, reopened.list().size());
        reopened.remove(digest);
        assertFalse(saved.pdf.exists());
        assertEquals(1, reopened.list().size());
        assertEquals(second, Dav.sha256(reopened.list().get(0).pdf));
    }

    @Test public void failedSavesLeaveNoOrphanedDownloads() throws Exception {
        File root = temp.newFolder();
        OfflineShelf shelf = new OfflineShelf(root);
        File stage = new File(root, "pending-interrupted");
        assertTrue(stage.mkdir());
        assertTrue(new File(stage, "document.pdf").createNewFile());
        assertTrue(shelf.list().isEmpty());
        assertFalse(stage.exists());
        assertThrows(IOException.class, () -> shelf.remove("../catalog"));
        Catalog.Paper paper = new Catalog.Paper(new History.Row("article"));
        History.Row row = new History.Row("file");
        row.data.put("base", Dav.sha256(temp.newFile()));
        assertThrows(IOException.class, () -> shelf.save(new File(root, "missing"), paper, new Catalog.Attachment(row)));
        assertEquals(0, root.listFiles().length);
    }
}

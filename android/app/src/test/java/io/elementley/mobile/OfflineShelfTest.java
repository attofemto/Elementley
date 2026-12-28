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

    private static Catalog.Paper addPaper(Catalog catalog, String id) throws Exception {
        History.Row row = new History.Row(id);
        row.data.put("title", "Identical title");
        Catalog.Paper paper = new Catalog.Paper(row);
        catalog.papers.add(paper);
        return paper;
    }

    private static Catalog.Attachment attach(Catalog.Paper paper, String id, String digest) throws Exception {
        History.Row row = new History.Row(id);
        row.data.put("base", digest).put("name", "Paper.pdf");
        Catalog.Attachment file = new Catalog.Attachment(row);
        paper.attachments.add(file);
        return file;
    }

    @Test public void sharedDownloadRetainsChosenPaperAndAttachmentAfterRestart() throws Exception {
        File root = temp.newFolder();
        OfflineShelf shelf = new OfflineShelf(root);
        File pdf = temp.newFile();
        String digest = Dav.sha256(pdf);
        Catalog catalog = new Catalog();
        Catalog.Paper other = addPaper(catalog, "other");
        Catalog.Attachment shared = attach(other, "shared", digest);
        Catalog.Paper chosen = addPaper(catalog, "chosen");
        Catalog.Attachment original = attach(chosen, "original", digest);
        shelf.save(pdf, chosen, original);
        shelf.save(temp.newFile(), other, shared);

        List<OfflineShelf.Copy> copies = new OfflineShelf(root).list();
        assertEquals(1, copies.size());
        OfflineShelf.Copy copy = copies.get(0);
        assertFalse(copy.legacy());
        assertSame(chosen, copy.candidate(catalog).paper);
        assertSame(original, copy.candidate(catalog).file);
    }

    @Test public void samePaperDifferentAttachmentsHaveIndependentNotesContexts() throws Exception {
        OfflineShelf shelf = new OfflineShelf(temp.newFolder());
        File pdf = temp.newFile();
        String digest = Dav.sha256(pdf);
        Catalog catalog = new Catalog();
        Catalog.Paper paper = addPaper(catalog, "paper");
        attach(paper, "main", digest);
        Catalog.Attachment supplement = attach(paper, "supplement", digest);
        shelf.save(pdf, paper, supplement);
        OfflineShelf.Copy copy = shelf.list().get(0);
        assertSame(supplement, copy.candidate(catalog).file);
        paper.attachments.remove(supplement);
        assertNull(copy.candidate(catalog));
    }

    @Test public void changedOrReassignedAttachmentNeverRedirectsSavedNotes() throws Exception {
        OfflineShelf shelf = new OfflineShelf(temp.newFolder());
        File pdf = temp.newFile();
        String digest = Dav.sha256(pdf);
        Catalog catalog = new Catalog();
        Catalog.Paper paper = addPaper(catalog, "paper");
        Catalog.Attachment original = attach(paper, "file", digest);
        shelf.save(pdf, paper, original);
        OfflineShelf.Copy copy = shelf.list().get(0);
        paper.attachments.clear();
        Catalog.Paper other = addPaper(catalog, "other");
        other.attachments.add(original);
        assertNull(copy.candidate(catalog));
        other.attachments.clear();
        File replacement = temp.newFile();
        Files.write(replacement.toPath(), new byte[]{1, 2, 3});
        attach(paper, "file", Dav.sha256(replacement));
        attach(other, "shared", digest);
        assertNull(copy.candidate(catalog));
        assertEquals(digest, Dav.sha256(copy.pdf));
    }

    @Test public void legacyCopyOffersOnlyUniqueCandidateForExplicitConfirmation() throws Exception {
        File root = temp.newFolder();
        File pdf = temp.newFile();
        String digest = Dav.sha256(pdf);
        File directory = new File(root, digest);
        assertTrue(directory.mkdir());
        Files.move(pdf.toPath(), new File(directory, "document.pdf").toPath());
        Files.write(new File(directory, "paper.json").toPath(), "{}".getBytes(java.nio.charset.StandardCharsets.UTF_8));
        OfflineShelf.Copy copy = new OfflineShelf(root).list().get(0);
        Catalog catalog = new Catalog();
        assertTrue(copy.legacy());
        assertNull(copy.candidate(catalog));
        Catalog.Paper paper = addPaper(catalog, "paper");
        Catalog.Attachment only = attach(paper, "file", digest);
        assertSame(only, copy.candidate(catalog).file);
        attach(paper, "duplicate", digest);
        assertNull(copy.candidate(catalog));
        paper.attachments.remove(1);
        attach(addPaper(catalog, "other"), "other-file", digest);
        assertNull(copy.candidate(catalog));
    }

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

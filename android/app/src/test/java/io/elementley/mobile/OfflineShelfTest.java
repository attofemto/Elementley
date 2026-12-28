package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.List;
import java.util.Map;

import static io.elementley.mobile.PaperFilter.Field.*;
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

    private static Catalog.Paper describedPaper() throws Exception {
        History.Row row = new History.Row("p");
        row.data.put("title", "Pulsów").put("authors", new JSONArray().put("Álvarez, T."))
                .put("year", 2024).put("publication", "Optical Letters").put("doi", "10.0000/Sample")
                .put("tags", new JSONArray().put("Lasers").put("Pulses")).put("citation_key", "Alvarez2024");
        return new Catalog.Paper(row);
    }

    @Test public void fieldSearchUsesTheSavedRevisionEvenWithoutACatalog() throws Exception {
        File root = temp.newFolder();
        Catalog.Paper paper = describedPaper();
        File pdf = temp.newFile();
        new OfflineShelf(root).save(pdf, paper, attach(paper, "f", Dav.sha256(pdf)));
        OfflineShelf.Copy copy = new OfflineShelf(root).list().get(0);
        assertEquals("Pulsów", copy.filterValue(TITLE, null));
        assertEquals("Álvarez, T.", copy.filterValue(AUTHOR, null));
        assertEquals("2024", copy.filterValue(YEAR, null));
        assertEquals("Optical Letters", copy.filterValue(PUBLICATION, null));
        assertEquals("10.0000/Sample", copy.filterValue(DOI, null));
        assertEquals("Lasers, Pulses", copy.filterValue(TAG, null));
        assertEquals("Alvarez2024", copy.filterValue(CITATION_KEY, null));
        assertEquals(copy.searchText, copy.filterValue(ALL, null));
        assertTrue(copy.searchText.contains("paper.pdf"));
        assertTrue(copy.searchText.contains("10.0000/sample"));
        assertTrue(new PaperFilter(Map.of(AUTHOR, "alvarez", TAG, "pulses")).matches(copy, null));
        assertFalse(new PaperFilter(Map.of(TITLE, "paper.pdf")).matches(copy, null));
    }

    @Test public void olderFieldsUseOnlyTheLinkedRevisionWithoutGuessingFromKeywords() throws Exception {
        Catalog catalog = new Catalog();
        Catalog.Paper paper = describedPaper();
        catalog.papers.add(paper);
        String digest = Dav.sha256(temp.newFile());
        attach(paper, "f", digest);
        attach(addPaper(catalog, "other"), "other-file", digest);
        JSONObject metadata = new JSONObject().put("paper_id", "p").put("attachment_id", "f")
                .put("title", "Original title").put("keywords", "Optical Letters 10.0000/Sample Lasers");
        OfflineShelf.Copy copy = new OfflineShelf.Copy(new File(digest), metadata);
        Catalog.Paper linked = OfflineShelf.links(catalog, List.of(copy)).get(copy);
        assertSame(paper, linked);
        assertEquals("Original title", copy.filterValue(TITLE, linked));
        assertEquals("Optical Letters", copy.filterValue(PUBLICATION, linked));
        assertEquals("10.0000/Sample", copy.filterValue(DOI, linked));
        assertEquals("Lasers, Pulses", copy.filterValue(TAG, linked));
        assertEquals("Alvarez2024", copy.filterValue(CITATION_KEY, linked));
        assertEquals("", copy.filterValue(DOI, null));
        assertTrue(copy.filterValue(ALL, null).contains("10.0000/sample"));
        OfflineShelf.Copy emptyDoi = new OfflineShelf.Copy(new File(digest), metadata.put("doi", ""));
        assertEquals("", emptyDoi.filterValue(DOI, linked));
        paper.attachments.clear();
        attach(paper, "f", "changed");
        assertTrue(OfflineShelf.links(catalog, List.of(copy)).isEmpty());
    }

    @Test public void lookupRejectsPartialIdentifiersAndAmbiguousLegacyCopies() throws Exception {
        Catalog catalog = new Catalog();
        Catalog.Paper paper = describedPaper();
        catalog.papers.add(paper);
        File directory = new File(Dav.sha256(temp.newFile()));
        attach(paper, "f", directory.getName());
        OfflineShelf.Copy legacy = new OfflineShelf.Copy(directory, new JSONObject());
        List<OfflineShelf.Copy> copies = Arrays.asList(legacy,
                new OfflineShelf.Copy(directory, new JSONObject().put("paper_id", "p")),
                new OfflineShelf.Copy(directory, new JSONObject().put("attachment_id", "f")));
        Map<OfflineShelf.Copy, Catalog.Paper> links = OfflineShelf.links(catalog, copies);
        assertEquals(1, links.size());
        assertSame(paper, links.get(legacy));
        attach(paper, "duplicate", directory.getName());
        assertTrue(OfflineShelf.links(catalog, copies).isEmpty());
        attach(addPaper(catalog, "other"), "third", directory.getName());
        assertTrue(OfflineShelf.links(catalog, copies).isEmpty());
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

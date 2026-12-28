package io.elementley.mobile;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Each offline revision owns its title and file, even after the desktop replaces or unlinks it. */
final class OfflineShelf {
    static final class Link {
        final Catalog.Paper paper;
        final Catalog.Attachment file;

        Link(Catalog.Paper paper, Catalog.Attachment file) {
            this.paper = paper;
            this.file = file;
        }
    }

    static final class Copy {
        final String digest, title, authors, year, name, searchText;
        private final String paperId, attachmentId;
        final File pdf;

        Copy(File directory, JSONObject metadata) {
            digest = directory.getName();
            pdf = new File(directory, "document.pdf");
            paperId = metadata.optString("paper_id");
            attachmentId = metadata.optString("attachment_id");
            title = metadata.optString("title");
            authors = metadata.optString("authors");
            year = metadata.optString("year");
            name = metadata.optString("name");
            searchText = Catalog.normalize(String.join(" ", title, name, authors, year, metadata.optString("keywords")));
        }

        boolean legacy() {
            return paperId.isEmpty() && attachmentId.isEmpty();
        }

        // The digest identifies PDF bytes. Notes belong to one specific attachment.
        // For a legacy copy a sole candidate still requires user confirmation.
        Link candidate(Catalog catalog) {
            Link possible = null;
            for (Catalog.Paper paper : catalog.papers) {
                if (!legacy() && !paper.id.equals(paperId)) continue;
                for (Catalog.Attachment file : paper.attachments) {
                    if (!file.digest.equals(digest)) continue;
                    if (file.id.equals(attachmentId)) return new Link(paper, file);
                    if (!legacy()) continue;
                    if (possible != null) return null;
                    possible = new Link(paper, file);
                }
            }
            return possible;
        }
    }

    private final File root;

    OfflineShelf(File root) {
        this.root = root;
    }

    private File directory(String digest) throws IOException {
        if (!digest.matches("[a-f0-9]{64}")) throw new IOException("Invalid PDF reference.");
        return new File(root, digest);
    }

    List<Copy> list() throws IOException {
        List<Copy> copies = new ArrayList<>();
        File[] entries = root.listFiles();
        if (entries == null) return copies;
        for (File entry : entries) {
            if (entry.getName().startsWith("pending-")) {
                discard(entry);
                continue;
            }
            if (!entry.getName().matches("[a-f0-9]{64}")) continue;
            JSONObject metadata;
            try {
                byte[] raw = Files.readAllBytes(new File(entry, "paper.json").toPath());
                metadata = new JSONObject(new String(raw, UTF_8));
            } catch (IOException | JSONException damaged) {
                metadata = new JSONObject();
            }
            Copy copy = new Copy(entry, metadata);
            if (copy.pdf.isFile()) copies.add(copy);
        }
        copies.sort(Comparator.comparingLong((Copy c) -> c.pdf.lastModified()).reversed());
        return copies;
    }

    // Dav.download verifies the PDF before handing ownership to the shelf.
    void save(File verified, Catalog.Paper paper, Catalog.Attachment file) throws IOException, JSONException {
        File target = directory(file.digest);
        // Repeated requests for identical bytes must not reassign the saved notes context.
        if (new File(target, "document.pdf").isFile()) return;
        Files.createDirectories(root.toPath());
        File staged = Files.createTempDirectory(root.toPath(), "pending-").toFile();
        try {
            JSONObject metadata = new JSONObject().put("paper_id", paper.id).put("attachment_id", file.id)
                    .put("title", paper.title).put("authors", paper.authors)
                    .put("year", paper.year).put("name", file.name)
                    .put("keywords", String.join(" ", paper.publication, paper.doi, paper.tags, paper.citationKey));
            Files.write(new File(staged, "paper.json").toPath(), metadata.toString().getBytes(UTF_8));
            Files.move(verified.toPath(), new File(staged, "document.pdf").toPath());
            Files.move(staged.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE);
        } finally {
            discard(staged);
        }
    }

    void remove(String digest) throws IOException {
        File entry = directory(digest);
        discard(entry);
    }

    private static void discard(File directory) throws IOException {
        Files.deleteIfExists(new File(directory, "document.pdf").toPath());
        Files.deleteIfExists(new File(directory, "paper.json").toPath());
        Files.deleteIfExists(directory.toPath());
    }
}

package io.elementley.mobile;

import android.app.Application;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;

import com.tom_roush.pdfbox.android.PDFBoxResourceLoader;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.net.UnknownHostException;
import java.nio.file.Files;
import java.security.GeneralSecurityException;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.function.Consumer;

import okhttp3.OkHttpClient;

/** One queue owns account, cache and file mutations, even when Android recreates an activity. */
public final class Library extends Application {
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final ExecutorService uploads = Executors.newSingleThreadExecutor();
    private Catalog working = new Catalog();
    private File metadata, temporary;
    private OfflineShelf shelf;
    private Connection connection;
    private Dav dav;
    MainActivity screen;
    ReaderActivity viewer;
    int pending;
    boolean uploading;
    String syncError;
    Catalog catalog = new Catalog();
    List<OfflineShelf.Copy> copies = Collections.emptyList();
    String progress, error;
    Intent reader;
    boolean ready, connected;

    @Override public void onCreate() {
        super.onCreate();
        PDFBoxResourceLoader.init(this);
        metadata = new File(getNoBackupFilesDir(), "catalog");
        temporary = new File(getCacheDir(), "reading");
        shelf = new OfflineShelf(new File(getNoBackupFilesDir(), "offline"));
        connection = new Connection(this);
        run("Opening library…", () -> {
            File[] leftovers = temporary.listFiles();
            if (leftovers != null) {
                for (File file : leftovers) file.delete();
            }
            List<OfflineShelf.Copy> local = shelf.list();
            ui.post(() -> copies = local);
            dav = connection.load();
            installCatalog(Dav.cached(metadata));
        });
    }

    private interface Job { void execute() throws Exception; }

    private void run(String label, Job job) {
        if (progress != null) return;
        progress = label;
        error = null;
        if (screen != null) screen.showProgress();
        worker.execute(() -> {
            try {
                job.execute();
            } catch (Exception problem) {
                String message = describe(problem);
                ui.post(() -> error = message);
            } finally {
                ui.post(() -> {
                    ready = true;
                    connected = dav != null;
                    progress = null;
                    if (screen != null) screen.render();
                });
            }
        });
    }

    private static String describe(Exception problem) {
        if (problem instanceof UnknownHostException || problem instanceof java.net.SocketException
                || problem instanceof java.net.SocketTimeoutException) {
            return "Cannot reach Nextcloud. Check your connection or open a saved PDF in Offline.";
        }
        if (problem instanceof GeneralSecurityException) return "Could not unlock this connection. Sign in again.";
        if (problem instanceof IOException && problem.getMessage() != null) return problem.getMessage();
        return "Could not complete the request. Check the library and available storage.";
    }

    private void report(int count, int total) {
        if (count % 10 == 0 || count == total) {
            ui.post(() -> {
                progress = "Reading library  ·  " + count + " / " + total;
                if (screen != null) screen.showProgress();
            });
        }
    }

    void connect(String url, String user, String password) {
        run("Connecting to Nextcloud…", () -> {
            Dav remote = new Dav(url, user, password);
            Catalog fresh = remote.refresh(metadata, this::report);
            connection.save(url, user, password);
            dav = remote;
            installCatalog(fresh);
        });
    }

    void refresh() {
        run("Checking Nextcloud…", () -> {
            Catalog fresh = dav.refresh(metadata, this::report);
            installCatalog(fresh);
        });
    }

    void disconnect() {
        run("Removing data from this device…", () -> {
            if (!AnnotationOutbox.pending(metadata).isEmpty()) {
                throw new IOException("Sync your saved comments and highlights over Wi-Fi before disconnecting.");
            }
            connection.clear();
            dav = null;
            File[] records = metadata.listFiles();
            if (records != null) {
                for (File file : records) Files.deleteIfExists(file.toPath());
            }
            for (OfflineShelf.Copy copy : shelf.list()) shelf.remove(copy.digest);
            working = new Catalog();
            ui.post(() -> {
                catalog = new Catalog();
                copies = Collections.emptyList();
                pending = 0;
                syncError = null;
            });
        });
    }

    private void installCatalog(Catalog fresh) throws IOException {
        working = fresh;
        int remaining = AnnotationOutbox.pending(metadata).size();
        ui.post(() -> {
            catalog = fresh;
            pending = remaining;
            if (pending == 0) syncError = null;
            else if (!uploading) requestUpload(false);
            notifyChanges();
        });
    }

    private void notifyChanges() {
        if (screen != null) screen.render();
        if (viewer != null) viewer.refreshMarks();
    }

    String annotationStatus() {
        if (pending == 0) return "";
        if (uploading) return "Syncing annotations over Wi-Fi…";
        if (syncError != null) return "Saved locally. " + syncError + " Tap to retry.";
        return "Saved locally · " + pending + " waiting for Wi-Fi";
    }

    void requestUpload(boolean retryNow) {
        if (pending == 0 || uploading) return;
        syncError = null;
        try {
            if (!AnnotationSync.schedule(this, retryNow)) syncError = "Could not schedule sync.";
        } catch (IllegalStateException | SecurityException rejected) {
            syncError = "Background sync unavailable.";
        }
    }

    void annotate(String attachment, String digest, JSONObject mark, Consumer<String> result) {
        worker.execute(() -> {
            try {
                AnnotationOutbox.enqueue(metadata, working, attachment, digest, mark);
                ui.post(() -> {
                    pending++;
                    requestUpload(false);
                    result.accept(null);
                    notifyChanges();
                });
            } catch (IOException e) {
                ui.post(() -> result.accept(describe(e)));
            }
        });
    }

    // Keep network publication off the queue that durably saves a reader's next mark.
    void uploadAnnotations(OkHttpClient client, Consumer<Boolean> finished) {
        uploading = true;
        notifyChanges();
        worker.execute(() -> {
            try {
                List<AnnotationOutbox.Pending> batch = AnnotationOutbox.pending(metadata);
                if (batch.isEmpty()) {
                    finishUpload(finished, null);
                    return;
                }
                if (dav == null) throw new IOException("Sign in again to sync.");
                Dav account = dav;
                Dav remote = account.withClient(client);
                uploads.execute(() -> {
                    try {
                        for (AnnotationOutbox.Pending record : batch) remote.publish(record.bytes);
                        worker.execute(() -> {
                            try {
                                if (dav == account) installCatalog(remote.refresh(metadata, null));
                                finishUpload(finished, null);
                            } catch (Exception problem) {
                                finishUpload(finished, problem);
                            }
                        });
                    } catch (Exception problem) {
                        finishUpload(finished, problem);
                    }
                });
            } catch (Exception problem) {
                finishUpload(finished, problem);
            }
        });
    }

    private void finishUpload(Consumer<Boolean> finished, Exception problem) {
        ui.post(() -> {
            uploading = false;
            boolean synced = problem == null && pending == 0;
            syncError = problem == null || pending == 0 ? null : describe(problem);
            if (synced && viewer != null) viewer.hint("Annotations synced to Nextcloud");
            finished.accept(problem != null);
            notifyChanges();
        });
    }

    OfflineShelf.Copy saved(String digest) {
        for (OfflineShelf.Copy copy : copies) {
            if (copy.digest.equals(digest)) return copy;
        }
        return null;
    }

    void save(Catalog.Paper paper, Catalog.Attachment file) {
        run("Saving PDF offline…", () -> {
            File download = dav.download(file.digest, temporary);
            try {
                shelf.save(download, paper, file);
            } finally {
                download.delete();
            }
            updateCopies();
        });
    }

    void remove(String digest) {
        run("Removing download…", () -> {
            shelf.remove(digest);
            updateCopies();
        });
    }

    private void updateCopies() throws IOException {
        List<OfflineShelf.Copy> local = shelf.list();
        ui.post(() -> copies = local);
    }

    void open(String digest, String title, String attachmentId) {
        OfflineShelf.Copy copy = saved(digest);
        run("Opening PDF…", () -> {
            File pdf;
            if (copy == null) {
                pdf = dav.download(digest, temporary);
            } else {
                pdf = copy.pdf;
                if (!Dav.sha256(pdf).equals(digest)) {
                    throw new IOException("This offline copy is damaged. Remove it and save the PDF again.");
                }
            }
            Intent request = new Intent(this, ReaderActivity.class)
                    .putExtra("name", pdf.getName()).putExtra("digest", digest)
                    .putExtra("title", title).putExtra("attachment", attachmentId)
                    .putExtra("temporary", copy == null);
            ui.post(() -> reader = request);
        });
    }

    File readerFile(Intent request) throws IOException {
        if (request.getBooleanExtra("temporary", false)) {
            String name = request.getStringExtra("name");
            if (name != null && name.matches("paper-[a-zA-Z0-9-]+[.]part")) return new File(temporary, name);
        } else {
            OfflineShelf.Copy copy = saved(request.getStringExtra("digest"));
            if (copy != null) return copy.pdf;
        }
        throw new IOException("Open the paper again from your library.");
    }
}

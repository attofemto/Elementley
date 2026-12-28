package io.elementley.mobile;

import android.app.AlertDialog;
import android.app.Application;
import android.content.Intent;
import android.net.ConnectivityManager;
import android.net.Network;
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

/** Serial catalog mutations, with an independent queue for opening and saving PDFs. */
public final class Library extends Application {
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final ExecutorService uploads = Executors.newSingleThreadExecutor();
    private Catalog working = new Catalog();
    private File metadata, temporary;
    private OfflineShelf shelf;
    private Connection connection;
    private volatile Dav dav;
    private final ExecutorService files = Executors.newSingleThreadExecutor();
    private File previewFile;
    private int previewSize;
    private Load load;
    CatalogSync service;
    String loadMessage;
    int total, completed;
    boolean incomplete;
    private boolean resumeOnOpen;
    private int retries;
    private final Runnable retry = () -> {
        resumeOnOpen = true;
        resumeIfNeeded();
    };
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
        previewFile = new File(metadata, "catalog.preview");
        run("Opening library…", () -> {
            File[] leftovers = temporary.listFiles();
            if (leftovers != null) {
                for (File file : leftovers) file.delete();
            }
            List<OfflineShelf.Copy> local = shelf.list();
            ui.post(() -> copies = local);
            dav = connection.load();
            openCatalog();
        });
    }

    private interface Job { void execute() throws Exception; }

    private void run(String label, Job job) {
        run(worker, label, job);
    }

    private void run(ExecutorService queue, String label, Job job) {
        if (progress != null) return;
        progress = label;
        error = null;
        if (screen != null) screen.showProgress();
        queue.execute(() -> {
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
                    resumeIfNeeded();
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

    private void openCatalog() throws IOException {
        if (dav == null || Dav.libraryId(metadata) != null) {
            installCatalog(Dav.cached(metadata));
            return;
        }
        // The account is already verified. A partial manifest is never a writable head.
        if (previewFile.isFile()) {
            try (java.io.BufferedReader lines = Files.newBufferedReader(previewFile.toPath())) {
                if (connection.libraryId.equals(lines.readLine())) {
                    Catalog partial = Dav.preview(metadata, previewFile);
                    previewSize = (int) lines.lines().count();
                    ui.post(() -> catalog = partial);
                }
            } catch (IOException damaged) {
                // A refresh revalidates the cached changes and repairs a broken checkpoint.
                previewSize = 0;
            }
        }
        ui.post(() -> {
            incomplete = true;
            resumeOnOpen = !paused();
            loadMessage = resumeOnOpen ? "Resuming library…" : "Library loading paused";
        });
    }

    private boolean paused() {
        return getSharedPreferences("library", MODE_PRIVATE).getBoolean("paused", false);
    }

    private void paused(boolean value) {
        getSharedPreferences("library", MODE_PRIVATE).edit().putBoolean("paused", value).apply();
    }

    boolean loading() { return load != null; }

    void resumeIfNeeded() {
        if (resumeOnOpen && ready && connected && (screen != null || viewer != null) && !loading() && progress == null) {
            startLoad(null, null, null);
        }
    }

    void connect(String url, String user, String password) {
        retries = 0;
        startLoad(url, user, password);
    }

    void refresh() {
        if (connected) connect(null, null, null);
    }

    private void startLoad(String url, String user, String password) {
        if (loading() || progress != null) return;
        ui.removeCallbacks(retry);
        resumeOnOpen = false;
        paused(false);
        error = null;
        total = completed = 0;
        loadMessage = url == null ? "Checking Nextcloud…" : "Connecting to Nextcloud…";
        Load task = new Load();
        load = task;
        if (screen != null) screen.showProgress();
        if (viewer != null) viewer.updateTools();
        try {
            startForegroundService(new Intent(this, CatalogSync.class));
        } catch (IllegalStateException | SecurityException restricted) {
            // Foreground transfers still work when Android limits background execution.
        }
        worker.execute(() -> task.execute(url, user, password));
    }

    void pauseLoad() {
        if (load == null) return;
        paused(true);
        load.cancelled = true;
        Dav active = load.remote;
        if (active != null) active.cancelRefresh();
        loadMessage = "Pausing…";
        if (screen != null) screen.showProgress();
    }

    private final class Load implements Dav.Progress {
        volatile boolean cancelled;
        volatile Dav remote;
        private ImportPreview preview;
        private long lastUpdate;

        void execute(String url, String user, String password) {
            Exception failure = null;
            try {
                remote = url == null ? connection.load() : new Dav(url, user, password);
                if (remote == null) throw new IOException("Please sign in again.");
                if (cancelled) return;
                String library = remote.checkLibrary(metadata, this);
                if (cancelled) return;
                if (connection.libraryId != null && !connection.libraryId.isEmpty()
                        && !connection.libraryId.equals(library)) {
                    throw new IOException("Disconnect before switching libraries.");
                }
                boolean initial = Dav.libraryId(metadata) == null;
                if (url != null) {
                    // Commit the encrypted account as soon as the descriptor is authenticated.
                    connection.save(url, user, password, library);
                    dav = new Dav(url, user, password);
                }
                ui.post(() -> {
                    connected = true;
                    incomplete = initial;
                    if (screen != null) screen.render();
                });
                if (initial) preview = new ImportPreview(library, previewSize);
                Catalog fresh = remote.refresh(metadata, this, library);
                previewSize = 0;
                previewFile.delete();
                ui.post(() -> incomplete = false);
                installCatalog(fresh);
                cancelled = false;
            } catch (Exception problem) {
                failure = problem;
                try {
                    if (preview != null) checkpoint();
                } catch (IOException ignored) {
                    // The preceding atomic checkpoint remains readable.
                }
            } finally {
                Exception result = failure;
                ui.post(() -> finishLoad(result, cancelled));
            }
        }

        @Override public void loaded(String path, JSONObject record) throws IOException {
            if (preview == null || cancelled) return;
            try {
                preview.accept(path, record);
            } catch (IOException | RuntimeException invalid) {
                // A failed change may have applied only some of its fields. Never checkpoint it.
                preview = null;
                throw invalid;
            }
            if (preview.due(android.os.SystemClock.elapsedRealtime())) checkpoint();
        }

        private void checkpoint() throws IOException {
            Catalog partial = preview.snapshot(previewFile, android.os.SystemClock.elapsedRealtime());
            if (partial == null) return;
            previewSize = preview.size();
            ui.post(() -> {
                if (load != this) return;
                catalog = partial;
                notifyChanges();
            });
        }

        @Override public void update(int done, int count) {
            if (done == count) preview = null;
            long now = android.os.SystemClock.elapsedRealtime();
            if (done > 1 && done != count && now - lastUpdate < 300) return;
            lastUpdate = now;
            post("Library changes  ·  " + done + " / " + count, done, count);
        }

        @Override public void stage(String message) { post(message, 0, 0); }

        private void post(String message, int done, int count) {
            ui.post(() -> {
                if (load != this || cancelled) return;
                loadMessage = message;
                completed = done;
                total = count;
                if (screen != null) screen.showProgress();
                if (service != null) service.update();
                if (viewer != null && incomplete) viewer.updateTools();
            });
        }
    }

    private void finishLoad(Exception failure, boolean stopped) {
        load = null;
        if (service != null) service.finish();
        loadMessage = null;
        if (stopped) {
            if (connected) loadMessage = "Library loading paused";
        } else if (failure != null) {
            if (!connected) error = describe(failure);
            else if (failure instanceof Dav.TransientFailure && retries < 3) {
                loadMessage = "Connection interrupted. Retrying…";
                ui.postDelayed(retry, 8000L << retries++);
            } else loadMessage = describe(failure);
        } else {
            retries = 0;
            paused(false);
        }
        if (screen != null) screen.render();
        if (viewer != null) viewer.updateTools();
    }

    void disconnect() {
        if (progress != null) return;
        ui.removeCallbacks(retry);
        resumeOnOpen = false;
        if (loading()) pauseLoad();
        run("Removing data from this device…", () -> {
            if (!AnnotationOutbox.pending(metadata).isEmpty()) {
                throw new IOException("Sync your saved comments and highlights over Wi-Fi before disconnecting.");
            }
            connection.clear();
            previewSize = 0;
            paused(false);
            dav = null;
            File[] records = metadata.listFiles();
            if (records != null) {
                for (File file : records) Files.deleteIfExists(file.toPath());
            }
            for (OfflineShelf.Copy copy : shelf.list()) shelf.remove(copy.digest);
            working = new Catalog();
            ui.post(() -> {
                incomplete = false;
                loadMessage = null;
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

    boolean askBeforeDownload() {
        return getSharedPreferences("library", MODE_PRIVATE).getBoolean("askBeforeDownload", true);
    }

    void setAskBeforeDownload(boolean value) {
        getSharedPreferences("library", MODE_PRIVATE).edit().putBoolean("askBeforeDownload", value).apply();
    }

    private interface DownloadAction { void accept(File verified) throws Exception; }

    private void fetch(String digest, String title, String label, DownloadAction action) {
        MainActivity host = screen;
        Dav account = dav;
        if (host == null || host.isFinishing() || host.isDestroyed() || progress != null) return;
        if (account == null) {
            error = "Sign in again to download PDFs.";
            host.showProgress();
            return;
        }
        ConnectivityManager manager = getSystemService(ConnectivityManager.class);
        Network active = manager.getActiveNetwork();
        if (askBeforeDownload()) {
            if (AnnotationSync.eligible(manager, active)) {
                run(files, label, () -> action.accept(new WifiDownload(manager, active)
                        .fetch(account, digest, temporary)));
                return;
            }
            new AlertDialog.Builder(host).setTitle("Download without Wi-Fi?")
                    .setMessage("This PDF may use mobile data. Download it once?" +
                            (title.isEmpty() ? "" : "\n\n" + title))
                    .setNegativeButton("Cancel", null)
                    .setPositiveButton("Download once", (dialog, which) -> {
                        if (host != screen || host.isFinishing() || host.isDestroyed()
                                || account != dav || saved(digest) != null) return;
                        run(files, label, () -> action.accept(account.download(digest, temporary)));
                    }).show();
            return;
        }
        run(files, label, () -> action.accept(account.download(digest, temporary)));
    }

    void save(Catalog.Paper paper, Catalog.Attachment file) {
        if (saved(file.digest) != null) return;
        fetch(file.digest, file.name.isEmpty() ? paper.title : file.name, "Saving PDF offline…", download -> {
            try {
                shelf.save(download, paper, file);
            } finally {
                download.delete();
            }
            updateCopies();
        });
    }

    void remove(String digest) {
        run(files, "Removing download…", () -> {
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
        if (copy == null) {
            fetch(digest, title, "Opening PDF…", pdf -> openReader(pdf, digest, title, attachmentId, true));
            return;
        }
        run(files, "Opening PDF…", () -> {
            if (!Dav.sha256(copy.pdf).equals(digest)) {
                throw new IOException("This offline copy is damaged. Remove it and save the PDF again.");
            }
            openReader(copy.pdf, digest, title, attachmentId, false);
        });
    }

    private void openReader(File pdf, String digest, String title, String attachmentId, boolean transientFile) {
        Intent request = new Intent(this, ReaderActivity.class)
                .putExtra("name", pdf.getName()).putExtra("digest", digest)
                .putExtra("title", title).putExtra("attachment", attachmentId)
                .putExtra("temporary", transientFile);
        ui.post(() -> reader = request);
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

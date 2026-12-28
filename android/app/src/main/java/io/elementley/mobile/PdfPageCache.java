package io.elementley.mobile;

import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.pdf.PdfRenderer;
import android.os.Handler;
import android.os.Looper;

import java.io.File;
import java.io.IOException;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ExecutorService;

/** A moving window of pages. Only the UI thread owns the window and published entries. */
final class PdfPageCache implements AutoCloseable {
    private static final int CAPACITY = 5;

    static final class Entry {
        final int index;
        Bitmap bitmap;
        PageSpace space;
        boolean readOnly = true;
        boolean textFailed, renderFailed;

        Entry(int index) { this.index = index; }
    }

    private final PdfRenderer renderer;
    private final File pdf;
    private final ExecutorService worker;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable onChanged;
    private final int targetWidth;
    // ARGB_8888 requires four bytes per pixel. Leave room for PDFBox and the library.
    private final long pixelLimit = Math.min(2_500_000L,
            Runtime.getRuntime().maxMemory() / (3 * CAPACITY * 4));
    private Map<Integer, Entry> window = new LinkedHashMap<>();
    private boolean busy, closed;
    private PdfText text; // worker thread only

    PdfPageCache(PdfRenderer renderer, File pdf, ExecutorService worker, int targetWidth, Runnable onChanged) {
        this.renderer = renderer;
        this.pdf = pdf;
        this.worker = worker;
        this.targetWidth = targetWidth;
        this.onChanged = onChanged;
    }

    Entry get(int index) { return window.get(index); }

    void request(int[] indices) {
        if (closed) return;
        Map<Integer, Entry> updated = new LinkedHashMap<>();
        for (int index : indices) {
            Entry entry = get(index);
            updated.put(index, entry == null ? new Entry(index) : entry);
            if (updated.size() == CAPACITY) break;
        }
        // Displayed bitmaps can still be referenced by Android's drawing pipeline.
        // Drop them from the cache without recycling them underneath a frame.
        window = updated;
        dispatch();
    }

    // One operation in flight, no backlog. After every result consult the latest
    // priorities so a long fling doesn't queue every page it passed through.
    private void dispatch() {
        if (closed || busy) return;
        for (Entry entry : window.values()) {
            if (entry.bitmap == null && !entry.renderFailed) {
                busy = true;
                worker.execute(() -> render(entry));
                return;
            }
        }
        for (Entry entry : window.values()) {
            if (entry.bitmap != null && entry.space == null && !entry.textFailed) {
                busy = true;
                worker.execute(() -> extract(entry));
                return;
            }
        }
    }

    private void render(Entry entry) {
        Bitmap bitmap = null;
        try (PdfRenderer.Page source = renderer.openPage(entry.index)) {
            int w = source.getWidth(), h = source.getHeight();
            double scale = Math.min(targetWidth / (double) w,
                    Math.min(3200.0 / h, Math.sqrt((double) pixelLimit / w / h)));
            bitmap = Bitmap.createBitmap(Math.max(1, (int) (w * scale)),
                    Math.max(1, (int) (h * scale)), Bitmap.Config.ARGB_8888);
            bitmap.eraseColor(Color.WHITE);
            source.render(bitmap, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
        } catch (RuntimeException error) {
            if (bitmap != null) bitmap.recycle();
            bitmap = null;
        }
        Bitmap result = bitmap;
        main.post(() -> {
            if (get(entry.index) == entry) {
                entry.bitmap = result;
                entry.renderFailed = result == null;
                onChanged.run();
            } else if (result != null) {
                result.recycle(); // Became obsolete before it was ever drawn.
            }
            busy = false;
            dispatch();
        });
    }

    private void extract(Entry entry) {
        try {
            if (text == null) text = new PdfText(pdf);
            PageSpace space = text.page(entry.index);
            boolean locked = text.readOnly;
            main.post(() -> publishText(entry, space, locked));
        } catch (IOException | RuntimeException | LinkageError unavailable) {
            main.post(() -> publishText(entry, null, true));
        }
    }

    private void publishText(Entry entry, PageSpace space, boolean locked) {
        if (get(entry.index) == entry) {
            entry.space = space;
            entry.readOnly = locked;
            entry.textFailed = space == null;
            onChanged.run();
        }
        busy = false;
        dispatch();
    }

    @Override public void close() {
        if (closed) return;
        closed = true;
        window.clear();
        // Queue behind any page operation on the reader's single worker.
        worker.execute(() -> {
            if (text != null) {
                try { text.close(); } catch (IOException ignored) {}
            }
        });
    }
}

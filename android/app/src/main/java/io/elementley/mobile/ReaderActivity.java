package io.elementley.mobile;

import android.app.AlertDialog;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.pdf.PdfRenderer;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.text.InputFilter;
import android.text.InputType;
import android.widget.Toast;
import android.view.Gravity;
import android.view.View;
import android.widget.EditText;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Renders just the visible page. No external PDF app or exported file URI is needed. */
public final class ReaderActivity extends Screen {
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final List<JSONObject> notes = new ArrayList<>();
    private PdfRenderer renderer;
    private File pdf;
    private MarkupView page;
    private ReaderChrome chrome;
    private Library library;
    private PdfText pdfText;
    private String digest, attachment;
    private TextView highlight, comment, status, notesButton;
    private ImageView cancel;
    private boolean locked = true, saving, extractionFailed;
    private ImageView previous, next;
    private TextView counter;
    private int number, total;
    private volatile int generation;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        digest = getIntent().getStringExtra("digest");
        attachment = getIntent().getStringExtra("attachment");
        library = (Library) getApplication();
        LinearLayout footer = stack();
        LinearLayout header = row();
        header.addView(icon(R.drawable.ic_back, "Back to library", this::finish));
        header.addView(single(getIntent().getStringExtra("title"), 16, INK), stretch());
        notesButton = button("Notes", false, this::showNotes);
        header.addView(notesButton);
        header.addView(icon(R.drawable.ic_fullscreen, "Hide controls", this::hideControls));
        page = new MarkupView(this);
        status = text("", 13, MUTED, false);
        status.setGravity(Gravity.CENTER);
        status.setPadding(dp(6), dp(3), dp(6), dp(3));
        status.setOnClickListener(v -> {
            if (library.incomplete) {
                if (!library.loading()) library.refresh();
            } else library.requestUpload(true);
            updateTools();
        });
        footer.addView(status);
        LinearLayout tools = row();
        tools.setPadding(dp(8), dp(3), dp(8), 0);
        highlight = button("Highlight", false, this::highlightAction);
        comment = button("Comment", false, this::commentAction);
        cancel = icon(R.drawable.ic_clear, "Cancel selection", () -> page.reset(MarkupView.Tool.READ));
        tools.addView(highlight, stretch());
        tools.addView(new View(this), dp(6), 1);
        tools.addView(comment, stretch());
        tools.addView(cancel);

        LinearLayout controls = row();
        controls.setGravity(Gravity.CENTER);
        previous = icon(R.drawable.ic_back, "Previous page", () -> render(number - 1));
        next = icon(R.drawable.ic_forward, "Next page", () -> render(number + 1));
        counter = button("Opening…", false, this::jump);
        controls.addView(previous);
        controls.addView(counter);
        controls.addView(next);
        controls.setPadding(dp(6), dp(6), dp(6), dp(6));
        if (getResources().getConfiguration().screenWidthDp >= 520) {
            LinearLayout strip = row();
            strip.addView(controls);
            strip.addView(tools, stretch());
            footer.addView(strip);
        } else {
            footer.addView(tools);
            footer.addView(controls);
        }
        chrome = new ReaderChrome(this, page, header, footer);
        loadDraft(state);
        if (state == null) chrome.explain();
        int start = state == null ? 0 : state.getInt("page");
        worker.execute(() -> {
            try {
                pdf = library.readerFile(getIntent());
                ParcelFileDescriptor fd = ParcelFileDescriptor.open(pdf, ParcelFileDescriptor.MODE_READ_ONLY);
                try {
                    renderer = new PdfRenderer(fd);
                } catch (Exception problem) {
                    fd.close();
                    throw problem;
                }
                int pages = renderer.getPageCount();
                if (pages == 0) throw new IOException("Empty PDF");
                runOnUiThread(() -> {
                    total = pages;
                    render(start);
                });
            } catch (Exception problem) {
                runOnUiThread(() -> fail("Cannot open this PDF. It may be locked or damaged."));
            }
        });
    }

    @Override public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus && chrome != null) chrome.applyBars();
    }

    void showControls() { chrome.setVisible(true); }

    private void hideControls() {
        if (page.tool != MarkupView.Tool.READ) {
            hint("Finish or cancel the annotation first.");
            return;
        }
        chrome.setVisible(false);
    }

    void toggleControls() { chrome.toggle(); }

    private void fail(String message) {
        if (isFinishing() || isDestroyed()) return;
        new AlertDialog.Builder(this).setMessage(message).setPositiveButton("Close", null)
                .setOnDismissListener(d -> finish()).show();
    }

    private void render(int index) {
        if (index < 0 || index >= total || isFinishing() || isDestroyed()) return;
        number = index;
        extractionFailed = false;
        page.loading();
        previous.setEnabled(index > 0);
        next.setEnabled(index + 1 < total);
        previous.setAlpha(previous.isEnabled() ? 1f : .32f);
        next.setAlpha(next.isEnabled() ? 1f : .32f);
        counter.setText(getString(R.string.page_count, number + 1, total));
        page.setContentDescription("Page " + (number + 1) + " of " + total);
        int request = ++generation;
        int target = Math.min(2560, getResources().getDisplayMetrics().widthPixels * 2);
        worker.execute(() -> {
            if (request != generation) return;
            try (PdfRenderer.Page source = renderer.openPage(index)) {
                int w = source.getWidth(), h = source.getHeight();
                double scale = Math.min(target / (double) w, Math.min(3200.0 / h, Math.sqrt(4000000.0 / w / h)));
                Bitmap bitmap = Bitmap.createBitmap(Math.max(1, (int) (w * scale)),
                        Math.max(1, (int) (h * scale)), Bitmap.Config.ARGB_8888);
                bitmap.eraseColor(Color.WHITE);
                source.render(bitmap, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY);
                runOnUiThread(() -> {
                    if (generation == request) page.display(bitmap);
                    else bitmap.recycle();
                });
            } catch (RuntimeException error) {
                runOnUiThread(() -> fail("Could not display this page."));
                return;
            }
            if (request != generation) return;
            try {
                if (pdfText == null) pdfText = new PdfText(pdf);
                PageSpace model = pdfText.page(index);
                runOnUiThread(() -> {
                    if (generation != request) return;
                    locked = pdfText.readOnly;
                    page.space = model;
                    refreshMarks();
                });
            } catch (IOException | RuntimeException | LinkageError unavailable) {
                runOnUiThread(() -> {
                    if (generation != request) return;
                    extractionFailed = true;
                    updateTools();
                });
            }
        });
    }

    private void jump() {
        if (total == 0) return;
        EditText field = input("1 – " + total, InputType.TYPE_CLASS_NUMBER);
        field.setText(String.valueOf(number + 1));
        field.selectAll();
        new AlertDialog.Builder(this).setTitle("Go to page").setView(field)
                .setNegativeButton("Cancel", null).setPositiveButton("Go", (d, w) -> {
                    try {
                        render(Math.min(total, Math.max(1, Integer.parseInt(field.getText().toString()))) - 1);
                    } catch (NumberFormatException ignored) {
                        // An empty page number keeps the current page.
                    }
                }).show();
    }

    private void showNotes() {
        notes.sort(Comparator.comparingInt(note -> note.optInt("page")));
        List<JSONObject> displayed = new ArrayList<>(notes);
        String[] labels = new String[notes.size()];
        for (int i = 0; i < notes.size(); i++) {
            JSONObject note = notes.get(i);
            String text = note.optString("text");
            if (text.isEmpty()) text = note.optString("type").equals("highlight") ? "Highlight" : "Note";
            labels[i] = "Page " + (note.optInt("page") + 1) + "  ·  " + text;
        }
        new AlertDialog.Builder(this).setTitle("Notes and highlights")
                .setItems(labels, (d, i) -> render(displayed.get(i).optInt("page"))).show();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putInt("page", number);
        Bundle draft = captureDraft();
        if (draft != null) {
            state.putBundle("annotationDraft", draft);
            if (total == 0) state.putInt("page", draft.getInt("page"));
        }
        super.onSaveInstanceState(state);
    }

    @Override protected void onDestroy() {
        generation++;
        closeDraftEditor();
        boolean remove = isFinishing() && getIntent().getBooleanExtra("temporary", false);
        worker.execute(() -> {
            if (renderer != null) renderer.close();
            if (pdfText != null) {
                try { pdfText.close(); } catch (IOException ignored) { }
            }
            if (remove && pdf != null) pdf.delete();
        });
        worker.shutdown();
        super.onDestroy();
    }

    @Override protected void onResume() {
        super.onResume();
        library.viewer = this;
        refreshMarks();
        library.resumeIfNeeded();
    }

    @Override protected void onPause() {
        library.viewer = null;
        super.onPause();
    }

    void turn(int by) {
        render(number + by);
    }

    void refreshMarks() {
        notes.clear();
        page.editable = false;
        for (Catalog.Paper paper : library.catalog.papers) {
            for (Catalog.Attachment file : paper.attachments) {
                if (file.id.equals(attachment) && file.digest.equals(digest)) {
                    notes.addAll(file.annotations);
                    page.editable = !library.incomplete && page.space != null && !locked && !file.conflict && !paper.trashConflict;
                }
            }
        }
        if (!page.editable && page.tool != MarkupView.Tool.READ) page.reset(MarkupView.Tool.READ);
        page.showMarks(notes, number);
        restoreDraft();
        notesButton.setEnabled(!notes.isEmpty());
        notesButton.setText(notes.isEmpty() ? "Notes" : "Notes (" + notes.size() + ")");
        notesButton.setAlpha(notes.isEmpty() ? .5f : 1f);
        updateTools();
    }

    void hint(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    void showComment(String message) {
        new AlertDialog.Builder(this).setTitle("Comment").setMessage(message)
                .setPositiveButton("Close", null).show();
    }

    void updateTools() {
        boolean enabled = page.editable && !saving;
        boolean selected = !page.selection.isEmpty();
        boolean highlighting = page.tool == MarkupView.Tool.HIGHLIGHT;
        boolean placing = page.tool == MarkupView.Tool.COMMENT;
        highlight.setEnabled(enabled && !page.space.words.isEmpty());
        comment.setEnabled(enabled);
        highlight.setAlpha(highlight.isEnabled() ? 1f : .45f);
        comment.setAlpha(comment.isEnabled() ? 1f : .45f);
        style(highlight, highlighting ? 0xffffe490 : LIGHT, 12);
        style(comment, placing ? BLUE : LIGHT, 12);
        comment.setTextColor(placing ? PAPER : BLUE);
        highlight.setText(selected ? "Save highlight" : "Highlight");
        cancel.setVisibility((highlighting || placing) && !saving ? View.VISIBLE : View.GONE);
        String label = library.annotationStatus();
        if (saving && library.loading()) label = "Waiting for library refresh to finish before saving…";
        else if (saving) label = "Saving on this device…";
        else if (page.space == null && !extractionFailed) label = "Preparing page…";
        else if (library.incomplete) {
            String message = library.loadMessage == null ? "Loading library…" : library.loadMessage;
            label = library.loading() ? message + " · Editing after sync" : message + " · Tap to resume";
        }
        else if (!page.editable) label = "This PDF is available for reading only.";
        else if (placing) label = "Tap the page to place your comment.";
        else if (selected) label = "Save the selection or attach a comment.";
        else if (highlighting) label = "Drag across the words to highlight.";
        else if (label.isEmpty() && page.space.words.isEmpty()) label = "No selectable text on this page.";
        else if (label.isEmpty()) label = "Hold and drag to select text.";
        status.setText(label);
    }

    private void highlightAction() {
        if (!page.selection.isEmpty()) {
            saveMark("", 0, 0, null);
        } else {
            page.reset(page.tool == MarkupView.Tool.HIGHLIGHT ? MarkupView.Tool.READ : MarkupView.Tool.HIGHLIGHT);
        }
    }

    private void commentAction() {
        if (!page.selection.isEmpty()) comment(0, 0);
        else page.reset(page.tool == MarkupView.Tool.COMMENT ? MarkupView.Tool.READ : MarkupView.Tool.COMMENT);
    }

    private Bundle pendingDraft;
    private AlertDialog draftEditor;
    private EditText draftField;
    private float draftX, draftY;

    private Bundle captureDraft() {
        // A submitted mark already belongs to the library queue. Never offer it for a second save.
        if (saving) return null;
        if (pendingDraft != null && (total == 0 || pendingDraft.getInt("page") == number)) return pendingDraft;
        boolean writing = draftEditor != null && draftEditor.isShowing();
        if (!writing && page.selection.isEmpty()) return null;
        Bundle draft = new Bundle();
        draft.putString("digest", digest);
        draft.putString("attachment", attachment);
        draft.putInt("page", number);
        if (writing) {
            draft.putString("text", draftField.getText().toString());
            draft.putInt("cursor", draftField.getSelectionStart());
            draft.putFloat("x", draftX);
            draft.putFloat("y", draftY);
        }
        // Keep PDF coordinates, independent of screen size and orientation.
        float[] boxes = new float[page.selection.size() * 4];
        int i = 0;
        for (PageSpace.Box box : page.selection) {
            boxes[i++] = box.left;
            boxes[i++] = box.bottom;
            boxes[i++] = box.right;
            boxes[i++] = box.top;
        }
        draft.putFloatArray("boxes", boxes);
        return draft;
    }

    void loadDraft(Bundle state) {
        Bundle draft = state == null ? null : state.getBundle("annotationDraft");
        if (draft != null && java.util.Objects.equals(digest, draft.getString("digest"))
                && java.util.Objects.equals(attachment, draft.getString("attachment"))
                && draft.getInt("page") == state.getInt("page")) {
            pendingDraft = draft;
        }
    }

    void restoreDraft() {
        if (pendingDraft == null || page.space == null || !page.editable || saving) return;
        Bundle draft = pendingDraft;
        pendingDraft = null;
        if (draft.getInt("page") != number) return;
        float[] boxes = draft.getFloatArray("boxes");
        if (boxes == null || boxes.length % 4 != 0) return;
        List<PageSpace.Box> selection = new ArrayList<>();
        for (int i = 0; i < boxes.length; i += 4) {
            selection.add(new PageSpace.Box(boxes[i], boxes[i + 1], boxes[i + 2], boxes[i + 3]));
        }
        page.reset(selection.isEmpty() ? MarkupView.Tool.COMMENT : MarkupView.Tool.HIGHLIGHT);
        page.selection = selection;
        page.invalidate();
        showControls();
        updateTools();
        if (draft.containsKey("text")) {
            comment(draft.getFloat("x"), draft.getFloat("y"));
            draftField.setText(draft.getString("text"));
            draftField.setSelection(Math.max(0, Math.min(draft.getInt("cursor"), draftField.length())));
        }
    }

    void closeDraftEditor() {
        if (draftEditor != null) draftEditor.dismiss();
    }

    private void setEditorSaving(AlertDialog editor, boolean busy) {
        if (editor == null || editor != draftEditor) return;
        editor.setCancelable(!busy);
        draftField.setEnabled(!busy);
        editor.getButton(AlertDialog.BUTTON_NEGATIVE).setEnabled(!busy);
        editor.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(!busy);
        editor.getButton(AlertDialog.BUTTON_POSITIVE).setText(busy ? "Saving…" : "Save");
    }

    void comment(float x, float y) {
        if (saving) return;
        EditText field = input("Write a comment", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE
                | InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        field.setSingleLine(false);
        field.setGravity(Gravity.TOP | Gravity.START);
        field.setMinLines(3);
        field.setMaxLines(8);
        field.setFilters(new InputFilter[]{new InputFilter.LengthFilter(8192)});
        LinearLayout container = stack();
        container.setPadding(dp(20), dp(12), dp(20), dp(4));
        container.addView(field);
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle(page.selection.isEmpty() ? "Add comment" : "Comment on highlight")
                .setView(container).setNegativeButton("Cancel", null)
                .setPositiveButton("Save", null).create();
        draftEditor = dialog;
        draftField = field;
        draftX = x;
        draftY = y;
        dialog.setOnDismissListener(d -> {
            if (draftEditor == dialog) {
                draftEditor = null;
                draftField = null;
            }
        });
        dialog.show();
        field.requestFocus();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String message = field.getText().toString().trim();
            if (message.isEmpty()) {
                field.setError("Enter a comment.");
                return;
            }
            saveMark(message, x, y, dialog);
        });
    }

    private void saveMark(String text, float x, float y, AlertDialog editor) {
        if (saving) return;
        if (!page.editable) {
            hint("The PDF changed. Reopen this paper before saving.");
            return;
        }
        try {
            JSONObject mark = page.selection.isEmpty()
                    ? page.space.note(number, x, y, text)
                    : PageSpace.highlight(number, page.selection, text);
            saving = true;
            setEditorSaving(editor, true);
            updateTools();
            library.annotate(attachment, digest, mark, failure -> {
                if (isDestroyed() || isFinishing()) return;
                saving = false;
                if (failure != null) {
                    setEditorSaving(editor, false);
                    updateTools();
                    new AlertDialog.Builder(this).setTitle("Could not save annotation").setMessage(failure)
                            .setPositiveButton("Close", null).show();
                } else {
                    if (editor != null) editor.dismiss();
                    page.reset(MarkupView.Tool.READ);
                    hint("Saved on this device");
                }
            });
        } catch (JSONException invalid) {
            hint("Choose a smaller selection inside the page.");
        }
    }
}

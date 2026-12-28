package io.elementley.mobile;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.RectF;
import android.view.GestureDetector;
import android.view.HapticFeedbackConstants;
import android.view.MotionEvent;
import android.view.ScaleGestureDetector;
import android.view.View;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/** Selection, saved overlays and the bitmap all share one PDF-to-view transform. */
final class MarkupView extends View {
    enum Tool { READ, HIGHLIGHT, COMMENT }

    private final ReaderActivity reader;
    private final Paint paint = new Paint(Paint.FILTER_BITMAP_FLAG | Paint.ANTI_ALIAS_FLAG);
    private final RectF target = new RectF();
    private final RectF screen = new RectF();
    private final GestureDetector gestures;
    private final ScaleGestureDetector pinch;
    private final List<Overlay> marks = new ArrayList<>();
    private Bitmap image;
    private float zoom = 1, offsetX, offsetY;
    private int anchor = -1;
    private boolean placePage;
    private boolean fullPage;
    boolean editable;
    PageSpace space;
    Tool tool = Tool.READ;
    List<PageSpace.Box> selection = Collections.emptyList();

    MarkupView(ReaderActivity reader) {
        super(reader);
        this.reader = reader;
        setClickable(true);
        setBackgroundColor(0xffe1e8f4);
        pinch = new ScaleGestureDetector(getContext(), new ScaleGestureDetector.SimpleOnScaleGestureListener() {
            @Override public boolean onScale(ScaleGestureDetector d) {
                zoomAt(zoom * d.getScaleFactor(), d.getFocusX(), d.getFocusY());
                return true;
            }
        });
        gestures = new GestureDetector(getContext(), new GestureDetector.SimpleOnGestureListener() {
            @Override public boolean onDown(MotionEvent e) { return true; }

            @Override public void onLongPress(MotionEvent e) {
                if (editable && tool == Tool.READ && beginSelection(e)) {
                    performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
                }
            }

            @Override public boolean onSingleTapConfirmed(MotionEvent e) {
                if (tool != Tool.READ) return true;
                for (Overlay mark : marks) {
                    if (!mark.message.isEmpty() && bounds(mark.box).contains(e.getX(), e.getY())) {
                        reader.showComment(mark.message);
                        return true;
                    }
                }
                return performClick();
            }

            @Override public boolean onDoubleTap(MotionEvent e) {
                fullPage = zoom > 1.01f;
                zoomAt(fullPage ? 1 : Math.max(2.4f, widthZoom()), e.getX(), e.getY());
                return true;
            }

            @Override public boolean onScroll(MotionEvent a, MotionEvent b, float dx, float dy) {
                if (zoom > 1 && !pinch.isInProgress()) {
                    offsetX -= dx;
                    offsetY -= dy;
                    invalidate();
                }
                return true;
            }

            @Override public boolean onFling(MotionEvent a, MotionEvent b, float vx, float vy) {
                if (target.width() > getWidth() + 1 || a == null || Math.abs(vx) < Math.abs(vy)
                        || Math.abs(a.getX() - b.getX()) < reader.dp(50)) return false;
                reader.turn(vx < 0 ? 1 : -1);
                return true;
            }
        });
    }

    private float widthZoom() {
        if (image == null || getHeight() == 0) return 1f;
        return ReadingScale.widthZoom(getWidth(), getHeight(), image.getWidth(), image.getHeight());
    }

    private void zoomAt(float value, float x, float y) {
        float updated = Math.max(1f, Math.min(5f, value));
        offsetX += (x - getWidth() / 2f - offsetX) * (1 - updated / zoom);
        offsetY += (y - getHeight() / 2f - offsetY) * (1 - updated / zoom);
        zoom = updated;
        invalidate();
    }

    void reset(Tool next) {
        anchor = -1;
        tool = next;
        selection = Collections.emptyList();
        reader.updateTools();
        invalidate();
    }

    void loading() {
        space = null;
        marks.clear();
        editable = false;
        reset(Tool.READ);
    }

    void display(Bitmap bitmap) {
        image = bitmap;
        placePage = true;
        invalidate();
    }

    private float u(MotionEvent e) { return (e.getX() - target.left) / target.width(); }
    private float v(MotionEvent e) { return (e.getY() - target.top) / target.height(); }

    private int word(MotionEvent e, boolean dragging) {
        float u = u(e), v = v(e);
        float pageWidth = space.rotation % 180 == 0 ? space.width : space.height;
        float tolerance = dragging ? Float.MAX_VALUE : reader.dp(10) * pageWidth / target.width();
        return space.nearest(space.x(u, v), space.y(u, v), tolerance);
    }

    private boolean beginSelection(MotionEvent e) {
        if (space == null || !target.contains(e.getX(), e.getY())) return false;
        anchor = word(e, false);
        if (anchor < 0) return false;
        tool = Tool.HIGHLIGHT;
        selection = space.selection(anchor, anchor);
        reader.updateTools();
        invalidate();
        return true;
    }

    @Override public boolean onTouchEvent(MotionEvent event) {
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_CANCEL) anchor = -1;
        if (editable && tool != Tool.READ) {
            if (action == MotionEvent.ACTION_POINTER_DOWN) {
                reset(Tool.READ);
                return true;
            }
            if (tool == Tool.COMMENT) {
                if (action == MotionEvent.ACTION_UP && target.contains(event.getX(), event.getY())) {
                    reader.comment(space.x(u(event), v(event)), space.y(u(event), v(event)));
                }
                return true;
            }
            if (action == MotionEvent.ACTION_DOWN && !beginSelection(event)) {
                reader.hint("Drag across words to select text.");
            }
            if (anchor >= 0 && (action == MotionEvent.ACTION_MOVE || action == MotionEvent.ACTION_UP)) {
                int end = word(event, true);
                if (end >= 0) selection = space.selection(anchor, end);
                if (action == MotionEvent.ACTION_UP) {
                    anchor = -1;
                    reader.showControls();
                }
                invalidate();
            }
            return true;
        }
        pinch.onTouchEvent(event);
        gestures.onTouchEvent(event);
        return true;
    }

    @Override public boolean performClick() {
        super.performClick();
        if (tool == Tool.READ) reader.toggleControls();
        return true;
    }

    private static final class Overlay {
        final PageSpace.Box box;
        final boolean pin;
        final int color;
        final String message;

        Overlay(PageSpace.Box box, boolean pin, int color, String message) {
            this.box = box;
            this.pin = pin;
            this.color = color;
            this.message = message;
        }
    }

    void showMarks(List<JSONObject> notes, int page) {
        marks.clear();
        if (space == null) return;
        for (JSONObject note : notes) {
            if (note.optInt("page", -1) != page) continue;
            boolean pin = "note".equals(note.optString("type"));
            JSONArray rgb = note.optJSONArray("color");
            int color = Color.argb(pin ? 255 : 105, channel(rgb, 0, 255), channel(rgb, 1, 217), channel(rgb, 2, 51));
            JSONArray data = note.optJSONArray("quads");
            int stride = 8;
            if (pin || data == null || data.length() == 0) {
                data = note.optJSONArray("rect");
                stride = 4;
            }
            if (data == null) continue;
            for (int i = 0; i + stride <= data.length(); i += stride) {
                float x1 = Float.POSITIVE_INFINITY, y1 = x1, x2 = -x1, y2 = -y1;
                for (int j = i; j < i + stride; j += 2) {
                    float x = (float) data.optDouble(j), y = (float) data.optDouble(j + 1);
                    x1 = Math.min(x1, x);
                    y1 = Math.min(y1, y);
                    x2 = Math.max(x2, x);
                    y2 = Math.max(y2, y);
                }
                PageSpace.Box box = space.clip(new PageSpace.Box(x1, y1, x2, y2));
                if (box != null) marks.add(new Overlay(box, pin, color, note.optString("text")));
            }
        }
        invalidate();
    }

    private static int channel(JSONArray rgb, int index, int fallback) {
        if (rgb == null) return fallback;
        return Math.max(0, Math.min(255, (int) Math.round(255 * rgb.optDouble(index, fallback / 255.0))));
    }

    private RectF bounds(PageSpace.Box box) {
        screen.set(target.left + target.width() * space.u(box.left, box.top),
                target.top + target.height() * space.v(box.left, box.top),
                target.left + target.width() * space.u(box.right, box.bottom),
                target.top + target.height() * space.v(box.right, box.bottom));
        screen.sort();
        return screen;
    }

    @Override protected void onDraw(Canvas canvas) {
        if (image == null || getWidth() == 0 || getHeight() == 0) return;
        if (placePage) {
            // Landscape starts at the top of a readable page. Keep the whole-page
            // preference after a double tap, including subsequent page turns.
            zoom = !fullPage && getWidth() > getHeight() ? widthZoom() : 1f;
            offsetX = 0;
            offsetY = Float.MAX_VALUE;
            placePage = false;
        }
        float scale = zoom * Math.min(getWidth() / (float) image.getWidth(), getHeight() / (float) image.getHeight());
        float width = image.getWidth() * scale, height = image.getHeight() * scale;
        float limitX = Math.max(0, (width - getWidth()) / 2f);
        float limitY = Math.max(0, (height - getHeight()) / 2f);
        offsetX = Math.min(limitX, Math.max(-limitX, offsetX));
        offsetY = Math.min(limitY, Math.max(-limitY, offsetY));
        float x = (getWidth() - width) / 2f + offsetX, y = (getHeight() - height) / 2f + offsetY;
        target.set(x, y, x + width, y + height);
        paint.setColor(Color.WHITE);
        canvas.drawBitmap(image, null, target, paint);
        if (space == null) return;
        for (Overlay overlay : marks) {
            RectF box = bounds(overlay.box);
            paint.setColor(overlay.color);
            if (overlay.pin) {
                canvas.drawRoundRect(box, 3, 3, paint);
                paint.setColor(0xff775c12);
                for (int i = 0; i < 2; i++) {
                    float line = box.top + box.height() * (.35f + .25f * i);
                    canvas.drawLine(box.left + box.width() * .2f, line, box.right - box.width() * .2f, line, paint);
                }
            } else canvas.drawRect(box, paint);
        }
        paint.setColor(0x754184eb);
        for (PageSpace.Box line : selection) canvas.drawRect(bounds(line), paint);
    }
}

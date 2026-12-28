package io.elementley.mobile;

import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.RectF;
import android.view.GestureDetector;
import android.view.HapticFeedbackConstants;
import android.view.MotionEvent;
import android.view.ScaleGestureDetector;
import android.view.View;
import android.widget.OverScroller;
import android.util.SparseArray;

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
    private final OverScroller scroller;
    private final SparseArray<List<Overlay>> marks = new SparseArray<>();
    private List<JSONObject> notes = Collections.emptyList();
    private PageStrip strip;
    private PdfPageCache cache;
    private int[] window = {};
    private int count, active = -1, anchor = -1;
    private int lastX, lastY;
    private boolean braking, multiTouch, waitingForSize;
    boolean editable;
    PageSpace space;
    Tool tool = Tool.READ;
    List<PageSpace.Box> selection = Collections.emptyList();

    MarkupView(ReaderActivity reader) {
        super(reader);
        this.reader = reader;
        scroller = new OverScroller(reader);
        setClickable(true);
        setBackgroundColor(0xffe1e8f4);
        pinch = new ScaleGestureDetector(getContext(), new ScaleGestureDetector.SimpleOnScaleGestureListener() {
            @Override public boolean onScale(ScaleGestureDetector d) {
                if (strip != null) {
                    strip.zoomAt(strip.zoom * d.getScaleFactor(), d.getFocusX(), d.getFocusY());
                    moved();
                }
                return true;
            }
        });
        gestures = new GestureDetector(getContext(), new GestureDetector.SimpleOnGestureListener() {
            @Override public boolean onDown(MotionEvent e) { return true; }

            @Override public void onLongPress(MotionEvent e) {
                if (!braking && !multiTouch && tool == Tool.READ && beginSelection(e)) {
                    performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
                }
            }

            @Override public boolean onSingleTapConfirmed(MotionEvent e) {
                if (braking || multiTouch || tool != Tool.READ || strip == null) return true;
                int index = strip.hit(e.getX(), e.getY());
                PdfPageCache.Entry entry = cache.get(index);
                if (entry == null || entry.space == null) return performClick();
                RectF rect = rectFor(index);
                for (Overlay mark : overlays(index, entry.space)) {
                    if (!mark.message.isEmpty() && bounds(mark.box, entry.space, rect).contains(e.getX(), e.getY())) {
                        reader.showComment(mark.message);
                        return true;
                    }
                }
                return performClick();
            }

            @Override public boolean onDoubleTap(MotionEvent e) {
                if (braking || strip == null) return true;
                if (strip.zoom > 1.01f) {
                    int hit = strip.hit(e.getX(), e.getY());
                    int index = hit < 0 ? strip.current : hit;
                    strip.zoomAt(1, e.getX(), e.getY());
                    strip.jump(index);
                } else strip.zoomAt(Math.max(2.4f, strip.widthZoom()), e.getX(), e.getY());
                moved();
                return true;
            }

            @Override public boolean onScroll(MotionEvent a, MotionEvent b, float dx, float dy) {
                if (strip != null && !multiTouch && !pinch.isInProgress()) {
                    strip.move(-dx, -dy);
                    moved();
                }
                return true;
            }

            @Override public boolean onFling(MotionEvent a, MotionEvent b, float vx, float vy) {
                if (strip == null || multiTouch || pinch.isInProgress() || a == null) return false;
                boolean fits = strip.width(strip.current) <= getWidth() + 1;
                float dx = b.getX() - a.getX(), dy = b.getY() - a.getY();
                if (fits && Math.abs(vx) > Math.abs(vy) && Math.abs(dx) > Math.abs(dy)
                        && Math.abs(dx) >= reader.dp(50)) {
                    reader.turn(vx < 0 ? 1 : -1);
                    return true;
                }
                // The scroller supplies deltas. PageStrip owns the document bounds,
                // even while more accurate page sizes arrive during the glide.
                lastX = lastY = 0;
                scroller.fling(0, 0, fits ? 0 : Math.round(vx), Math.round(vy),
                        -1000000, 1000000, -1000000, 1000000);
                postInvalidateOnAnimation();
                return true;
            }
        });
    }

    void stop() { scroller.forceFinished(true); }

    @Override public void computeScroll() {
        if (strip == null || !scroller.computeScrollOffset()) return;
        int x = scroller.getCurrX(), y = scroller.getCurrY();
        int center = strip.current;
        float oldTop = strip.top(center), oldLeft = strip.left(center);
        strip.move(x - lastX, y - lastY);
        if (strip.current == center && strip.top(center) == oldTop && strip.left(center) == oldLeft
                && (x != lastX || y != lastY)) {
            stop();
            return;
        }
        lastX = x;
        lastY = y;
        moved();
        if (!scroller.isFinished()) postInvalidateOnAnimation();
    }

    @Override protected void onSizeChanged(int w, int h, int oldWidth, int oldHeight) {
        if (strip != null && w > 0 && h > 0) {
            stop();
            strip.viewport(w, h);
        }
    }

    void open(PdfPageCache cache, int pages) {
        this.cache = cache;
        count = pages;
        strip = new PageStrip(pages, reader.dp(8));
        strip.viewport(getWidth(), getHeight());
    }

    void jump(int index) {
        stop();
        anchor = -1;
        tool = Tool.READ;
        selection = Collections.emptyList();
        strip.jump(index);
        waitingForSize = true;
        requestPages();
        cacheChanged();
        activate(index);
    }

    private void moved() {
        waitingForSize = false;
        if (window[0] != strip.current) requestPages();
        if (active != strip.current) activate(strip.current);
        invalidate();
    }

    private void requestPages() {
        int center = strip.current;
        int direction = window.length == 0 || center >= window[0] ? 1 : -1;
        int first = Math.max(0, center - 2), last = Math.min(count - 1, center + 2);
        window = new int[last - first + 1];
        window[0] = center;
        int n = 1;
        for (int step = 1; step <= 2; step++) {
            int delta = direction * step;
            if (center + delta >= first && center + delta <= last) window[n++] = center + delta;
            if (center - delta >= first && center - delta <= last) window[n++] = center - delta;
        }
        cache.request(window);
    }

    void cacheChanged() {
        for (int index : window) {
            PdfPageCache.Entry entry = cache.get(index);
            if (entry.bitmap != null) {
                strip.size(index, entry.bitmap.getWidth(), entry.bitmap.getHeight());
                if (waitingForSize && index == window[0]) {
                    strip.jump(index);
                    waitingForSize = false;
                }
            }
        }
        if (strip.current != window[0]) moved();
        PdfPageCache.Entry entry = cache.get(active);
        if (entry != null && (space != entry.space || entry.renderFailed || entry.textFailed)) activate(active);
        invalidate();
    }

    private void activate(int index) {
        if (active != index) selection = Collections.emptyList();
        active = index;
        reader.visiblePage(index, cache.get(index));
    }

    private final RectF drawing = new RectF();

    private RectF rectFor(int i) {
        float x = strip.left(i), y = strip.top(i);
        drawing.set(x, y, x + strip.width(i), y + strip.height(i));
        return drawing;
    }

    private boolean targetPage(MotionEvent e) {
        if (strip == null) return false;
        int index = strip.hit(e.getX(), e.getY());
        if (index == -1) return false;
        PdfPageCache.Entry entry = cache.get(index);
        if (entry == null || entry.space == null || entry.readOnly) return false;
        if (active != index) activate(index);
        target.set(rectFor(index));
        return editable;
    }

    void reset(Tool next) {
        stop();
        anchor = -1;
        tool = next;
        selection = Collections.emptyList();
        if (next == Tool.READ && strip != null && active != strip.current) activate(strip.current);
        reader.updateTools();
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
        if (!targetPage(e)) return false;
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
        if (action == MotionEvent.ACTION_DOWN) {
            braking = !scroller.isFinished();
            multiTouch = false;
            stop();
        } else if (action == MotionEvent.ACTION_POINTER_DOWN) {
            multiTouch = true;
            stop();
        } else if (action == MotionEvent.ACTION_CANCEL) {
            anchor = -1;
            stop();
        }
        if (editable && tool != Tool.READ) {
            if (action == MotionEvent.ACTION_POINTER_DOWN) {
                reset(Tool.READ);
                return true;
            }
            if (tool == Tool.COMMENT) {
                if (action == MotionEvent.ACTION_UP && targetPage(event)) {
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

    void showMarks(List<JSONObject> notes) {
        this.notes = notes;
        marks.clear();
        invalidate();
    }

    private List<Overlay> overlays(int page, PageSpace space) {
        List<Overlay> result = marks.get(page);
        if (result != null) return result;
        result = new ArrayList<>();
        marks.put(page, result);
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
                if (box != null) result.add(new Overlay(box, pin, color, note.optString("text")));
            }
        }
        return result;
    }

    private static int channel(JSONArray rgb, int index, int fallback) {
        if (rgb == null) return fallback;
        return Math.max(0, Math.min(255, (int) Math.round(255 * rgb.optDouble(index, fallback / 255.0))));
    }

    private RectF bounds(PageSpace.Box box, PageSpace space, RectF target) {
        screen.set(target.left + target.width() * space.u(box.left, box.top),
                target.top + target.height() * space.v(box.left, box.top),
                target.left + target.width() * space.u(box.right, box.bottom),
                target.top + target.height() * space.v(box.right, box.bottom));
        screen.sort();
        return screen;
    }

    @Override protected void onDraw(Canvas canvas) {
        if (strip == null || getWidth() == 0 || getHeight() == 0) return;
        for (int i : window) {
            RectF rect = rectFor(i);
            if (rect.bottom <= 0 || rect.top >= getHeight()) continue;
            PdfPageCache.Entry entry = cache.get(i);
            paint.setColor(Color.WHITE);
            if (entry.bitmap == null) {
                canvas.drawRect(rect, paint);
                paint.setColor(0xff42567b);
                paint.setTextSize(reader.dp(14));
                String label = (entry.renderFailed ? "Cannot display page " : "Loading page ") + (i + 1);
                canvas.drawText(label, (getWidth() - paint.measureText(label)) / 2,
                        (Math.max(0, rect.top) + Math.min(getHeight(), rect.bottom)) / 2, paint);
            } else {
                canvas.drawBitmap(entry.bitmap, null, rect, paint);
                if (entry.space != null) drawMarks(canvas, i, entry.space, rect);
            }
        }
    }

    private void drawMarks(Canvas canvas, int index, PageSpace space, RectF rect) {
        for (Overlay overlay : overlays(index, space)) {
            RectF box = bounds(overlay.box, space, rect);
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
        if (index == active) {
            for (PageSpace.Box line : selection) canvas.drawRect(bounds(line, space, rect), paint);
        }
    }
}

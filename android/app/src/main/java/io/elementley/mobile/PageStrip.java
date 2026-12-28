package io.elementley.mobile;

/**
 * Coordinates in screen pixels, anchored to the page under the viewport center.
 * A long document needs no absolute scroll offset. Measuring earlier pages never
 * moves the current one and a fling keeps its remaining distance across a seam.
 */
final class PageStrip {
    private final int[] widths, heights;
    private final int gap;
    private int viewWidth = 1, viewHeight = 1;
    private float y, pan;
    private boolean fitWidth, wholePage;
    int current;
    float zoom = 1;

    PageStrip(int count, int gap) {
        widths = new int[count];
        heights = new int[count];
        this.gap = gap;
    }

    void viewport(int width, int height) {
        viewWidth = Math.max(1, width);
        viewHeight = Math.max(1, height);
        jump(current);
    }

    void size(int index, int width, int height) {
        if (widths[index] != 0) return;
        float oldHeight = height(index);
        widths[index] = width;
        heights[index] = height;
        if (index == current) {
            if (fitWidth) zoom = widthZoom();
            // The very top stays put when a loading placeholder is replaced.
            y *= height(index) / oldHeight;
            move(0, 0);
        }
    }

    private float aspect(int i) {
        return widths[i] == 0 ? 4f / 3 : heights[i] / (float) widths[i];
    }

    float widthZoom() {
        return ReadingScale.widthZoom(viewWidth, viewHeight,
                widths[current] == 0 ? 3 : widths[current],
                heights[current] == 0 ? 4 : heights[current]);
    }

    float width(int i) {
        float fit = Math.min(viewWidth, viewHeight / aspect(i));
        return fitWidth ? Math.min(viewWidth, 5 * fit) : fit * zoom;
    }

    float height(int i) { return width(i) * aspect(i); }

    float left(int i) {
        float margin = (viewWidth - width(i)) / 2;
        return margin + (margin < 0 ? Math.max(margin, Math.min(-margin, pan)) : 0);
    }

    float top(int i) {
        float result = y;
        for (int p = current; p < i; ++p) result += height(p) + gap;
        for (int p = current; p > i; --p) result -= height(p - 1) + gap;
        return result;
    }

    int hit(float x, float screenY) {
        int p = current;
        while (p > 0 && screenY < top(p)) --p;
        while (p + 1 < widths.length && screenY >= top(p) + height(p)) ++p;
        return x >= left(p) && x < left(p) + width(p)
                && screenY >= top(p) && screenY < top(p) + height(p) ? p : -1;
    }

    void jump(int index) {
        current = index;
        fitWidth = viewWidth > viewHeight && !wholePage;
        zoom = fitWidth ? widthZoom() : 1;
        pan = 0;
        y = Math.max(0, (viewHeight - height(index)) / 2);
    }

    void zoomAt(float value, float x, float focusY) {
        float updated = Math.max(1, Math.min(5, value));
        int page = hit(x, focusY);
        if (page < 0) page = current;
        float u = (x - left(page)) / width(page);
        float v = (focusY - top(page)) / height(page);
        zoom = updated;
        fitWidth = false;
        wholePage = zoom == 1;
        // Anchor the touched page even if the pinch starts across the gap.
        // The gap has a fixed screen size and must not scale with the paper.
        pan = x - (viewWidth - width(page)) / 2 - u * width(page);
        y += focusY - top(page) - v * height(page);
        move(0, 0);
    }

    void move(float dx, float dy) {
        y += dy;
        float center = viewHeight / 2f;
        while (current + 1 < widths.length && y + height(current) + gap / 2f < center) {
            y += height(current) + gap;
            current++;
        }
        while (current > 0 && y - gap / 2f > center) {
            current--;
            y -= height(current) + gap;
        }
        float h = height(current);
        if (current == 0) y = Math.min(y, Math.max(0, (viewHeight - h) / 2));
        if (current == widths.length - 1) y = Math.max(y, Math.min(viewHeight - h, (viewHeight - h) / 2));
        if (fitWidth) zoom = widthZoom();
        float limit = Math.max(0, (width(current) - viewWidth) / 2);
        pan = Math.max(-limit, Math.min(limit, pan + dx));
    }
}

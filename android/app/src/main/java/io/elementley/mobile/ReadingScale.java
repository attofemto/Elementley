package io.elementley.mobile;

/** Zoom multiplier relative to the whole page, with the same cap as pinch-to-zoom. */
final class ReadingScale {
    private ReadingScale() {}

    static float widthZoom(int viewWidth, int viewHeight, int imageWidth, int imageHeight) {
        float ratio = (viewWidth / (float) viewHeight) / (imageWidth / (float) imageHeight);
        return Math.max(1f, Math.min(5f, ratio));
    }
}

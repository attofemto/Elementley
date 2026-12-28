package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;

/** PDF points are absolute and bottom-up. The displayed crop is top-down and may be rotated. */
final class PageSpace {
    final float left, bottom, width, height;
    final int rotation;
    final List<Box> words = new ArrayList<>();

    PageSpace(float left, float bottom, float width, float height, int rotation) {
        this.left = left;
        this.bottom = bottom;
        this.width = width;
        this.height = height;
        this.rotation = rotation;
    }

    // Map to fractions of the rendered bitmap, independent of bitmap resolution and zoom.
    float u(float x, float y) {
        return switch (rotation) {
            case 90 -> (y - bottom) / height;
            case 180 -> 1 - (x - left) / width;
            case 270 -> 1 - (y - bottom) / height;
            default -> (x - left) / width;
        };
    }

    float v(float x, float y) {
        return switch (rotation) {
            case 90 -> (x - left) / width;
            case 180 -> (y - bottom) / height;
            case 270 -> 1 - (x - left) / width;
            default -> 1 - (y - bottom) / height;
        };
    }

    float x(float u, float v) {
        return left + width * switch (rotation) {
            case 90 -> v;
            case 180 -> 1 - u;
            case 270 -> 1 - v;
            default -> u;
        };
    }

    float y(float u, float v) {
        return bottom + height * switch (rotation) {
            case 90 -> u;
            case 180 -> v;
            case 270 -> 1 - u;
            default -> 1 - v;
        };
    }

    static final class Box {
        final float left, bottom, right, top;

        Box(float left, float bottom, float right, float top) {
            this.left = left;
            this.bottom = bottom;
            this.right = right;
            this.top = top;
        }

        Box union(Box b) {
            return new Box(Math.min(left, b.left), Math.min(bottom, b.bottom),
                    Math.max(right, b.right), Math.max(top, b.top));
        }

        boolean adjacent(Box b) {
            float line = Math.min(top - bottom, b.top - b.bottom);
            return Math.abs(bottom - b.bottom) < line * .38f
                    && Math.max(left - b.right, b.left - right) < line;
        }
    }

    Box clip(Box b) {
        Box result = new Box(Math.max(b.left, left), Math.max(b.bottom, bottom),
                Math.min(b.right, left + width), Math.min(b.top, bottom + height));
        return result.left < result.right && result.bottom < result.top ? result : null;
    }

    int nearest(float x, float y, float tolerance) {
        double best = tolerance;
        int choice = -1;
        for (int i = 0; i < words.size(); i++) {
            Box box = words.get(i);
            float dx = Math.max(0, Math.max(box.left - x, x - box.right));
            float dy = Math.max(0, Math.max(box.bottom - y, y - box.top));
            double distance = Math.hypot(dx, dy);
            if (distance < best) {
                best = distance;
                choice = i;
                if (distance == 0) break;
            }
        }
        return choice;
    }

    List<Box> selection(int anchor, int end) {
        List<Box> result = new ArrayList<>();
        for (int i = Math.min(anchor, end); i <= Math.max(anchor, end); i++) {
            Box word = words.get(i);
            int last = result.size() - 1;
            if (last >= 0 && result.get(last).adjacent(word)) {
                result.set(last, result.get(last).union(word));
            } else {
                result.add(word);
            }
        }
        return result;
    }

    JSONObject note(int page, float x, float y, String text) throws JSONException {
        Box box = clip(new Box(x - 9, y - 9, x + 9, y + 9));
        if (box == null) throw new JSONException("Comment outside the page");
        JSONArray rect = new JSONArray().put(box.left).put(box.bottom).put(box.right).put(box.top);
        return new JSONObject().put("page", page).put("type", "note").put("rect", rect).put("text", text);
    }

    static JSONObject highlight(int page, List<Box> lines, String text) throws JSONException {
        if (lines.isEmpty() || lines.size() > 2000) throw new JSONException("Invalid selection");
        JSONArray quads = new JSONArray();
        for (Box b : lines) {
            quads.put(b.left).put(b.top).put(b.right).put(b.top)
                    .put(b.left).put(b.bottom).put(b.right).put(b.bottom);
        }
        return new JSONObject().put("page", page).put("type", "highlight").put("quads", quads).put("text", text);
    }
}

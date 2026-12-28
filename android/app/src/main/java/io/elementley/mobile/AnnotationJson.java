package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.Iterator;
import java.util.Set;
import java.util.TreeSet;

import static java.nio.charset.StandardCharsets.UTF_8;

/** The desktop hashes sorted, compact, UTF-8 JSON. Android's JSONObject.toString escapes '/' and
 * formats floating-point values differently, so use the restricted annotation record vocabulary. */
final class AnnotationJson {
    static JSONObject normalize(JSONObject mark, String attachment, String digest) throws JSONException {
        String kind = mark.getString("type");
        Object page = mark.get("page");
        if (!(page instanceof Integer || page instanceof Long) || ((Number) page).longValue() < 0
                || ((Number) page).longValue() > Integer.MAX_VALUE) throw new JSONException("Invalid page");
        String text = mark.optString("text", "");
        if (text.codePointCount(0, text.length()) > 15000) throw new JSONException("Comment too long");
        JSONArray rect;
        JSONArray quads = new JSONArray();
        if (kind.equals("highlight")) {
            quads = numbers(mark.getJSONArray("quads"), 8, 16000);
            double left = quads.getDouble(0), right = left, bottom = quads.getDouble(1), top = bottom;
            for (int i = 2; i < quads.length(); i += 2) {
                double x = quads.getDouble(i), y = quads.getDouble(i + 1);
                left = Math.min(left, x);
                right = Math.max(right, x);
                bottom = Math.min(bottom, y);
                top = Math.max(top, y);
            }
            rect = new JSONArray().put(left).put(bottom).put(right).put(top);
        } else if (kind.equals("note")) {
            rect = numbers(mark.getJSONArray("rect"), 4, 4);
        } else {
            throw new JSONException("Invalid annotation type");
        }
        if (rect.getDouble(0) >= rect.getDouble(2) || rect.getDouble(1) >= rect.getDouble(3)) {
            throw new JSONException("Empty annotation");
        }
        JSONArray color = mark.has("color") ? numbers(mark.getJSONArray("color"), 3, 3)
                : new JSONArray().put(1).put(0.85).put(0.2);
        for (int i = 0; i < 3; i++) {
            if (color.getDouble(i) < 0 || color.getDouble(i) > 1) throw new JSONException("Invalid color");
        }
        return new JSONObject().put("attachment", attachment).put("base", digest).put("page", page)
                .put("type", kind).put("text", text).put("rect", rect).put("quads", quads).put("color", color);
    }

    private static JSONArray numbers(JSONArray values, int multiple, int maximum) throws JSONException {
        if (values.length() == 0 || values.length() > maximum || values.length() % multiple != 0) {
            throw new JSONException("Invalid geometry");
        }
        JSONArray normalized = new JSONArray();
        for (int i = 0; i < values.length(); i++) {
            if (!(values.get(i) instanceof Number)) throw new JSONException("Invalid coordinate");
            double number = values.getDouble(i);
            if (!Double.isFinite(number) || Math.abs(number) > 1e8) throw new JSONException("Invalid coordinate");
            // Thousandths of a PDF point round-trip as ordinary decimal JSON in Java and Python.
            normalized.put(BigDecimal.valueOf(number).setScale(3, RoundingMode.HALF_UP).doubleValue());
        }
        return normalized;
    }

    static byte[] encode(JSONObject record) throws JSONException {
        StringBuilder json = new StringBuilder();
        append(json, record);
        return json.toString().getBytes(UTF_8);
    }

    private static void append(StringBuilder out, Object value) throws JSONException {
        if (value instanceof JSONObject object) {
            Set<String> keys = new TreeSet<>();
            for (Iterator<String> it = object.keys(); it.hasNext();) keys.add(it.next());
            out.append('{');
            boolean comma = false;
            for (String key : keys) {
                if (comma) out.append(',');
                quote(out, key);
                out.append(':');
                append(out, object.get(key));
                comma = true;
            }
            out.append('}');
        } else if (value instanceof JSONArray array) {
            out.append('[');
            for (int i = 0; i < array.length(); i++) {
                if (i > 0) out.append(',');
                append(out, array.get(i));
            }
            out.append(']');
        } else if (value instanceof String text) {
            quote(out, text);
        } else if (value instanceof Number) {
            out.append(new BigDecimal(value.toString()).stripTrailingZeros().toPlainString());
        } else {
            throw new JSONException("Unsupported annotation value");
        }
    }

    private static void quote(StringBuilder out, String text) throws JSONException {
        out.append('"');
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            switch (c) {
                case '"': out.append("\\\""); break;
                case '\\': out.append("\\\\"); break;
                case '\n': out.append("\\n"); break;
                case '\r': out.append("\\r"); break;
                case '\t': out.append("\\t"); break;
                case '\b': out.append("\\b"); break;
                case '\f': out.append("\\f"); break;
                default:
                    if (c < 32) {
                        out.append("\\u00").append(Character.forDigit(c >> 4, 16))
                                .append(Character.forDigit(c & 15, 16));
                    } else if (Character.isSurrogate(c)) {
                        if (i + 1 >= text.length() || !Character.isSurrogatePair(c, text.charAt(i + 1))) {
                            throw new JSONException("Invalid Unicode comment");
                        }
                        out.append(c).append(text.charAt(++i));
                    } else out.append(c);
            }
        }
        out.append('"');
    }
}

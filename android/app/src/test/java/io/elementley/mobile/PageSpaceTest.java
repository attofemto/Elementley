package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;

import static org.junit.Assert.*;

public class PageSpaceTest {
    @Test public void rotatedCropMapsPdfPointsToBitmapAndBack() {
        // Point (100, 440) is a quarter across and three quarters up the visible page.
        float[][] expected = {{.25f, .25f}, {.75f, .25f}, {.75f, .75f}, {.25f, .75f}};
        for (int i = 0; i < expected.length; i++) {
            PageSpace page = new PageSpace(20, -10, 320, 600, i * 90);
            float u = page.u(100, 440), v = page.v(100, 440);
            assertEquals(expected[i][0], u, .0001f);
            assertEquals(expected[i][1], v, .0001f);
            assertEquals(100, page.x(u, v), .001f);
            assertEquals(440, page.y(u, v), .001f);
        }
    }

    @Test public void backwardSelectionUsesOneQuadPerLineAndPreservesGapsBetweenColumns() throws JSONException {
        PageSpace page = new PageSpace(20, 40, 320, 600, 0);
        page.words.add(new PageSpace.Box(22, 400, 50, 412));
        page.words.add(new PageSpace.Box(54, 400, 102, 412));
        page.words.add(new PageSpace.Box(22, 385, 60, 397));
        page.words.add(new PageSpace.Box(180, 385, 215, 397));
        assertEquals(1, page.nearest(56, 410, 2));
        assertEquals(-1, page.nearest(144, 410, 5));
        assertEquals(3, page.selection(0, 3).size());
        JSONObject mark = PageSpace.highlight(4, page.selection(2, 0), "Check this passage");
        JSONArray points = mark.getJSONArray("quads");
        assertEquals(16, points.length());
        assertEquals(22, points.getInt(0));
        assertEquals(412, points.getInt(1));
        assertEquals(102, points.getInt(2));
        assertEquals(397, points.getInt(9));
        assertEquals(4, mark.getInt("page"));
        assertEquals("Check this passage", mark.getString("text"));
    }

    @Test public void stickyNoteStaysInsideVisiblePageEvenWithoutText() throws JSONException {
        PageSpace page = new PageSpace(20, 40, 320, 600, 90);
        assertEquals(-1, page.nearest(30, 45, 50));
        JSONArray rect = page.note(0, 20, 640, "Margin").getJSONArray("rect");
        assertEquals(20, rect.getInt(0));
        assertEquals(631, rect.getInt(1));
        assertEquals(29, rect.getInt(2));
        assertEquals(640, rect.getInt(3));
        assertThrows(JSONException.class, () -> page.note(0, -30, -40, "Outside"));
    }
}

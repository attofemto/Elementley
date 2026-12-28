package io.elementley.mobile;

import org.junit.Test;
import static org.junit.Assert.assertEquals;

public class PageStripTest {
    private static PageStrip landscape() {
        PageStrip strip = new PageStrip(4, 20);
        for (int i = 0; i < 4; i++) strip.size(i, 450, 600);
        strip.viewport(900, 600);
        strip.jump(0);
        return strip;
    }

    @Test public void crossingTheSeamCarriesTheEntireDragInEitherDirection() {
        PageStrip strip = landscape();
        assertEquals(900, strip.width(0), .01f);
        assertEquals(1200, strip.height(0), .01f);
        strip.move(0, -880);
        assertEquals(0, strip.current);
        assertEquals(340, strip.top(1), .01f);
        assertEquals(0, strip.hit(450, 310));
        assertEquals(-1, strip.hit(450, 330));
        assertEquals(1, strip.hit(450, 350));

        strip.move(0, -100);
        assertEquals(1, strip.current);
        assertEquals(240, strip.top(1), .01f);
        assertEquals(0, strip.hit(450, 210));
        strip.move(0, 100);
        assertEquals(0, strip.current);
        assertEquals(-880, strip.top(0), .01f);
    }

    @Test public void aSingleFlingStepCanCrossPagesOfDifferentHeights() {
        PageStrip strip = new PageStrip(3, 20);
        strip.size(0, 600, 800);
        strip.size(1, 600, 600);
        strip.size(2, 600, 900);
        strip.viewport(600, 1000);
        strip.jump(0);
        assertEquals(100, strip.top(0), .01f);
        strip.move(0, -1280);
        assertEquals(2, strip.current);
        assertEquals(260, strip.top(2), .01f);
        strip.move(0, 820);
        assertEquals(1, strip.current);
        assertEquals(460, strip.top(1), .01f);
        strip.move(0, 460);
        assertEquals(0, strip.current);
        assertEquals(100, strip.top(0), .01f);
    }

    @Test public void measuringAnEarlierPageDoesNotShiftThePageBeingRead() {
        PageStrip strip = new PageStrip(3, 20);
        strip.size(1, 450, 600);
        strip.viewport(900, 600);
        strip.jump(1);
        strip.move(0, -250);
        strip.size(0, 900, 400);
        assertEquals(1, strip.current);
        assertEquals(-250, strip.top(1), .01f);
        assertEquals(-670, strip.top(0), .01f);
        assertEquals(1, strip.hit(450, 300));
    }

    @Test public void pinchOnNextPageKeepsItsTextUnderTheFingersAcrossFixedGap() {
        PageStrip strip = landscape();
        strip.move(0, -880);
        float v = (450 - strip.top(1)) / strip.height(1);
        strip.zoomAt(3, 450, 450);
        assertEquals(450, strip.top(1) + v * strip.height(1), .01f);
        assertEquals(20, strip.top(1) - strip.top(0) - strip.height(0), .01f);
    }

    @Test public void aLongThrowStopsAtTheDocumentEndsAndReversesImmediately() {
        PageStrip strip = landscape();
        strip.move(0, -50000);
        assertEquals(3, strip.current);
        assertEquals(600, strip.top(3) + strip.height(3), .01f);
        strip.move(0, 15);
        assertEquals(-585, strip.top(3), .01f);
        strip.move(0, 50000);
        assertEquals(0, strip.current);
        assertEquals(0, strip.top(0), .01f);
        strip.move(0, -10);
        assertEquals(-10, strip.top(0), .01f);
    }

    @Test public void pinchKeepsTheSamePdfPointUnderTheFingersAndRespectsZoomLimits() {
        PageStrip strip = landscape();
        strip.move(0, -100);
        float u = (300 - strip.left(0)) / strip.width(0);
        float v = (200 - strip.top(0)) / strip.height(0);
        strip.zoomAt(3, 300, 200);
        assertEquals(3, strip.zoom, .001f);
        assertEquals(300, strip.left(0) + u * strip.width(0), .01f);
        assertEquals(200, strip.top(0) + v * strip.height(0), .01f);
        strip.zoomAt(99, 300, 200);
        assertEquals(5, strip.zoom, .001f);
        strip.zoomAt(.1f, 300, 200);
        assertEquals(1, strip.zoom, .001f);
        assertEquals(-1, strip.hit(10, 300));
    }
}

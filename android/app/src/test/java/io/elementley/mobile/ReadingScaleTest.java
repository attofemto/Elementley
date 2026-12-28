package io.elementley.mobile;

import org.junit.Test;
import static org.junit.Assert.assertEquals;

public class ReadingScaleTest {
    @Test public void portraitPaperFillsLandscapeWidth() {
        assertEquals(1280f / 540f, ReadingScale.widthZoom(1280, 720, 450, 600), .001f);
    }

    @Test public void alreadyWidePagesHaveNoExtraZoom() {
        assertEquals(1f, ReadingScale.widthZoom(1280, 720, 2400, 900), 0);
    }

    @Test public void narrowPagesRespectPinchLimit() {
        assertEquals(5f, ReadingScale.widthZoom(1920, 720, 300, 2400), 0);
    }
}

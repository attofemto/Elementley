package io.elementley.mobile;

import com.tom_roush.pdfbox.cos.COSName;
import com.tom_roush.pdfbox.pdmodel.PDDocument;
import com.tom_roush.pdfbox.pdmodel.PDPage;
import com.tom_roush.pdfbox.pdmodel.common.PDRectangle;
import com.tom_roush.pdfbox.text.PDFTextStripper;
import com.tom_roush.pdfbox.text.TextPosition;

import java.io.Closeable;
import java.io.File;
import java.io.IOException;
import java.util.List;

/** Uses the page text layer for hit testing; PdfRenderer still draws the original PDF. */
final class PdfText implements Closeable {
    private final PDDocument document;
    final boolean readOnly;

    PdfText(File pdf) throws IOException {
        document = PDDocument.load(pdf);
        try {
            readOnly = document.isEncrypted() || !document.getSignatureDictionaries().isEmpty()
                    || document.getDocumentCatalog().getCOSObject().containsKey(COSName.getPDFName("Perms"));
        } catch (IOException | RuntimeException e) {
            document.close();
            throw e;
        }
    }

    PageSpace page(int number) {
        PDPage page = document.getPage(number);
        PDRectangle crop = page.getCropBox();
        PageSpace space = new PageSpace(crop.getLowerLeftX(), crop.getLowerLeftY(),
                crop.getWidth(), crop.getHeight(), page.getRotation());
        if (!readOnly) {
            try {
                Words words = new Words(space);
                words.setStartPage(number + 1);
                words.setEndPage(number + 1);
                words.getText(document);
            } catch (IOException | RuntimeException unreadableText) {
                // A scan or a broken font still has valid page coordinates for a sticky note.
                space.words.clear();
            }
        }
        return space;
    }

    @Override public void close() throws IOException {
        document.close();
    }

    private static final class Words extends PDFTextStripper {
        final PageSpace space;

        Words(PageSpace space) throws IOException {
            this.space = space;
        }

        @Override protected void writeString(String text, List<TextPosition> glyphs) {
            PageSpace.Box word = null;
            for (TextPosition glyph : glyphs) {
                if (glyph.getUnicode().trim().isEmpty()) {
                    if (word != null) space.words.add(word);
                    word = null;
                    continue;
                }
                // PDFBox supplies crop-relative baseline endpoints. Extrude along the
                // perpendicular so rotated runs retain their original PDF coordinates.
                float x = glyph.getTextMatrix().getTranslateX() + space.left;
                float y = glyph.getTextMatrix().getTranslateY() + space.bottom;
                float endX = glyph.getEndX() + space.left, endY = glyph.getEndY() + space.bottom;
                float length = (float) Math.hypot(endX - x, endY - y);
                if (length <= 0) continue;
                float height = Math.max(glyph.getHeightDir() * 1.55f, glyph.getYScale() * .92f);
                float riseX = (y - endY) * height / length, riseY = (endX - x) * height / length;
                float x1 = x - riseX * .2f, y1 = y - riseY * .2f;
                float x2 = endX + riseX * .8f, y2 = endY + riseY * .8f;
                PageSpace.Box box = space.clip(new PageSpace.Box(Math.min(x1, x2), Math.min(y1, y2),
                        Math.max(x1, x2), Math.max(y1, y2)));
                if (box != null) word = word == null ? box : word.union(box);
            }
            if (word != null) space.words.add(word);
        }
    }
}

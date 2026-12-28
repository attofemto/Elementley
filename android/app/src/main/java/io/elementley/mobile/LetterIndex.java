package io.elementley.mobile;

import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.function.Function;
import java.util.regex.Pattern;

/** Alphabetical jump targets independent of the adapter's display order. */
final class LetterIndex {
    private static final Pattern LEADING = Pattern.compile("^[\\p{P}\\p{Z}\\s]+");

    static String key(String label) {
        String normalized = Catalog.normalize(label == null ? "" : label.trim());
        String value = LEADING.matcher(normalized).replaceFirst("");
        return !value.isEmpty() && Character.isLetter(value.codePointAt(0)) ? value : "#" + value;
    }

    static String initial(String key) {
        if (key.isEmpty()) return "#";
        int first = key.codePointAt(0);
        if (!Character.isLetter(first)) return "#";
        return new String(Character.toChars(Character.toUpperCase(first)));
    }

    private static final class Section {
        final String letter;
        final int firstRow;
        int index;

        Section(String letter, int firstRow) {
            this.letter = letter;
            this.firstRow = firstRow;
        }
    }

    private final Section[] sections, rows;

    LetterIndex(List<String> labels) {
        this(labels, LetterIndex::key);
    }

    <T> LetterIndex(List<T> labels, Function<T, String> sortKey) {
        Map<String, Section> byLetter = new TreeMap<>();
        rows = new Section[labels.size()];
        int row = 0;
        for (T label : labels) {
            String letter = initial(sortKey.apply(label));
            Section section = byLetter.get(letter);
            if (section == null) {
                section = new Section(letter, row);
                byLetter.put(letter, section);
            }
            // In a folder tree the same letter can recur in unrelated branches.
            rows[row++] = section;
        }
        sections = byLetter.values().toArray(new Section[0]);
        for (int i = 0; i < sections.length; i++) sections[i].index = i;
    }

    int size() { return sections.length; }
    String letter(int section) { return sections[section].letter; }
    int position(int section) { return sections[section].firstRow; }

    int sectionForPosition(int row) {
        return row < 0 || row >= rows.length ? -1 : rows[row].index;
    }

    int sectionAt(float fraction) {
        if (sections.length == 0) return -1;
        return Math.max(0, Math.min(sections.length - 1, (int) (fraction * sections.length)));
    }
}

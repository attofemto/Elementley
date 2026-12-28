package io.elementley.mobile;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/** An immutable snapshot so drawer counts and visible results use the same criteria. */
final class PaperFilter {
    enum Field { ALL, AUTHOR, TITLE, YEAR, PUBLICATION, DOI, TAG, CITATION_KEY }

    private static final class Clause {
        final Field field;
        final String[] terms;

        Clause(Field field, String normalized) {
            this.field = field;
            terms = normalized.split("\\s+");
        }

        boolean matches(String text) {
            for (String term : terms) if (!text.contains(term)) return false;
            return true;
        }
    }

    private final List<Clause> clauses = new ArrayList<>();

    PaperFilter(Map<Field, String> values) {
        for (Map.Entry<Field, String> entry : values.entrySet()) {
            String value = Catalog.normalize(entry.getValue()).trim();
            if (!value.isEmpty()) clauses.add(new Clause(entry.getKey(), value));
        }
    }

    boolean isEmpty() { return clauses.isEmpty(); }

    boolean matches(Catalog.Paper paper) {
        for (Clause clause : clauses) {
            if (!clause.matches(paper.filterText(clause.field))) return false;
        }
        return true;
    }

    boolean matches(OfflineShelf.Copy copy, Catalog.Paper linked) {
        for (Clause clause : clauses) {
            String value = copy.filterValue(clause.field, linked);
            if (!clause.matches(clause.field == Field.ALL ? value : Catalog.normalize(value))) return false;
        }
        return true;
    }
}

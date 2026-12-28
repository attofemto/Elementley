package io.elementley.mobile;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Search and favorites apply to the whole tree before a collection is selected. */
final class CollectionTree {
    private final Catalog catalog;
    private final boolean favoritesOnly;
    private final String[] terms;
    private final Set<String> parents = new HashSet<>();
    private Map<String, Integer> counts;

    CollectionTree(Catalog catalog, boolean favoritesOnly, String[] normalizedTerms) {
        this.catalog = catalog;
        this.favoritesOnly = favoritesOnly;
        terms = normalizedTerms.clone();
        for (Catalog.Folder folder : catalog.folders) parents.add(folder.parentId);
    }

    boolean matches(Catalog.Paper paper) {
        if (favoritesOnly && !paper.favorite) return false;
        for (String term : terms) if (!paper.searchText.contains(term)) return false;
        return true;
    }

    int count(String folderId) {
        // Avoid counting every folder on each search keystroke while the drawer is closed.
        if (counts == null) {
            counts = new HashMap<>();
            int total = 0;
            for (Catalog.Paper paper : catalog.papers) {
                if (!matches(paper)) continue;
                total++;
                // Catalog has already added each ancestor once, including shared parents.
                for (String id : paper.folderIds) counts.merge(id, 1, Integer::sum);
            }
            counts.put("", total);
        }
        return counts.getOrDefault(folderId, 0);
    }

    boolean hasChildren(String folderId) {
        return parents.contains(folderId);
    }

    List<Catalog.Folder> visible(Set<String> collapsed) {
        List<Catalog.Folder> result = new ArrayList<>();
        // Catalog order is depth-first, so each collapsed branch is a contiguous range.
        int hiddenFrom = Integer.MAX_VALUE;
        for (Catalog.Folder folder : catalog.folders) {
            if (folder.depth >= hiddenFrom) continue;
            result.add(folder);
            hiddenFrom = collapsed.contains(folder.id) ? folder.depth + 1 : Integer.MAX_VALUE;
        }
        return result;
    }
}

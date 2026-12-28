package io.elementley.mobile;

import android.app.AlertDialog;
import android.content.Context;
import android.content.Intent;
import android.graphics.drawable.ColorDrawable;
import android.os.Bundle;
import android.text.Editable;
import android.text.InputType;
import android.text.TextUtils;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.InputMethodManager;
import android.widget.BaseAdapter;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.CheckBox;
import android.widget.PopupMenu;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.WeakHashMap;
import java.util.Map;
import java.util.List;

import static android.view.ViewGroup.LayoutParams.MATCH_PARENT;
import static android.view.ViewGroup.LayoutParams.WRAP_CONTENT;

public final class MainActivity extends Screen {
    private static final String[] TABS = {"Library", "Favorites", "Offline"};
    private static final int[] ICONS = {R.drawable.ic_library, R.drawable.ic_star, R.drawable.ic_saved};
    private Library library;
    private LinearLayout root, body, banner;
    private TextView status, count, collection, action;
    private ProgressBar meter;
    private Catalog displayed;
    private EditText url, user, password, search;
    private ListView list;
    private final Papers papers = new Papers();
    private final ArrayList<TextView> tabs = new ArrayList<>();
    private boolean showingLibrary;
    private int tab;
    private String folder = "", query = "";
    private int position;
    private static final String[] SORTS = {"Title A–Z", "Author A–Z", "Newest first"};
    private final PaperShortcut shortcuts = new PaperShortcut();
    private CollectionDrawer drawer;
    private IndexedList indexed;
    private ImageView menu;
    private TextView sort;
    private int order;
    // Paper models are immutable. Reuse sort keys while typing, but let superseded
    // catalog batches and offline revisions be collected.
    private final Map<Object, String> orderKeys = new WeakHashMap<>();

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        shortcuts.receive(getIntent(), state);
        order = getPreferences(MODE_PRIVATE).getInt("sort", 0);
        if (state != null) {
            tab = state.getInt("tab");
            query = state.getString("query", "");
            folder = state.getString("folder", "");
            position = state.getInt("position");
        }
        library = (Library) getApplication();
        root = stack();
        body = stack();
        status = text("", 14, BLUE, false);
        status.setGravity(Gravity.CENTER);
        status.setPadding(dp(16), dp(10), dp(16), dp(10));
        banner = row();
        banner.addView(status, stretch());
        action = text("", 14, BLUE, true);
        action.setGravity(Gravity.CENTER);
        action.setMinHeight(dp(48));
        action.setPadding(dp(12), 0, dp(18), 0);
        action.setOnClickListener(v -> {
            if (library.loading()) library.pauseLoad();
            else library.refresh();
        });
        banner.addView(action);
        root.addView(banner);
        meter = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        root.addView(meter, MATCH_PARENT, dp(4));
        root.addView(body, fill());
        drawer = new CollectionDrawer(this, root, state, this::hideKeyboard, id -> {
            folder = id;
            filter();
            list.setSelection(0);
        });
        FrameLayout insets = new FrameLayout(this);
        insets.addView(drawer.layout, MATCH_PARENT, MATCH_PARENT);
        content(insets);
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        shortcuts.receive(intent, null);
    }

    @Override protected void onResume() {
        super.onResume();
        library.screen = this;
        render();
        library.resumeIfNeeded();
    }

    @Override protected void onPause() {
        root.setKeepScreenOn(false);
        library.screen = null;
        super.onPause();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        shortcuts.save(state);
        drawer.save(state);
        state.putInt("tab", tab);
        state.putString("query", query);
        state.putString("folder", folder);
        if (list != null) state.putInt("position", list.getFirstVisiblePosition());
    }

    void showProgress() {
        boolean busy = library.progress != null;
        boolean loading = library.loading();
        boolean showLoad = !busy && library.error == null && library.loadMessage != null;
        boolean failed = !busy && (library.error != null || !showLoad && library.syncError != null);
        String message = busy ? library.progress : library.error;
        if (message == null) message = showLoad ? library.loadMessage : library.annotationStatus();
        root.setKeepScreenOn(loading && (!library.connected || library.incomplete));
        banner.setVisibility(message.isEmpty() ? View.GONE : View.VISIBLE);
        action.setVisibility(showLoad && (loading || library.connected) ? View.VISIBLE : View.GONE);
        action.setText(loading ? "Pause" : "Resume");
        meter.setVisibility(loading ? View.VISIBLE : View.GONE);
        if (loading) {
            meter.setIndeterminate(library.total == 0);
            meter.setMax(Math.max(1, library.total));
            meter.setProgress(library.completed);
        }
        status.setText(message);
        status.setTextColor(failed ? ERROR : BLUE);
        banner.setBackgroundColor(failed ? 0xffffede9 : LIGHT);
        status.setOnClickListener(v -> {
            if (!busy && !showLoad) {
                if (library.error == null) library.requestUpload(true);
                library.error = null;
                showProgress();
            }
        });
    }

    void render() {
        showProgress();
        if (!library.ready) return;
        boolean hasLibrary = library.connected || !library.copies.isEmpty();
        if (body.getChildCount() == 0 || hasLibrary != showingLibrary) {
            body.removeAllViews();
            showingLibrary = hasLibrary;
            if (hasLibrary) browser();
            else signIn();
        }
        if (hasLibrary) {
            // Keep the same paper in view as batches are inserted above it.
            int first = list.getFirstVisiblePosition();
            View top = list.getChildAt(0);
            String anchor = displayed != library.catalog && first > 0 && first < papers.getCount()
                    && top != null && papers.getItem(first) instanceof Catalog.Paper p ? p.id : null;
            int offset = top == null ? 0 : top.getTop();
            filter();
            displayed = library.catalog;
            if (anchor != null) {
                for (int i = 0; i < papers.getCount(); i++) {
                    if (papers.getItem(i) instanceof Catalog.Paper p && p.id.equals(anchor)) {
                        list.setSelectionFromTop(i, offset);
                        break;
                    }
                }
            }
            if (position > 0) {
                list.setSelection(position);
                position = 0;
            }
        }
        if (library.reader != null) {
            startActivity(library.reader);
            library.reader = null;
        } else shortcuts.consume(this, library, this::details);
    }

    private void signIn() {
        tab = 0;
        drawer.bind(null, "");
        folder = query = "";
        ScrollView scroll = new ScrollView(this);
        LinearLayout form = stack();
        form.setPadding(dp(22), dp(20), dp(22), dp(20));
        LinearLayout brand = row();
        ImageView mark = new ImageView(this);
        mark.setImageResource(R.drawable.elementley);
        brand.addView(mark, dp(36), dp(54));
        TextView name = text("Elementley", 27, INK, true);
        name.setPadding(dp(12), 0, 0, 0);
        brand.addView(name);
        form.addView(brand);
        gap(form, 18);
        form.addView(text("Connect your library", 22, INK, true));
        gap(form, 8);
        form.addView(text("Use the Nextcloud folder from Elementley on your PC. PDFs download when you open or save them.", 15, MUTED, false));
        gap(form, 18);
        url = field(form, "Share link or WebDAV folder", "https://", InputType.TYPE_TEXT_VARIATION_URI);
        user = field(form, "Username", "Leave blank for a share link", InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        password = field(form, "Password", "Share or app password", InputType.TYPE_TEXT_VARIATION_PASSWORD);
        gap(form, 8);
        form.addView(button("Connect to Nextcloud", true, () -> {
            hideKeyboard();
            library.connect(url.getText().toString().trim(), user.getText().toString().trim(),
                    password.getText().toString());
        }));
        gap(form, 14);
        form.addView(text("Your sign-in is encrypted on this device. Disconnect to clear it.", 13, MUTED, false));
        scroll.addView(form);
        body.addView(scroll);
    }

    private EditText field(LinearLayout form, String label, String hint, int variation) {
        form.addView(text(label, 14, INK, true));
        gap(form, 6);
        EditText view = input(hint, InputType.TYPE_CLASS_TEXT | variation);
        view.setContentDescription(label);
        view.setSaveEnabled(false);
        form.addView(view);
        gap(form, 12);
        return view;
    }

    private void hideKeyboard() {
        InputMethodManager manager = (InputMethodManager) getSystemService(Context.INPUT_METHOD_SERVICE);
        manager.hideSoftInputFromWindow(root.getWindowToken(), 0);
    }

    private void browser() {
        tabs.clear();
        if (password != null) password.getText().clear();
        url = user = password = null;
        LinearLayout top = row();
        top.setPadding(dp(4), dp(6), dp(4), dp(4));
        menu = icon(R.drawable.ic_menu, "Open collections", this::openDrawer);
        top.addView(menu);
        ImageView mark = new ImageView(this);
        mark.setImageResource(R.drawable.elementley);
        top.addView(mark, dp(23), dp(36));
        TextView title = single("Elementley", 21, INK);
        title.setPadding(dp(10), 0, 0, 0);
        top.addView(title, stretch());
        top.addView(icon(R.drawable.ic_refresh, "Refresh library", () -> {
            if (library.connected) library.refresh();
            else connectionInfo();
        }));
        top.addView(icon(R.drawable.ic_more, "Library settings", this::connectionInfo));
        body.addView(top);
        LinearLayout find = row();
        style(find, 0xffeaf0fa, 15);
        find.addView(icon(R.drawable.ic_search, "", null));
        search = input("Title, author, DOI or tag", InputType.TYPE_CLASS_TEXT);
        search.setPadding(0, 0, 0, 0);
        search.setBackground(null);
        search.setText(query);
        find.addView(search, stretch());
        ImageView clear = icon(R.drawable.ic_clear, "Clear search", () -> search.setText(""));
        find.addView(clear);
        clear.setVisibility(query.isEmpty() ? View.GONE : View.VISIBLE);
        LinearLayout.LayoutParams margins = new LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT);
        margins.setMargins(dp(14), dp(8), dp(14), dp(4));
        body.addView(find, margins);
        LinearLayout filters = row();
        filters.setPadding(dp(14), 0, dp(8), 0);
        collection = single("", 14, BLUE);
        collection.setGravity(Gravity.CENTER_VERTICAL);
        collection.setMinHeight(dp(48));
        collection.setCompoundDrawablePadding(dp(6));
        collection.setOnClickListener(v -> openDrawer());
        filters.addView(collection, stretch());
        count = single("", 13, MUTED);
        count.setPadding(dp(4), 0, dp(5), 0);
        filters.addView(count);
        sort = single("", 14, BLUE);
        sort.setMinHeight(dp(48));
        sort.setGravity(Gravity.CENTER);
        sort.setPadding(dp(8), 0, dp(4), 0);
        sort.setOnClickListener(v -> chooseOrder());
        filters.addView(sort);
        body.addView(filters);
        indexed = new IndexedList(this);
        list = indexed.list;
        list.setDivider(new ColorDrawable(LINE));
        list.setDividerHeight(1);
        list.setBackgroundColor(PAPER);
        list.setAdapter(papers);
        list.setOnItemClickListener((parent, view, index, id) -> {
            hideKeyboard();
            Object item = papers.getItem(index);
            if (item instanceof Catalog.Paper paper) details(paper);
            else openCopy((OfflineShelf.Copy) item);
        });
        TextView empty = text("", 16, MUTED, false);
        empty.setPadding(dp(26), dp(12), dp(26), dp(12));
        empty.setGravity(Gravity.CENTER);
        list.setEmptyView(empty);
        indexed.addView(empty, MATCH_PARENT, MATCH_PARENT);
        body.addView(indexed, fill());
        search.addTextChangedListener(new TextWatcher() {
            public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            public void onTextChanged(CharSequence s, int start, int before, int count) {}
            public void afterTextChanged(Editable s) {
                query = s.toString();
                clear.setVisibility(query.isEmpty() ? View.GONE : View.VISIBLE);
                filter();
                list.setSelection(0);
            }
        });
        LinearLayout nav = row();
        nav.setPadding(dp(8), dp(7), dp(8), dp(7));
        tabs.clear();
        for (int i = 0; i < TABS.length; i++) {
            int destination = i;
            TextView target = text(TABS[i], 13, INK, true);
            target.setCompoundDrawablesWithIntrinsicBounds(0, ICONS[i], 0, 0);
            target.setGravity(Gravity.CENTER);
            target.setPadding(0, dp(7), 0, dp(6));
            target.setOnClickListener(v -> {
                hideKeyboard();
                tab = destination;
                folder = "";
                search.setText("");
                list.setSelection(0);
            });
            nav.addView(target, stretch());
            tabs.add(target);
        }
        body.addView(nav);
    }

    private void connectionInfo() {
        LinearLayout form = stack();
        form.setPadding(dp(20), dp(14), dp(20), dp(8));
        CheckBox confirm = new CheckBox(this);
        confirm.setText(R.string.ask_for_wifi);
        confirm.setTextColor(INK);
        confirm.setTextSize(16);
        confirm.setMinHeight(dp(52));
        confirm.setChecked(library.askBeforeDownload());
        confirm.setOnCheckedChangeListener((button, checked) -> library.setAskBeforeDownload(checked));
        form.addView(confirm);
        gap(form, 6);
        form.addView(text("Applies to Open PDF and offline downloads. Saved PDFs open without asking.", 14, MUTED, false));
        gap(form, 20);
        form.addView(text("Nextcloud", 16, INK, true));
        int size = library.copies.size();
        paragraph(form, getResources().getQuantityString(R.plurals.pdfs, size, size) + " saved on this device");
        ScrollView scroll = new ScrollView(this);
        scroll.addView(form);
        AlertDialog settings = new AlertDialog.Builder(this).setTitle("Settings").setView(scroll)
                .setPositiveButton("Done", null).create();
        gap(form, 14);
        form.addView(button("Sign in again", false, () -> {
            settings.dismiss();
            renewConnection();
        }));
        gap(form, 6);
        TextView disconnect = button("Disconnect", false, () -> {
            settings.dismiss();
            new AlertDialog.Builder(this).setTitle("Disconnect from Nextcloud?")
                    .setMessage("This removes your sign-in, library index and offline copies from this device. Your Nextcloud library stays intact.")
                    .setNegativeButton("Cancel", null)
                    .setPositiveButton("Disconnect", (d, w) -> library.disconnect()).show();
        });
        disconnect.setTextColor(ERROR);
        form.addView(disconnect);
        settings.show();
    }

    private void renewConnection() {
        LinearLayout form = stack();
        form.setPadding(dp(20), dp(12), dp(20), 0);
        EditText link = field(form, "Share link or WebDAV folder", "https://", InputType.TYPE_TEXT_VARIATION_URI);
        EditText account = field(form, "Username", "Leave blank for a share link", InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        EditText secret = field(form, "Password", "Share or app password", InputType.TYPE_TEXT_VARIATION_PASSWORD);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(form);
        new AlertDialog.Builder(this).setTitle("Reconnect this library").setView(scroll)
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Connect", (d, w) -> library.connect(link.getText().toString().trim(),
                        account.getText().toString().trim(), secret.getText().toString())).show();
    }

    private void openDrawer() {
        hideKeyboard();
        drawer.open();
    }

    private void chooseOrder() {
        PopupMenu options = new PopupMenu(this, sort);
        for (int i = 0; i < SORTS.length; i++) options.getMenu().add(0, i, i, orderLabel(i));
        options.setOnMenuItemClickListener(item -> {
            order = item.getItemId();
            orderKeys.clear();
            getPreferences(MODE_PRIVATE).edit().putInt("sort", order).apply();
            filter();
            list.setSelection(0);
            return true;
        });
        options.show();
    }

    private String orderLabel(int i) {
        return tab == 2 && i == 2 ? "Default" : SORTS[i];
    }

    private String label(Object item) {
        if (item instanceof Catalog.Paper p) return order == 1 ? p.authors : title(p.title);
        OfflineShelf.Copy copy = (OfflineShelf.Copy) item;
        return order == 1 ? copy.authors : title(copy.title);
    }

    private void indexPapers() {
        sort.setText(getString(R.string.sort_label, orderLabel(order)));
        sort.setContentDescription("Sort papers by " + orderLabel(order));
        if (order == 2) {
            indexed.letters(Collections.emptyList());
            return;
        }
        for (Object item : papers.items) orderKeys.computeIfAbsent(item, it -> LetterIndex.key(label(it)));
        papers.items.sort(Comparator.comparing(orderKeys::get));
        indexed.letters(new LetterIndex(papers.items, orderKeys::get));
    }

    private static boolean matches(String[] terms, String value) {
        for (String term : terms) if (!value.contains(term)) return false;
        return true;
    }

    private void filter() {
        for (int i = 0; i < tabs.size(); i++) {
            style(tabs.get(i), tab == i ? LIGHT : 0x00000000, 16);
            tabs.get(i).setTextColor(tab == i ? BLUE : MUTED);
        }
        menu.setVisibility(tab == 2 ? View.GONE : View.VISIBLE);
        collection.setVisibility(tab == 2 ? View.INVISIBLE : View.VISIBLE);
        Catalog.Folder selected = null;
        for (Catalog.Folder item : library.catalog.folders) {
            if (folder.equals(item.id)) {
                selected = item;
                break;
            }
        }
        if (selected == null && !library.incomplete) folder = "";
        collection.setText(selected == null ? "Collections" : selected.name);
        collection.setCompoundDrawablesRelativeWithIntrinsicBounds(
                CollectionIcons.drawable(selected == null ? "" : selected.icon), 0, 0, 0);
        String[] terms = query.trim().isEmpty() ? new String[0] : Catalog.normalize(query.trim()).split("\\s+");
        CollectionTree tree = tab == 2 ? null : new CollectionTree(library.catalog, tab == 1, terms);
        drawer.bind(tree, folder);
        papers.items.clear();
        if (tab == 2) {
            for (OfflineShelf.Copy copy : library.copies) {
                if (matches(terms, copy.searchText)) papers.items.add(copy);
            }
        } else {
            for (Catalog.Paper p : library.catalog.papers) {
                if ((folder.isEmpty() || p.folderIds.contains(folder)) && tree.matches(p)) papers.items.add(p);
            }
        }
        indexPapers();
        int size = papers.getCount();
        int unit = tab == 2 ? R.plurals.pdfs : R.plurals.papers;
        count.setText(getResources().getQuantityString(unit, size, size));
        String empty = "No matching papers";
        if (terms.length == 0 && folder.isEmpty()) {
            empty = switch (tab) {
                case 2 -> "Tap the download icon beside a paper to read it offline.";
                case 1 -> "Star papers in Elementley on your PC to see them here.";
                default -> "No papers yet. Refresh after syncing your desktop library.";
            };
        }
        if (library.incomplete && tab != 2) {
            empty = query.isEmpty() && folder.isEmpty() && tab == 0
                    ? "Papers will appear here as they load." : "No matches in the papers loaded so far.";
        }
        ((TextView) list.getEmptyView()).setText(empty);
        papers.notifyDataSetChanged();
    }

    private void openCopy(OfflineShelf.Copy copy) {
        OfflineShelf.Link link = copy.candidate(library.catalog);
        if (link != null && !copy.legacy()) {
            library.open(copy.digest, link.paper.title, link.file.id);
            return;
        }
        AlertDialog.Builder dialog = new AlertDialog.Builder(this).setNegativeButton("Cancel", null);
        if (link == null) {
            String reason = copy.legacy()
                    ? "This older download has no unique paper link."
                    : "The original attachment is unavailable or has changed.";
            dialog.setTitle("Open read-only?")
                    .setMessage(reason + " To view or add notes, open the matching PDF from Library.")
                    .setPositiveButton("Read only", (d, w) -> library.open(copy.digest, copy.title, ""));
        } else {
            dialog.setTitle("Use this paper’s notes?")
                    .setMessage("This older download has no saved paper link. Check the matching entry before adding notes.\n\n"
                            + title(link.paper.title) + "\n" + link.paper.authors + "\n" + link.file.name)
                    .setNeutralButton("Read only", (d, w) -> library.open(copy.digest, copy.title, ""))
                    .setPositiveButton("Use notes", (d, w) -> {
                        OfflineShelf.Link current = copy.candidate(library.catalog);
                        if (current == null || !current.file.id.equals(link.file.id)
                                || !current.paper.id.equals(link.paper.id)) openCopy(copy);
                        else library.open(copy.digest, current.paper.title, current.file.id);
                    });
        }
        dialog.show();
    }

    private void confirmRemoval(String digest) {
        new AlertDialog.Builder(this).setTitle("Remove offline copy?")
                .setMessage("This removes the downloaded PDF from every entry that uses it on this device. "
                        + "Your notes and the Nextcloud file will stay in place.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Remove", (d, w) -> library.remove(digest)).show();
    }

    private void details(Catalog.Paper paper) {
        LinearLayout panel = stack();
        panel.setPadding(dp(20), dp(24), dp(20), dp(10));
        ScrollView scroll = new ScrollView(this);
        scroll.addView(panel);
        AlertDialog dialog = new AlertDialog.Builder(this).setView(scroll).setNegativeButton("Close", null).create();
        panel.addView(text(title(paper.title), 21, INK, true));
        paragraph(panel, paper.authors);
        paragraph(panel, citation(paper.year, paper.publication));
        if (paper.conflict) paragraph(panel, "Resolve pending changes on your PC.");
        if (paper.attachments.isEmpty()) paragraph(panel, library.incomplete ? "No PDF loaded yet" : "No PDF attached");
        for (Catalog.Attachment file : paper.attachments) {
            boolean saved = library.saved(file.digest) != null;
            boolean main = file == paper.main;
            gap(panel, 18);
            panel.addView(text(main ? "Main PDF" : "Supplementary PDF", 14, BLUE, true));
            if (!file.name.isEmpty()) panel.addView(text(file.name, 14, MUTED, false));
            gap(panel, 8);
            panel.addView(button("Open PDF", true, () -> {
                dialog.dismiss();
                library.open(file.digest, paper.title, file.id);
            }));
            gap(panel, 6);
            panel.addView(button(saved ? "Remove offline copy" : "Make available offline", false, () -> {
                dialog.dismiss();
                if (saved) confirmRemoval(file.digest);
                else library.save(paper, file);
            }));
        }
        gap(panel, 12);
        panel.addView(button("Add to Home screen", false, () -> {
            dialog.dismiss();
            PaperShortcut.pin(this, library, paper);
        }));
        if (!paper.doi.isEmpty()) paragraph(panel, "DOI  " + paper.doi);
        if (!paper.tags.isEmpty()) paragraph(panel, paper.tags);
        if (!paper.abstractText.isEmpty()) {
            gap(panel, 18);
            panel.addView(text("Abstract", 16, INK, true));
            paragraph(panel, paper.abstractText);
        }
        dialog.show();
    }

    private void paragraph(LinearLayout panel, String value) {
        if (value.isEmpty()) return;
        gap(panel, 9);
        TextView label = text(value, 15, MUTED, false);
        label.setTextIsSelectable(true);
        panel.addView(label);
    }

    private static String title(String value) {
        return value.isEmpty() ? "Untitled paper" : value;
    }

    private static String citation(String year, String source) {
        if (year.isEmpty() || source.isEmpty()) return year + source;
        return year + "  ·  " + source;
    }

    private final class Papers extends BaseAdapter {
        final List<Object> items = new ArrayList<>();
        public int getCount() { return items.size(); }
        public Object getItem(int position) { return items.get(position); }
        public long getItemId(int position) { return position; }

        @Override public View getView(int index, View recycled, ViewGroup parent) {
            PaperRow view = recycled == null ? new PaperRow() : (PaperRow) recycled;
            Object item = items.get(index);
            if (item instanceof Catalog.Paper paper) {
                Catalog.Attachment file = paper.main;
                String source = citation(paper.year, paper.publication);
                if (file == null) source = citation(source, paper.attachments.isEmpty() ? "No PDF" : "Supplements");
                view.bind(paper.title, paper.authors, source, file == null ? null : file.digest,
                        () -> library.save(paper, file));
            } else {
                OfflineShelf.Copy copy = (OfflineShelf.Copy) item;
                view.bind(copy.title, copy.authors, citation(copy.year, copy.name), copy.digest, null);
            }
            return view;
        }
    }

    private final class PaperRow extends LinearLayout {
        final TextView heading = text("", 17, INK, true);
        final TextView authors = text("", 14, MUTED, false);
        final TextView source = single("", 13, BLUE);
        final ImageView action = icon(R.drawable.ic_save, "", () -> {});

        PaperRow() {
            super(MainActivity.this);
            setGravity(Gravity.CENTER_VERTICAL);
            setPadding(dp(18), dp(14), dp(6), dp(14));
            LinearLayout labels = stack();
            heading.setMaxLines(3);
            heading.setEllipsize(TextUtils.TruncateAt.END);
            labels.addView(heading);
            authors.setMaxLines(2);
            authors.setEllipsize(TextUtils.TruncateAt.END);
            authors.setPadding(0, dp(4), 0, 0);
            labels.addView(authors);
            source.setPadding(0, dp(5), 0, 0);
            labels.addView(source);
            addView(labels, stretch());
            action.setFocusable(false);
            addView(action);
        }

        void bind(String name, String byline, String info, String digest, Runnable save) {
            heading.setText(title(name));
            authors.setText(byline);
            authors.setVisibility(byline.isEmpty() ? GONE : VISIBLE);
            source.setText(info);
            source.setVisibility(info.isEmpty() ? GONE : VISIBLE);
            action.setVisibility(digest == null ? INVISIBLE : VISIBLE);
            if (digest == null) return;
            boolean saved = library.saved(digest) != null;
            action.setImageResource(saved ? R.drawable.ic_saved : R.drawable.ic_save);
            action.setContentDescription((saved ? "Remove offline copy of " : "Make available offline: ") + name);
            action.setOnClickListener(v -> {
                if (saved) confirmRemoval(digest);
                else save.run();
            });
        }
    }
}

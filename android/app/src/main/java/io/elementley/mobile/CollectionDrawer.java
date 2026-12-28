package io.elementley.mobile;

import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.BaseAdapter;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.core.view.GravityCompat;
import androidx.drawerlayout.widget.DrawerLayout;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.function.Consumer;

/** Overlays the library so opening and dismissing the tree never moves a paper. */
final class CollectionDrawer {
    final DrawerLayout layout;
    private final Screen host;
    private final IndexedList folders;
    private final TextView all;
    private final Rows rows = new Rows();
    private final Set<String> collapsed = new HashSet<>();
    private final Consumer<String> choose;
    private CollectionTree tree;
    private List<Catalog.Folder> visible = Collections.emptyList();
    private String selected = "";
    private boolean restoreOpen, dirty;
    private int restorePosition;

    CollectionDrawer(Screen host, View content, Bundle state, Runnable hideKeyboard, Consumer<String> choose) {
        this.host = host;
        this.choose = choose;
        if (state != null) {
            ArrayList<String> ids = state.getStringArrayList("collapsed");
            if (ids != null) collapsed.addAll(ids);
            restoreOpen = state.getBoolean("drawer");
            restorePosition = state.getInt("drawerPosition");
        }
        layout = new DrawerLayout(host);
        layout.addView(content, -1, -1);
        LinearLayout panel = host.stack();
        panel.setBackgroundColor(Screen.PAPER);
        LinearLayout header = host.row();
        header.setPadding(host.dp(18), host.dp(6), host.dp(6), host.dp(6));
        header.addView(host.text("Collections", 21, Screen.INK, true), host.stretch());
        header.addView(host.icon(R.drawable.ic_clear, "Close collections", () -> layout.closeDrawer(GravityCompat.START)));
        panel.addView(header);
        all = host.single("All collections", 15, Screen.BLUE);
        all.setGravity(Gravity.CENTER_VERTICAL);
        all.setPadding(host.dp(18), 0, host.dp(12), 0);
        all.setCompoundDrawablesWithIntrinsicBounds(R.drawable.ic_library, 0, 0, 0);
        all.setCompoundDrawablePadding(host.dp(12));
        all.setOnClickListener(v -> pick(""));
        panel.addView(all, -1, host.dp(50));
        folders = new IndexedList(host);
        folders.list.setDivider(null);
        folders.list.setAdapter(rows);
        folders.list.setOnItemClickListener((parent, v, position, id) -> pick(visible.get(position).id));
        panel.addView(folders, host.fill());
        int width = Math.min(host.dp(352), host.getResources().getDisplayMetrics().widthPixels - host.dp(64));
        layout.addView(panel, new DrawerLayout.LayoutParams(width, -1, GravityCompat.START));
        layout.setDrawerTitle(GravityCompat.START, "Collections");
        layout.setScrimColor(0x63112342);
        layout.setDrawerLockMode(DrawerLayout.LOCK_MODE_LOCKED_CLOSED);
        layout.addDrawerListener(new DrawerLayout.SimpleDrawerListener() {
            @Override public void onDrawerSlide(View view, float offset) {
                if (offset > 0 && dirty) {
                    hideKeyboard.run();
                    refresh();
                }
            }
        });
    }

    void save(Bundle state) {
        state.putStringArrayList("collapsed", new ArrayList<>(collapsed));
        state.putBoolean("drawer", layout.isDrawerOpen(GravityCompat.START));
        state.putInt("drawerPosition", folders.list.getFirstVisiblePosition());
    }

    void bind(CollectionTree model, String selection) {
        tree = model;
        selected = selection;
        dirty = true;
        layout.setDrawerLockMode(tree == null ? DrawerLayout.LOCK_MODE_LOCKED_CLOSED : DrawerLayout.LOCK_MODE_UNLOCKED);
        if (tree == null) {
            visible = Collections.emptyList();
            rows.notifyDataSetChanged();
            folders.letters(Collections.emptyList());
            return;
        }
        if (restoreOpen || layout.isDrawerVisible(GravityCompat.START)) refresh();
        if (restoreOpen) {
            restoreOpen = false;
            layout.openDrawer(GravityCompat.START, false);
        }
    }

    void open() {
        if (tree == null) return;
        if (dirty) refresh();
        layout.openDrawer(GravityCompat.START);
    }

    private void pick(String id) {
        layout.closeDrawer(GravityCompat.START);
        choose.accept(id);
    }

    private void refresh() {
        if (tree == null) return;
        dirty = false;
        host.style(all, selected.isEmpty() ? Screen.LIGHT : 0xfff6f8fc, 0);
        all.setText(host.getString(R.string.collection_count, tree.count("")));
        visible = tree.visible(collapsed);
        List<String> labels = new ArrayList<>(visible.size());
        for (Catalog.Folder item : visible) labels.add(item.name);
        rows.notifyDataSetChanged();
        folders.letters(labels);
        if (restorePosition > 0 && restorePosition < visible.size()) {
            folders.list.setSelection(restorePosition);
            restorePosition = 0;
        }
    }

    private final class Rows extends BaseAdapter {
        public int getCount() { return visible.size(); }
        public Catalog.Folder getItem(int i) { return visible.get(i); }
        public long getItemId(int i) { return i; }

        @Override public View getView(int i, View reuse, ViewGroup parent) {
            FolderRow row = reuse == null ? new FolderRow() : (FolderRow) reuse;
            row.bind(getItem(i));
            return row;
        }
    }

    private final class FolderRow extends LinearLayout {
        final ImageView arrow = host.icon(R.drawable.ic_chevron, "", () -> {});
        final TextView name = host.single("", 15, Screen.INK);
        final TextView count = host.text("", 13, Screen.MUTED, false);

        FolderRow() {
            super(host);
            setGravity(Gravity.CENTER_VERTICAL);
            setMinimumHeight(host.dp(52));
            arrow.setFocusable(false);
            addView(arrow);
            name.setCompoundDrawablePadding(host.dp(8));
            addView(name, host.stretch());
            count.setPadding(host.dp(6), 0, host.dp(6), 0);
            addView(count);
        }

        void bind(Catalog.Folder item) {
            boolean active = selected.equals(item.id);
            setBackgroundColor(active ? Screen.LIGHT : Screen.PAPER);
            setPadding(host.dp(Math.min(5, item.depth) * 13), 0, 0, 0);
            name.setText(item.name);
            name.setCompoundDrawablesRelativeWithIntrinsicBounds(CollectionIcons.drawable(item.icon), 0, 0, 0);
            name.setTextColor(active ? Screen.BLUE : Screen.INK);
            count.setText(String.valueOf(tree.count(item.id)));
            boolean closed = collapsed.contains(item.id);
            arrow.setVisibility(tree.hasChildren(item.id) ? VISIBLE : INVISIBLE);
            arrow.setContentDescription((closed ? "Expand " : "Collapse ") + item.name);
            arrow.setRotation(closed ? 0 : 90);
            arrow.setOnClickListener(v -> {
                if (!collapsed.remove(item.id)) collapsed.add(item.id);
                refresh();
            });
        }
    }
}

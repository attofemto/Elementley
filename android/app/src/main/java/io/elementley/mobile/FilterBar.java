package io.elementley.mobile;

import android.os.Bundle;
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.HorizontalScrollView;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.TextView;

import java.util.EnumMap;

import io.elementley.mobile.PaperFilter.Field;

/** One live query plus optional field filters kept while the user refines the list. */
final class FilterBar {
    final LinearLayout view;
    private final Screen host;
    private final Runnable changed;
    private final TextView selector;
    private final EditText input;
    private final ImageView clear, add;
    private final HorizontalScrollView scroll;
    private final LinearLayout chips;
    private final EnumMap<Field, String> kept = new EnumMap<>(Field.class);
    private Field active = Field.ALL;
    private PaperFilter filter;

    FilterBar(Screen host, Bundle state, Runnable changed) {
        this.host = host;
        this.changed = changed;
        if (state != null) {
            for (Field field : Field.values()) {
                if (field.name().equals(state.getString("active"))) active = field;
                String value = state.getString(field.name(), "");
                if (!value.isEmpty()) kept.put(field, value);
            }
            kept.remove(active);
        }
        view = host.stack();
        view.setPadding(host.dp(14), host.dp(8), host.dp(14), host.dp(4));
        LinearLayout row = host.row();
        host.style(row, 0xffeaf0fa, 15);
        selector = host.single("", 14, Screen.BLUE);
        selector.setGravity(Gravity.CENTER);
        selector.setMinHeight(host.dp(48));
        selector.setMaxWidth(host.dp(130));
        selector.setCompoundDrawablePadding(host.dp(5));
        selector.setPadding(host.dp(12), 0, host.dp(10), 0);
        selector.setOnClickListener(v -> choose(false));
        row.addView(selector);
        input = host.input("", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        input.setFilters(new InputFilter[]{new InputFilter.LengthFilter(1024)});
        input.setPadding(host.dp(9), 0, 0, 0);
        input.setBackground(null);
        input.setImeOptions(EditorInfo.IME_ACTION_SEARCH);
        input.setOnEditorActionListener((v, action, event) -> {
            if (action != EditorInfo.IME_ACTION_SEARCH) return false;
            host.getSystemService(InputMethodManager.class).hideSoftInputFromWindow(input.getWindowToken(), 0);
            return true;
        });
        row.addView(input, host.stretch());
        clear = host.icon(R.drawable.ic_clear, "Clear search", () -> input.setText(""));
        add = host.icon(R.drawable.ic_add_filter, "Add another filter", () -> choose(true));
        add.setTooltipText("Add another filter");
        row.addView(clear);
        row.addView(add);
        view.addView(row);
        scroll = new HorizontalScrollView(host);
        chips = host.row();
        scroll.addView(chips);
        LinearLayout.LayoutParams strip = new LinearLayout.LayoutParams(-1, -2);
        strip.topMargin = host.dp(6);
        view.addView(scroll, strip);
        updateSelector();
        drawFilters();
        input.setText(state == null ? "" : state.getString("query", ""));
        input.setSelection(input.length());
        updateQuery();
        input.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
            @Override public void afterTextChanged(Editable s) {
                updateQuery();
                changed.run();
            }
        });
    }

    PaperFilter filter() { return filter; }

    Bundle save() {
        Bundle state = new Bundle();
        state.putString("active", active.name());
        state.putString("query", input.getText().toString());
        kept.forEach((field, value) -> state.putString(field.name(), value));
        return state;
    }

    private String label(Field field) {
        return switch (field) {
            case ALL -> "All fields";
            case AUTHOR -> "Author";
            case TITLE -> "Title";
            case YEAR -> "Year";
            case PUBLICATION -> "Publication";
            case DOI -> "DOI";
            case TAG -> "Tag";
            case CITATION_KEY -> "Citation key";
        };
    }

    private void updateSelector() {
        selector.setText(host.getString(R.string.sort_label, label(active)));
        selector.setContentDescription("Filter by " + label(active));
        selector.setCompoundDrawablesRelativeWithIntrinsicBounds(
                active == Field.ALL ? R.drawable.ic_search : 0, 0, 0, 0);
        host.style(selector, active == Field.ALL ? 0x00000000 : 0xffd5e4fa, 14);
        String hint = switch (active) {
            case ALL -> "Search papers";
            case AUTHOR -> "Name or coauthors";
            case TITLE -> "Title words";
            case YEAR -> "Publication year";
            case PUBLICATION -> "Journal or source";
            case DOI -> "Enter DOI";
            case TAG -> "Tag name";
            case CITATION_KEY -> "Enter key";
        };
        input.setHint(hint);
        input.setContentDescription("Search " + label(active));
    }

    private void updateQuery() {
        String text = input.getText().toString();
        clear.setVisibility(text.isEmpty() ? View.GONE : View.VISIBLE);
        add.setVisibility(!text.trim().isEmpty() && kept.size() + 1 < Field.values().length ? View.VISIBLE : View.GONE);
        EnumMap<Field, String> values = new EnumMap<>(kept);
        values.put(active, text);
        filter = new PaperFilter(values);
    }

    private void choose(boolean keepCurrent) {
        PopupMenu menu = new PopupMenu(host, keepCurrent ? add : selector);
        for (Field field : Field.values()) {
            if (kept.containsKey(field) || keepCurrent && field == active) continue;
            menu.getMenu().add(label(field)).setOnMenuItemClickListener(item -> {
                if (keepCurrent) keep();
                edit(field, keepCurrent ? "" : input.getText().toString());
                return true;
            });
        }
        menu.show();
    }

    private void keep() {
        String text = input.getText().toString().trim();
        if (!text.isEmpty()) kept.put(active, text);
    }

    private void edit(Field field, String value) {
        active = field;
        updateSelector();
        drawFilters();
        input.setText(value);
        input.setSelection(input.length());
        input.requestFocus();
        host.getSystemService(InputMethodManager.class).showSoftInput(input, InputMethodManager.SHOW_IMPLICIT);
    }

    private void drawFilters() {
        chips.removeAllViews();
        scroll.setVisibility(kept.isEmpty() ? View.GONE : View.VISIBLE);
        if (kept.isEmpty()) return;
        kept.forEach((field, value) -> {
            LinearLayout chip = host.row();
            host.style(chip, Screen.LIGHT, 14);
            TextView title = host.single(label(field) + " · " + value, 14, Screen.BLUE);
            title.setMaxWidth(host.dp(185));
            title.setMinHeight(host.dp(48));
            title.setGravity(Gravity.CENTER_VERTICAL);
            title.setPadding(host.dp(12), 0, 0, 0);
            title.setOnClickListener(v -> {
                kept.remove(field);
                keep();
                edit(field, value);
            });
            chip.addView(title);
            chip.addView(host.icon(R.drawable.ic_clear, "Remove " + label(field) + " filter", () -> {
                kept.remove(field);
                drawFilters();
                updateQuery();
                changed.run();
            }));
            LinearLayout.LayoutParams margins = new LinearLayout.LayoutParams(-2, -2);
            margins.setMarginEnd(host.dp(6));
            chips.addView(chip, margins);
        });
        TextView reset = host.button("Clear all", false, () -> {
            kept.clear();
            edit(Field.ALL, "");
        });
        host.style(reset, 0x00000000, 12);
        chips.addView(reset);
    }
}

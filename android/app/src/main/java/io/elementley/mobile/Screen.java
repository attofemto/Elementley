package io.elementley.mobile;

import android.app.Activity;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.os.Build;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.widget.EditText;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import static android.view.ViewGroup.LayoutParams.MATCH_PARENT;
import static android.view.ViewGroup.LayoutParams.WRAP_CONTENT;

abstract class Screen extends Activity {
    static final int INK = 0xff172c50, BLUE = 0xff284f93, MUTED = 0xff536887,
            LIGHT = 0xffe6eefb, PAPER = 0xffffffff, LINE = 0xffdae2f0, ERROR = 0xff963727;

    int dp(int size) {
        return Math.round(size * getResources().getDisplayMetrics().density);
    }

    void content(View view) {
        view.setBackgroundColor(0xfffafbff);
        if (Build.VERSION.SDK_INT >= 35) {
            view.setOnApplyWindowInsetsListener((v, insets) -> {
                android.graphics.Insets edges = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                v.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(view);
    }

    LinearLayout stack() {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        return layout;
    }

    LinearLayout row() {
        LinearLayout layout = new LinearLayout(this);
        layout.setGravity(Gravity.CENTER_VERTICAL);
        return layout;
    }

    LinearLayout.LayoutParams stretch() {
        return new LinearLayout.LayoutParams(0, WRAP_CONTENT, 1);
    }

    LinearLayout.LayoutParams fill() {
        return new LinearLayout.LayoutParams(MATCH_PARENT, 0, 1);
    }

    TextView text(String value, int size, int color, boolean bold) {
        TextView label = new TextView(this);
        label.setText(value);
        label.setTextSize(size);
        label.setTextColor(color);
        if (bold) label.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        return label;
    }

    TextView single(String value, int size, int color) {
        TextView label = text(value, size, color, true);
        label.setSingleLine(true);
        label.setEllipsize(TextUtils.TruncateAt.END);
        return label;
    }

    void style(View view, int color, int radius) {
        GradientDrawable background = new GradientDrawable();
        background.setColor(color);
        background.setCornerRadius(dp(radius));
        view.setBackground(new RippleDrawable(ColorStateList.valueOf(0x282f5eaa), background, null));
    }

    TextView button(String title, boolean primary, Runnable click) {
        TextView view = text(title, 15, primary ? PAPER : BLUE, true);
        view.setPadding(dp(12), dp(8), dp(12), dp(8));
        view.setMinHeight(dp(48));
        view.setGravity(Gravity.CENTER);
        style(view, primary ? BLUE : LIGHT, 12);
        view.setOnClickListener(v -> click.run());
        return view;
    }

    ImageView icon(int resource, String description, Runnable click) {
        ImageView icon = new ImageView(this);
        icon.setImageResource(resource);
        icon.setContentDescription(description);
        icon.setLayoutParams(new LinearLayout.LayoutParams(dp(48), dp(48)));
        icon.setPadding(dp(12), dp(12), dp(12), dp(12));
        if (click != null) {
            style(icon, 0x00000000, 24);
            icon.setOnClickListener(v -> click.run());
        } else {
            icon.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        }
        return icon;
    }

    EditText input(String hint, int type) {
        EditText field = new EditText(this);
        field.setSingleLine(true);
        field.setInputType(type);
        field.setHint(hint);
        field.setTextSize(16);
        field.setTextColor(INK);
        field.setHintTextColor(MUTED);
        field.setMinHeight(dp(50));
        field.setPadding(dp(14), dp(8), dp(14), dp(8));
        style(field, 0xffedf2fa, 12);
        return field;
    }

    void gap(LinearLayout parent, int height) {
        parent.addView(new View(this), MATCH_PARENT, dp(height));
    }
}

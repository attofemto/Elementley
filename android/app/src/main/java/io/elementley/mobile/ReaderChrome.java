package io.elementley.mobile;

import android.os.Build;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Put the controls over the page. A tap never changes the PDF transform or reopens the file. */
final class ReaderChrome {
    private final Window window;
    private final FrameLayout root, overlay;
    private final TextView tip;
    private boolean visible;

    ReaderChrome(ReaderActivity activity, MarkupView page, LinearLayout header, LinearLayout footer) {
        window = activity.getWindow();
        root = new FrameLayout(activity);
        root.setBackgroundColor(0xffe1e8f4);
        root.addView(page, -1, -1);
        overlay = new FrameLayout(activity);
        for (LinearLayout bar : new LinearLayout[]{header, footer}) {
            bar.setBackgroundColor(0xfffafbff);
            bar.setClickable(true); // A gap in a toolbar is not a tap on the document.
            bar.setElevation(activity.dp(4));
            overlay.addView(bar, new FrameLayout.LayoutParams(-1, -2,
                    bar == header ? Gravity.TOP : Gravity.BOTTOM));
        }
        root.addView(overlay, -1, -1);
        tip = activity.text("Tap for controls · Double-tap to zoom", 13, Screen.PAPER, false);
        activity.style(tip, 0xee172c50, 16);
        tip.setGravity(Gravity.CENTER);
        tip.setPadding(activity.dp(14), activity.dp(8), activity.dp(14), activity.dp(8));
        FrameLayout.LayoutParams hint = new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        hint.setMargins(activity.dp(8), 0, activity.dp(8), activity.dp(20));
        tip.setVisibility(View.GONE);
        root.addView(tip, hint);
        if (Build.VERSION.SDK_INT >= 30) window.setDecorFitsSystemWindows(false);
        // Keep system bars transient even when the reading tools are open.
        // Cutouts and freeform window captions are permanent unsafe areas.
        if (Build.VERSION.SDK_INT >= 28) root.setOnApplyWindowInsetsListener((view, insets) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets edges = insets.getInsetsIgnoringVisibility(
                        WindowInsets.Type.captionBar() | WindowInsets.Type.displayCutout());
                root.setPadding(edges.left, edges.top, edges.right, edges.bottom);
            } else {
                android.view.DisplayCutout cutout = insets.getDisplayCutout();
                if (cutout == null) root.setPadding(0, 0, 0, 0);
                else root.setPadding(cutout.getSafeInsetLeft(), cutout.getSafeInsetTop(),
                        cutout.getSafeInsetRight(), cutout.getSafeInsetBottom());
            }
            return insets;
        });
        activity.setContentView(root);
        setVisible(false);
    }

    void explain() {
        if (visible) return;
        tip.setVisibility(View.VISIBLE);
        tip.postDelayed(() -> tip.setVisibility(View.GONE), 3000);
    }

    void toggle() { setVisible(!visible); }

    void setVisible(boolean show) {
        visible = show;
        tip.setVisibility(View.GONE);
        overlay.setVisibility(show ? View.VISIBLE : View.GONE);
        applyBars();
    }

    void applyBars() {
        if (Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController controller = window.getInsetsController();
            if (controller == null) return;
            controller.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            controller.hide(WindowInsets.Type.systemBars());
        } else {
            int layout = View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION;
            int bars = View.SYSTEM_UI_FLAG_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY;
            window.getDecorView().setSystemUiVisibility(layout | bars);
        }
    }
}

package io.elementley.mobile;

import android.graphics.Canvas;
import android.graphics.Paint;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.widget.AbsListView;
import android.widget.FrameLayout;
import android.widget.ListView;
import android.widget.TextView;

import java.util.Collections;
import java.util.List;

/** A fast index next to the list, with a large letter clear of the dragging finger. */
final class IndexedList extends FrameLayout {
    final ListView list;
    private final Screen host;
    private final TextView preview;
    private final Rail rail;
    private LetterIndex index = new LetterIndex(Collections.emptyList());
    private final Runnable hide = () -> hidePreview();

    // This programmatic view uses the Android screen's typography and colors.
    IndexedList(Screen host) {
        super(host);
        this.host = host;
        list = new ListView(host);
        addView(list, -1, -1);
        rail = new Rail();
        addView(rail, new LayoutParams(host.dp(28), -1, Gravity.END));
        preview = host.text("", 26, Screen.PAPER, true);
        host.style(preview, Screen.BLUE, 28);
        preview.setGravity(Gravity.CENTER);
        preview.setElevation(host.dp(5));
        LayoutParams bubble = new LayoutParams(host.dp(56), host.dp(56), Gravity.END);
        bubble.setMarginEnd(host.dp(42));
        addView(preview, bubble);
        hidePreview();
        list.setOnScrollListener(new AbsListView.OnScrollListener() {
            @Override public void onScrollStateChanged(AbsListView view, int state) {}
            @Override public void onScroll(AbsListView view, int first, int visible, int total) {
                if (!rail.dragging && first >= 0 && first < total && index.size() > 0) {
                    rail.select(index.sectionForPosition(first));
                }
            }
        });
    }

    void letters(List<String> labels) {
        letters(new LetterIndex(labels));
    }

    void letters(LetterIndex replacement) {
        index = replacement;
        boolean show = index.size() > 1;
        rail.setVisibility(show ? VISIBLE : GONE);
        LayoutParams params = (LayoutParams) list.getLayoutParams();
        int margin = show ? host.dp(28) : 0;
        if (params.getMarginEnd() != margin) {
            params.setMarginEnd(margin);
            list.setLayoutParams(params);
        }
        list.setVerticalScrollBarEnabled(!show);
        rail.dragging = false;
        rail.select(show ? index.sectionForPosition(Math.min(list.getCount() - 1, list.getFirstVisiblePosition())) : -1);
        rail.invalidate();
        hidePreview();
    }

    private void hidePreview() { preview.setVisibility(GONE); }

    private final class Rail extends View {
        final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        int selected = -1;
        boolean dragging;

        Rail() {
            super(host);
            paint.setTextAlign(Paint.Align.CENTER);
            paint.setFakeBoldText(true);
            setContentDescription("Jump by letter");
            setClickable(true);
            setFocusable(true);
        }

        void select(int section) {
            if (section == selected) return;
            selected = section;
            invalidate();
        }

        private float span() { return Math.min(getHeight(), index.size() * host.dp(24)); }

        @Override protected void onDraw(Canvas canvas) {
            int n = index.size();
            if (n == 0) return;
            float height = span(), cell = height / n;
            float center = getWidth() / 2f, start = (getHeight() - height) / 2f;
            int stride = Math.max(1, (int) Math.ceil(host.dp(12) / cell));
            paint.setTextSize(Math.min(host.dp(11), cell * stride * .8f));
            float baseline = -(paint.ascent() + paint.descent()) / 2;
            for (int i = 0; i < n; i++) {
                if (i != selected && i != n - 1 && i % stride != 0) continue;
                if (i != selected && selected >= 0 && Math.abs(i - selected) < stride) continue;
                if (i != selected && i != n - 1 && n - 1 - i < stride) continue;
                float y = start + cell * (i + .5f);
                if (i == selected) {
                    paint.setColor(Screen.BLUE);
                    canvas.drawCircle(center, y, Math.min(host.dp(10), cell * stride * .48f), paint);
                }
                paint.setColor(i == selected ? Screen.PAPER : Screen.MUTED);
                canvas.drawText(index.letter(i), center, y + baseline, paint);
            }
        }

        private void jumpTo(int section, float y) {
            select(section);
            list.setSelectionFromTop(index.position(section), 0);
            preview.setText(index.letter(section));
            preview.setTranslationY(Math.max(0, Math.min(getHeight() - host.dp(56), y - host.dp(28))));
            preview.setVisibility(VISIBLE);
            removeCallbacks(hide);
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            if (index.size() == 0 || getHeight() == 0) return false;
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    getParent().requestDisallowInterceptTouchEvent(true);
                    dragging = true;
                    break;
                case MotionEvent.ACTION_MOVE:
                    if (!dragging) return false;
                    break;
                case MotionEvent.ACTION_UP:
                    if (dragging) performClick();
                    dragging = false;
                    postDelayed(hide, 320);
                    return true;
                case MotionEvent.ACTION_CANCEL:
                    dragging = false;
                    hidePreview();
                    return true;
                default: return true;
            }
            float y = event.getY();
            int section = index.sectionAt((y - (getHeight() - span()) / 2) / span());
            if (event.getActionMasked() == MotionEvent.ACTION_DOWN || section != selected) jumpTo(section, y);
            return true;
        }

        @Override public boolean performClick() {
            super.performClick();
            if (!dragging && index.size() > 0) {
                jumpTo((selected + 1) % index.size(), getHeight() / 2f);
                postDelayed(hide, 500);
            }
            return true;
        }
    }
}

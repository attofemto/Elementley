package io.elementley.mobile;

import android.content.Intent;
import android.content.pm.ShortcutInfo;
import android.content.pm.ShortcutManager;
import android.graphics.drawable.Icon;
import android.os.Bundle;
import android.widget.Toast;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Base64;
import java.util.function.Consumer;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Resolve a launcher shortcut against the current verified catalog, including after a cold start. */
final class PaperShortcut {
    private static final String ACTION = "io.elementley.mobile.OPEN_PAPER";
    private static final String TOKEN = "io.elementley.mobile.paperShortcut";
    private String pending;

    static void pin(MainActivity activity, Library library, Catalog.Paper paper) {
        Catalog catalog = library.catalog;
        if (library.incomplete || catalog.state == null) {
            message(activity, "Finish loading the library before adding a shortcut.");
            return;
        }
        if (!library.connected || !catalog.papers.contains(paper)) {
            message(activity, "Reopen this paper in your current library.");
            return;
        }
        ShortcutManager manager = activity.getSystemService(ShortcutManager.class);
        try {
            if (manager == null || !manager.isRequestPinShortcutSupported()) {
                message(activity, "Your home screen doesn’t support pinned shortcuts.");
                return;
            }
            String id = token(catalog.state, paper.id);
            // Keep a background reader with unfinished comments on its back stack.
            Intent launch = new Intent(activity, MainActivity.class)
                    .setAction(ACTION)
                    .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)
                    .putExtra(TOKEN, id);
            ShortcutInfo info = new ShortcutInfo.Builder(activity, id)
                    .setShortLabel(label(paper.title, 40))
                    .setLongLabel(label(paper.title, 96))
                    .setIcon(Icon.createWithResource(activity, R.mipmap.launcher))
                    .setIntent(launch)
                    .build();
            // The launcher asks for confirmation. A successful request is not a confirmed pin.
            if (manager.requestPinShortcut(info, null)) return;
        } catch (IllegalArgumentException | IllegalStateException | SecurityException unavailable) {
            // The launcher or policy can change between the support check and the request.
        }
        message(activity, "Couldn’t request a home screen shortcut.");
    }

    static String label(String title, int limit) {
        String text = title.replaceAll("[\\p{Cc}\\p{Z}]+", " ").trim();
        if (text.isEmpty()) return "Untitled paper";
        if (text.codePointCount(0, text.length()) <= limit) return text;
        return text.substring(0, text.offsetByCodePoints(0, limit - 1)) + "…";
    }

    // Only the label and an opaque ID go to the launcher. Disconnecting removes
    // this device's actor, invalidating shortcuts even if a paper ID is reused.
    private static MessageDigest sha256() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    private static byte[] scope(AnnotationOutbox.State state) {
        return (state.library + ":" + state.actor + ":").getBytes(UTF_8);
    }

    static String token(AnnotationOutbox.State state, String paperId) {
        MessageDigest hash = sha256();
        hash.update(scope(state));
        return Base64.getUrlEncoder().withoutPadding().encodeToString(hash.digest(paperId.getBytes(UTF_8)));
    }

    static Catalog.Paper resolve(Catalog catalog, String id) {
        if (catalog.state == null || id == null || id.length() != 43) return null;
        byte[] target;
        try {
            target = Base64.getUrlDecoder().decode(id);
        } catch (IllegalArgumentException malformed) {
            return null;
        }
        MessageDigest hash = sha256();
        byte[] prefix = scope(catalog.state);
        for (Catalog.Paper paper : catalog.papers) {
            hash.update(prefix);
            if (MessageDigest.isEqual(hash.digest(paper.id.getBytes(UTF_8)), target)) return paper;
        }
        return null;
    }

    void receive(Intent launch, Bundle state) {
        // Never replay an already consumed launch on rotation, task restore or Back.
        if (state != null) {
            pending = state.getString(TOKEN);
        } else if (ACTION.equals(launch.getAction())
                && (launch.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0) {
            pending = launch.getStringExtra(TOKEN);
            launch.removeExtra(TOKEN);
        } else {
            pending = null;
        }
    }

    void save(Bundle state) {
        if (pending != null) state.putString(TOKEN, pending);
    }

    void consume(MainActivity activity, Library library, Consumer<Catalog.Paper> details) {
        if (pending == null || !library.ready || library.progress != null) return;
        if (library.incomplete) {
            library.resumeIfNeeded();
            if (library.loading()) return;
        }
        String id = pending;
        pending = null;
        if (!library.connected) {
            message(activity, "Connect to your library to open this paper.");
        } else if (library.incomplete) {
            message(activity, "Finish loading the library, then open the shortcut again.");
        } else {
            Catalog.Paper paper = resolve(library.catalog, id);
            if (paper == null) {
                message(activity, "This paper is no longer available in this library.");
            } else if (paper.main == null || paper.trashConflict || paper.main.conflict) {
                details.accept(paper);
            } else {
                library.open(paper.main.digest, paper.title, paper.main.id);
            }
        }
    }

    private static void message(MainActivity activity, String text) {
        Toast.makeText(activity, text, Toast.LENGTH_LONG).show();
    }
}

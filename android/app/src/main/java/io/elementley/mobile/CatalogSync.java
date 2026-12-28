package io.elementley.mobile;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.os.SystemClock;

/** Keep a user-started transfer running when the phone locks. No account data in the notification. */
public final class CatalogSync extends Service {
    private static final String CHANNEL = "library-load";
    private static final int ID = 372;
    private PowerManager.WakeLock wake;
    private long lastUpdate;
    private Library library;

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        library = (Library) getApplication();
        NotificationManager manager = getSystemService(NotificationManager.class);
        manager.createNotificationChannel(new NotificationChannel(CHANNEL, "Library loading",
                NotificationManager.IMPORTANCE_LOW));
        if (!showNotification()) {
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        if (!library.loading()) {
            finish();
            return START_NOT_STICKY;
        }
        library.service = this;
        if (wake == null) {
            wake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,
                    "Elementley:CatalogSync");
            wake.setReferenceCounted(false);
            wake.acquire(30 * 60 * 1000L);
        }
        return START_NOT_STICKY;
    }

    private boolean showNotification() {
        try {
            Notification notification = notification();
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            } else {
                startForeground(ID, notification);
            }
            return true;
        } catch (IllegalStateException | SecurityException restricted) {
            // Foreground-service time budget or background launch restrictions. The UI can continue.
            return false;
        }
    }

    private Notification notification() {
        Intent open = new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        return new Notification.Builder(this, CHANNEL)
                .setSmallIcon(R.drawable.ic_library)
                .setContentTitle("Loading Elementley library")
                .setContentText(library.loadMessage)
                .setProgress(library.total, library.completed, library.total == 0)
                .setOngoing(true).setOnlyAlertOnce(true)
                .setContentIntent(PendingIntent.getActivity(this, 0, open, PendingIntent.FLAG_IMMUTABLE))
                .build();
    }

    void update() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastUpdate < 2000) return;
        lastUpdate = now;
        if (getSystemService(NotificationManager.class).areNotificationsEnabled()) showNotification();
    }

    @Override public void onTimeout(int startId, int fgsType) {
        library.pauseLoad();
        finish();
    }

    void finish() {
        release();
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void release() {
        if (library != null && library.service == this) library.service = null;
        if (wake != null && wake.isHeld()) wake.release();
        wake = null;
    }

    @Override public void onDestroy() {
        release();
        super.onDestroy();
    }
}

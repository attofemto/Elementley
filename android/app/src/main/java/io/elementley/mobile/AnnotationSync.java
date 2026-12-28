package io.elementley.mobile;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.Build;

import java.io.IOException;
import java.util.Arrays;
import java.util.concurrent.TimeUnit;

import okhttp3.OkHttpClient;

/** A persisted job survives process death and reboot. Bind every upload to the chosen route. */
public final class AnnotationSync extends JobService {
    private static final int ID = 371;
    private volatile JobParameters current;
    private OkHttpClient client;
    private ConnectivityManager.NetworkCallback callback;

    static boolean schedule(Context context, boolean retryNow) {
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        if (!retryNow && scheduler.getPendingJob(ID) != null) return true;
        JobInfo.Builder job = new JobInfo.Builder(ID, new ComponentName(context, AnnotationSync.class))
                .setPersisted(true).setBackoffCriteria(30000, JobInfo.BACKOFF_POLICY_EXPONENTIAL);
        if (Build.VERSION.SDK_INT >= 28) {
            job.setRequiredNetwork(new NetworkRequest.Builder()
                    .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                    .removeCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET).build());
        } else {
            // API 26–27 cannot express Wi-Fi in JobInfo. The transport gate below still applies.
            job.setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY);
        }
        return scheduler.schedule(job.build()) == JobScheduler.RESULT_SUCCESS;
    }

    static boolean eligible(ConnectivityManager manager, Network network) {
        if (network == null || !network.equals(manager.getActiveNetwork())) return false;
        return wifi(manager.getNetworkCapabilities(network));
    }

    static boolean wifi(NetworkCapabilities caps) {
        return caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                && !caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR);
    }

    @Override public boolean onStartJob(JobParameters params) {
        ConnectivityManager manager = getSystemService(ConnectivityManager.class);
        Network assigned = Build.VERSION.SDK_INT >= 28 ? params.getNetwork() : manager.getActiveNetwork();
        Network active = manager.getActiveNetwork();
        NetworkCapabilities activeCaps = manager.getNetworkCapabilities(active);
        // The job can be matched against the physical Wi-Fi under a VPN. Keep private
        // Nextcloud routes on the VPN, with the same Wi-Fi-only checks on every request.
        Network network = activeCaps != null && activeCaps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
                ? active : assigned;
        if (!eligible(manager, network)) {
            // Android can relax job constraints. Never fall back to another route.
            new android.os.Handler(getMainLooper()).post(() -> jobFinished(params, true));
            return true;
        }
        current = params;
        OkHttpClient bound = new OkHttpClient.Builder()
                .socketFactory(network.getSocketFactory())
                .dns(host -> Arrays.asList(network.getAllByName(host)))
                .callTimeout(45, TimeUnit.SECONDS)
                .addInterceptor(chain -> {
                    if (current != params || !eligible(manager, network)) throw new IOException("Waiting for Wi-Fi.");
                    return chain.proceed(chain.request());
                }).build();
        client = bound;
        callback = new ConnectivityManager.NetworkCallback() {
            @Override public void onLost(Network lost) {
                if (lost.equals(network)) bound.dispatcher().cancelAll();
            }

            @Override public void onCapabilitiesChanged(Network changed, NetworkCapabilities caps) {
                if (!eligible(manager, network)) bound.dispatcher().cancelAll();
            }
        };
        manager.registerDefaultNetworkCallback(callback);
        Library library = (Library) getApplication();
        library.uploadAnnotations(bound, retry -> {
            if (current != params) return;
            release();
            jobFinished(params, retry);
            if (!retry && library.pending > 0) library.requestUpload(true);
        });
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        if (current == params) release();
        return true;
    }

    private void release() {
        current = null;
        getSystemService(ConnectivityManager.class).unregisterNetworkCallback(callback);
        client.dispatcher().cancelAll();
        client.connectionPool().evictAll();
        client = null;
        callback = null;
    }
}

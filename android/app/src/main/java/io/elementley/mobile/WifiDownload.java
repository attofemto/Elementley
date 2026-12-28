package io.elementley.mobile;

import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;

import java.io.File;
import java.io.IOException;
import java.util.Arrays;
import java.util.concurrent.TimeUnit;

import okhttp3.Call;
import okhttp3.OkHttpClient;

/** One PDF requested on Wi-Fi without permission to switch to mobile data. */
final class WifiDownload extends ConnectivityManager.NetworkCallback {
    private static final String STOPPED = "Wi-Fi connection changed. Tap the PDF again to retry.";
    private final ConnectivityManager manager;
    private final Network network;
    private volatile boolean stopped;
    private volatile Call call;

    WifiDownload(ConnectivityManager manager, Network network) {
        this.manager = manager;
        this.network = network;
    }

    File fetch(Dav account, String digest, File temporary) throws IOException {
        // Keep private VPN routes intact. The same VPN may change its underlying
        // transport while a response is streaming, even if its Network ID stays put.
        if (!AnnotationSync.eligible(manager, network)) throw new IOException(STOPPED);
        OkHttpClient bound = new OkHttpClient.Builder()
                .socketFactory(network.getSocketFactory())
                .dns(host -> Arrays.asList(network.getAllByName(host)))
                .readTimeout(60, TimeUnit.SECONDS)
                .addInterceptor(chain -> {
                    call = chain.call();
                    if (stopped || !AnnotationSync.eligible(manager, network)) throw new IOException(STOPPED);
                    return chain.proceed(chain.request());
                }).build();
        manager.registerDefaultNetworkCallback(this);
        try {
            return account.downloadVia(bound, digest, temporary);
        } catch (IOException failure) {
            if (stopped || !AnnotationSync.eligible(manager, network)) throw new IOException(STOPPED, failure);
            throw failure;
        } finally {
            manager.unregisterNetworkCallback(this);
            bound.connectionPool().evictAll();
            call = null;
        }
    }

    private void stop() {
        stopped = true;
        // A synchronous call can leave the dispatcher before its body has been read.
        Call active = call;
        if (active != null) active.cancel();
    }

    @Override public void onAvailable(Network active) {
        if (!network.equals(active)) stop();
    }

    @Override public void onLost(Network lost) {
        if (network.equals(lost)) stop();
    }

    @Override public void onCapabilitiesChanged(Network changed, NetworkCapabilities caps) {
        if (network.equals(changed) && !AnnotationSync.wifi(caps)) stop();
    }
}

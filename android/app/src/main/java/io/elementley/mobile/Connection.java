package io.elementley.mobile;

import android.content.Context;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.AtomicFile;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.security.KeyStore;
import java.util.Arrays;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

import static java.nio.charset.StandardCharsets.UTF_8;

final class Connection {
    // Keep the original private alias so upgrades can decrypt existing sign-ins.
    private static final String KEY = "elementley-nextcloud";
    private static final String STORE = "AndroidKeyStore";
    private static final String AES = "AES/GCM/NoPadding";
    private final AtomicFile settings;
    String libraryId;

    Connection(Context context) {
        settings = new AtomicFile(new File(context.getNoBackupFilesDir(), "connection"));
    }

    private static KeyStore keyStore() throws Exception {
        KeyStore store = KeyStore.getInstance(STORE);
        store.load(null);
        return store;
    }

    private static SecretKey key() throws Exception {
        SecretKey existing = (SecretKey) keyStore().getKey(KEY, null);
        if (existing != null) return existing;
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, STORE);
        generator.init(new KeyGenParameterSpec.Builder(KEY,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
        return generator.generateKey();
    }

    void save(String url, String username, String password, String library) throws Exception {
        byte[] bytes = new JSONObject().put("endpointVersion", 2).put("url", url).put("username", username)
                .put("password", password).put("library", library).toString().getBytes(UTF_8);
        Cipher cipher = Cipher.getInstance(AES);
        cipher.init(Cipher.ENCRYPT_MODE, key());
        byte[] encrypted = cipher.doFinal(bytes);
        FileOutputStream output = settings.startWrite();
        try {
            output.write(cipher.getIV());
            output.write(encrypted);
            settings.finishWrite(output);
            libraryId = library;
        } catch (Exception error) {
            settings.failWrite(output);
            throw error;
        }
    }

    Dav load() throws Exception {
        if (!settings.getBaseFile().exists()) return null;
        byte[] encrypted = settings.readFully();
        Cipher cipher = Cipher.getInstance(AES);
        cipher.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, Arrays.copyOf(encrypted, 12)));
        JSONObject config = new JSONObject(new String(cipher.doFinal(encrypted, 12, encrypted.length - 12), UTF_8));
        libraryId = config.optString("library", "");
        return Dav.saved(config);
    }

    void clear() throws Exception {
        settings.delete();
        libraryId = null;
        keyStore().deleteEntry(KEY);
    }
}

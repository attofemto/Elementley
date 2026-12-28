package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CompletionService;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorCompletionService;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import okhttp3.Credentials;
import okhttp3.HttpUrl;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Metadata and selected PDFs are read on demand. Only the Wi-Fi session can publish annotations. */
public final class Dav {
    public interface Progress {
        void update(int completed, int total);
    }

    private static final Pattern IDENTIFIER = Pattern.compile("[0-9a-f]{32}");
    private static final Pattern DIGEST = Pattern.compile("[0-9a-f]{64}");
    private static final Pattern SHARE = Pattern.compile("(.*?)/(?:index[.]php/)?s/([A-Za-z0-9_-]+)");
    private static final Pattern ENTRY = Pattern.compile("([0-9a-f]{32})/([0-9]{20})-([0-9a-f]{64})[.]json");
    private static final RequestBody PROPERTIES = RequestBody.create(
            "<d:propfind xmlns:d=\"DAV:\"><d:prop><d:resourcetype/></d:prop></d:propfind>",
            MediaType.parse("application/xml"));
    private static final int MAX_RECORD_BYTES = 64 * 1024 * 1024;
    private static final int WORKERS = 4;
    private static final String INDEX = "catalog.index";
    private final OkHttpClient client;
    private final HttpUrl root;
    private final String authorization;
    private final boolean canPublish;
    private Remote uploadSnapshot;

    public Dav(String url, String username, String password) throws IOException {
        client = new OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
                .readTimeout(60, TimeUnit.SECONDS).build();
        canPublish = false;
        HttpUrl parsed = HttpUrl.parse(url.trim());
        if (parsed == null || (!parsed.isHttps() && !parsed.host().equals("127.0.0.1"))
                || !parsed.username().isEmpty()
                || !parsed.password().isEmpty() || parsed.query() != null || parsed.fragment() != null
                || parsed.encodedPath().matches("/+")) {
            throw new IOException("Enter an HTTPS Nextcloud folder or share link without embedded credentials.");
        }
        String path = parsed.encodedPath().replaceFirst("/+$", "");
        Matcher share = SHARE.matcher(path);
        if (!path.contains("/remote.php/")) {
            if (!path.contains("/public.php/") && share.matches()) {
                path = share.group(1) + "/public.php/dav/files/" + share.group(2);
                username = "anonymous";
            } else if (path.matches(".*/public[.]php/dav/files/[A-Za-z0-9_-]+(?:/.*)?")) {
                username = "anonymous";
            }
        }
        root = parsed.newBuilder().encodedPath(path + "/").build();
        authorization = Credentials.basic(username, password, UTF_8);
    }

    private Dav(Dav source, OkHttpClient bound) {
        root = source.root;
        authorization = source.authorization;
        client = bound.newBuilder().followRedirects(false).followSslRedirects(false).build();
        canPublish = true;
    }

    /** One network-bound client and remote snapshot per serial Wi-Fi upload job. */
    Dav withClient(OkHttpClient bound) {
        return new Dav(this, bound);
    }

    private HttpUrl url(String path) {
        return root.newBuilder().addPathSegments(path).build();
    }

    private Request.Builder request(String path) {
        return new Request.Builder().url(url(path)).header("Authorization", authorization)
                .header("X-Requested-With", "XMLHttpRequest");
    }

    private Response execute(Request.Builder request, int... accepted) throws IOException {
        Request built = request.build();
        Response response = client.newCall(built).execute();
        int code = response.code();
        for (int expected : accepted) if (code == expected) return response;
        response.close();
        if (code == 401 || code == 403) throw new IOException("Check the Nextcloud credentials and folder permissions.");
        if (code == 404 && built.url().equals(url("library.json"))) {
            throw new IOException("Choose the Elementley sync folder. Sync it from the desktop app first.");
        }
        if (code >= 300 && code < 400) throw new IOException("Enter the final Nextcloud URL without a redirect.");
        throw new IOException("Nextcloud could not complete the request (HTTP " + code + ").");
    }

    private static byte[] readMetadata(InputStream source) throws IOException {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        byte[] buffer = new byte[16384];
        int count;
        while ((count = source.read(buffer)) != -1) {
            if (bytes.size() + count > MAX_RECORD_BYTES) throw new IOException("Oversized library record.");
            bytes.write(buffer, 0, count);
        }
        return bytes.toByteArray();
    }

    private byte[] get(String path) throws IOException {
        try (Response response = execute(request(path), 200)) {
            return readMetadata(response.body().byteStream());
        }
    }

    private List<String> list(String path, boolean folders) throws IOException {
        try (Response response = execute(request(path).method("PROPFIND", PROPERTIES).header("Depth", "1"), 207)) {
            return DavListing.parse(response.request().url(), folders, readMetadata(response.body().byteStream()));
        }
    }

    private static JSONObject parse(byte[] raw) throws IOException {
        try {
            return new JSONObject(new String(raw, UTF_8));
        } catch (JSONException e) {
            throw new IOException("Invalid library metadata.", e);
        }
    }

    private static String checkLibraryId(String id) throws IOException {
        if (id == null || !IDENTIFIER.matcher(id).matches()) throw new IOException("Invalid library ID.");
        return id;
    }

    public static String libraryId(File directory) throws IOException {
        File index = new File(directory, INDEX);
        if (!index.isFile()) return null;
        try (BufferedReader reader = Files.newBufferedReader(index.toPath(), UTF_8)) {
            return checkLibraryId(reader.readLine());
        }
    }

    private static class Entry {
        final String path;
        final String actor;
        final long seq;
        final String id;

        Entry(Matcher entry) throws IOException {
            path = entry.group();
            actor = entry.group(1);
            id = entry.group(3);
            try {
                seq = Long.parseLong(entry.group(2));
            } catch (NumberFormatException e) {
                throw new IOException("Invalid device sequence.", e);
            }
            if (seq < 1) throw new IOException("Invalid device sequence.");
        }

        File file(File directory) {
            return new File(directory, id + ".json");
        }

        JSONObject verify(byte[] bytes, String library) throws IOException {
            // Python hashes the canonical UTF-8 bytes before inserting the sorted id
            // field. Keep original Unicode and floating-point coordinate spellings.
            byte[] start = ("{\"actor\":\"" + actor + "\",").getBytes(UTF_8);
            byte[] field = ("\"id\":\"" + id + "\",").getBytes(UTF_8);
            int after = start.length + field.length;
            if (bytes.length < after) throw new IOException("Truncated library record.");
            for (int i = 0; i < start.length; i++) {
                if (bytes[i] != start[i]) throw new IOException("Invalid library record actor.");
            }
            for (int i = 0; i < field.length; i++) {
                if (bytes[start.length + i] != field[i]) throw new IOException("Invalid library record ID.");
            }
            MessageDigest hash = sha();
            hash.update(start);
            hash.update(bytes, after, bytes.length - after);
            if (!hex(hash.digest()).equals(id)) throw new IOException("Library record SHA-256 mismatch.");
            JSONObject change = parse(bytes);
            Object sequence = change.opt("seq");
            if (change.length() != 6 || !library.equals(change.opt("library"))
                    || !id.equals(change.opt("id")) || !actor.equals(change.opt("actor"))
                    || !(sequence instanceof Integer || sequence instanceof Long)
                    || ((Number) sequence).longValue() != seq || change.optJSONArray("ops") == null
                    || change.optJSONArray("parents") == null) {
                throw new IOException("Library record identity mismatch.");
            }
            return change;
        }

        JSONObject read(File directory, String library) throws IOException {
            try (InputStream source = new FileInputStream(file(directory))) {
                return verify(readMetadata(source), library);
            }
        }
    }

    public static Catalog cached(File directory) throws IOException {
        File index = new File(directory, INDEX);
        if (!index.isFile()) return new Catalog();
        List<JSONObject> changes = new ArrayList<>();
        try (BufferedReader reader = Files.newBufferedReader(index.toPath(), UTF_8)) {
            String library = checkLibraryId(reader.readLine());
            String line;
            while ((line = reader.readLine()) != null) {
                Matcher entry = ENTRY.matcher(line);
                if (!entry.matches()) throw new IOException("Invalid local library index.");
                changes.add(new Entry(entry).read(directory, library));
            }
        }
        return AnnotationOutbox.project(directory, changes);
    }

    private static void publish(File target, byte[] raw) throws IOException {
        File temporary = File.createTempFile("catalog-", ".part", target.getParentFile());
        try {
            Files.write(temporary.toPath(), raw);
            Files.move(temporary.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE,
                    StandardCopyOption.REPLACE_EXISTING);
        } finally {
            temporary.delete();
        }
    }

    private static final class Loaded {
        final Entry entry;
        final JSONObject change;
        final byte[] downloaded;

        Loaded(Entry entry, JSONObject change, byte[] downloaded) {
            this.entry = entry;
            this.change = change;
            this.downloaded = downloaded;
        }
    }

    private Loaded readOrFetch(Entry entry, File directory, String library) throws IOException {
        if (entry.file(directory).isFile()) {
            try {
                return new Loaded(entry, entry.read(directory, library), null);
            } catch (IOException damaged) {
                // Repair a damaged local copy only after verifying its replacement.
            }
        }
        byte[] bytes = get("commits/" + entry.path);
        return new Loaded(entry, entry.verify(bytes, library), bytes);
    }

    private String remoteLibrary() throws IOException {
        JSONObject descriptor = parse(get("library.json"));
        if (!Integer.valueOf(1).equals(descriptor.opt("format"))) throw new IOException("Unsupported library format.");
        return checkLibraryId(descriptor.optString("library"));
    }

    private static final class Remote {
        final Set<String> ids = new HashSet<>();
        final Map<String, Map<Long, String>> actors = new HashMap<>();
        final List<Entry> entries = new ArrayList<>();

        void add(Entry entry) throws IOException {
            if (!ids.add(entry.id) || actors.get(entry.actor).put(entry.seq, entry.id) != null) {
                throw new IOException("Duplicate library change or conflicting device sequence.");
            }
            entries.add(entry);
        }
    }

    private Remote scan() throws IOException {
        Remote remote = new Remote();
        for (String actor : list("commits", true)) {
            if (!IDENTIFIER.matcher(actor).matches()) continue;
            remote.actors.put(actor, new HashMap<>());
            for (String name : list("commits/" + actor, false)) {
                Matcher match = ENTRY.matcher(actor + "/" + name);
                if (match.matches()) remote.add(new Entry(match));
            }
        }
        return remote;
    }

    private static Entry annotationEntry(JSONObject change, byte[] raw) throws IOException {
        String path = String.format(Locale.ROOT, "%s/%020d-%s.json", change.optString("actor"),
                change.optLong("seq"), change.optString("id"));
        Matcher match = ENTRY.matcher(path);
        if (!match.matches()) throw new IOException("Invalid queued annotation identity.");
        Entry entry = new Entry(match);
        entry.verify(raw, checkLibraryId(change.optString("library")));
        JSONArray ops = change.optJSONArray("ops");
        JSONObject op = ops.optJSONObject(0);
        JSONObject data = op == null ? null : op.optJSONObject("value");
        if (ops.length() != 1 || data == null || op.length() != 4
                || !"annotation".equals(op.optString("entity")) || !"data".equals(op.optString("field"))
                || !IDENTIFIER.matcher(op.optString("key")).matches()
                || !IDENTIFIER.matcher(data.optString("attachment")).matches()
                || !DIGEST.matcher(data.optString("base")).matches()
                || !("note".equals(data.optString("type")) || "highlight".equals(data.optString("type")))) {
            throw new IOException("Only new PDF notes and highlights can be uploaded.");
        }
        return entry;
    }

    /** Publish the exact queued bytes. The local queue is retired by a successful refresh. */
    void publish(byte[] raw) throws IOException {
        if (!canPublish) throw new IOException("Wait for a Wi-Fi connection before publishing annotations.");
        if (raw.length > MAX_RECORD_BYTES) throw new IOException("Oversized annotation.");
        JSONObject change = parse(raw);
        Entry entry = annotationEntry(change, raw);
        if (!remoteLibrary().equals(change.optString("library"))) {
            throw new IOException("The queued annotation belongs to a different library.");
        }
        if (uploadSnapshot == null) uploadSnapshot = scan();
        JSONArray parents = change.optJSONArray("parents");
        if (parents.length() == 0) throw new IOException("Missing annotation history.");
        for (int i = 0; i < parents.length(); i++) {
            if (!uploadSnapshot.ids.contains(parents.optString(i))) {
                throw new IOException("Nextcloud is missing a change required by this annotation.");
            }
        }
        String target = "commits/" + entry.path;
        Map<Long, String> sequences = uploadSnapshot.actors.get(entry.actor);
        if (sequences != null && sequences.containsKey(entry.seq)) {
            if (!entry.id.equals(sequences.get(entry.seq))) {
                throw new IOException("Nextcloud has a conflicting change from this device.");
            }
            verifyBytes(target, raw);
            return;
        }
        long known = sequences == null ? 0 : sequences.size();
        if (entry.seq != known + 1 || (known > 0 && !sequences.containsKey(known))) {
            throw new IOException("Nextcloud is missing an earlier annotation from this device.");
        }
        String base = change.optJSONArray("ops").optJSONObject(0).optJSONObject("value").optString("base");
        // The desktop has already published the immutable PDF. Never transfer its bytes here.
        execute(request("objects/" + base + ".pdf").head(), 200).close();
        if (sequences == null) {
            try (Response response = execute(request("commits/" + entry.actor).method("MKCOL", null), 201, 405)) {
                if (response.code() == 405) {
                    // Someone created this device directory since the scan. Retry against a fresh listing.
                    uploadSnapshot = null;
                    throw new IOException("The Nextcloud device folder changed. Retry annotation sync.");
                }
            }
            uploadSnapshot.actors.put(entry.actor, new HashMap<>());
        }
        publishImmutable(target, raw);
        uploadSnapshot.add(entry);
    }

    private void verifyBytes(String path, byte[] expected) throws IOException {
        if (!Arrays.equals(expected, get(path))) throw new IOException("Nextcloud annotation verification failed.");
    }

    private void publishImmutable(String target, byte[] raw) throws IOException {
        String stage = "staging/" + UUID.randomUUID().toString().replace("-", "");
        RequestBody body = RequestBody.create(raw, MediaType.parse("application/json"));
        execute(request(stage).put(body).header("If-None-Match", "*"), 200, 201, 204).close();
        boolean moved = false;
        try {
            verifyBytes(stage, raw);
            Request.Builder move = request(stage).method("MOVE", null)
                    .header("Destination", url(target).toString()).header("Overwrite", "F");
            try (Response response = execute(move, 201, 204, 412)) {
                moved = response.code() != 412;
            } catch (IOException uncertain) {
                // A lost MOVE response is safe to accept only if the immutable target matches.
                try {
                    verifyBytes(target, raw);
                    return;
                } catch (IOException unavailable) {
                    uncertain.addSuppressed(unavailable);
                    throw uncertain;
                }
            }
            verifyBytes(target, raw);
        } finally {
            if (!moved) {
                try {
                    execute(request(stage).delete(), 200, 204, 404).close();
                } catch (IOException ignored) {
                    // The private staging object is never enumerated by desktop or mobile clients.
                }
            }
        }
    }

    public Catalog refresh(File directory, Progress progress) throws IOException {
        String library = remoteLibrary();
        String previous = libraryId(directory);
        if (previous != null && !previous.equals(library)) {
            throw new IOException("This folder contains a different library. Disconnect before switching libraries.");
        }
        Files.createDirectories(directory.toPath());
        Remote remote = scan();
        List<Entry> entries = remote.entries;
        File index = new File(directory, INDEX);
        if (previous != null) {
            Set<String> paths = new HashSet<>();
            for (Entry entry : entries) paths.add(entry.path);
            try (BufferedReader reader = Files.newBufferedReader(index.toPath(), UTF_8)) {
                reader.readLine();
                String path;
                while ((path = reader.readLine()) != null) {
                    if (!paths.contains(path)) throw new IOException("Nextcloud is missing a prior change. Retry refresh.");
                }
            }
        }
        List<JSONObject> changes = new ArrayList<>();
        ExecutorService workers = Executors.newFixedThreadPool(WORKERS);
        CompletionService<Loaded> pending = new ExecutorCompletionService<>(workers);
        try {
            if (progress != null) progress.update(0, entries.size());
            int submitted = 0;
            while (changes.size() < entries.size()) {
                while (submitted < entries.size() && submitted - changes.size() < WORKERS) {
                    Entry entry = entries.get(submitted++);
                    pending.submit(() -> readOrFetch(entry, directory, library));
                }
                // Only the owning queue mutates the cache, even when another worker
                // is still finishing a cancelled request during a disconnect.
                Loaded result = pending.take().get();
                if (result.downloaded != null) publish(result.entry.file(directory), result.downloaded);
                changes.add(result.change);
                if (progress != null) progress.update(changes.size(), entries.size());
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new InterruptedIOException("Library refresh cancelled.");
        } catch (ExecutionException failed) {
            if (failed.getCause() instanceof IOException) throw (IOException) failed.getCause();
            throw new IOException("Could not read the library metadata.", failed.getCause());
        } finally {
            workers.shutdownNow();
            if (changes.size() < entries.size()) client.dispatcher().cancelAll();
        }
        // Only a complete, replayable history replaces the previous offline index.
        Catalog catalog = AnnotationOutbox.project(directory, changes);
        StringBuilder manifest = new StringBuilder(library).append('\n');
        for (Entry entry : entries) manifest.append(entry.path).append('\n');
        publish(index, manifest.toString().getBytes(UTF_8));
        AnnotationOutbox.acknowledge(directory, remote.ids);
        return catalog;
    }

    private static MessageDigest sha() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException e) {
            throw new AssertionError(e);
        }
    }

    private static String hex(byte[] bytes) {
        StringBuilder text = new StringBuilder();
        for (byte b : bytes) {
            text.append(Character.forDigit((b >> 4) & 15, 16));
            text.append(Character.forDigit(b & 15, 16));
        }
        return text.toString();
    }

    private static String digest(InputStream input, FileOutputStream output) throws IOException {
        MessageDigest hash = sha();
        byte[] buffer = new byte[65536];
        int count;
        while ((count = input.read(buffer)) != -1) {
            if (Thread.currentThread().isInterrupted()) throw new InterruptedIOException("Download cancelled.");
            hash.update(buffer, 0, count);
            if (output != null) output.write(buffer, 0, count);
        }
        return hex(hash.digest());
    }

    public static String sha256(File file) throws IOException {
        try (InputStream input = new FileInputStream(file)) {
            return digest(input, null);
        }
    }

    /** Caller owns the verified temporary file. Only explicitly saved files should be retained. */
    public File download(String digest, File temporaryDir) throws IOException {
        if (!DIGEST.matcher(digest).matches()) throw new IOException("Invalid attachment reference.");
        Files.createDirectories(temporaryDir.toPath());
        File file = File.createTempFile("paper-", ".part", temporaryDir);
        try (Response response = execute(request("objects/" + digest + ".pdf"), 200);
             FileOutputStream out = new FileOutputStream(file)) {
            if (!digest.equals(digest(response.body().byteStream(), out))) {
                throw new IOException("PDF SHA-256 mismatch. Retry the download.");
            }
            return file;
        } catch (IOException | RuntimeException e) {
            file.delete();
            throw e;
        }
    }
}

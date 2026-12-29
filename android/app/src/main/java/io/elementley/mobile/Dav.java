package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.EOFException;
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
import java.util.Comparator;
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
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.Consumer;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import javax.net.ssl.SSLException;

import okhttp3.Call;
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
        default void stage(String message) {}
        default void loaded(String path, JSONObject verifiedChange) throws IOException {}
    }

    static final class TransientFailure extends IOException {
        TransientFailure(IOException cause) {
            super("The WebDAV server is temporarily unavailable. Verified changes are saved on this device.", cause);
        }
    }

    private static final class OversizedRecord extends IOException {
        OversizedRecord() { super("Oversized library record."); }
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
    private static final int MAX_RETRIES = 3;
    private static final String INDEX = "catalog.index";
    private final OkHttpClient client;
    private final HttpUrl root;
    private final String authorization;
    private final boolean canPublish;
    private final Set<Call> metadataCalls = new HashSet<>();
    private volatile boolean cancelled;
    private Remote uploadSnapshot;

    public Dav(String url, String username, String password) throws IOException {
        this(url, username, password, false);
    }

    static Dav saved(JSONObject config) throws IOException, JSONException {
        // Earlier profiles treated every short /s/token URL as a share even if
        // the user had filled in an account name. Keep their original route.
        return new Dav(config.getString("url"), config.getString("username"), config.getString("password"),
                config.optInt("endpointVersion", 1) == 1);
    }

    private Dav(String url, String username, String password, boolean legacyShares) throws IOException {
        client = new OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
                .readTimeout(60, TimeUnit.SECONDS).build();
        canPublish = false;
        HttpUrl parsed = HttpUrl.parse(url.trim());
        if (parsed == null || (!parsed.isHttps() && !parsed.host().equals("127.0.0.1"))
                || !parsed.username().isEmpty()
                || !parsed.password().isEmpty() || parsed.query() != null || parsed.fragment() != null
                || parsed.encodedPath().matches("/+")) {
            throw new IOException("Enter an HTTPS WebDAV folder URL or share link without embedded credentials.");
        }
        String path = parsed.encodedPath().replaceFirst("/+$", "");
        Matcher share = SHARE.matcher(path);
        if (!path.contains("/remote.php/")) {
            if (!path.contains("/public.php/") && share.matches()
                    && (legacyShares || username.isEmpty() || username.equals("anonymous")
                    || path.contains("/index.php/s/"))) {
                path = share.group(1) + "/public.php/dav/files/" + share.group(2);
                username = "anonymous";
            } else if (path.matches(".*/public[.]php/dav/files/[A-Za-z0-9_-]+(?:/.*)?")) {
                username = "anonymous";
            }
        }
        root = parsed.newBuilder().encodedPath(path + "/").build();
        authorization = Credentials.basic(username, password, UTF_8);
    }

    private Dav(Dav source, OkHttpClient bound, boolean publishAllowed) {
        root = source.root;
        authorization = source.authorization;
        client = bound.newBuilder().followRedirects(false).followSslRedirects(false).build();
        canPublish = publishAllowed;
    }

    /** One network-bound client and remote snapshot per serial Wi-Fi upload job. */
    Dav withClient(OkHttpClient bound) {
        return new Dav(this, bound, true);
    }

    /** Download a single PDF on a selected route with the normal read-only policy. */
    File downloadVia(OkHttpClient bound, String digest, File temporaryDir) throws IOException {
        return new Dav(this, bound, false).download(digest, temporaryDir);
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
        throw httpFailure(response);
    }

    private IOException httpFailure(Response response) {
        int code = response.code();
        if (code == 401) return new IOException("Check your WebDAV username and password or the share password.");
        if (code == 403) return new IOException("Access denied. Check the sync folder permissions.");
        if (code == 404 && response.request().url().equals(url("library.json"))) {
            return new IOException("Choose the Elementley sync folder. Sync it from the desktop app first.");
        }
        if (code >= 300 && code < 400) return new IOException("Enter the final WebDAV folder URL without a redirect.");
        if (code == 405 || (code == 200 && "PROPFIND".equals(response.request().method()))) {
            return new IOException("Check that the server supports WebDAV at this folder URL.");
        }
        return new IOException("The WebDAV request failed (HTTP " + code + ").");
    }

    // Cancel only the metadata reads for this session. A PDF or annotation upload
    // can use the same OkHttp dispatcher, so dispatcher.cancelAll() is too broad.
    void cancelRefresh() {
        cancelled = true;
        cancelReads();
    }

    private void cancelReads() {
        Call[] calls;
        synchronized (metadataCalls) {
            calls = metadataCalls.toArray(new Call[0]);
            metadataCalls.notifyAll();
        }
        for (Call call : calls) call.cancel();
    }

    private void checkCancelled() throws InterruptedIOException {
        if (cancelled || Thread.currentThread().isInterrupted()) {
            throw new InterruptedIOException("Library refresh cancelled.");
        }
    }

    private void waitForRetry(long delay) throws InterruptedIOException {
        synchronized (metadataCalls) {
            checkCancelled();
            try {
                metadataCalls.wait(delay);
            } catch (InterruptedException stopped) {
                Thread.currentThread().interrupt();
                throw new InterruptedIOException("Library refresh cancelled.");
            }
            checkCancelled();
        }
    }

    // Only retry idempotent metadata reads. XML, record and hash validation all
    // happen after this returns, so a bad response cannot trigger a retry loop.
    private byte[] metadata(Request request, int expected, Consumer<String> notice) throws IOException {
        for (int attempt = 0; ; attempt++) {
            Call call = client.newCall(request);
            if (!canPublish) call.timeout().timeout(90, TimeUnit.SECONDS);
            synchronized (metadataCalls) {
                checkCancelled();
                metadataCalls.add(call);
            }
            IOException failure;
            boolean retryable = true;
            long delay = 500L << attempt;
            try (Response response = call.execute()) {
                int code = response.code();
                if (code == expected) return readMetadata(response.body().byteStream(), response.body().contentLength());
                retryable = code == 408 || code == 429 || (code >= 500 && code < 600);
                String retryAfter = response.header("Retry-After");
                if (retryAfter != null && retryAfter.matches("[0-9]{1,6}")) {
                    delay = Math.max(delay, Long.parseLong(retryAfter) * 1000L);
                }
                failure = httpFailure(response);
            } catch (IOException problem) {
                failure = problem;
            } finally {
                synchronized (metadataCalls) {
                    metadataCalls.remove(call);
                }
            }
            checkCancelled();
            if (!retryable || canPublish || failure instanceof OversizedRecord || failure instanceof SSLException) {
                throw failure;
            }
            if (attempt == MAX_RETRIES || delay > 10000) throw new TransientFailure(failure);
            if (notice != null) notice.accept("Retrying connection…  " + (attempt + 1) + " / " + MAX_RETRIES);
            waitForRetry(delay);
        }
    }

    private static byte[] readMetadata(InputStream source, long length) throws IOException {
        if (length > MAX_RECORD_BYTES) throw new OversizedRecord();
        // Most entries have a Content-Length or a known local size. Allocate once
        // instead of retaining a growing buffer and a second copy of the record.
        if (length >= 0) {
            byte[] result = new byte[(int) length];
            for (int offset = 0; offset < length;) {
                int count = source.read(result, offset, result.length - offset);
                if (count < 0) throw new EOFException("Incomplete WebDAV response.");
                offset += count;
            }
            return result;
        }
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int count;
        while ((count = source.read(buffer)) != -1) {
            if (bytes.size() + count > MAX_RECORD_BYTES) throw new OversizedRecord();
            bytes.write(buffer, 0, count);
        }
        return bytes.toByteArray();
    }

    private byte[] get(String path) throws IOException {
        try (Response response = execute(request(path), 200)) {
            return readMetadata(response.body().byteStream(), response.body().contentLength());
        }
    }

    private List<String> list(String path, boolean folders, Progress progress) throws IOException {
        Request request = request(path).method("PROPFIND", PROPERTIES).header("Depth", "1").build();
        byte[] bytes = metadata(request, 207, progress == null ? null : progress::stage);
        checkCancelled();
        return DavListing.parse(request.url(), folders, bytes);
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
            JSONObject change;
            try {
                change = History.parse(bytes);
            } catch (JSONException invalid) {
                throw new IOException("Invalid library metadata.", invalid);
            }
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
            try (FileInputStream source = new FileInputStream(file(directory))) {
                return verify(readMetadata(source, source.getChannel().size()), library);
            }
        }
    }

    public static Catalog cached(File directory) throws IOException {
        File index = new File(directory, INDEX);
        if (!index.isFile()) return new Catalog();
        return AnnotationOutbox.project(directory, readIndex(directory, index));
    }

    // A verified, causally closed preview is readable but cannot be used to
    // acknowledge queued annotations or as the base for a new annotation.
    static Catalog preview(File directory, File previewIndex) throws IOException {
        try {
            return Catalog.from(readIndex(directory, previewIndex));
        } catch (JSONException invalid) {
            throw new IOException("Invalid library preview.", invalid);
        }
    }

    private static List<JSONObject> readIndex(File directory, File index) throws IOException {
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
        return changes;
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

    private Loaded readOrFetch(Entry entry, File directory, String library, Consumer<String> retry) throws IOException {
        checkCancelled();
        if (entry.file(directory).isFile()) {
            try {
                return new Loaded(entry, entry.read(directory, library), null);
            } catch (IOException damaged) {
                // Repair a damaged local copy only after verifying its replacement.
            }
        }
        byte[] bytes = metadata(request("commits/" + entry.path).build(), 200, retry);
        checkCancelled();
        return new Loaded(entry, entry.verify(bytes, library), bytes);
    }

    private String remoteLibrary(Progress progress) throws IOException {
        JSONObject descriptor = parse(metadata(request("library.json").build(), 200,
                progress == null ? null : progress::stage));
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

    private Remote scan(Progress progress) throws IOException {
        Remote remote = new Remote();
        if (progress != null) progress.stage("Scanning the sync folder…");
        List<String> actors = list("commits", true, progress);
        actors.removeIf(actor -> !IDENTIFIER.matcher(actor).matches());
        for (String actor : actors) {
            checkCancelled();
            if (progress != null) progress.stage("Scanning device " + (remote.actors.size() + 1)
                    + " / " + actors.size() + " · " + remote.entries.size() + " changes found");
            remote.actors.put(actor, new HashMap<>());
            for (String name : list("commits/" + actor, false, progress)) {
                checkCancelled();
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
        if (!remoteLibrary(null).equals(change.optString("library"))) {
            throw new IOException("The queued annotation belongs to a different library.");
        }
        if (uploadSnapshot == null) uploadSnapshot = scan(null);
        JSONArray parents = change.optJSONArray("parents");
        if (parents.length() == 0) throw new IOException("Missing annotation history.");
        for (int i = 0; i < parents.length(); i++) {
            if (!uploadSnapshot.ids.contains(parents.optString(i))) {
                throw new IOException("The server is missing a change required by this annotation.");
            }
        }
        String target = "commits/" + entry.path;
        Map<Long, String> sequences = uploadSnapshot.actors.get(entry.actor);
        if (sequences != null && sequences.containsKey(entry.seq)) {
            if (!entry.id.equals(sequences.get(entry.seq))) {
                throw new IOException("The server has a conflicting change from this device.");
            }
            verifyBytes(target, raw);
            return;
        }
        long known = sequences == null ? 0 : sequences.size();
        if (entry.seq != known + 1 || (known > 0 && !sequences.containsKey(known))) {
            throw new IOException("The server is missing an earlier annotation from this device.");
        }
        String base = change.optJSONArray("ops").optJSONObject(0).optJSONObject("value").optString("base");
        // The desktop has already published the immutable PDF. Never transfer its bytes here.
        execute(request("objects/" + base + ".pdf").head(), 200).close();
        if (sequences == null) {
            try (Response response = execute(request("commits/" + entry.actor).method("MKCOL", null), 201, 405)) {
                if (response.code() == 405) {
                    // Someone created this device directory since the scan. Retry against a fresh listing.
                    uploadSnapshot = null;
                    throw new IOException("The device folder on the server changed. Retry annotation sync.");
                }
            }
            uploadSnapshot.actors.put(entry.actor, new HashMap<>());
        }
        publishImmutable(target, raw);
        uploadSnapshot.add(entry);
    }

    private void verifyBytes(String path, byte[] expected) throws IOException {
        if (!Arrays.equals(expected, get(path))) throw new IOException("Could not verify the annotation on the server.");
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

    String checkLibrary(File directory) throws IOException {
        return checkLibrary(directory, null);
    }

    String checkLibrary(File directory, Progress progress) throws IOException {
        checkCancelled();
        String library = remoteLibrary(progress);
        checkCancelled();
        checkLocalLibrary(directory, library);
        return library;
    }

    private static void checkLocalLibrary(File directory, String library) throws IOException {
        String previous = libraryId(directory);
        if (previous != null && !previous.equals(library)) {
            throw new IOException("This folder contains a different library. Disconnect before switching libraries.");
        }
    }

    public Catalog refresh(File directory, Progress progress) throws IOException {
        return refresh(directory, progress, checkLibrary(directory, progress));
    }

    Catalog refresh(File directory, Progress progress, String library) throws IOException {
        checkCancelled();
        checkLocalLibrary(directory, checkLibraryId(library));
        Files.createDirectories(directory.toPath());
        Remote remote = scan(progress);
        List<Entry> entries = remote.entries;
        // DAV does not define a listing order. Start older changes first so
        // progressive readers can resolve parents without waiting for the tail.
        entries.sort(Comparator.comparingLong((Entry entry) -> entry.seq).thenComparing(entry -> entry.actor));
        File index = new File(directory, INDEX);
        if (index.isFile()) {
            Set<String> paths = new HashSet<>();
            for (Entry entry : entries) paths.add(entry.path);
            try (BufferedReader reader = Files.newBufferedReader(index.toPath(), UTF_8)) {
                reader.readLine();
                String path;
                while ((path = reader.readLine()) != null) {
                    checkCancelled();
                    if (!paths.contains(path)) throw new IOException("The server is missing a prior change. Retry refresh.");
                }
            }
        }
        List<JSONObject> changes = new ArrayList<>();
        ExecutorService workers = Executors.newFixedThreadPool(WORKERS);
        CompletionService<Loaded> pending = new ExecutorCompletionService<>(workers);
        AtomicReference<String> notice = new AtomicReference<>();
        try {
            if (progress != null) progress.update(0, entries.size());
            int submitted = 0;
            while (changes.size() < entries.size()) {
                checkCancelled();
                while (submitted < entries.size() && submitted - changes.size() < WORKERS) {
                    Entry entry = entries.get(submitted++);
                    pending.submit(() -> readOrFetch(entry, directory, library, notice::set));
                }
                // Only the owning queue mutates the cache, even when another worker
                // is still finishing a cancelled request during a disconnect.
                String message = notice.getAndSet(null);
                if (progress != null && message != null) progress.stage(message);
                Future<Loaded> done = pending.poll(250, TimeUnit.MILLISECONDS);
                if (done == null) continue;
                Loaded result = done.get();
                checkCancelled();
                if (result.downloaded != null) publish(result.entry.file(directory), result.downloaded);
                changes.add(result.change);
                if (progress != null) {
                    progress.loaded(result.entry.path, result.change);
                    progress.update(changes.size(), entries.size());
                }
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new InterruptedIOException("Library refresh cancelled.");
        } catch (ExecutionException failed) {
            if (failed.getCause() instanceof IOException) throw (IOException) failed.getCause();
            throw new IOException("Could not read the library metadata.", failed.getCause());
        } finally {
            workers.shutdownNow();
            if (changes.size() < entries.size()) cancelReads();
        }
        // Only a complete, replayable history replaces the previous offline index.
        checkCancelled();
        if (progress != null) progress.stage("Building library…");
        checkCancelled();
        Catalog catalog = AnnotationOutbox.project(directory, changes);
        StringBuilder manifest = new StringBuilder(library).append('\n');
        for (Entry entry : entries) manifest.append(entry.path).append('\n');
        checkCancelled();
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

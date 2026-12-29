package io.elementley.mobile;

import org.json.JSONObject;

import org.junit.After;
import org.junit.Before;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.InetAddress;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

import okhttp3.Credentials;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okhttp3.mockwebserver.Dispatcher;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.MockWebServer;
import okhttp3.mockwebserver.RecordedRequest;
import okhttp3.mockwebserver.SocketPolicy;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.junit.Assert.*;

/** Exercise the real network client against a disposable, read-only Elementley DAV folder. */
public class DavTest {
    private static final String LIBRARY = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    private static final String ACTOR = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    private static final String PAPER = "cccccccccccccccccccccccccccccccc";
    private static final String PDF = "%PDF-1.7\nSynthetic content\n%%EOF";
    private static final String SHARE = "/cloud/public.php/dav/files/a-b_c";
    private final Map<String, String> commits = new ConcurrentHashMap<>();
    private final Map<String, MockResponse> failOnce = new ConcurrentHashMap<>();
    private final AtomicInteger metadataRequests = new AtomicInteger();
    private final AtomicInteger objectRequests = new AtomicInteger();
    private volatile String root = SHARE;
    private volatile String user = "anonymous";
    private volatile String library = LIBRARY;
    private volatile String pdf = PDF;
    private volatile boolean redirect;
    private volatile boolean badXml;
    private MockWebServer server;
    private Dav dav;
    private String origin;
    private String digest;
    private File directory;
    @Rule public TemporaryFolder temp = new TemporaryFolder();

    @Before public void start() throws Exception {
        directory = temp.newFolder();
        server = new MockWebServer();
        server.setDispatcher(new Dispatcher() {
            @Override public MockResponse dispatch(RecordedRequest request) {
                return handle(request);
            }
        });
        server.start(InetAddress.getByName("127.0.0.1"), 0);
        origin = "http://127.0.0.1:" + server.getPort();
        dav = new Dav(origin + "/cloud/index.php/s/a-b_c/", "unused", "test");
        digest = hash(PDF);
    }

    @After public void stop() throws IOException {
        server.shutdown();
    }

    private static String hash(String content) throws Exception {
        StringBuilder text = new StringBuilder();
        for (byte b : MessageDigest.getInstance("SHA-256").digest(content.getBytes(UTF_8))) {
            text.append(String.format(Locale.ROOT, "%02x", b));
        }
        return text.toString();
    }

    private String add(int sequence, String parent, String title) throws Exception {
        String actor = "{\"actor\":\"" + ACTOR + "\",";
        String change = "\"library\":\"" + LIBRARY + "\",\"ops\":[{\"entity\":\"article\",\"field\":\"title\","
                + "\"key\":\"" + PAPER + "\",\"value\":\"" + title + "\"}],\"parents\":["
                + (parent == null ? "" : "\"" + parent + "\"") + "],\"seq\":" + sequence + "}";
        String id = hash(actor + change);
        String file = String.format(Locale.ROOT, "%020d-%s.json", sequence, id);
        commits.put(file, actor + "\"id\":\"" + id + "\"," + change);
        return id;
    }

    private static String entry(String path, boolean folder) {
        return "<d:response><d:href>" + path + "</d:href><d:propstat><d:prop><d:resourcetype>"
                + (folder ? "<d:collection/>" : "") + "</d:resourcetype></d:prop>"
                + "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>";
    }

    private MockResponse handle(RecordedRequest request) {
        String path = request.getPath();
        MockResponse response = new MockResponse();
        if (!Credentials.basic(user, "test").equals(request.getHeader("Authorization"))
                || !"XMLHttpRequest".equals(request.getHeader("X-Requested-With"))
                || !path.startsWith(root + "/")) {
            return response.setResponseCode(401);
        }
        String relative = path.substring(root.length() + 1);
        MockResponse failure = failOnce.remove(relative);
        if (failure != null) return failure;
        if (request.getMethod().equals("PROPFIND") && "1".equals(request.getHeader("Depth"))) {
            StringBuilder rows = new StringBuilder(entry(path + "/", true));
            if (relative.equals("commits")) {
                rows.append(entry(path + "/" + ACTOR + "/", true));
                rows.append(entry("https://elsewhere.test" + path + "/" + PAPER, true));
            } else if (relative.equals("commits/" + ACTOR)) {
                for (String file : commits.keySet()) rows.append(entry(path + "/" + file, false));
            } else {
                return response.setResponseCode(404);
            }
            return response.setResponseCode(207).setBody((badXml ? "<!DOCTYPE d:multistatus>" : "")
                    + "<d:multistatus xmlns:d=\"DAV:\">" + rows + "</d:multistatus>");
        }
        if (!request.getMethod().equals("GET")) return response.setResponseCode(405);
        if (relative.equals("library.json")) {
            if (redirect) {
                return response.setResponseCode(302).setHeader("Location", root + "/objects/" + digest + ".pdf");
            }
            return response.setBody("{\"format\":1,\"library\":\"" + library + "\"}");
        }
        if (relative.startsWith("commits/" + ACTOR + "/")) {
            metadataRequests.incrementAndGet();
            return response.setBody(commits.get(path.substring(path.lastIndexOf('/') + 1)));
        }
        if (relative.equals("objects/" + digest + ".pdf")) {
            objectRequests.incrementAndGet();
            return response.setBody(pdf);
        }
        return response.setResponseCode(404);
    }

    @Test public void largeDesktopImportIsReadOnceAndReopensWithoutNetwork() throws Exception {
        String actor = "{\"actor\":\"" + ACTOR + "\",";
        StringBuilder change = new StringBuilder("\"library\":\"" + LIBRARY + "\",\"ops\":[");
        char[] abstractText = new char[2048];
        Arrays.fill(abstractText, 'a');
        for (int i = 0; i < 2000; i++) {
            if (i > 0) change.append(',');
            String key = String.format(Locale.ROOT, "%032x", i);
            change.append("{\"entity\":\"article\",\"field\":\"title\",\"key\":\"").append(key)
                    .append("\",\"value\":\"Paper ").append(i).append("\"},")
                    .append("{\"entity\":\"article\",\"field\":\"abstract\",\"key\":\"").append(key)
                    .append("\",\"value\":\"").append(abstractText).append("\"}");
        }
        change.append("],\"parents\":[],\"seq\":1}");
        String id = hash(actor + change);
        commits.put("00000000000000000001-" + id + ".json", actor + "\"id\":\"" + id + "\"," + change);
        assertEquals(2000, dav.refresh(directory, null).papers.size());
        assertEquals(2000, Dav.cached(directory).papers.size());
        assertEquals(1, metadataRequests.get());
        assertEquals(0, objectRequests.get());
    }

    @Test public void metadataRefreshIsIncrementalAndDoesNotFetchPdfs() throws Exception {
        assertNull(Dav.libraryId(directory));
        assertTrue(Dav.cached(directory).papers.isEmpty());
        String previous = add(1, null, "Žluté světlo");
        List<Integer> progress = new ArrayList<>();
        Catalog catalog = dav.refresh(directory, (count, total) -> progress.add(count));
        assertEquals(Arrays.asList(0, 1), progress);
        assertEquals("Žluté světlo", catalog.papers.get(0).title);
        assertEquals(LIBRARY, Dav.libraryId(directory));
        add(2, previous, "Updated");
        assertEquals("Updated", dav.refresh(directory, null).papers.get(0).title);
        dav.refresh(directory, null);
        assertEquals(2, metadataRequests.get());
        assertEquals(0, objectRequests.get());
        assertEquals("Updated", Dav.cached(directory).papers.get(0).title);
        Files.write(new File(directory, previous + ".json").toPath(), new byte[]{1});
        assertThrows(IOException.class, () -> Dav.cached(directory));
        assertEquals("Updated", dav.refresh(directory, null).papers.get(0).title);
        assertEquals(3, metadataRequests.get());
    }

    @Test public void transientFailuresRetryOnlyTheAffectedMetadataRead() throws Exception {
        add(1, null, "Recovered");
        String path = ACTOR + "/" + commits.keySet().iterator().next();
        failOnce.put("library.json", new MockResponse().setResponseCode(503));
        failOnce.put("commits", new MockResponse().setResponseCode(429));
        failOnce.put("commits/" + ACTOR, new MockResponse().setResponseCode(408));
        failOnce.put("commits/" + path, new MockResponse().setBody(commits.values().iterator().next())
                .setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY));
        List<String> stages = new ArrayList<>();
        Thread owner = Thread.currentThread();
        Dav.Progress observer = new Dav.Progress() {
            @Override public void stage(String message) {
                assertSame(owner, Thread.currentThread());
                stages.add(message);
            }
            @Override public void loaded(String name, JSONObject change) {
                assertSame(owner, Thread.currentThread());
                assertEquals(path, name);
                assertTrue(new File(directory, change.optString("id") + ".json").isFile());
                stages.add("loaded");
            }
            @Override public void update(int count, int total) {
                if (count > 0) assertEquals("loaded", stages.get(stages.size() - 1));
            }
        };
        String id = dav.checkLibrary(directory, observer);
        assertEquals(LIBRARY, id);
        assertEquals("Recovered", dav.refresh(directory, observer, id).papers.get(0).title);
        assertTrue(stages.get(0).startsWith("Retrying"));
        assertTrue(stages.get(stages.size() - 1).startsWith("Building"));
        assertTrue(failOnce.isEmpty());
        assertEquals(8, server.getRequestCount()); // Includes the four failed requests.
        assertEquals(0, objectRequests.get());
    }

    @Test public void credentialsIntegrityAndLongServerBackoffAreDistinguished() throws Exception {
        for (int code : new int[]{401, 403, 404}) {
            failOnce.put("library.json", new MockResponse().setResponseCode(code));
            IOException error = assertThrows(IOException.class, () -> dav.checkLibrary(directory));
            assertFalse(error instanceof Dav.TransientFailure);
        }
        assertEquals(3, server.getRequestCount());
        failOnce.put("library.json", new MockResponse().setResponseCode(503).setHeader("Retry-After", "90"));
        assertThrows(Dav.TransientFailure.class, () -> dav.checkLibrary(directory));
        assertEquals(4, server.getRequestCount());
        add(1, null, "Intact");
        commits.replaceAll((key, raw) -> raw.replace("Intact", "Damaged"));
        IOException error = assertThrows(IOException.class, () -> dav.refresh(directory, null));
        assertFalse(error instanceof Dav.TransientFailure);
        assertEquals(1, metadataRequests.get());
        assertNull(Dav.libraryId(directory));
    }

    @Test public void cancelAbortsBlockedMetadataReadAndLeavesPdfClientUsable() throws Exception {
        failOnce.put("library.json", new MockResponse().setSocketPolicy(SocketPolicy.NO_RESPONSE));
        FutureTask<String> blocked = new FutureTask<>(() -> dav.checkLibrary(directory));
        new Thread(blocked).start();
        assertNotNull(server.takeRequest(5, TimeUnit.SECONDS));
        dav.cancelRefresh();
        ExecutionException stopped = assertThrows(ExecutionException.class, () -> blocked.get(3, TimeUnit.SECONDS));
        assertTrue(stopped.getCause() instanceof InterruptedIOException);
        assertEquals(1, server.getRequestCount());
        assertEquals(digest, Dav.sha256(dav.download(digest, directory)));
    }

    @Test public void resumeReusesVerifiedRecordsWithoutPublishingPartialIndex() throws Exception {
        String previous = null;
        for (int sequence = 1; sequence <= 12; sequence++) previous = add(sequence, previous, "Title " + sequence);
        List<String> saved = new ArrayList<>();
        Dav.Progress observer = new Dav.Progress() {
            @Override public void loaded(String path, JSONObject change) {
                saved.add(path);
            }
            @Override public void update(int count, int total) {
                assertEquals(saved.size(), count);
                if (count == 4) dav.cancelRefresh();
            }
        };
        assertThrows(InterruptedIOException.class, () -> dav.refresh(directory, observer));
        assertEquals(4, saved.size());
        assertEquals(4, directory.listFiles().length);
        assertNull(Dav.libraryId(directory));
        assertTrue(Dav.cached(directory).papers.isEmpty());
        // A fresh job can read all four files locally, whatever order the
        // outstanding network calls completed in. Fail any duplicate GET.
        for (String path : saved) failOnce.put("commits/" + path, new MockResponse().setResponseCode(403));
        Dav resumed = new Dav(origin + SHARE, user, "test");
        List<Integer> counts = new ArrayList<>();
        Catalog catalog = resumed.refresh(directory, (count, total) -> counts.add(count));
        assertEquals("Title 12", catalog.papers.get(0).title);
        assertEquals(13, counts.size());
        assertEquals(4, failOnce.size());
        assertEquals(0, objectRequests.get());
    }

    @Test public void previewReadsOnlyCachedVerifiedRecordsAndCannotPublishAnnotations() throws Exception {
        add(1, null, "Preview");
        List<String> manifest = new ArrayList<>();
        manifest.add(LIBRARY);
        assertThrows(InterruptedIOException.class, () -> dav.refresh(directory, new Dav.Progress() {
            @Override public void loaded(String path, JSONObject change) {
                manifest.add(path);
                dav.cancelRefresh();
            }
            @Override public void update(int count, int total) {}
        }));
        File preview = new File(directory, "preview.index");
        Files.write(preview.toPath(), manifest, UTF_8);
        Catalog partial = Dav.preview(directory, preview);
        assertEquals("Preview", partial.papers.get(0).title);
        assertNull(partial.state);
        assertNull(Dav.libraryId(directory));
        assertEquals(1, metadataRequests.get());
        assertEquals(0, objectRequests.get());
    }

    @Test public void selectedFileIsVerifiedAndFailedDownloadLeavesNoBytes() throws Exception {
        File selected = dav.download(digest, directory);
        assertEquals(digest, Dav.sha256(selected));
        assertArrayEquals(PDF.getBytes(UTF_8), Files.readAllBytes(selected.toPath()));
        pdf = "Wrong file";
        assertThrows(IOException.class, () -> dav.download(digest, directory));
        assertThrows(IOException.class, () -> dav.download("../anything", directory));
        assertArrayEquals(new File[]{selected}, directory.listFiles());
        assertEquals(2, objectRequests.get());
    }

    @Test public void failedRefreshKeepsThePreviousOfflineIndex() throws Exception {
        String id = add(1, null, "Original");
        dav.refresh(directory, null);
        library = PAPER;
        assertThrows(IOException.class, () -> dav.refresh(directory, null));
        library = LIBRARY;
        add(2, id, "Second");
        commits.replaceAll((key, raw) -> raw.replace("Second", "Damaged"));
        assertThrows(IOException.class, () -> dav.refresh(directory, null));
        commits.keySet().removeIf(key -> !key.endsWith(id + ".json"));
        add(3, id, "Skipped a sequence");
        assertThrows(IOException.class, () -> dav.refresh(directory, null));
        commits.clear();
        assertThrows(IOException.class, () -> dav.refresh(directory, null));
        assertEquals("Original", Dav.cached(directory).papers.get(0).title);
    }

    @Test public void directAccountPathKeepsUsernameAndRejectsUnsafeTargets() throws Exception {
        root = "/remote.php/dav/files/user/s/library";
        user = "user";
        Dav direct = new Dav(origin + root, user, "test");
        direct.refresh(directory, null);
        badXml = true;
        assertThrows(IOException.class, () -> direct.refresh(directory, null));
        badXml = false;
        redirect = true;
        assertThrows(IOException.class, () -> direct.refresh(directory, null));
        assertEquals(0, objectRequests.get());
        for (String url : Arrays.asList("http://server.test/dav", "https://user:test@server.test/dav",
                "https://server.test/dav?secret=1", "https://server.test/", "https://server.test/dav#fragment")) {
            assertThrows(IOException.class, () -> new Dav(url, user, "test"));
        }
    }

    @Test public void ordinaryWebDavAccountLoadsCatalogAndOnlyRequestedPdf() throws Exception {
        user = "researcher";
        root = "/dav/Research%20papers/Elementley";
        add(1, null, "A paper on WebDAV");
        Dav direct = new Dav(origin + root + "/", user, "test");
        assertEquals("A paper on WebDAV", direct.refresh(directory, null).papers.get(0).title);
        assertEquals(1, metadataRequests.get());
        assertEquals(0, objectRequests.get());
        assertEquals(digest, Dav.sha256(direct.download(digest, directory)));
        assertEquals(1, objectRequests.get());
    }

    @Test public void savedShortShareLinksKeepTheirRouteWhileNewAccountPathsAreLiteral() throws Exception {
        JSONObject config = new JSONObject().put("url", origin + "/cloud/s/a-b_c")
                .put("username", "reader").put("password", "test");
        assertEquals(LIBRARY, Dav.saved(config).checkLibrary(directory));
        assertEquals(LIBRARY, new Dav(config.getString("url"), "", "test").checkLibrary(directory));
        assertEquals(LIBRARY, new Dav(origin + SHARE, "reader", "test").checkLibrary(directory));
        user = "reader";
        root = "/cloud/s/a-b_c";
        assertEquals(LIBRARY, new Dav(origin + root, user, "test").checkLibrary(directory));
        assertEquals(LIBRARY, Dav.saved(config.put("endpointVersion", 2)).checkLibrary(directory));
    }

    @Test public void httpsAccountRequestUsesTheSuppliedFolderAndUtf8Credentials() throws Exception {
        String folder = "https://dav.example.org/libraries/Elementley/";
        Dav direct = new Dav(folder, "reader", "Příliš");
        // Inspect the HTTPS request before transport. No external lookup or test trust override.
        OkHttpClient intercepted = new OkHttpClient.Builder().addInterceptor(chain -> {
            assertEquals(folder + "library.json", chain.request().url().toString());
            assertEquals(Credentials.basic("reader", "Příliš", UTF_8), chain.request().header("Authorization"));
            return new Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1)
                    .code(200).message("OK").body(ResponseBody.create(
                            "{\"format\":1,\"library\":\"" + LIBRARY + "\"}", MediaType.parse("application/json")))
                    .build();
        }).build();
        assertEquals(LIBRARY, direct.withClient(intercepted).checkLibrary(directory));
    }
}

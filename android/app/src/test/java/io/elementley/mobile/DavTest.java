package io.elementley.mobile;

import org.junit.After;
import org.junit.Before;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.net.InetAddress;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

import okhttp3.Credentials;
import okhttp3.mockwebserver.Dispatcher;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.MockWebServer;
import okhttp3.mockwebserver.RecordedRequest;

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
}

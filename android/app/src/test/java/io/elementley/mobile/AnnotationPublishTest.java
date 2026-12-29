package io.elementley.mobile;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.After;
import org.junit.Before;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;
import java.net.InetAddress;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.Collections;
import java.util.Locale;
import java.util.concurrent.TimeUnit;

import okhttp3.Credentials;
import okhttp3.OkHttpClient;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.MockWebServer;
import okhttp3.mockwebserver.RecordedRequest;
import okio.Buffer;

import static org.junit.Assert.*;

/** Drive real desktop-compatible outbox bytes through the DAV client. */
public class AnnotationPublishTest {
    private static final String LIBRARY = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    private static final String DESKTOP = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    private static final String PAPER = "cccccccccccccccccccccccccccccccc";
    private static final String ATTACHMENT = "dddddddddddddddddddddddddddddddd";
    private static final String PDF = PAPER + ATTACHMENT;
    private String root = "/public.php/dav/files/demo/";
    private static final String SEQ = "00000000000000000001-";
    private final MockWebServer server = new MockWebServer();
    @Rule public TemporaryFolder temp = new TemporaryFolder();
    private File directory;
    private Dav dav, wifi;
    private String parent, mobileFolder, target;
    private AnnotationOutbox.Pending pending;

    @Before public void setup() throws Exception {
        directory = temp.newFolder();
        server.start(InetAddress.getByName("127.0.0.1"), 0);
        dav = new Dav("http://127.0.0.1:" + server.getPort() + "/s/demo", "", "test");
        wifi = dav.withClient(new OkHttpClient.Builder().readTimeout(2, TimeUnit.SECONDS)
                .addInterceptor(chain -> chain.proceed(chain.request().newBuilder()
                        .header("Bound", "wifi").build())).build());
        JSONObject imported = new JSONObject().put("actor", DESKTOP).put("library", LIBRARY)
                .put("seq", 1).put("parents", new JSONArray()).put("ops", new JSONArray()
                        .put(operation("article", PAPER, "title", "Test paper"))
                        .put(operation("attachment", ATTACHMENT, "article", PAPER))
                        .put(operation("attachment", ATTACHMENT, "base", PDF)));
        File raw = temp.newFile();
        Files.write(raw.toPath(), AnnotationJson.encode(imported));
        parent = Dav.sha256(raw);
        imported.put("id", parent);
        Files.write(new File(directory, parent + ".json").toPath(), AnnotationJson.encode(imported));
        Catalog catalog = AnnotationOutbox.project(directory, Collections.singletonList(imported));
        AnnotationOutbox.enqueue(directory, catalog, ATTACHMENT, PDF, new JSONObject()
                .put("type", "note").put("page", 0).put("text", "Calibration")
                .put("rect", new JSONArray(Arrays.asList(10, 10, 24, 24))));
        pending = AnnotationOutbox.pending(directory).get(0);
        mobileFolder = "commits/" + pending.actor;
        target = mobileFolder + "/" + SEQ + pending.id + ".json";
    }

    private static JSONObject operation(String kind, String key, String field, String value) throws Exception {
        return new JSONObject().put("entity", kind).put("key", key).put("field", field).put("value", value);
    }

    @After public void close() throws IOException {
        server.shutdown();
    }

    private String entry(String path, boolean folder) {
        return "<d:response><d:href>" + root + path + "</d:href><d:propstat><d:prop><d:resourcetype>"
                + (folder ? "<d:collection/>" : "") + "</d:resourcetype></d:prop>"
                + "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>";
    }

    private void listing(String folder, String entries) {
        server.enqueue(new MockResponse().setResponseCode(207).setBody("<d:multistatus xmlns:d='DAV:'>"
                + entry(folder, true) + entries + "</d:multistatus>"));
    }

    private void descriptor(String library) {
        server.enqueue(new MockResponse().setBody("{\"format\":1,\"library\":\"" + library + "\"}"));
    }

    private void remote(String mobileId) {
        descriptor(LIBRARY);
        String source = "commits/" + DESKTOP;
        listing("commits", entry(source, true) + (mobileId == null ? "" : entry(mobileFolder, true)));
        listing(source, entry(source + "/" + SEQ + parent + ".json", false));
        if (mobileId != null) listing(mobileFolder, entry(mobileFolder + "/" + SEQ + mobileId + ".json", false));
    }

    private void reply(int code) {
        server.enqueue(new MockResponse().setResponseCode(code));
    }

    private void bytes() {
        server.enqueue(new MockResponse().setBody(new Buffer().write(pending.bytes)));
    }

    private void staged() {
        remote(null);
        reply(200); // HEAD of original object
        reply(201); // MKCOL for this device
        reply(201); // PUT private staging object
    }

    private RecordedRequest request(String method, String path) throws Exception {
        RecordedRequest actual = server.takeRequest(1, TimeUnit.SECONDS);
        assertNotNull(actual);
        assertEquals("wifi", actual.getHeader("Bound"));
        assertEquals(method, actual.getMethod());
        if (path != null) assertEquals(root + path, actual.getPath());
        return actual;
    }

    @Test public void verifiedMoveAndRefreshRetireOnlyThePublishedRecord() throws Exception {
        staged();
        bytes();
        reply(201);
        bytes();
        wifi.publish(pending.bytes);
        request("GET", "library.json");
        request("PROPFIND", "commits");
        request("PROPFIND", "commits/" + DESKTOP);
        request("HEAD", "objects/" + PDF + ".pdf");
        request("MKCOL", mobileFolder);
        RecordedRequest put = request("PUT", null);
        assertEquals("*", put.getHeader("If-None-Match"));
        assertArrayEquals(pending.bytes, put.getBody().readByteArray());
        String stage = put.getPath().substring(root.length());
        assertTrue(stage.matches("staging/[a-f0-9]{32}"));
        request("GET", stage);
        RecordedRequest move = request("MOVE", stage);
        assertEquals("F", move.getHeader("Overwrite"));
        assertEquals("http://127.0.0.1:" + server.getPort() + root + target, move.getHeader("Destination"));
        request("GET", target);
        assertEquals(1, AnnotationOutbox.pending(directory).size());

        // Retrying after a process interruption verifies the same record without any writes.
        remote(pending.id);
        bytes();
        int before = server.getRequestCount();
        dav.withClient(new OkHttpClient()).publish(pending.bytes);
        assertEquals(before + 5, server.getRequestCount());
        remote(pending.id);
        bytes();
        assertEquals(1, wifi.refresh(directory, null).papers.get(0).main.annotations.size());
        assertTrue(AnnotationOutbox.pending(directory).isEmpty());
        assertEquals(1, Dav.cached(directory).papers.get(0).main.annotations.size());
    }

    @Test public void directAccountKeepsBasicAuthAndFolderDuringAnnotationPublication() throws Exception {
        root = "/dav/team/Elementley/";
        String folder = "http://127.0.0.1:" + server.getPort() + root;
        Dav account = new Dav(folder, "reader", "test").withClient(new OkHttpClient());
        staged();
        bytes();
        reply(201);
        bytes();
        account.publish(pending.bytes);
        for (String method : Arrays.asList("GET", "PROPFIND", "PROPFIND", "HEAD", "MKCOL", "PUT", "GET", "MOVE", "GET")) {
            RecordedRequest actual = server.takeRequest(1, TimeUnit.SECONDS);
            assertNotNull(actual);
            assertEquals(method, actual.getMethod());
            assertTrue(actual.getPath().startsWith(root));
            assertEquals(Credentials.basic("reader", "test"), actual.getHeader("Authorization"));
            if (method.equals("MOVE")) {
                assertEquals(folder + target, actual.getHeader("Destination"));
                assertEquals("F", actual.getHeader("Overwrite"));
            }
        }
    }

    @Test public void mismatchedDestinationAndDamagedStageNeverReplaceAnotherRecord() throws Exception {
        staged();
        bytes();
        reply(412);
        server.enqueue(new MockResponse().setBody("competing record"));
        reply(204);
        assertThrows(IOException.class, () -> wifi.publish(pending.bytes));
        assertEquals(10, server.getRequestCount());
        descriptor(LIBRARY);
        reply(200);
        reply(201);
        server.enqueue(new MockResponse().setBody("damaged stage"));
        reply(204);
        assertThrows(IOException.class, () -> wifi.publish(pending.bytes));
        assertEquals(15, server.getRequestCount());
        assertArrayEquals(pending.bytes, AnnotationOutbox.pending(directory).get(0).bytes);
    }

    @Test public void uncertainMoveIsAcceptedOnlyAfterReadingBackTheSameBytes() throws Exception {
        staged();
        bytes();
        reply(502);
        bytes();
        reply(404);
        wifi.publish(pending.bytes);
        assertEquals(10, server.getRequestCount());
        assertEquals(1, AnnotationOutbox.pending(directory).size());
    }

    @Test public void ordinaryClientForeignLibraryMissingPdfAndActorCollisionPreventWrites() throws Exception {
        assertThrows(IOException.class, () -> dav.publish(pending.bytes));
        assertEquals(0, server.getRequestCount());
        descriptor(DESKTOP);
        assertThrows(IOException.class, () -> wifi.publish(pending.bytes));
        remote(null);
        reply(404);
        assertThrows(IOException.class, () -> wifi.publish(pending.bytes));
        remote(String.format(Locale.ROOT, "%064d", 3));
        Dav other = dav.withClient(new OkHttpClient());
        assertThrows(IOException.class, () -> other.publish(pending.bytes));
        assertEquals(9, server.getRequestCount());
        assertEquals(1, AnnotationOutbox.pending(directory).size());
    }
}

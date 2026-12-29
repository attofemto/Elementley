package io.elementley.mobile;

import org.xml.sax.Attributes;
import org.xml.sax.InputSource;
import org.xml.sax.SAXException;
import org.xml.sax.helpers.DefaultHandler;

import java.io.IOException;
import java.io.StringReader;
import java.util.ArrayList;
import java.util.List;

import javax.xml.parsers.ParserConfigurationException;
import javax.xml.parsers.SAXParserFactory;

import okhttp3.HttpUrl;

import static java.nio.charset.StandardCharsets.UTF_8;

/** Read the successful DAV resourcetype property for direct children of one folder. */
final class DavListing extends DefaultHandler {
    private final HttpUrl folder;
    private final boolean folders;
    private final List<String> entries = new ArrayList<>();
    private final StringBuilder text = new StringBuilder();
    private boolean foundSelf;
    private String href;
    private Boolean directory;
    private boolean ok;

    private DavListing(HttpUrl folder, boolean folders) {
        this.folder = folder.newBuilder().addPathSegment("").build();
        this.folders = folders;
    }

    static List<String> parse(HttpUrl url, boolean folders, byte[] raw) throws IOException {
        String xml = new String(raw, UTF_8);
        // Android's SAX implementation does not support every desktop JAXP feature.
        // Restrict parsing to an already-decoded UTF-8 character source without DTDs.
        if (xml.contains("<!DOCTYPE")) throw new IOException("Unexpected WebDAV XML document type.");
        DavListing listing = new DavListing(url, folders);
        SAXParserFactory factory = SAXParserFactory.newInstance();
        factory.setNamespaceAware(true);
        try {
            factory.newSAXParser().parse(new InputSource(new StringReader(xml)), listing);
        } catch (ParserConfigurationException | SAXException e) {
            throw new IOException("Invalid WebDAV folder listing.", e);
        }
        if (!listing.foundSelf) throw new IOException("The WebDAV server did not identify the requested folder.");
        return listing.entries;
    }

    @Override public InputSource resolveEntity(String publicId, String systemId) throws SAXException {
        throw new SAXException("External entities are unsupported.");
    }

    @Override public void startElement(String uri, String name, String qName, Attributes attributes) {
        text.setLength(0);
        if (!"DAV:".equals(uri)) return;
        switch (name) {
            case "response":
                href = null;
                break;
            case "propstat":
                directory = null;
                ok = false;
                break;
            case "resourcetype":
                directory = false;
                break;
            case "collection":
                if (directory != null) directory = true;
                break;
        }
    }

    @Override public void characters(char[] chars, int start, int count) {
        text.append(chars, start, count);
    }

    @Override public void endElement(String uri, String name, String qName) {
        if (!"DAV:".equals(uri)) return;
        switch (name) {
            case "href":
                href = text.toString().trim();
                break;
            case "status":
                String[] parts = text.toString().trim().split("\\s+");
                ok = parts.length >= 2 && parts[1].equals("200");
                break;
            case "propstat":
                if (ok && directory != null && href != null) acceptEntry(href, directory);
                break;
        }
    }

    private void acceptEntry(String href, boolean directory) {
        HttpUrl location = folder.resolve(href);
        if (location == null || !location.scheme().equals(folder.scheme())
                || !location.host().equals(folder.host()) || location.port() != folder.port()) return;
        List<String> parts = location.pathSegments();
        int size = parts.size();
        if (parts.get(size - 1).isEmpty()) size--;
        int depth = folder.pathSize() - 1;
        if (size < depth || size > depth + 1
                || !parts.subList(0, depth).equals(folder.pathSegments().subList(0, depth))) return;
        if (size == depth) {
            foundSelf |= directory;
        } else if (directory == folders) {
            entries.add(parts.get(depth));
        }
    }
}

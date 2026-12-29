import { actions, api, byId, closeDialog, dialog, escape, field, listenForm, report, routeId, toast } from "./ui.js";

const labels = {
  article: "Paper", attachment: "PDF", annotation: "Annotation", collection: "Collection", membership: "Collection membership",
  title: "Title", authors: "Authors", publication: "Publication", doi: "DOI", year: "Year", tags: "Tags",
  publication_short: "Short publication name",
  citation_key: "Citation key", name: "Name", parent_id: "Parent collection", deleted: "Deletion", base: "PDF revision",
  trashed: "Trash status", removed: "Collection status",
};

function heading(title, tools = "") {
  return `<div class="page-heading"><div><p class="breadcrumb">My Library</p><h1 id="aux-title">${escape(title)}</h1></div>${tools}</div>`;
}

function display(value) {
  if (value === null || value === undefined) return "Empty";
  return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
}

function attachmentConflict(item) {
  return item.entity === "attachment" && item.field === "base";
}

function revisionDigest(value) {
  return typeof value === "string" && value.length === 64 && /^[a-f0-9]+$/.test(value);
}

function pdfRevisionLink(item, digest, text) {
  const url = `/api/v1/attachments/${routeId(item.key)}/revisions/${routeId(digest)}/pdf`;
  return `<a class="button secondary" href="${url}" target="_blank" rel="noopener">${escape(text)}</a>`;
}

function removalConflict(item) {
  return (item.entity === "article" && item.field === "trashed")
    || (item.entity === "collection" && item.field === "removed");
}

function removalChoice(item, value) {
  if (item.entity === "collection") return value ? "Move collection to Trash" : "Keep collection";
  return value ? "Move to Trash" : "Keep in Library";
}

const phases = {
  connecting: "Connecting", scanning: "Scanning sync folder", checking_files: "Checking files",
  downloading: "Downloading changes", ingesting: "Applying changes", uploading: "Uploading changes",
  verifying: "Verifying uploads", refreshing: "Updating library",
  complete: "Sync complete", waiting: "Waiting for dependencies", error: "Sync issue", interrupted: "Sync interrupted",
};

const count = (value) => Number(value || 0).toLocaleString();
function duration(value) {
  if (value > 0 && value < 1) return "<1s";
  const seconds = Math.floor(value || 0);
  if (seconds < 60) return `${seconds}s`;
  const hours = Math.floor(seconds / 3600);
  return `${hours ? hours + "h " : ""}${Math.floor(seconds / 60) % 60}m ${seconds % 60}s`;
}

function liveProgress(p) {
  let title = phases[p.phase] || "Syncing";
  let label = title;
  let done = 0, total = 0;
  const checkingIncoming = p.phase === "checking_files" && (p.downloaded || p.ingested);
  if (p.phase === "checking_files" && p.files && !checkingIncoming) {
    done = p.checked;
    total = p.files;
    label = `Checking ${count(done)} / ${count(total)}`;
  } else if (p.phase === "downloading" || p.phase === "ingesting" || checkingIncoming) {
    // File checks, transfers and applying changes alternate for each incoming record.
    title = "Receiving changes";
    done = p.ingested;
    total = p.missing;
    label = total ? `Sync ${count(done)} / ${count(total)}` : title;
  } else if (p.phase === "uploading") {
    label = `Uploaded ${count(p.uploaded)}`;
  }
  const stalled = p.idle_seconds >= 60;
  const idle = duration(p.idle_seconds);
  const activity = stalled ? `Possible stall · no progress for ${idle}`
    : p.idle_seconds >= 15 ? `Slow response · no progress for ${idle}`
    : p.idle_seconds >= 1 ? `Last progress ${idle} ago` : "Making progress";
  return { title, label, done, total, activity, stalled, files: p.phase === "checking_files" && !checkingIncoming };
}

export function renderSyncButton(status, button) {
  const sync = status.sync_state || "idle";
  const p = sync === "syncing" && status.sync_progress;
  const live = p && liveProgress(p);
  const label = {
    syncing: "Syncing…", offline: "Offline", error: "Sync issue", pending: "Sync pending",
    waiting_for_dependencies: "Sync pending", ok: "Synced", complete: "Synced", synced: "Synced",
  }[sync] || "Sync";
  button.dataset.state = sync;
  button.classList.toggle("sync-stalled", Boolean(live?.stalled));
  button.style.setProperty("--sync-percent", live?.total ? `${100 * live.done / live.total}%` : "0%");
  button.title = live
    ? `${live.title} · ${duration(p.elapsed_seconds)} elapsed\n${count(p.downloaded)} changes downloaded · ${count(p.ingested)} applied · ${count(p.uploaded)} uploaded\n${live.activity}\nOpen Activity for details`
    : status.error || status.last_sync || "Sync via WebDAV";
  byId("sync-label").textContent = live?.stalled ? `No progress · ${duration(p.idle_seconds)}` : live?.label || label;
}

function syncDetails(status) {
  const p = status.sync_progress;
  if (!p) return `<p>${escape(status.sync_state || "Idle")}</p>`;
  const live = status.sync_state === "syncing" && liveProgress(p);
  const timings = Object.entries(phases).filter(([phase]) => (phase !== p.phase || live) && Object.hasOwn(p.timings || {}, phase));
  const stopped = ["interrupted", "error"].includes(p.phase) && phases[p.ended_during];
  const metrics = [["Remote changes", p.remote], ["To receive at start", p.missing],
    ["Downloaded", p.downloaded], ["Applied", p.ingested], ["Uploaded", p.uploaded]];
  if (p.files) metrics.push(["Files checked", p.checked, p.files]);
  return `<div class="sync-summary"><strong>${escape(live?.title || phases[p.phase] || status.sync_state)}</strong>
      <span>${escape(duration(p.elapsed_seconds))} elapsed</span>
      ${live ? `<span class="${live.stalled ? "warning" : "muted"}">${escape(live.activity)}</span>` : ""}</div>
    ${stopped ? `<p>Last phase · ${escape(stopped)}</p>` : ""}
    ${live?.total ? `<progress value="${Number(live.done)}" max="${Number(live.total)}" aria-label="${live.files ? "Files checked" : "Changes applied"}"></progress>` : ""}
    <dl class="sync-metrics">${metrics.map(([name, value, total]) =>
      `<div><dt>${name}</dt><dd>${count(value)}${total ? " / " + count(total) : ""}</dd></div>`).join("")}</dl>
    ${timings.length ? `<h3>Time by phase</h3><dl class="sync-timings">${timings.map(([phase, name]) =>
      `<div><dt>${name}</dt><dd>${escape(duration(p.timings[phase]))}</dd></div>`).join("")}</dl>` : ""}
    ${live ? `<p class="muted small">${escape(phases[p.phase] || "Syncing")} · ${escape(duration(p.phase_seconds))} in this phase</p>` : ""}
    <p class="muted small">Changes include papers, files, annotations and collection edits. A paper can have several changes.</p>`;
}

export function renderActivity(status, target, refresh, openImportedPdf) {
  const synced = status.last_sync ? new Date(status.last_sync) : null;
  const summary = `${syncDetails(status)}
    ${synced && Number.isFinite(synced.getTime()) ? `<p class="muted small">Last sync ${escape(synced.toLocaleString())}</p>` : ""}
    ${status.error ? `<p class="error">${escape(status.error)}</p>` : ""}`;
  const current = target.querySelector(".sync-details");
  const logs = JSON.stringify([status.imports, status.warnings]);
  if (current && current.logs === logs) {
    current.innerHTML = summary;
    return;
  }
  const imports = (status.imports || []).map((item) => {
    const duplicate = item.state === "imported" && item.commit === null && item.id && item.attachment;
    return `<li><strong>${escape(item.name || "PDF")}</strong> · ${escape(duplicate ? "Already in library" : item.state || "Queued")}
      ${duplicate ? `<button class="button quiet small" type="button" data-import-paper="${escape(item.id)}" data-import-pdf="${escape(item.attachment)}">Open PDF</button>` : ""}
      ${item.error ? `<p class="error small">${escape(item.error)}</p>` : ""}</li>`;
  });
  const warnings = status.warnings || [];
  target.innerHTML = `${heading("Activity", '<button class="button secondary" type="button" data-refresh>Refresh</button>')}
    <div class="settings-grid"><section class="panel"><h2>WebDAV sync</h2>
      <div class="sync-details">${summary}</div></section>
    <section class="panel"><h2>Imports</h2>${imports.length ? `<ul class="log-list">${imports.join("")}</ul>` : '<p class="muted">No import activity yet.</p>'}</section>
    ${warnings.length ? `<section class="panel"><h2>Warnings</h2><ul class="log-list">${warnings.map((item) => `<li>${escape(typeof item === "string" ? item : item.message || display(item))}</li>`).join("")}</ul></section>` : ""}</div>`;
  target.querySelector(".sync-details").logs = logs;
  target.querySelector("[data-refresh]").addEventListener("click", () => refresh().catch(report));
  for (const button of target.querySelectorAll("[data-import-pdf]")) {
    button.addEventListener("click", () => openImportedPdf(button.dataset.importPaper, button.dataset.importPdf).catch(report));
  }
}

export function renderConflicts(conflicts, target, refresh) {
  target.innerHTML = `${heading("Conflicts", '<button class="button secondary" type="button" data-refresh>Refresh</button>')}
    <section class="panel settings-grid">${!conflicts.length ? '<h2>No conflicts</h2><p class="muted">Edits that need a decision will appear here after synchronization.</p>'
    : `<div class="conflict-list">${conflicts.map((item, index) => {
      const attachment = attachmentConflict(item);
      const pdf = attachment && item.is_pdf !== false;
      const entity = attachment && !pdf ? "File" : labels[item.entity] || item.entity;
      const name = attachment && !pdf ? "Revision" : labels[item.field] || item.field;
      const variants = item.variants || [];
      const detach = attachment && variants.some((variant) => variant.value === null);
      const agreed = item.agreed_value;
      let agreedStatus = "";
      if (attachment && Object.hasOwn(item, "agreed_value")) {
        const text = agreed === null ? "Empty attachment slot" : pdf && revisionDigest(agreed)
          ? pdfRevisionLink(item, agreed, "Open agreed PDF") : `<code>${escape(display(agreed))}</code>`;
        agreedStatus = `<p class="muted small"><strong>Last agreed</strong> ${text}</p>`;
      }
      return `<article class="conflict-item"><h2>${escape(entity)} · ${escape(name)}</h2><p class="muted small mono">${escape(item.title || item.key)}</p>
        ${detach ? "<p>Choose whether to detach this file or keep a revision.</p>" : pdf ? "<p>Open each PDF to compare it. Annotations stay with their PDF revision.</p>" : ""}
        ${removalConflict(item) ? item.entity === "collection"
          ? "<p>Moving this collection to Trash overlapped with an edit to the collection or a subcollection. Choose where the collection should appear.</p>"
          : "<p>A Trash change overlapped with another change to this paper. Choose where the paper should appear.</p>" : ""}
        ${agreedStatus}
        <div class="stack">${variants.map((variant, position) => {
          const selection = `data-conflict="${index}" data-variant="${position}"`;
          if (attachment && variants.findIndex((entry) => entry.value === variant.value) !== position) return "";
          if (removalConflict(item)) {
            if (variants.findIndex((entry) => entry.value === variant.value) !== position) return "";
            return `<button type="button" class="button secondary conflict-value" ${selection}>${removalChoice(item, variant.value)}</button>`;
          }
          if (attachment && variant.value === null) {
            return `<button type="button" class="button secondary conflict-value" ${selection}>Detach file</button>`;
          }
          if (pdf && revisionDigest(variant.value)) {
            return `<div class="button-row start">${pdfRevisionLink(item, variant.value, `Open PDF version ${position + 1}`)}
              <button type="button" class="button secondary" ${selection}>Choose version ${position + 1}</button></div>`;
          }
          return `<button type="button" class="button secondary conflict-value" ${selection}><code>${escape(display(variant.value))}</code></button>`;
        }).join("")}</div></article>`;
    }).join("")}</div>`}</section>`;
  target.querySelector("[data-refresh]").addEventListener("click", () => refresh().catch(report));
  for (const button of target.querySelectorAll("[data-conflict]")) {
    button.addEventListener("click", () => {
      const item = conflicts[Number(button.dataset.conflict)];
      const chosen = item.variants[Number(button.dataset.variant)];
      const attachment = attachmentConflict(item);
      const pdf = attachment && item.is_pdf !== false;
      let description;
      let submit;
      if (removalConflict(item)) {
        const prompt = item.entity === "collection"
          ? chosen.value ? "Move this collection and its subcollections to Trash? The papers stay in My Library."
            : "Keep this collection and its changes in My Library?"
          : chosen.value ? "Move this paper to Trash? It can still be restored." : "Keep this paper and its changes in All Documents?";
        description = `<p>${prompt}</p>`;
        submit = removalChoice(item, chosen.value);
      } else if (attachment && chosen.value === null) {
        description = "<p>Detach this file from the paper?</p>";
        submit = "Detach file";
      } else if (attachment && revisionDigest(chosen.value)) {
        description = `<p>Use ${pdf ? "PDF" : "file"} version ${Number(button.dataset.variant) + 1} for this paper?</p>`;
        submit = pdf ? "Use this PDF" : "Use this file";
      } else {
        description = `<p>Use this value for ${escape(labels[item.field] || item.field)}?</p><pre class="mono conflict-value">${escape(display(chosen.value))}</pre>`;
        submit = "Use this value";
      }
      const form = dialog("Resolve conflict", `<form class="stack">${description}${actions(submit)}</form>`).querySelector("form");
      listenForm(form, async () => {
        const { entity, key, field, variants } = item;
        const versions = variants.map((variant) => variant.commit || variant.version || variant.id);
        if (versions.some((version) => !version)) throw new Error("This conflict has incomplete version information. Refresh and retry.");
        await api("/conflicts/resolve", { method: "POST", body: { entity, key, field, value: chosen.value, versions } });
        closeDialog();
        await refresh();
        toast("Conflict resolved.");
      });
    });
  }
}

function readerSettingOptions(id, selected) {
  return Array.from(byId(id).options, ({ value, text }) =>
    `<option value="${escape(value)}"${value === selected ? " selected" : ""}>${escape(text)}</option>`).join("");
}

// Keep path recognition in step with sync.webdav_connection, including subfolder installs.
function webdavPath(url) {
  let path;
  try { path = new URL(url).pathname; }
  catch { return "account"; }
  if (path.includes("/remote.php/")) return "account";
  if (path.includes("/public.php/")) return /\/public\.php\/dav\/files\/[A-Za-z0-9_-]+(?:\/.*)?$/.test(path) ? "share" : "account";
  if (/\/index\.php\/s\/[A-Za-z0-9_-]+\/?$/.test(path)) return "share";
  // A short share URL can also be the literal path to an account folder.
  return /\/s\/[A-Za-z0-9_-]+\/?$/.test(path) ? "ambiguous" : "account";
}

function connectionValues(data) {
  const webdav_url = data.get("webdav_url")?.trim() ?? "";
  // Share mode disables the username, so FormData omits it.
  const webdav_username = data.get("webdav_username")?.trim() ?? "";
  if (webdavPath(webdav_url) === "ambiguous" && data.has("webdav_username") &&
      (!webdav_username || webdav_username === "anonymous")) {
    throw new Error("Enter your WebDAV username or choose Use share link.");
  }
  const values = { webdav_url, webdav_username };
  const password = data.get("webdav_password");
  if (password) values.webdav_password = password;
  return values;
}

async function showLegacyVersion(label) {
  let version;
  try {
    const response = await fetch("/openapi.json", { cache: "no-store" });
    if (response.ok) version = (await response.json()).info?.version;
  } catch { /* The older process may already be restarting. */ }
  if (label.isConnected && label.textContent === "…") label.textContent = version || "Unavailable";
}

function bindConnection(form, settings) {
  const url = form.elements.webdav_url;
  const username = form.elements.webdav_username;
  const password = form.elements.webdav_password;
  const button = form.querySelector("#test-connection");
  const result = form.querySelector("#connection-result");
  const hint = form.querySelector("#connection-hint");
  const mode = form.querySelector("#connection-mode");
  const toggle = form.querySelector("#connection-toggle");
  const usernameSupported = !username.disabled;
  const savedKind = webdavPath(settings.webdav_url);
  const savedShare = savedKind === "share" || (savedKind === "ambiguous" &&
    (!settings.webdav_username || settings.webdav_username === "anonymous"));
  if (savedShare) username.value = "";
  let accountUrl = savedShare ? "" : settings.webdav_url;
  let accountName = username.value;
  let share = false;
  let pending;
  function feedback(text, state = "") {
    result.textContent = text;
    result.dataset.state = state;
  }
  function updateConnection() {
    pending?.abort();
    pending = null;
    const kind = webdavPath(url.value);
    const publicLink = kind === "share" || (kind === "ambiguous" && url.value.trim() !== accountUrl);
    if (publicLink !== share) {
      if (publicLink) accountName = username.value;
      username.value = publicLink ? "" : accountName;
      share = publicLink;
    }
    username.disabled = share || !usernameSupported;
    username.closest("label").hidden = share;
    password.closest("label").classList.toggle("wide", share);
    form.querySelector("#password-label").textContent = share ? "Share password" : "Password or app password";
    mode.hidden = !url.value;
    mode.textContent = share ? "Share link" : "WebDAV account";
    toggle.hidden = kind !== "ambiguous" || !usernameSupported;
    toggle.textContent = share ? "Use WebDAV account" : "Use share link";
    const saved = settings.webdav_password_set && url.value.trim() === settings.webdav_url &&
      share === savedShare && (share || username.value.trim() === settings.webdav_username);
    password.placeholder = saved ? "Saved on this PC" : "";
    hint.textContent = (share ? "Use the password for this share link. No username is needed."
      : "Enter your WebDAV username and password. If your server requires an app password, use it here.") +
      (saved ? " Leave the password blank to use the saved one." : "");
    button.disabled = !settings.backend_version;
    if (button.disabled) feedback("Restart the updated Elementley background process and reload Settings to test the connection.", "warning");
    else feedback("Checks access without saving settings or syncing files.");
  }
  for (const control of [url, username, password]) control.addEventListener("input", updateConnection);
  toggle.addEventListener("click", () => {
    accountUrl = share ? url.value.trim() : "";
    updateConnection();
    (share ? password : username).focus();
  });
  updateConnection();
  button.addEventListener("click", async () => {
    const request = new AbortController();
    pending = request;
    button.disabled = true;
    feedback("Checking WebDAV access…", "pending");
    try {
      const body = connectionValues(new FormData(form));
      const reply = await api("/settings/test-connection", { method: "POST", body, signal: request.signal });
      if (request === pending) feedback(reply.message, reply.library === "different" ? "warning" : "success");
    } catch (error) {
      if (request === pending) feedback(error.message || "Could not reach the WebDAV server.", "error");
    } finally {
      if (request === pending) {
        pending = null;
        button.disabled = false;
      }
    }
  });
}

export function renderSettings(settings, target, update, reloadLibrary) {
  const styles = Object.entries(settings.citation_styles || {}).map(([id, label]) =>
    `<option value="${escape(id)}" ${settings.citation_style === id ? "selected" : ""}>${escape(label)}</option>`).join("");
  const version = `<p class="settings-version">Running backend <strong id="backend-version">${escape(settings.backend_version || "…")}</strong></p>`;
  target.innerHTML = `${heading("Settings", version)}
    <div class="settings-grid">
    <form id="settings-form" class="stack">
      <p class="warning" id="settings-backend-changed" role="status" hidden>The background process has changed. Save your edits and reopen Settings to refresh the available options.</p>
      <p class="warning" id="settings-compatibility" role="status" hidden>An older Elementley background process is running. You can still save the available settings. To enable the disabled options, restart the background process or restart Windows, then reopen Elementley. Closing the window alone leaves the process running.</p>
      <section class="panel"><h2>Local folders</h2><div class="stack">
        ${field("Watched inbox", "inbox", settings.inbox, 'placeholder="C:\\Papers\\Inbox"')}
        ${field("Managed PDFs", "managed", settings.managed)}
        ${field("BibTeX exports", "bibtex", settings.bibtex)}
        <label>PDF path template<span class="setting-hint">Use fields such as {year}, {firstAuthor}, and {title}.</span><input name="template" value="${escape(settings.template || "{year}/{firstAuthor}/{title}.pdf")}" required></label>
        <label><input type="checkbox" name="recycle_inbox" ${settings.recycle_inbox ? "checked" : ""}> Recycle inbox files after verified synchronization</label>
      </div></section>
      <section class="panel"><h2>PDF viewing</h2><div class="form-grid">
        <p class="wide setting-hint">New PDF tabs use this layout. A PDF with a saved position keeps its page and zoom.</p>
        <label>Default page layout<select name="pdf_default_layout">${readerSettingOptions("reader-layout-mode", settings.pdf_default_layout)}</select></label>
        <label>Default zoom<select name="pdf_default_zoom_mode">${readerSettingOptions("reader-zoom-mode", settings.pdf_default_zoom_mode)}</select></label>
        ${field("Fixed zoom (%)", "pdf_default_zoom_percent", settings.pdf_default_zoom_percent ?? "100", 'type="number" min="50" max="250" step="1" required')}
      </div></section>
      <section class="panel"><h2>Reading and citations</h2><div class="form-grid">
        <label class="wide"><span><input type="checkbox" name="auto_mark_read" ${settings.auto_mark_read ? "checked" : ""}> Automatically mark papers as read</span></label>
        <label>Citation style<select name="citation_style">${styles}</select></label>
        ${field("Copy citation shortcut", "shortcut", settings.shortcut || "Ctrl+Shift+Y", 'placeholder="Ctrl+Shift+Y" maxlength="50"')}
        <label class="wide">OCR languages<span class="setting-hint">Use Tesseract language codes joined by +, such as eng+ces.</span><input name="ocr_languages" value="${escape(settings.ocr_languages || "eng")}"></label>
      </div></section>
      <section class="panel"><div class="connection-heading"><h2>WebDAV sync</h2>
        <div><button type="button" class="button secondary small" id="connection-toggle" hidden></button> <span id="connection-mode"></span></div>
      </div><div class="stack">
        <div>
          <label><input type="checkbox" name="mirror_documents" aria-describedby="mirror-documents-hint" ${settings.mirror_documents !== false ? "checked" : ""}> Keep all documents offline on this PC</label>
          <span id="mirror-documents-hint" class="setting-hint">Turn this off to download files when you open them. Existing local copies stay on this PC. Metadata and annotations still sync, and local files still upload. Full-text search covers only PDFs indexed on this PC.</span>
        </div>
        <label><span id="webdav-url-label">HTTPS WebDAV folder URL</span>
          <span id="webdav-url-hint" class="setting-hint">Paste the WebDAV URL or a supported share link for a dedicated folder you can read and write to.</span>
          <input name="webdav_url" type="url" aria-labelledby="webdav-url-label" aria-describedby="webdav-url-hint" value="${escape(settings.webdav_url)}" placeholder="https://example.org/dav/elementley/"></label>
        <div class="form-grid">
          ${field("Username", "webdav_username", settings.webdav_username, 'autocomplete="username"')}
          <label><span id="password-label">Password or app password</span><input name="webdav_password" type="password" autocomplete="new-password" aria-describedby="connection-hint"></label>
          <p class="wide setting-hint" id="connection-hint"></p>
        </div>
        <div class="connection-check">
          <button type="button" class="button secondary" id="test-connection" aria-describedby="connection-result">Test connection</button>
          <p id="connection-result" role="status" aria-atomic="true"></p>
        </div>
      </div></section>
      <div class="button-row start"><button type="submit" class="button dark">Save settings</button></div>
    </form>
    <section class="panel settings-extra"><h2>Organize managed files</h2><p class="muted">Preview where the saved template would move existing managed PDFs.</p><div class="button-row start"><button type="button" class="button secondary" data-organize>Preview moves</button></div></section>
    <section class="panel"><h2>Migrate from Mendeley</h2><p class="muted">Import your existing metadata, collections, and matched local PDFs once.</p><div class="button-row start"><button type="button" class="button secondary" data-migrate>Open migration</button></div></section>
    </div>`;
  const form = target.querySelector("#settings-form");
  if (!settings.backend_version) showLegacyVersion(target.querySelector("#backend-version"));
  // A running backend can serve updated static files before it restarts.
  // GET advertises its supported settings, except for the write-only password.
  const supported = (name) => name === "webdav_password" || Object.hasOwn(settings, name);
  const unsupported = [...form.elements].filter((control) => control.name && !supported(control.name));
  form.querySelector("#settings-compatibility").hidden = !unsupported.length;
  for (const control of unsupported) {
    control.disabled = true;
    control.setAttribute("aria-describedby", "settings-compatibility");
  }
  if (!supported("mirror_documents")) {
    form.querySelector("#mirror-documents-hint").textContent = "Restart Elementley’s background process to enable on-demand downloads.";
  }
  bindConnection(form, settings);
  const zoomMode = form.elements.namedItem("pdf_default_zoom_mode");
  const zoomPercent = form.elements.namedItem("pdf_default_zoom_percent");
  function showFixedZoom() {
    zoomPercent.disabled = !supported(zoomPercent.name) || zoomMode.value !== "fixed";
    zoomPercent.closest("label").hidden = zoomMode.value !== "fixed";
  }
  zoomMode.addEventListener("change", showFixedZoom);
  showFixedZoom();
  listenForm(form, async (data) => {
    const body = connectionValues(data);
    for (const [key, value] of data) {
      if (!key.startsWith("webdav_")) body[key] = String(value).trim();
    }
    for (const key of Object.keys(body)) if (!supported(key)) delete body[key];
    for (const checkbox of form.querySelectorAll('input[type="checkbox"][name]:enabled')) {
      body[checkbox.name] = data.has(checkbox.name);
    }
    const shortcut = body.shortcut || "";
    if (shortcut && !/^(?:(?:Ctrl|Alt|Shift|Meta)\+)+[A-Z0-9]$/i.test(shortcut)) throw new Error("Enter a shortcut such as Ctrl+Shift+Y.");
    const modifiers = shortcut.toLowerCase().split("+").slice(0, -1);
    if (modifiers.length !== new Set(modifiers).size || (shortcut && !modifiers.some((key) => key !== "shift"))) {
      throw new Error("Use Ctrl, Alt, or Meta plus a letter or number, with each modifier once.");
    }
    const saved = await api("/settings", { method: "PATCH", body });
    update(saved);
    renderSettings(saved, target, update, reloadLibrary);
    toast("Settings saved.");
  });
  target.querySelector("[data-organize]").addEventListener("click", () => organize().catch(report));
  target.querySelector("[data-migrate]").addEventListener("click", () => migrate(reloadLibrary).catch(report));
}

async function organize() {
  const response = await api("/organize/preview", { method: "POST", body: {} });
  const moves = Array.isArray(response) ? response : response.moves || [];
  if (!moves.length) return toast("The managed PDF paths already match the saved template.");
  const form = dialog("Preview file moves", `<form class="stack"><p>${moves.length} managed ${moves.length === 1 ? "PDF will move" : "PDFs will move"}.</p><ul class="log-list">${moves.map((move) => `<li><span class="mono">${escape(move.from || move.source || move.old_path)}</span><br>→ <span class="mono">${escape(move.to || move.destination || move.new_path)}</span></li>`).join("")}</ul>${actions("Apply moves")}</form>`).querySelector("form");
  listenForm(form, async () => {
    const result = await api("/organize/apply", { method: "POST", body: { moves } });
    closeDialog();
    const warnings = result?.warnings || [];
    if (warnings.length) dialog("File move results", `<ul class="log-list">${warnings.map((item) => `<li>${escape(item)}</li>`).join("")}</ul>`);
    else toast("Managed PDF paths updated.");
  });
}

async function migrate(reloadLibrary) {
  const shell = dialog("Migrate from Mendeley", `<div class="stack">
    <label>Migration scope<select name="scope">
      <option value="pilot">Existing pilot papers only</option>
      <option value="full">Full Mendeley library</option>
      <option value="attachments">Recover missing PDFs</option>
    </select></label>
    <p class="muted small" id="migration-scope-count"></p>
    <section id="migration-login" class="stack">
      <p class="muted small">In <a href="https://dev.mendeley.com/myapps.html" target="_blank" rel="noopener noreferrer">Mendeley My Applications</a>, register Elementley with this redirect URL. Enter the resulting credentials below.</p>
      <div class="stack">
        <span>Redirect URL to register</span>
        <div class="mendeley-credential-row"><code id="callback-url" class="mono"></code><button class="button secondary" type="button" data-copy-redirect disabled>Copy URL</button></div>
      </div>
      <form class="stack" id="mendeley-connect">
        <div><label><input name="remember" type="checkbox" aria-describedby="mendeley-remember-hint"${new URLSearchParams(location.search).get("remember-mendeley") === "1" ? " checked" : ""}> <strong>Remember Mendeley sign-in on this PC</strong></label>
          <p class="setting-hint" id="mendeley-remember-hint">Windows Credential Manager saves the sign-in. Select Disconnect to clear it.</p></div>
        <div class="stack"><label for="mendeley-client-id">Client ID</label>
          <div class="mendeley-credential-row"><input id="mendeley-client-id" name="client_id" required autocomplete="off"><button type="button" class="button secondary" data-paste-credential="client_id" aria-label="Paste Client ID">Paste</button></div>
        </div>
        <div class="stack"><label for="mendeley-client-secret">Client secret</label>
          <div class="mendeley-credential-row"><input id="mendeley-client-secret" name="client_secret" type="password" required autocomplete="new-password"><button type="button" class="button secondary" data-paste-credential="client_secret" aria-label="Paste Client secret">Paste</button></div>
        </div>
        <div class="button-row start"><button class="button dark" type="submit">Prepare sign-in</button></div></form>
    </section>
    <p id="migration-status" class="muted small" role="status">Checking sign-in…</p>
    <div class="button-row start" id="migration-actions"><button class="button secondary" type="button" data-check>Check sign-in</button><button class="button secondary" type="button" data-remember-signin hidden>Remember this sign-in</button><button class="button quiet" type="button" data-disconnect hidden>Disconnect</button></div>
    <form class="stack" id="migration-preview" hidden>
      <div class="stack" id="migration-archive">
        ${field("Existing PDF archive", "archive_root", "", 'placeholder="C:\\Papers\\Archive"')}
        <p class="setting-hint" id="migration-archive-hint"></p>
      </div>
      <p class="setting-hint" id="migration-recovery-hint" hidden>Elementley retrieves missing main and supplementary PDFs from Mendeley for your existing papers.</p>
      <div id="migration-pilot-collections" hidden>
        <label><input name="include_collections" type="checkbox" aria-describedby="migration-collections-hint"> Include Mendeley collections</label>
        <p class="setting-hint" id="migration-collections-hint">Reads your personal Mendeley folders and their membership IDs, including IDs outside the pilot. The preview keeps the pilot memberships, the matching folders, and their parent folders.</p>
      </div>
      <div class="button-row start"><button class="button dark" type="submit">Preview import</button></div>
    </form>
    <div id="migration-results"></div></div>`);
  const status = shell.querySelector("#migration-status");
  const login = shell.querySelector("#migration-login");
  const preview = shell.querySelector("#migration-preview");
  const results = shell.querySelector("#migration-results");
  const disconnect = shell.querySelector("[data-disconnect]");
  const rememberSignIn = shell.querySelector("[data-remember-signin]");
  const scope = shell.querySelector('select[name="scope"]');
  const archive = preview.elements.namedItem("archive_root");
  const includeCollections = preview.elements.namedItem("include_collections");
  const collectionOption = shell.querySelector("#migration-pilot-collections");
  const archiveSection = shell.querySelector("#migration-archive");
  const archiveHint = shell.querySelector("#migration-archive-hint");
  const recoveryHint = shell.querySelector("#migration-recovery-hint");
  const scopeCount = shell.querySelector("#migration-scope-count");
  let scopeChosen = false;
  let signInUrl = "";
  let previewRevision = 0;
  let allowResume = true;
  const dialogOpen = () => Boolean(preview.closest("dialog")?.open);
  const invalidatePreview = () => {
    previewRevision += 1;
    results.replaceChildren();
    preview.querySelector("[data-form-error]")?.remove();
  };
  const editPreview = () => {
    allowResume = false;
    invalidatePreview();
  };
  const updateScope = () => {
    const recovering = scope.value === "attachments";
    archive.disabled = archiveSection.hidden = recovering;
    recoveryHint.hidden = !recovering;
    scopeCount.hidden = recovering;
    archive.required = scope.value === "full";
    includeCollections.disabled = collectionOption.hidden = scope.value !== "pilot";
    archiveHint.textContent = archive.required
      ? "Enter the folder path on this PC. All subfolders will be scanned."
      : "Optional. Leave this empty to use Elementley’s verified local copies.";
  };
  scope.addEventListener("change", () => {
    scopeChosen = true;
    editPreview();
    updateScope();
  });
  includeCollections.addEventListener("change", editPreview);
  archive.addEventListener("input", editPreview);
  const callback = shell.querySelector("#callback-url");
  const copyRedirect = shell.querySelector("[data-copy-redirect]");
  copyRedirect.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(callback.textContent); }
    catch (error) { report(error); }
  });
  const update = async () => {
    const result = await api("/migration/status");
    if (!dialogOpen()) return;
    callback.textContent = result.redirect_uri ?? "";
    copyRedirect.disabled = !result.redirect_uri;
    const pending = result.sign_in_pending;
    login.hidden = result.connected || pending;
    preview.hidden = !result.connected;
    disconnect.hidden = !result.connected && !pending && !result.remembered;
    rememberSignIn.hidden = !result.connected || Boolean(result.remembered);
    disconnect.textContent = pending ? "Cancel sign-in" : "Disconnect";
    const pilotAvailable = result.pilot_count > 0 && result.pilot_count <= result.pilot_limit;
    scope.options[0].disabled = !pilotAvailable;
    const defaultScope = pilotAvailable ? "pilot" : "full";
    if ((!scopeChosen || (scope.value === "pilot" && !pilotAvailable)) && scope.value !== defaultScope) {
      scope.value = defaultScope;
      invalidatePreview();
    }
    scopeCount.textContent = pilotAvailable
      ? `${result.pilot_count} existing Mendeley papers · pilot limit ${result.pilot_limit}`
      : `${result.pilot_count} existing Mendeley papers · pilot completion requires 1–${result.pilot_limit}`;
    updateScope();
    if (result.busy) {
      login.hidden = true;
      preview.hidden = true;
      disconnect.hidden = true;
      rememberSignIn.hidden = true;
      status.textContent = "Elementley is processing the current Mendeley request.";
      return result;
    }
    if (!pending) {
      signInUrl = "";
      if (result.connected) {
        if (result.remember_error) status.textContent = "Signed in for this session. Windows Credential Manager could not save the sign-in.";
        else status.textContent = result.remembered ? "Signed in · remembered on this PC." : "Signed in. Choose which papers to migrate.";
      } else {
        status.textContent = result.remembered ? "Sign-in saved on this PC. Sign in again to continue." : "Ready for Mendeley sign-in.";
      }
    } else if (signInUrl) {
      const link = document.createElement("a");
      link.className = "button dark";
      link.href = signInUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "Continue to Mendeley";
      status.replaceChildren(link, document.createTextNode(" After you sign in, return here and select Check sign-in."));
    } else {
      status.textContent = "Finish in your Mendeley sign-in tab and select Check sign-in. You can also cancel and start again.";
    }
    return result;
  };
  shell.querySelector("[data-check]").addEventListener("click", () => update().catch(report));
  rememberSignIn.addEventListener("click", async () => {
    rememberSignIn.disabled = true;
    try {
      await api("/migration/remember", { method: "POST", body: {} });
      await update();
    } catch (error) {
      report(error);
    } finally {
      rememberSignIn.disabled = false;
    }
  });
  disconnect.addEventListener("click", async () => {
    allowResume = false;
    try {
      await api("/migration/disconnect", { method: "POST", body: {} });
      scopeChosen = false;
      includeCollections.checked = false;
      invalidatePreview();
      await update();
    }
    catch (error) { report(error); }
  });
  const connectForm = login.querySelector("form");
  for (const button of connectForm.querySelectorAll("[data-paste-credential]")) {
    button.addEventListener("click", async () => {
      const field = connectForm.elements.namedItem(button.dataset.pasteCredential);
      field.focus();
      try {
        const value = await navigator.clipboard.readText();
        if (value) field.value = value;
        else report(new Error("The clipboard has no text to paste."));
      } catch {
        report(new Error("Clipboard access is unavailable. Focus the field and press Ctrl+V."));
      }
    });
  }
  listenForm(connectForm, async (data) => {
    const body = {
      client_id: String(data.get("client_id")).trim(), client_secret: String(data.get("client_secret")),
      remember: data.has("remember"),
    };
    try {
      const response = await api("/migration/connect", { method: "POST", body });
      const url = new URL(response.authorization_url);
      if (url.protocol !== "https:" || !/^(?:[a-z0-9-]+\.)*mendeley\.com$/i.test(url.hostname)) throw new Error("Mendeley returned an unexpected sign-in URL.");
      signInUrl = url.href;
      await update();
      status.querySelector("a")?.focus();
    } finally { connectForm.reset(); }
  });
  const showPreview = (result) => renderMigrationPreview(result, results, async (summary) => {
    await reloadLibrary();
    if (!dialogOpen()) return;
    const recovering = result.scope === "attachments";
    if (summary.errors?.length) {
      const previous = results.querySelector("[data-migration-error]");
      if (previous) previous.remove();
      results.insertAdjacentHTML("afterbegin", `<section class="panel" data-migration-error><h3>${recovering ? "PDF recovery needs attention" : "Migration needs attention"}</h3><ul class="log-list">${summary.errors.map((item) => `<li>${escape(typeof item === "string" ? item : item.message || display(item))}</li>`).join("")}</ul><p class="muted small">${recovering ? "Retry to resume downloads, or check your Mendeley sign-in." : "Review the errors, then retry this preview or scan the archive again."}</p><h4>${recovering ? "Recovered so far" : "Imported so far"}</h4>${migrationSummary(recovering ? summary : { counts: summary.counts })}</section>`);
      return;
    }
    scopeChosen = false;
    preview.reset();
    await update();
    if (!dialogOpen()) return;
    results.innerHTML = `<section class="panel"><h3>${recovering ? "PDF recovery complete" : "Migration complete"}</h3>${migrationSummary(summary)}</section>`;
    toast(recovering ? "PDF recovery finished." : "Migration imported.");
  });
  listenForm(preview, async (data) => {
    allowResume = false;
    const selected = scope.value;
    const revision = ++previewRevision;
    const body = { scope: selected };
    if (selected !== "attachments") body.archive_root = String(data.get("archive_root")).trim();
    if (selected === "pilot") body.include_collections = data.has("include_collections");
    if (selected === "attachments") {
      results.textContent = "Checking Mendeley for missing original PDFs on your existing papers…";
    } else if (selected === "pilot") {
      results.textContent = body.include_collections
        ? "Checking citation keys, annotations, and collection memberships for the pilot papers…"
        : "Checking original citation keys and annotations for the existing pilot papers…";
    } else {
      results.textContent = "Reading Mendeley and scanning the local archive…";
    }
    try {
      const result = await api("/migration/preview", { method: "POST", body });
      if (previewRevision !== revision || scope.value !== selected || !dialogOpen()) return;
      showPreview(result);
    } catch (error) {
      if (previewRevision !== revision || scope.value !== selected || !dialogOpen()) return;
      results.replaceChildren();
      throw error;
    }
  });
  const initial = await update().catch((error) => {
    if (dialogOpen()) status.textContent = error.message;
  });
  if (!initial?.connected || initial.busy || !initial.has_preview || !allowResume) return;
  try {
    const result = await api("/migration/preview/resume", { method: "POST", body: {} });
    if (!allowResume || !dialogOpen() || preview.hidden) return;
    if (!result) {
      await update();
      return;
    }
    scope.value = result.scope;
    scopeChosen = true;
    archive.value = result.archive_input ?? "";
    includeCollections.checked = result.scope === "pilot" && Boolean(result.include_collections);
    updateScope();
    showPreview(result);
  } catch (error) {
    if (allowResume && dialogOpen()) status.textContent = error.message;
  }
}

function migrationSummary(value) {
  const labels = {
    cloud_downloaded: "Downloaded from Mendeley", cloud_unavailable: "Mendeley originals still unavailable",
    cloud_checksum_differences: "Downloaded versions with a different checksum",
    cloud_annotations_skipped: "Old annotations skipped on those versions",
  };
  const summary = Object.entries(value?.counts || value || {}).filter(([, count]) => typeof count === "number");
  const warnings = value?.warnings || [];
  return `<ul class="log-list">${summary.map(([key, count]) => `<li>${escape(labels[key] || key.replace(/_/g, " "))} · ${count}</li>`).join("")}${warnings.map((item) => `<li>${escape(typeof item === "string" ? item : item.message || display(item))}</li>`).join("")}</ul>`;
}

function renderMigrationPreview(preview, target, complete) {
  const articles = preview.articles || [];
  const collections = preview.collections || [];
  const collectionById = new Map(collections.map((collection) => [collection.mendeley_id, collection]));
  const exact = [];
  const candidates = [];
  const withoutLocalPdf = [];
  const unmatched = preview.unmatched_pdfs || [];
  const warnings = preview.warnings || [];
  const keyChanges = preview.citation_key_changes || [];
  const pilot = preview.scope === "pilot";
  const recovering = preview.scope === "attachments";
  const pilotCollections = pilot && preview.include_collections;
  const pilotMembers = new Map();
  const restoredKeys = keyChanges.filter((entry) => entry.action === "restore").length;
  let notes = 0;
  for (const article of articles) {
    if (pilotCollections) {
      for (const id of article.collection_ids || []) pilotMembers.set(id, (pilotMembers.get(id) || 0) + 1);
    }
    const title = article.metadata?.title || article.mendeley_id;
    const attachments = article.attachments || [];
    const suggestions = recovering ? [] : attachments.filter((item) => item.candidates?.length);
    let hasExactMatch = false;
    for (const item of attachments) {
      if (!item.path) continue;
      exact.push({ item, title });
      hasExactMatch = true;
      notes += (item.annotations || []).length;
    }
    for (const [index, item] of suggestions.entries()) {
      const attachment = `PDF attachment ${index + 1}${item.name ? ` (${item.name})` : ""}`;
      const label = suggestions.length > 1 ? `${title} · ${attachment}` : title;
      candidates.push({ item, label });
    }
    if (!hasExactMatch && !suggestions.length) withoutLocalPdf.push(title);
  }
  const collectionPaths = collections.map((collection) => {
    const names = [collection.name];
    const visited = new Set([collection.mendeley_id]);
    let parent = collectionById.get(collection.parent_id);
    while (parent && !visited.has(parent.mendeley_id)) {
      visited.add(parent.mendeley_id);
      names.unshift(parent.name);
      parent = collectionById.get(parent.parent_id);
    }
    const path = names.join(" / ");
    if (!pilotCollections) return path;
    const count = pilotMembers.get(collection.mendeley_id);
    return `${path} · ${count ? `${count} direct pilot ${count === 1 ? "paper" : "papers"}` : "Parent folder"}`;
  });
  const heading = recovering ? "Missing PDF recovery preview" : pilot ? "Pilot update preview" : "Import preview";
  const action = recovering ? "Recover PDFs" : pilot ? "Update pilot papers" : "Import library";
  const scopeSummary = pilot
    ? `${articles.length} of ${preview.pilot_count} pilot papers${pilotCollections ? ` · ${collections.length} ${collections.length === 1 ? "collection" : "collections"}` : ""}`
    : `${articles.length} papers · ${collections.length} collections`;
  const reviewSummary = recovering
    ? `${preview.cloud_candidates ?? 0} Mendeley download candidates · ${preview.already_linked ?? 0} already linked`
    : `${scopeSummary} · ${exact.length} matched PDFs · ${notes} eligible annotations`;
  target.innerHTML = `<form class="stack"><section class="panel"><h3>${heading}</h3>
    <p>${escape(reviewSummary)}</p>
    ${exact.length ? `<details><summary>Exact PDF matches (${exact.length})</summary><ul class="log-list">${exact.map(({ item, title }) => `<li><strong>${escape(title)}</strong>${item.name ? `<br>${escape(item.name)}` : ""}<br><span class="mono">${escape(item.path)}</span>${item.annotations?.length ? `<br>${item.annotations.length} eligible ${item.annotations.length === 1 ? "annotation" : "annotations"}` : ""}</li>`).join("")}</ul></details>` : ""}
    ${collectionPaths.length ? `<details><summary>Collections (${collectionPaths.length})</summary><ul class="log-list">${collectionPaths.map((path) => `<li>${escape(path)}</li>`).join("")}</ul></details>` : ""}
    ${pilotCollections && !collectionPaths.length ? "<p>No Mendeley collections matched the retrieved pilot papers.</p>" : ""}
    ${!recovering && withoutLocalPdf.length ? `<details><summary>Papers without local PDFs (${withoutLocalPdf.length})</summary><ul class="log-list">${withoutLocalPdf.map((title) => `<li>${escape(title)}</li>`).join("")}</ul></details>` : ""}
    ${keyChanges.length ? `<details open><summary>Citation keys · ${restoredKeys} to restore · ${keyChanges.length - restoredKeys} to review</summary><ul class="log-list">${keyChanges.map((entry) => `<li><strong>${escape(entry.title)}</strong><br>${escape(entry.current || "No local key")} → ${escape(entry.proposed)}${entry.reason ? `<br><span class="muted small">${escape(entry.reason)}</span>` : ""}</li>`).join("")}</ul></details>` : ""}
    ${unmatched.length ? `<details><summary>${unmatched.length} unmatched PDFs</summary><ul class="log-list">${unmatched.map((item) => `<li>${escape(typeof item === "string" ? item : item.path || item.name || display(item))}</li>`).join("")}</ul></details>` : ""}
    ${warnings.length ? `<details><summary>${warnings.length} warnings</summary><ul class="log-list">${warnings.map((item) => `<li>${escape(typeof item === "string" ? item : item.message || display(item))}</li>`).join("")}</ul></details>` : ""}</section>
    ${candidates.length ? `<div class="migration-list"><p>Review suggested PDF matches.</p>${candidates.map(({ item, label }, index) => `<label>${escape(label)}<select name="${index}"><option value="">Import metadata only</option>${item.candidates.map((candidate) => `<option value="${escape(candidate.path)}">${escape(candidate.path)}</option>`).join("")}</select></label>`).join("")}</div>` : ""}
    <div class="button-row"><button type="submit" class="button dark" ${pilot && !articles.length ? "disabled" : ""}>${action}</button></div></form>`;
  const counts = {};
  const reportedWarnings = new Set();
  const form = target.querySelector("form");
  listenForm(form, async (data) => {
    const selections = Object.fromEntries(candidates.flatMap(({ item }, index) => {
      const path = data.get(String(index));
      return path ? [[item.selection_id ?? item.mendeley_file_id, path]] : [];
    }));
    const body = { preview_id: preview.preview_id, selections };
    if (recovering) body.download_missing = true;
    const submit = recovering ? form.querySelector('button[type="submit"]') : null;
    if (submit) submit.textContent = "Recovering PDFs…";
    let result;
    try { result = await api("/migration/apply", { method: "POST", body }); }
    finally { if (submit) submit.textContent = action; }
    if (recovering) {
      delete counts.cloud_unavailable;
      reportedWarnings.clear();
    }
    for (const [field, count] of Object.entries(result)) {
      if (typeof count === "number") counts[field] = (counts[field] || 0) + count;
    }
    for (const warning of result.warnings || []) reportedWarnings.add(warning);
    await complete({ counts, errors: result.errors, warnings: [...reportedWarnings] });
  });
}

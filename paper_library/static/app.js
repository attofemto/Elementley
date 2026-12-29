import { actions, api, byId, closeDialog, dialog, escape, field, listenForm, metadataFields, report, routeId, toast } from "./ui.js";
import { activeReaderArticle, closeReader, connectReaderAutoRead, connectReaderDefaults, connectReaderHistory, connectReaderInspector, refreshReaderAfterSync, refreshReaderArticles, showReader } from "./reader.js?v=38f98fa24b31";
import { renderActivity, renderConflicts, renderSettings, renderSyncButton } from "./workspace.js?v=0993c39cf676";
import { showContextMenu } from "./context-menu.js?v=cdca29390ddc";
import { collectionIcons, collectionIcon } from "./collection-icons.js?v=e43ddcc75086";
import { bindPanelSizing } from "./panel-sizing.js?v=a95a7633b8df";

const state = {
  view: "library", collection: null, current: null, articles: [], collections: [],
  selected: new Set(), selectionAnchor: null,
  settings: { citation_style: "apa", shortcut: "Ctrl+Shift+Y" }, status: {},
  filters: {}, appliedFilters: {}, appliedSearch: false, libraryTotal: null, libraryRequest: null,
  order: { key: "added_at", direction: -1 }, detailTab: "details", drafts: new Map(),
  collapsedCollections: new Set(), removedCollections: [], facets: [], facetScope: null,
};
const columns = [
  ["favorite", "Favorite", "★"], ["read", "Read", "●"], ["format", "Files", "📎︎"],
  ["authors", "Authors"], ["title", "Title"], ["year", "Year"],
  ["publication", "Published in"], ["added_at", "Added"],
];
const compareText = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const addedDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const addedDateTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const savedViews = {
  "recently-added": ["Recently Added", "No papers were added in the past 14 days."],
  "recently-read": ["Recently Read", "Open a PDF to add it to your reading history."],
  favorites: ["Favorites", "Star a paper to find it here."],
  unsorted: ["Unsorted", "Papers outside all collections appear here."],
};
const libraryViews = new Set(["library", "review", "collection", "trash", ...Object.keys(savedViews)]);
const recentOrders = new Map([
  ["recently-added", { key: "added_at", direction: -1 }],
  ["recently-read", { key: "last_read_at", direction: -1 }],
]);
const paperStatePending = new Set();
let searchTimer;
let statusRequest;
let lastStatusPoll = Date.now();
let loadedStatus;
let lastLibraryLoad;
let sortedPapers;
let lastFacetRender;
const facetOptions = new WeakMap();
const paperRows = new Map();
let libraryPaintPending = false;
let importRunning = false;
let trashChanging = false;
const paperDragType = "application/x-elementley-papers";
let draggedPaperIds = [];
let paperDropRow = null;

function display(value, fallback = "") {
  return Array.isArray(value) ? value.join(", ") || fallback : value === null || value === "" || value === undefined
    ? fallback
    : String(value);
}

function friendlyArticle(article) { return article?.title || "Untitled paper"; }
function getArticle() { return state.articles.find((item) => item.id === state.current); }
function isPdf(attachment) { return attachment.is_pdf !== false; }
function articleReadOnly(article) {
  return article.trash_readonly ?? Boolean(article.trashed || article.conflicts?.trashed || state.status.trash_readonly_ids?.includes(article.id));
}

function mainPdf(article) {
  const attachments = article?.attachments || [];
  return attachments.find((item) => item.role === "main" && isPdf(item))
    || attachments.find((item) => item.role === undefined && isPdf(item));
}

const cloudIcon = '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M7 18a5 5 0 0 1-1-9.9 6.5 6.5 0 0 1 12.6 1.4A4.3 4.3 0 0 1 18 18M12 11v10m-3-3 3 3 3-3"/></svg>';
const localIcon = '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="m8 10 3 3 5-5M12 17v3m-4 0h8"/></svg>';

function availability(attachment) {
  if (attachment?.available_offline === false) return "Cloud only";
  if (state.settings.mirror_documents === false && attachment?.available_offline === true) return "Available offline";
  return "";
}

function fileAvailability(attachment, prefix = "") {
  const label = availability(attachment);
  if (!label) return "";
  const local = attachment.available_offline;
  const hint = local ? "Saved on this PC. No connection needed." : "Downloads from Nextcloud when opened and stays on this PC.";
  return `<span class="file-availability" data-storage="${local ? "local" : "cloud"}" title="${hint}">${local ? localIcon : cloudIcon}${prefix}${label}</span>`;
}

function paperTime(value) {
  const parsed = typeof value === "string" && Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function openMainPdf(article) {
  const attachment = mainPdf(article);
  if (attachment) showReader(article, attachment).catch(report);
}

async function openImportedPdf(articleId, attachmentId) {
  const article = await api(`/articles/${routeId(articleId)}`);
  if (state.view !== "activity") return;
  const attachment = article.attachments.find((file) => file.id === attachmentId && isPdf(file));
  if (!attachment) throw new Error("This PDF is no longer attached to the paper.");
  await showReader(article, attachment);
}

function trashConflicts(status) {
  return (status.conflicts || []).filter((item) => item.entity === "article" && item.field === "trashed");
}

function readerSyncChanges(status) {
  return JSON.stringify([status.pdf_revision ?? status.last_sync,
    (status.conflicts || []).filter((item) => item.entity === "attachment" || item.entity === "annotation")]);
}

function updateEmptyLibrary() {
  const hint = byId("empty-library-hint");
  if (!hint) return;
  hint.textContent = state.status.sync_state === "syncing"
    ? "Syncing with Nextcloud. Papers will appear here as changes are applied."
    : "Import PDFs here or drop them into your watched inbox.";
}

function updateStatus(status, articles = []) {
  const priorConflicts = new Map(trashConflicts(state.status).map((item) => [item.key, JSON.stringify(item.variants)]));
  const priorReaderSync = readerSyncChanges(state.status);
  state.status = status || state.status;
  const backend = state.view === "settings" && byId("backend-version");
  if (backend && status?.backend_version && backend.textContent !== status.backend_version) {
    backend.textContent = status.backend_version;
    byId("settings-backend-changed").hidden = false;
  }
  const changedConflicts = [];
  for (const item of trashConflicts(state.status)) {
    if (priorConflicts.get(item.key) !== JSON.stringify(item.variants)) changedConflicts.push(item.key);
    priorConflicts.delete(item.key);
  }
  for (const id of priorConflicts.keys()) changedConflicts.push(id);
  const readerChanged = priorReaderSync !== readerSyncChanges(state.status);
  refreshReaderArticles(articles, state.status.duplicate_citation_keys, state.status.trash_readonly_ids, changedConflicts, readerChanged);
  refreshReaderAfterSync(readerChanged);
  renderSyncButton(state.status, byId("sync-button"));
  updateEmptyLibrary();
  byId("conflict-count").textContent = state.status.conflicts?.length || "";
  if (state.status.review_count !== undefined) byId("review-count").textContent = state.status.review_count || "";
  if (state.view === "activity") renderActivity(state.status, byId("aux-view"), refreshStatus, openImportedPdf);
}

async function checkStatus() {
  const collectionChanges = (status) => JSON.stringify([status.collection_removals,
    (status.conflicts || []).filter((item) => item.entity === "collection" && item.field === "removed")]);
  const status = await api("/status");
  // Compare with the last rows we actually displayed. A status poll can skip a
  // refresh during a burst of changes or while a user request is still in flight.
  const previous = loadedStatus || state.status;
  const libraryChanged = previous.library_revision !== status.library_revision ||
    (status.library_revision === undefined && previous.last_sync !== status.last_sync);
  const searchChanged = state.appliedSearch && previous.search_revision !== status.search_revision;
  updateStatus(status);
  const due = status.sync_state !== "syncing" || !lastLibraryLoad || Date.now() - lastLibraryLoad >= 6000;
  if (due && !state.libraryRequest && !searchTimer && !draggedPaperIds.length &&
      (collectionChanges(previous) !== collectionChanges(status) ||
       (libraryViews.has(state.view) && (libraryChanged || searchChanged)))) {
    await loadLibrary({ background: true });
  }
  return status;
}

function refreshStatus() {
  if (!statusRequest) {
    lastStatusPoll = Date.now();
    statusRequest = checkStatus().finally(() => { statusRequest = null; });
  }
  return statusRequest;
}

async function loadLibrary({ updateFacets = false, background = false } = {}) {
  state.libraryRequest?.abort();
  const request = new AbortController();
  state.libraryRequest = request;
  const args = new URLSearchParams();
  const query = byId("search").value.trim();
  if (query) args.set("query", query);
  const appliedFilters = Object.fromEntries(Object.entries(state.filters).filter(([, value]) => value));
  for (const [key, value] of Object.entries(appliedFilters)) args.set(key, value);
  if (state.collection) args.set("collection", state.collection);
  if (state.view === "review") args.set("review", "true");
  if (state.view === "trash") args.set("trash", "true");
  if (Object.hasOwn(savedViews, state.view)) args.set("view", state.view);
  const suffix = args.size ? `?${args}` : "";
  try {
    const data = await api(`/library${suffix}`, { signal: request.signal });
    if (state.libraryRequest !== request) return;
    state.appliedFilters = appliedFilters;
    state.appliedSearch = Boolean(query);
    renderFilterTone();
    const previousCollections = state.collections;
    state.articles = data.articles || [];
    state.collections = data.collections || [];
    state.removedCollections = data.removed_collections || [];
    loadedStatus = data.status;
    lastLibraryLoad = Date.now();
    updateStatus(data.status, state.articles);
    if (state.view === "collection" && !currentCollection()) {
      const byId = new Map(previousCollections.map((item) => [item.id, item]));
      const visible = new Set(state.collections.map((item) => item.id));
      let parent = byId.get(state.collection)?.parent_id;
      const visited = new Set([state.collection]);
      while (parent && !visible.has(parent) && !visited.has(parent)) {
        visited.add(parent);
        parent = byId.get(parent)?.parent_id;
      }
      history.replaceState(history.state, "", visible.has(parent) ? `#collection/${routeId(parent)}` : "#library");
      await openView({ preserveReader: true });
      return;
    }
    const scope = state.collection ?? state.view;
    if (state.facetScope !== scope || (!query && !Object.values(state.filters).some(Boolean))) {
      state.facets = state.articles;
      state.facetScope = scope;
    } else if (updateFacets) {
      const visibleArticles = new Map(state.articles.map((article) => [article.id, article]));
      state.facets = state.facets.map((article) => visibleArticles.get(article.id) ?? article);
    }
    if (!args.size) {
      state.libraryTotal = state.articles.length;
      byId("library-count").textContent = state.libraryTotal;
    }
    const visible = new Set(state.articles.map((article) => article.id));
    state.selected = new Set([...state.selected].filter((id) => visible.has(id)));
    if (!visible.has(state.current)) {
      const sorted = orderedArticles();
      state.current = sorted.find((article) => state.selected.has(article.id))?.id ?? sorted[0]?.id ?? null;
      if (!state.selected.size && state.current) state.selected.add(state.current);
    }
    if (!visible.has(state.selectionAnchor)) state.selectionAnchor = state.current;
    if (activeReaderArticle()) libraryPaintPending = true;
    else paintLibrary();
  } catch (error) {
    // Keep the readable list and editor on a transient background failure.
    // The loaded revision stays behind, so the next poll retries the refresh.
    if (error.name === "AbortError" || background) return;
    if (state.libraryRequest === request) {
      libraryPaintPending = false;
      paperRows.clear();
      byId("article-list").innerHTML = `<p class="empty error">${escape(error.message)}</p>`;
      byId("library-result").textContent = "";
      state.current = null;
      state.selected.clear();
      state.selectionAnchor = null;
      renderDetail();
    }
  } finally {
    if (state.libraryRequest === request) state.libraryRequest = null;
  }
}

function paintLibrary() {
  libraryPaintPending = false;
  renderCollectionTree();
  renderFacets();
  renderLibrary();
}

function currentCollection() { return state.collections.find((item) => item.id === state.collection); }
function libraryTitle() {
  return currentCollection()?.name || savedViews[state.view]?.[0]
    || ({ review: "Needs review", trash: "Trash" }[state.view] ?? "All Documents");
}

function libraryOrder() { return recentOrders.get(state.view) ?? state.order; }

function collectionChildren() {
  const ids = new Set(state.collections.map((item) => item.id));
  const children = new Map();
  for (const collection of state.collections) {
    const parent = ids.has(collection.parent_id) ? collection.parent_id : null;
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push(collection);
  }
  for (const group of children.values()) group.sort((a, b) => display(a.name).localeCompare(display(b.name)));
  return children;
}

function renderCollectionBranches(children, collapsed, renderEntry) {
  const seen = new Set();
  function visit(item, depth, visible) {
    if (seen.has(item.id)) return "";
    seen.add(item.id);
    const subfolders = children.get(item.id) || [];
    const expanded = !collapsed?.has(item.id);
    const descendants = subfolders.map((child) => visit(child, depth + 1, visible && expanded)).join("");
    return visible ? renderEntry(item, depth, subfolders.length > 0, expanded, descendants) : "";
  }
  const roots = children.get(null) || [];
  return [...roots, ...state.collections].map((item) => visit(item, 0, true)).join("");
}

function renderCollectionTree() {
  const children = collectionChildren();
  byId("collapse-collections").disabled = !state.collections.some((item) => children.has(item.id));
  byId("collection-tree").innerHTML = renderCollectionBranches(children, state.collapsedCollections,
    (item, depth, hasChildren, expanded, descendants) => {
      const name = display(item.name, "Unnamed collection");
      const active = state.collection === item.id;
      return `<div class="collection-row" style="--depth:${Math.min(depth, 9)}">
      ${hasChildren ? `<button type="button" class="tree-toggle" data-toggle-collection="${escape(item.id)}" aria-expanded="${expanded}" aria-label="${expanded ? "Collapse" : "Expand"} ${escape(name)}">${expanded ? "▾" : "▸"}</button>` : '<span class="tree-spacer"></span>'}
      <button type="button" class="nav-button${active ? " active" : ""}" data-collection="${escape(item.id)}" aria-current="${active ? "page" : "false"}">${collectionIcon(item.icon) || '<span class="folder-icon" aria-hidden="true"></span>'}<span class="collection-name" title="${escape(name)}">${escape(name)}</span></button></div>${descendants}`;
    });
}

function orderedArticles() {
  const { key, direction } = libraryOrder();
  if (sortedPapers?.source === state.articles && sortedPapers.key === key && sortedPapers.direction === direction) {
    return sortedPapers.items;
  }
  const value = (article) => {
    switch (key) {
      case "added_at":
      case "last_read_at": return paperTime(article[key]);
      case "year": return Number.isFinite(article.year) ? article.year : null;
      case "format": return mainPdf(article) ? 2 : Number(Boolean(article.attachments?.length));
      case "favorite":
      case "read": return Number(Boolean(article[key]));
      case "title": return friendlyArticle(article);
      default: return display(article[key]);
    }
  };
  const items = state.articles.map((article) => ({ article, value: value(article) })).sort((a, b) => {
    const first = a.value;
    const second = b.value;
    const missing = Number(first === null) - Number(second === null);
    if (missing) return missing;
    const comparison = first === null ? 0 : typeof first === "number" ? first - second : compareText.compare(first, second);
    return direction * comparison || compareText.compare(friendlyArticle(a.article), friendlyArticle(b.article)) ||
      a.article.id.localeCompare(b.article.id);
  }).map(({ article }) => article);
  sortedPapers = { source: state.articles, key, direction, items };
  return items;
}

function renderFilterTone() {
  const values = state.appliedFilters;
  const active = Object.values(values).some(Boolean);
  byId("article-list").classList.toggle("is-filtered", active || state.appliedSearch);
  byId("filters").classList.toggle("has-applied-filter", active);
  byId("filters-button").classList.toggle("has-applied-filter", active);
  byId("search").closest(".search-input").classList.toggle("has-applied-filter", state.appliedSearch);
  document.querySelector(".facet-pane").classList.toggle("has-applied-filter",
    Object.keys(values).some((key) => key.startsWith("facet_")));
  for (const input of byId("filters").querySelectorAll("input[name]")) {
    input.classList.toggle("has-applied-filter", Boolean(values[input.name] || values[`facet_${input.name}`]));
  }
}

function renderFacets() {
  const key = byId("facet-kind").value;
  const field = { author: "authors", publication: "publication", tag: "tags", year: "year" }[key];
  const articles = state.facets.length ? state.facets : state.articles;
  const active = state.filters[`facet_${key}`];
  const search = byId("facet-search").value.trim().toLocaleLowerCase();
  if (lastFacetRender?.articles === articles && lastFacetRender.key === key &&
      lastFacetRender.active === active && lastFacetRender.search === search) return;
  lastFacetRender = { articles, key, active, search };
  let byField = facetOptions.get(articles);
  if (!byField) facetOptions.set(articles, byField = new Map());
  if (!byField.has(field)) {
    const values = new Map();
    for (const article of articles) {
      const items = Array.isArray(article[field]) ? article[field] : [article[field]];
      for (const value of new Set(items.filter(Boolean).map(String))) values.set(value, (values.get(value) || 0) + 1);
    }
    byField.set(field, [...values].sort(([a], [b]) => compareText.compare(a, b)));
  }
  let options = byField.get(field);
  if (active && !options.some(([value]) => value === active)) {
    options = [...options, [active, 0]].sort(([a], [b]) => compareText.compare(a, b));
  }
  if (search) options = options.filter(([value]) => value.toLocaleLowerCase().includes(search));
  byId("facet-values").innerHTML = options.length
    ? options.map(([value, count]) => `<button type="button" data-facet="${escape(value)}" aria-pressed="${active === value}" title="${escape(value)}"><span>${escape(value)}</span><small>${count}</small></button>`).join("")
    : '<p class="facet-empty">No values</p>';
}

function paperStateLocked(article, field) {
  return articleReadOnly(article) || Boolean(article.conflicts?.[field]) || paperStatePending.has(`${article.id}:${field}`);
}

function paperStateButton(article, field, selected) {
  const pressed = Boolean(article[field]);
  const favorite = field === "favorite";
  const name = favorite ? "Favorite" : "Read";
  const action = favorite
    ? (pressed ? "Remove from favorites" : "Add to favorites")
    : (pressed ? "Mark as unread" : "Mark as read");
  const disabled = paperStateLocked(article, field);
  return `<button type="button" class="paper-state-button" data-paper-state="${field}" aria-pressed="${pressed}"
    aria-label="${escape(`${name} — ${friendlyArticle(article)}`)}" title="${action}" tabindex="${selected ? 0 : -1}" ${disabled ? "disabled" : ""}>
    <span aria-hidden="true">${favorite ? (pressed ? "★" : "☆") : (pressed ? "○" : "●")}</span></button>`;
}

function paperFiles(article) {
  const pdf = mainPdf(article);
  const companions = (article.attachments || []).filter((item) => item !== pdf).length;
  const summary = [pdf ? "PDF attached" : "", availability(pdf), companions ? `${companions} supplementary ${companions === 1 ? "file" : "files"}` : ""]
    .filter(Boolean).join(" · ") || "No attached files";
  return `<span class="paper-file-indicator" role="img" aria-label="${summary}" title="${summary}">
    <span aria-hidden="true">${pdf?.available_offline === false ? cloudIcon : pdf ? "▤" : ""}${companions ? '<span class="paper-supplement-indicator">📎︎</span>' : ""}${!pdf && !companions ? "—" : ""}</span></span>`;
}

function paperCellValue(value) {
  const text = escape(display(value, "—"));
  return `<span class="paper-cell-value" title="${text}">${text}</span>`;
}

function selectedPapers() {
  return orderedArticles().filter((article) => state.selected.has(article.id));
}

function singleSelectedPaper() {
  if (state.selected.size !== 1) return null;
  return state.articles.find((article) => state.selected.has(article.id)) || null;
}

function renderSelectionCount() {
  const count = state.articles.length;
  const suffix = state.selected.size > 1 ? ` · ${state.selected.size} selected` : "";
  byId("library-result").textContent = `${count} ${count === 1 ? "paper" : "papers"}${suffix}`;
}

function renderLibrary() {
  if (!libraryViews.has(state.view)) return;
  const collection = currentCollection();
  byId("page-title").textContent = libraryTitle();
  byId("edit-collection").hidden = !collection || collection.locked;
  byId("collection-locked").hidden = !collection?.locked;
  renderRemovedCollections();
  const count = state.articles.length;
  renderSelectionCount();
  const list = byId("article-list");
  paperRows.clear();
  if (count) {
    const readingView = state.view === "recently-read";
    const timeKey = readingView ? "last_read_at" : "added_at";
    const visibleColumns = readingView ? [...columns.slice(0, -1), [timeKey, "Last Read"]] : columns;
    const order = libraryOrder();
    const headers = visibleColumns.map(([key, label, icon]) => {
      const sorted = order.key === key;
      const ascending = order.direction > 0;
      const col = key === timeKey ? "added" : key;
      return `<th scope="col" class="col-${col}"${sorted ? ` aria-sort="${ascending ? "ascending" : "descending"}"` : ""}>
        <button type="button" data-sort="${key}" title="Sort by ${label}">${icon ? `<span class="paper-column-icon" aria-hidden="true">${icon}</span><span class="sr-only">${label}</span>` : label}
        ${sorted ? `<span class="paper-sort-direction" aria-hidden="true">${ascending ? "▴" : "▾"}</span>` : ""}</button></th>`;
    }).join("");
    const rows = orderedArticles().map((article) => {
      const snippet = article.snippets?.[0];
      const current = state.current === article.id;
      const stamp = paperTime(article[timeKey]);
      return `<tr data-article="${escape(article.id)}" data-current="${current}" aria-selected="${state.selected.has(article.id)}"${articleReadOnly(article) ? "" : ' draggable="true"'}>
        <td class="col-favorite">${paperStateButton(article, "favorite", current)}</td>
        <td class="col-read">${paperStateButton(article, "read", current)}</td>
        <td class="col-format">${paperFiles(article)}</td>
        <td class="col-authors">${paperCellValue(article.authors)}</td>
        <td class="col-title"><div class="paper-title-cell"><button type="button" class="paper-link" tabindex="${current ? 0 : -1}" title="${escape(friendlyArticle(article))}">${escape(friendlyArticle(article))}</button>
        ${article.duplicate_citation_key ? '<span class="paper-citation-warning warning" role="img" aria-label="Duplicate citation key" title="Duplicate citation key">!</span>' : ""}</div>
        ${snippet ? `<span class="article-snippet">Page ${Number(snippet.page) + 1} · ${escape(snippet.text)}</span>` : ""}</td>
        <td class="col-year">${paperCellValue(article.year)}</td>
        <td class="col-publication">${paperCellValue(article.publication)}</td>
        <td class="col-added">${stamp === null ? paperCellValue(null) : `<time class="paper-cell-value" datetime="${escape(article[timeKey])}" title="${escape(addedDateTime.format(stamp))}">${escape(addedDate.format(stamp))}</time>`}</td>
      </tr>`;
    }).join("");
    list.innerHTML = `<table class="paper-table" role="grid" aria-label="Papers" aria-multiselectable="true"><thead><tr>${headers}</tr></thead><tbody>${rows}</tbody></table>`;
    for (const row of list.querySelectorAll("[data-article]")) paperRows.set(row.dataset.article, row);
  } else {
    let title = "No papers yet";
    let text = "";
    let action = '<button class="button dark" type="button" data-pick-files>Import PDFs</button>';
    if (byId("search").value.trim() || Object.values(state.filters).some(Boolean)) {
      title = "No papers match";
      text = "Try a different search or clear the metadata filters.";
      action = "";
    } else if (state.view === "review") {
      title = "Nothing to review";
      text = "Papers with uncertain metadata or duplicate citation keys will be listed here.";
      action = "";
    } else if (state.view === "trash") {
      title = state.removedCollections.length ? "No papers in Trash" : "Trash is empty";
      text = "Papers moved here can be restored to their collections.";
      action = "";
    } else if (Object.hasOwn(savedViews, state.view)) {
      text = savedViews[state.view][1];
      action = "";
    } else if (collection) {
      title = "This collection is empty";
      text = "Import PDFs into this collection, or add a paper from All papers.";
    }
    list.innerHTML = `<div class="empty-library"><h2>${title}</h2><p class="muted"${action ? ' id="empty-library-hint"' : ""}>${text}</p>${action}</div>`;
    updateEmptyLibrary();
    list.querySelector("[data-pick-files]")?.addEventListener("click", () => pickImport("import-files"));
  }
  renderDetail();
}

function renderRemovedCollections() {
  const section = byId("removed-collections");
  section.hidden = state.view !== "trash" || !state.removedCollections.length;
  if (section.hidden) return;
  const visible = new Set(state.collections.map((item) => item.id));
  byId("removed-collection-list").innerHTML = state.removedCollections.map((item) => {
    const name = escape(display(item.name, "Unnamed collection"));
    const path = ["My Library", ...(item.path || [])].join(" › ");
    const parentMissing = item.parent_id && !visible.has(item.parent_id);
    return `<li class="removed-collection-row"><div><strong>${name}</strong>
      <p class="muted small">${escape(path)}</p>
      ${item.can_restore ? "" : parentMissing ? '<p class="muted small">Restore its parent collection first.</p>' :
        '<p class="muted small">Resolve the collection’s <a href="#conflicts">conflicts</a> to restore it.</p>'}</div>
      <button type="button" class="button secondary" data-restore-collection="${routeId(item.id)}" aria-label="Restore ${name}"${item.can_restore ? "" : " disabled"}>Restore</button></li>`;
  }).join("");
}

function selectArticle(id, { range = false, toggle = false } = {}) {
  const previousCurrent = state.current;
  const previousSelected = new Set(state.selected);
  const changed = previousCurrent !== id;
  if (range) {
    const visible = orderedArticles().map((article) => article.id);
    const last = visible.indexOf(id);
    const anchor = visible.indexOf(state.selectionAnchor || state.current);
    const first = anchor < 0 ? last : anchor;
    const ownRange = visible.slice(Math.min(first, last), Math.max(first, last) + 1);
    state.selected = new Set(toggle ? [...state.selected, ...ownRange] : ownRange);
    state.selectionAnchor = visible[first];
  } else {
    if (toggle) {
      if (!state.selected.delete(id)) state.selected.add(id);
    } else {
      if (!changed && state.selected.size === 1 && state.selected.has(id)) return;
      state.selected = new Set([id]);
    }
    state.selectionAnchor = id;
  }
  state.current = id;
  const changedRows = new Set([previousCurrent, id]);
  for (const key of previousSelected) if (!state.selected.has(key)) changedRows.add(key);
  for (const key of state.selected) if (!previousSelected.has(key)) changedRows.add(key);
  for (const key of changedRows) {
    const row = paperRows.get(key);
    if (!row) continue;
    const current = key === id;
    row.dataset.current = String(current);
    row.setAttribute("aria-selected", String(state.selected.has(key)));
    for (const control of row.querySelectorAll(".paper-link, [data-paper-state]")) control.tabIndex = current ? 0 : -1;
  }
  renderSelectionCount();
  renderDetail();
}

function renderDetail() {
  const article = getArticle();
  const detail = byId("article-detail");
  const multiple = state.selected.size > 1;
  const selected = singleSelectedPaper();
  const trashView = state.view === "trash";
  const collectionLocked = Boolean(currentCollection()?.locked);
  const canEditSelection = multiple && !trashView && !state.articles.some((item) => state.selected.has(item.id) && articleReadOnly(item));
  byId("add-reference").hidden = trashView;
  byId("add-reference").disabled = collectionLocked;
  for (const id of ["import-button", "import-folder-button"]) byId(id).disabled = importRunning || collectionLocked;
  const addSelected = byId("add-selected-collection");
  addSelected.hidden = !multiple || trashView;
  addSelected.disabled = !canEditSelection;
  byId("add-selected-tags").disabled = !canEditSelection;
  byId("merge-selected-papers").hidden = !multiple || trashView;
  byId("merge-selected-papers").disabled = !canEditSelection;
  const pdf = mainPdf(article);
  byId("toolbar-open").disabled = !pdf;
  byId("toolbar-open").title = pdf?.available_offline === false ? "Download from Nextcloud and open PDF" : "Open PDF";
  const copy = byId("toolbar-citation");
  copy.textContent = multiple ? "Copy citations" : "Copy citation";
  copy.disabled = !state.selected.size;
  byId("toolbar-copy-as").disabled = !state.selected.size;
  const trash = byId("toolbar-trash");
  trash.hidden = !article || selected?.id !== article.id;
  trash.textContent = article?.trashed ? "Restore" : "Move to Trash";
  trash.disabled = trashChanging || !article || Boolean(article.conflicts?.trashed) || (!article.trashed && articleReadOnly(article));
  if (!article) {
    detail.innerHTML = '<header class="inspector-header"><h2>Paper details</h2></header><p class="inspector-empty">Select a paper to inspect it.</p>';
    return;
  }
  const active = state.detailTab;
  const draft = state.drafts.get(article.id);
  if (active === "details" && !articleReadOnly(article) && draft && detail.dataset.article === article.id &&
      detail.querySelector("form")?.contains(document.activeElement)) return;
  detail.dataset.article = article.id;
  detail.innerHTML = `<div class="inspector-tabs" aria-label="Paper inspector">
    ${[["details", "Details"], ["notes", "Notes"], ["files", "Contents"]].map(([key, label]) =>
      `<button type="button" data-inspector="${key}" aria-pressed="${key === active}">${label}</button>`).join("")}</div>
    <div data-paper-inspector></div>`;
  for (const button of detail.querySelectorAll("[data-inspector]")) {
    button.addEventListener("click", () => {
      state.detailTab = button.dataset.inspector;
      renderDetail();
      detail.querySelector(`[data-inspector="${state.detailTab}"]`)?.focus();
    });
  }
  renderPaperInspector(detail.querySelector("[data-paper-inspector]"), article, active);
}

function renderPaperInspector(panel, article, active) {
  const draft = state.drafts.get(article.id);
  const readonly = articleReadOnly(article);
  if (active === "details" && !readonly && draft && panel.dataset.article === article.id &&
      panel.querySelector(".inspector-form")?.contains(document.activeElement)) return;
  panel.dataset.article = article.id;
  panel.innerHTML = `<header class="inspector-header"><h2>${escape(friendlyArticle(article))}</h2>
    ${active === "details" ? fileAvailability(mainPdf(article), "Main PDF · ") : ""}
    ${readonly ? `<p class="muted small">${article.trashed ? "In Trash" : article.conflicts?.trashed ? "Resolve the Trash status before editing." : "Read-only paper"}</p>` : ""}
    ${article.review ? '<p class="warning small">Metadata needs review</p>' : ""}
    ${article.duplicate_citation_key ? `<p class="warning small">Citation key <code>${escape(article.duplicate_citation_key)}</code> conflicts with another paper's key. Edit the key in Details.</p>` : ""}
    ${Object.keys(article.conflicts || {}).length ? '<a href="#conflicts" class="small">Resolve conflicting changes</a>' : ""}</header>
    <div class="inspector-content"></div>`;
  const content = panel.querySelector(".inspector-content");
  if (active === "details") {
    if (readonly) renderReadOnlyMetadata(content, article);
    else renderMetadataForm(content, article, draft);
    return;
  }
  if (active === "notes") {
    renderPaperNotes(content, article).catch(() => {
      content.textContent = "Could not load notes for this paper.";
    });
    return;
  }
  renderFiles(content, article);
}

function managedFileLocation(attachment) {
  if (attachment.available_offline === false) return "";
  return `<div class="file-location" data-managed-file="${routeId(attachment.id)}"><span class="muted small">Checking managed file…</span></div>`;
}

function attachmentRow(attachment, readonly) {
  const id = routeId(attachment.id);
  const title = escape(attachment.name || (isPdf(attachment) ? "Open PDF" : "Download file"));
  const locked = readonly || attachment.readonly;
  const cloud = attachment.available_offline === false;
  const remove = locked || !attachment.base_versions?.length ? "" :
    `<button type="button" class="button secondary small" data-detach-attachment="${id}" aria-label="Unlink ${title} from paper">Unlink</button>`;
  if (!isPdf(attachment)) {
    return `<div class="file-row"><span class="file-name">${title}</span>
      <a class="button secondary small" href="/api/v1/attachments/${id}/download" download aria-label="Download ${title}${cloud ? " from Nextcloud" : ""}">${cloud ? "Download from Nextcloud" : "Download"}</a>${remove}
      ${fileAvailability(attachment)}
      ${managedFileLocation(attachment)}</div>`;
  }
  const action = cloud ? `title="Download from Nextcloud and open PDF" aria-label="Download and open ${title}${locked ? " · read only" : ""}"` : "";
  return `<div class="file-row"><button type="button" class="attachment-link" data-attachment="${id}" ${action}>${title}${locked ? " · read only" : ""}</button>
    ${locked ? "" : `<button type="button" class="button secondary small" data-replace-attachment="${id}">Replace PDF</button>`}${remove}
    ${fileAvailability(attachment)}
    ${managedFileLocation(attachment)}</div>`;
}

function renderFiles(content, article) {
  const attachments = article.attachments || [];
  const main = mainPdf(article);
  const supplements = attachments.filter((item) => item !== main);
  const attachmentsById = new Map(attachments.map((item) => [routeId(item.id), item]));
  const detached = article.detached_attachments || [];
  const detachedById = new Map(detached.map((item) => [routeId(item.id), item]));
  const localFiles = new Map();
  const readonly = articleReadOnly(article);
  const attachMain = !readonly && !main && !article.main_pdf_conflicted;
  const snippets = (article.snippets || []).flatMap((snippet) => {
    const attachment = snippet.attachment_id ? attachments.find((item) => item.id === snippet.attachment_id) : main;
    return attachment && isPdf(attachment) ? [{ ...snippet, attachment }] : [];
  });
  content.innerHTML = `<div class="inspector-files">
    <section class="file-section"><div class="file-section-heading"><h3>Main PDF</h3>
      ${attachMain ? '<button type="button" class="button secondary small" data-attach-main>Attach main PDF</button>' : ""}</div>
      ${main ? attachmentRow(main, readonly) : article.main_pdf_conflicted ? "" : '<p class="muted small">No main PDF attached</p>'}
      ${article.main_pdf_conflicted ? '<p class="warning small">Resolve the main PDF conflict in <a href="#conflicts">Conflicts</a>.</p>' : ""}</section>
    <section class="file-section"><div class="file-section-heading"><h3>Supplementary files</h3>
      ${readonly ? "" : '<button type="button" class="button secondary small" data-add-supplements aria-label="Add supplementary files">Add files</button>'}</div>
      ${supplements.map((item) => attachmentRow(item, readonly)).join("") || '<p class="muted small">No supplementary files</p>'}</section>
    ${detached.length ? `<section class="file-section"><h3>Removed files</h3>
      ${detached.map((item) => {
        const title = escape(item.name || "Attachment");
        const canRestore = !readonly && item.restore_bases?.length && (item.role !== "main" || (!main && !article.main_pdf_conflicted));
        return `<div class="file-row"><span class="file-name">${title}${item.role === "main" ? " · Main PDF" : ""}</span>
          ${canRestore ? `<button type="button" class="button secondary small" data-restore-attachment="${routeId(item.id)}" aria-label="Restore ${title}">Restore</button>` : ""}
          ${managedFileLocation(item)}</div>`;
      }).join("")}</section>` : ""}
    ${snippets.length ? `<section class="file-section"><h3>Matches in the PDF text</h3>
      ${snippets.map((item, index) => `<button type="button" class="snippet-link" data-snippet="${index}">
        ${item.attachment === main ? "" : `${escape(item.attachment.name)} · `}Page ${item.page + 1} · ${escape(item.text)}</button>`).join("")}</section>` : ""}</div>`;
  content.querySelector("[data-add-supplements]")?.addEventListener("click", () => addSupplements(article));
  content.querySelector("[data-attach-main]")?.addEventListener("click", () => attachMainPdf(article));
  const locations = content.querySelectorAll("[data-managed-file]");
  if (locations.length) {
    api(`/articles/${routeId(article.id)}/local-files`).then(({ files }) => {
      if (!content.isConnected) return;
      for (const location of locations) {
        const id = location.dataset.managedFile;
        const linked = attachmentsById.get(id);
        const attachment = linked || detachedById.get(id);
        const file = files?.[attachment.id];
        if (!file?.path) {
          location.innerHTML = '<span class="muted small">No managed file on this PC.</span>';
          continue;
        }
        localFiles.set(id, file);
        const title = escape(attachment.name || "Attachment");
        const canRecycle = !readonly && !attachment.readonly && file.digest && Array.isArray(file.expected_versions);
        location.innerHTML = `<code class="mono small" data-managed-file-path>${escape(file.path)}</code>
          <div class="file-location-actions"><button type="button" class="button secondary small" data-copy-managed-path="${id}" aria-label="Copy path for ${title}">Copy path</button>
          ${canRecycle ? `<button type="button" class="button secondary small" data-recycle-managed-file="${id}" aria-label="Move local copy of ${title} to Recycle Bin">Recycle local copy</button>` : ""}</div>`;
      }
    }).catch(() => {
      if (!content.isConnected) return;
      for (const location of locations) location.innerHTML = '<span class="muted small">Managed file path unavailable.</span>';
    });
  }
  content.addEventListener("click", (event) => {
    const open = event.target.closest("[data-attachment]");
    const replace = event.target.closest("[data-replace-attachment]");
    const remove = event.target.closest("[data-detach-attachment]");
    const restore = event.target.closest("[data-restore-attachment]");
    const copy = event.target.closest("[data-copy-managed-path]");
    const recycle = event.target.closest("[data-recycle-managed-file]");
    const result = event.target.closest("[data-snippet]");
    if (open) showReader(article, attachmentsById.get(open.dataset.attachment)).catch(report);
    if (replace) replacePdf(article, attachmentsById.get(replace.dataset.replaceAttachment));
    if (remove) detachFile(article, attachmentsById.get(remove.dataset.detachAttachment));
    if (restore) restoreFile(article, detachedById.get(restore.dataset.restoreAttachment), restore);
    if (copy) {
      const file = localFiles.get(copy.dataset.copyManagedPath);
      if (file) copyText(file.path, "File path", "managed-file-path").catch(report);
    }
    if (recycle) {
      const id = recycle.dataset.recycleManagedFile;
      const linked = attachmentsById.get(id);
      const file = localFiles.get(id);
      if (file) recycleManagedFile(article, linked || detachedById.get(id), file, Boolean(linked));
    }
    if (result) {
      const { attachment, page } = snippets[Number(result.dataset.snippet)];
      showReader(article, attachment, page).catch(report);
    }
  });
}

async function setFileDetached(article, attachment, detached, restoreBase) {
  const body = { detached, expected_versions: attachment.base_versions };
  if (!detached) body.restore_base = restoreBase;
  let updated;
  try {
    updated = await api(`/attachments/${routeId(attachment.id)}/detached`, { method: "PUT", body });
  } catch (error) {
    if ([400, 404, 409].includes(error.status)) await changed(article.id);
    throw error;
  }
  await changed(article.id, updated);
  toast(detached ? "File unlinked from paper." : "File restored to paper.");
}

function detachFile(article, attachment) {
  const form = dialog("Unlink from paper", `<form class="stack">
    <p>Unlink ${escape(attachment.name || "this file")} from this paper? Elementley keeps the managed file and its annotations. You can restore the link from Contents.</p>
    ${actions("Unlink from paper")}
  </form>`).querySelector("form");
  listenForm(form, async () => {
    await setFileDetached(article, attachment, true);
    closeDialog();
  });
}

function recycleManagedFile(article, attachment, file, linked) {
  const action = linked ? "Unlink and move local copy to Recycle Bin" : "Move local copy to Recycle Bin";
  const form = dialog(action, `<form class="stack">
    <p><code class="mono">${escape(file.path)}</code></p>
    <p>This moves the shown managed file into the Recycle Bin on this PC. Its library revision and annotations remain available to restore. Archive originals and copies on other PCs are kept.</p>
    ${actions(action)}
  </form>`).querySelector("form");
  listenForm(form, async () => {
    let updated;
    try {
      updated = await api(`/attachments/${routeId(attachment.id)}/recycle`, { method: "POST", body: {
        path: file.path, digest: file.digest, expected_versions: file.expected_versions,
      } });
    } catch (error) {
      await changed(article.id);
      throw error;
    }
    closeDialog();
    await changed(article.id, updated);
    toast("Managed file moved to the Recycle Bin.");
  });
}

function restoreFile(article, attachment, button) {
  const bases = attachment.restore_bases;
  if (bases.length === 1) {
    button.disabled = true;
    setFileDetached(article, attachment, false, bases[0]).catch(report).finally(() => { button.disabled = false; });
    return;
  }
  const choices = bases.map((base, index) => ({ base, label: `Revision ${index + 1} (${base.slice(0, 12)})` }));
  const reviews = attachment.is_pdf === false ? "" : `<ul class="log-list">${choices.map(({ base, label }) =>
    `<li><a href="/api/v1/attachments/${routeId(attachment.id)}/revisions/${routeId(base)}/pdf" target="_blank" rel="noopener">Preview ${escape(label)}</a></li>`).join("")}</ul>`;
  const form = dialog("Restore file", `<form class="stack">
    ${reviews}
    <label>Revision<select name="revision" required autofocus><option value="">Choose a revision</option>
      ${choices.map(({ base, label }) => `<option value="${escape(base)}">${escape(label)}</option>`).join("")}
    </select></label>${actions("Restore file")}
  </form>`).querySelector("form");
  listenForm(form, async (data) => {
    await setFileDetached(article, attachment, false, data.get("revision"));
    closeDialog();
  });
}

function attachMainPdf(article) {
  const form = dialog("Attach main PDF", `<form class="stack">
    <label>Main PDF<input name="file" type="file" accept="application/pdf,.pdf" required autofocus></label>
    ${actions("Attach PDF")}
  </form>`).querySelector("form");
  listenForm(form, async (body) => {
    try {
      await api(`/articles/${routeId(article.id)}/main-pdf`, { method: "POST", body });
    } catch (error) {
      if (error.status === 409) await changed(article.id);
      throw error;
    }
    closeDialog();
    await changed(article.id);
    toast("Main PDF attached.");
  });
}

function addSupplements(article) {
  const form = dialog("Add supplementary files", `<form class="stack">
    <label>Files<input name="files" type="file" multiple required autofocus></label>
    ${actions("Add files")}
  </form>`).querySelector("form");
  listenForm(form, async (selection) => {
    const files = selection.getAll("files");
    const errors = [];
    for (const file of files) {
      const body = new FormData();
      body.append("file", file);
      try {
        await api(`/articles/${routeId(article.id)}/supplements`, { method: "POST", body });
      } catch (error) {
        errors.push(`${file.name}: ${error.message}`);
      }
    }
    await changed(article.id);
    if (errors.length) {
      throw new Error(`${files.length - errors.length} of ${files.length} files saved. ${errors.join(" · ")}`);
    }
    closeDialog();
    toast(files.length === 1 ? "Supplementary file saved." : `${files.length} supplementary files saved.`);
  });
}

function replacePdf(article, attachment) {
  const form = dialog("Replace PDF", `<form class="stack">
    <p>Choose another PDF for this paper. Existing annotations stay with the PDF revision they were made on.</p>
    <label>Replacement PDF<input name="file" type="file" accept="application/pdf,.pdf" required autofocus></label>
    ${actions("Replace PDF")}
  </form>`).querySelector("form");
  listenForm(form, async (body) => {
    body.set("expected_base", attachment.base);
    await api(`/attachments/${routeId(attachment.id)}/replace`, { method: "POST", body });
    closeDialog();
    await changed(article.id);
    toast("Replacement PDF saved.");
  });
}

async function renderPaperNotes(content, article) {
  const attachments = (article.attachments || []).filter(isPdf);
  if (!attachments.length) {
    content.textContent = "No PDF attached";
    return;
  }
  content.textContent = "Loading annotations…";
  const results = await Promise.allSettled(attachments.map((attachment) => {
    // Browsing Notes should never fetch a PDF just to inspect its embedded marks.
    const query = attachment.available_offline === false ? "" : "?include_embedded=true";
    return api(`/attachments/${routeId(attachment.id)}/annotations${query}`);
  }));
  if (!content.isConnected) return;
  const notes = results.flatMap((result, index) => result.status === "fulfilled"
    ? [...(result.value.annotations || []), ...(result.value.embedded || [])]
      .filter((item) => Number.isInteger(item.page)).map((item) => ({ ...item, attachment: attachments[index] }))
    : []);
  content.innerHTML = notes.length ? notes.map((item, index) =>
    `<button class="inspector-note" type="button" data-note="${index}"><strong>${item.embedded ? "Embedded " : ""}${item.type === "note" ? "Note" : "Highlight"} · Page ${item.page + 1}</strong>${item.attachment.role === "supplement" ? `<span class="muted small">${escape(item.attachment.name)}</span>` : ""}${item.text ? `<span>${escape(item.text)}</span>` : ""}</button>`
  ).join("") : '<p class="muted">No notes or highlights.</p>';
  if (results.some((result) => result.status === "rejected")) {
    content.insertAdjacentHTML("beforeend", '<p class="warning small">Some PDF annotations could not be loaded.</p>');
  }
  if (attachments.some((item) => item.available_offline === false)) {
    content.insertAdjacentHTML("beforeend", '<p class="muted small">Open a cloud-only PDF to see notes embedded in the file.</p>');
  }
  for (const button of content.querySelectorAll("[data-note]")) {
    const item = notes[Number(button.dataset.note)];
    button.addEventListener("click", () => showReader(article, item.attachment, item.page));
  }
}

function parseTags(value, separators = /[,\n]/) {
  return String(value || "").split(separators).map((tag) => tag.trim()).filter(Boolean);
}

function formValues(data) {
  const body = {};
  for (const [key] of metadataFields) {
    const value = String(data.get(key) || "").trim();
    if (key === "tags") body[key] = parseTags(value);
    else if (key === "authors") body[key] = value.split(/\r?\n/).map((author) => author.trim()).filter(Boolean);
    else if (key === "year") body[key] = value ? Number(value) : null;
    else body[key] = value || (key === "title" ? "Untitled paper" : null);
  }
  body.review = data.has("review");
  return body;
}

async function changed(articleId, savedArticle = null) {
  const article = savedArticle || await api(`/articles/${routeId(articleId)}`).catch(() => null);
  if (article) refreshReaderArticles([article]);
  if (libraryViews.has(state.view)) await loadLibrary();
  refreshStatus().catch(() => {});
}

async function changePaperState(article, field, control, value = !article?.[field]) {
  if (!article || paperStateLocked(article, field)) return;
  const pending = `${article.id}:${field}`;
  const focused = control && document.activeElement === control;
  paperStatePending.add(pending);
  if (control) control.disabled = true;
  try {
    const saved = await api(`/articles/${routeId(article.id)}`, {
      method: "PATCH",
      body: { [field]: value, expected_versions: { [field]: article.field_versions?.[field] ?? [] } },
    });
    await changed(article.id, saved);
  } catch (error) {
    if (error.status === 409) await changed(article.id);
    if (control || error.status !== 409) report(error);
  } finally {
    paperStatePending.delete(pending);
    const row = byId("article-list").querySelector(`[data-article="${CSS.escape(article.id)}"]`);
    const updated = row?.querySelector(`[data-paper-state="${field}"]`);
    const stored = state.articles.find((item) => item.id === article.id);
    if (updated && stored) {
      updated.disabled = paperStateLocked(stored, field);
      if (focused && !updated.disabled && document.activeElement === document.body && byId("reader").hidden) {
        updated.focus({ preventScroll: true });
      }
    }
  }
}

function markReadAfterProgress(article, versionsAtOpen) {
  if (!state.settings.auto_mark_read) return false;
  if (JSON.stringify(article.field_versions?.read ?? []) === JSON.stringify(versionsAtOpen)) {
    changePaperState(article, "read", null, true).catch(report);
  }
  return true;
}

async function rememberOpenedPdf(attachment, downloaded) {
  await api(`/attachments/${routeId(attachment)}/opened`, { method: "POST" });
  if (downloaded) await refreshStatus();
  else if (state.view === "recently-read" && byId("reader").hidden) await loadLibrary();
}

function renderReadOnlyMetadata(content, article) {
  const memberships = new Set(article.collection_ids || []);
  const collections = state.collections.filter((item) => memberships.has(item.id)).map((item) => item.name);
  content.innerHTML = `<dl class="inspector-metadata">${[...metadataFields.map(([name, label]) => [label, article[name]]),
    ["Collections", collections]].map(([label, value]) => `<div><dt>${escape(label)}</dt><dd>${escape(display(value, "—"))}</dd></div>`).join("")}</dl>`;
}

function metadataInputs(values) {
  return `${field("Title", "title", values.title, "required")}
    <label>Authors<textarea name="authors" rows="2" placeholder="One author per line">${escape((values.authors || []).join("\n"))}</textarea></label>
    ${field("Publication", "publication", values.publication)}
    ${field("Short publication name", "publication_short", values.publication_short)}
    ${field("Year", "year", values.year, 'type="number" min="1" max="9999" step="1"')}
    ${field("DOI", "doi", values.doi)}
    ${field("Citation key", "citation_key", values.citation_key)}
    <label>Tags<input name="tags" placeholder="Comma-separated tags" value="${escape(display(values.tags))}"></label>
    <label>Abstract<textarea name="abstract" rows="3">${escape(values.abstract)}</textarea></label>
    <label class="review-field"><input type="checkbox" name="review" ${values.review ? "checked" : ""}> Metadata needs review</label>`;
}

function renderMetadataForm(content, article, draft) {
  const values = { ...article, ...draft?.values };
  const collection = currentCollection();
  const directMembership = collection && !collection.locked && article.collection_ids?.includes(collection.id);
  content.innerHTML = `<div class="inspector-actions">
    <button class="button secondary" type="button" data-doi>DOI lookup</button>
    <button class="button secondary" type="button" data-memberships>Collections</button>
    ${directMembership ? '<button class="button secondary" type="button" data-remove-from-collection>Remove from collection</button>' : ""}</div>
    <form class="inspector-form">
    ${metadataInputs(values)}
    <div class="inspector-actions"><button class="button dark" type="submit">Save details</button><button class="button quiet" type="button" data-reset>Discard edits</button></div>
    </form>`;
  const form = content.querySelector("form");
  if (draft) {
    for (const input of form.querySelectorAll('input[name]:not([type="checkbox"]), textarea[name]')) {
      input.value = draft.raw[input.name] ?? input.value;
    }
  }
  const baseline = draft?.baseline || formValues(new FormData(form));
  const versions = draft?.versions || article.field_versions;
  const save = form.querySelector('[type="submit"]');
  const reset = form.querySelector("[data-reset]");
  save.disabled = reset.hidden = !draft;
  content.querySelector("[data-doi]").addEventListener("click", () => lookupDoi(article));
  content.querySelector("[data-memberships]").addEventListener("click", () => articleCollections(article));
  content.querySelector("[data-remove-from-collection]")?.addEventListener("click", () => removeFromCollection(article, collection));
  form.addEventListener("input", () => {
    const data = new FormData(form);
    const edited = formValues(data);
    const dirty = Object.keys(metadataPatch(edited, baseline)).length > 0;
    if (dirty) state.drafts.set(article.id, { baseline, values: edited, versions, raw: Object.fromEntries(data) });
    else state.drafts.delete(article.id);
    save.disabled = reset.hidden = !dirty;
  });
  reset.addEventListener("click", () => {
    state.drafts.delete(article.id);
    renderMetadataForm(content, article);
    changed(article.id).catch(report);
  });
  listenForm(form, async (data) => {
    const patch = metadataPatch(formValues(data), baseline);
    if (!Object.keys(patch).length) return;
    const submittedDraft = state.drafts.get(article.id);
    await saveMetadata(article.id, patch, versions, async (updated) => {
      if (state.drafts.get(article.id) === submittedDraft) state.drafts.delete(article.id);
      await changed(article.id, updated);
      toast(updated ? "Metadata saved." : "Saved metadata kept.");
    });
  });
}

function addReference() {
  const collection = currentCollection();
  const form = dialog("Add reference", `<form class="stack">
    <div class="button-row start"><button type="button" class="button secondary" data-import-bibtex>Import BibTeX</button></div>
    <label>Reference type<select name="type">
      <option value="journal">Journal article</option><option value="book">Book</option>
      <option value="conference_proceedings">Conference paper</option><option value="thesis">Thesis</option>
      <option value="generic">Other</option>
    </select></label>
    ${metadataInputs({})}
    ${actions("Save reference")}
  </form>`).querySelector("form");
  form.querySelector("[data-import-bibtex]").addEventListener("click", () => importBibtex(collection));
  form.elements.namedItem("title").focus();
  listenForm(form, async (data) => {
    const metadata = { ...formValues(data), title: String(data.get("title")).trim(), type: String(data.get("type")) };
    const article = await api("/articles", {
      method: "POST", body: { metadata, collection_id: collection?.id ?? null },
    });
    closeDialog();
    await loadLibrary();
    if (state.articles.some((item) => item.id === article.id)) selectArticle(article.id);
    toast("Reference added.");
  });
}

function importBibtex(collection) {
  const shell = dialog("Import BibTeX", `<div class="stack"><form class="stack">
    <p>Import reference metadata and citation keys from a BibTeX export. Attach PDFs separately.</p>
    <p>Destination <strong>${escape(collection?.name || "My Library")}</strong></p>
    <label>BibTeX file<input name="file" type="file" accept=".bib" required autofocus></label>
    ${actions("Preview import")}
  </form><div data-bibtex-preview></div></div>`);
  const picker = shell.querySelector("form");
  const fileInput = picker.elements.namedItem("file");
  const result = shell.querySelector("[data-bibtex-preview]");
  fileInput.addEventListener("change", () => result.replaceChildren());
  listenForm(picker, async (body) => {
    result.replaceChildren();
    const file = fileInput.files[0];
    if (!/\.bib$/i.test(file?.name || "")) throw new Error("Choose a .bib file.");
    if (collection) body.set("collection_id", collection.id);
    const preview = await api("/imports/bibtex/preview", { method: "POST", body });
    if (picker.isConnected && byId("dialog").open && fileInput.files[0] === file) {
      renderBibtexPreview(result, preview, body, collection);
    }
  });
}

function bibtexImportWarnings(warnings) {
  return warnings?.length ? `<ul class="log-list warning">${warnings.map((warning) => `<li>${escape(warning)}</li>`).join("")}</ul>` : "";
}

function renderBibtexPreview(result, preview, body, collection) {
  const labels = {
    new: "Ready to import", duplicate_key: "Citation key in use. Review after import.",
    existing: "Already in library", trashed: "In Trash. Skipped.",
  };
  const references = preview.references || [];
  const canApply = references.some((entry) => Object.hasOwn(labels, entry.status) && entry.status !== "trashed");
  result.innerHTML = `<form class="stack"><h3>Import preview</h3>
    <p role="status">${references.length} ${references.length === 1 ? "reference" : "references"} found.</p>
    ${bibtexImportWarnings(preview.warnings)}
    ${references.length ? `<details open><summary>Review references</summary><ul class="log-list">${references.map((entry) => {
      const byline = [display(entry.authors), entry.year].filter(Boolean).join(" · ");
      return `<li><strong>${escape(entry.title || "Untitled reference")}</strong><br>
        ${byline ? `${escape(byline)}<br>` : ""}<code>${escape(entry.citation_key)}</code> · ${escape(labels[entry.status] || "Review required")}</li>`;
    }).join("")}</ul></details>` : ""}
    ${canApply ? '<div class="button-row"><button type="submit" class="button dark">Import references</button></div>' : ""}
  </form>`;
  if (!canApply) return;
  const form = result.querySelector("form");
  listenForm(form, async () => {
    body.set("sha256", preview.sha256);
    const summary = await api("/imports/bibtex/apply", { method: "POST", body });
    if (form.isConnected) {
      result.innerHTML = `<section class="stack"><h3>BibTeX import complete</h3><ul class="log-list" role="status">
        <li>References added · ${summary.created}</li>${collection ? `<li>Added to collection · ${summary.filed}</li>` : ""}
        <li>Already in library · ${summary.existing}</li><li>Skipped · ${summary.skipped}</li>
      </ul>${bibtexImportWarnings(summary.warnings)}</section>`;
    }
    if (libraryViews.has(state.view)) await loadLibrary();
  });
}

function metadataPatch(values, baseline) {
  return Object.fromEntries(Object.entries(values).filter(([key, value]) => JSON.stringify(baseline[key]) !== JSON.stringify(value)));
}

async function saveMetadata(articleId, patch, versions, finish) {
  const expected = Object.fromEntries(Object.keys(patch).map((field) => [field, versions?.[field] || []]));
  let updated = null;
  if (Object.keys(patch).length) {
    try {
      updated = await api(`/articles/${routeId(articleId)}`, {
        method: "PATCH", body: { ...patch, expected_versions: expected },
      });
    } catch (error) {
      if (error.status !== 409 || !error.detail?.fields) throw error;
      if (error.detail.fields.trashed) {
        if (byId("dialog-content").querySelector("[data-metadata-review], #doi-result")) closeDialog();
        await changed(articleId);
        report(error);
        return;
      }
      reviewMetadataChanges(articleId, patch, versions, error.detail.fields, finish);
      return;
    }
  }
  if (byId("dialog").open && byId("dialog-content").querySelector("[data-metadata-review]")) closeDialog();
  await finish(updated);
}

function reviewMetadataChanges(articleId, patch, versions, fields, finish) {
  const labels = Object.fromEntries([...metadataFields, ["review", "Needs review"]]);
  const rows = Object.entries(fields).map(([field, current]) => `
    <fieldset><legend>${escape(labels[field] || field)}</legend><div class="doi-changes">
      <span>Saved</span><span>Your edit</span><span>Use</span>
      <span>${escape(display(current.value, "—"))}</span><span>${escape(display(patch[field], "—"))}</span>
      ${current.conflicted ? '<span>Resolve in Conflicts</span>' : `<span><select name="${escape(field)}" aria-label="Use value for ${escape(labels[field] || field)}" required>
        <option value="" disabled selected>Choose</option><option value="saved">Saved value</option><option value="edit">My edit</option>
      </select></span>`}</div></fieldset>`).join("");
  const link = Object.values(fields).some((entry) => entry.conflicted)
    ? '<a href="#conflicts" data-open-conflicts>Open Conflicts</a>' : "";
  const shell = dialog("Review metadata changes", `<form class="stack" data-metadata-review>
    <p class="muted">The saved metadata changed while you were editing.</p>${rows}${link}${actions("Apply choices")}</form>`);
  shell.querySelector("[data-open-conflicts]")?.addEventListener("click", closeDialog);
  listenForm(shell.querySelector("form"), async (selection) => {
    const next = Object.fromEntries(Object.entries(patch).filter(([field]) => !(field in fields) || selection.get(field) === "edit"));
    const reviewed = Object.fromEntries(Object.entries(fields).map(([field, current]) => [field, current.versions]));
    await saveMetadata(articleId, next, { ...versions, ...reviewed }, finish);
  });
}

function lookupDoi(article) {
  const shell = dialog("Check metadata by DOI", `<form class="stack"><label>DOI<input name="doi" value="${escape(article.doi)}" placeholder="10.1234/example" required autofocus></label><div class="button-row"><button type="submit" class="button dark">Look up DOI</button></div></form><div id="doi-result"></div>`);
  const result = shell.querySelector("#doi-result");
  listenForm(shell.querySelector("form"), async (data) => {
    result.textContent = "Looking up DOI…";
    let response;
    try { response = await api(`/articles/${routeId(article.id)}/doi-lookup`, { method: "POST", body: { doi: data.get("doi") } }); }
    catch (error) { result.textContent = error.message; throw error; }
    const fields = [...metadataFields, ["type", "Document type"], ["volume", "Volume"],
      ["issue", "Issue"], ["pages", "Pages"], ["publisher", "Publisher"]];
    const updates = fields.filter(([key]) => response.metadata?.[key] != null && display(response.metadata[key]) !== display(article[key]));
    if (!updates.length) { result.textContent = "The lookup found no changes to apply."; return; }
    result.innerHTML = `<form class="stack"><p class="muted small">${escape(response.provider || "DOI metadata")}</p>
      <div class="doi-changes"><span>Field</span><span>Current</span><span>Proposed</span>
      ${updates.map(([key, label]) => `<span><label><input type="checkbox" name="apply" value="${key}" checked> ${label}</label></span><span>${escape(display(article[key], "—"))}</span><span>${escape(display(response.metadata[key], "—"))}</span>`).join("")}</div>${actions("Apply changes")}</form>`;
    listenForm(result.querySelector("form"), async (selection) => {
      const patch = Object.fromEntries(selection.getAll("apply").map((key) => [key, response.metadata[key]]));
      if (!Object.keys(patch).length) return toast("Choose at least one field to apply.");
      await saveMetadata(article.id, patch, article.field_versions, async (updated) => {
        await changed(article.id, updated);
        closeDialog();
        toast(updated ? "DOI metadata applied." : "Saved metadata kept.");
      });
    });
  });
}

async function copyText(text, label = "Citation", inputId = "citation-text") {
  try {
    await navigator.clipboard.writeText(text);
    toast(`${label} copied.`);
  } catch {
    const body = dialog(`Copy ${label.toLowerCase()}`, `<label>${escape(label)}<textarea id="${escape(inputId)}" readonly autofocus></textarea></label>`);
    const input = body.querySelector("textarea");
    input.value = text;
    input.select();
    if (document.execCommand("copy")) { closeDialog(); toast(`${label} copied.`); }
    else toast(`${label} selected. Press Ctrl+C to copy it.`);
  }
}

async function copyCitations(papers, format = "formatted") {
  if (!papers.length) return;
  const style = routeId(state.settings.citation_style || "apa");
  let text;
  if (papers.length === 1) {
    const query = format === "formatted" ? `style=${style}` : `format=${routeId(format)}`;
    const result = await api(`/articles/${routeId(papers[0].id)}/citation?${query}`);
    text = result.text;
  } else {
    const query = format === "formatted" ? `?style=${style}` : "";
    const result = await api(`/citations/${routeId(format)}${query}`, {
      method: "POST", body: { article_ids: papers.map((article) => article.id) },
    });
    text = result.text;
  }
  if (!text) throw new Error(papers.length === 1 ? "This paper has no citation text." : "The selected papers have no citation text.");
  await copyText(text);
}

function showCitationFormats(papers) {
  if (!papers.length) return;
  const body = dialog("Copy as", `<div class="button-row start">
    <button class="button secondary" type="button" data-citation-format="formatted">Formatted ${papers.length > 1 ? "citations" : "citation"}</button>
    <button class="button secondary" type="button" data-citation-format="latex">LaTeX citation command</button>
    <button class="button secondary" type="button" data-citation-format="bibtex">BibTeX</button>
  </div>`);
  for (const button of body.querySelectorAll("[data-citation-format]")) {
    button.addEventListener("click", () => {
      closeDialog();
      copyCitations(papers, button.dataset.citationFormat).catch(report);
    });
  }
}

function shortcutMatches(event) {
  const tokens = (state.settings.shortcut || "Ctrl+Shift+Y").toLowerCase().split("+").map((item) => item.trim());
  const last = tokens.at(-1);
  return event.ctrlKey === tokens.includes("ctrl") && event.shiftKey === tokens.includes("shift")
    && event.altKey === tokens.includes("alt") && event.metaKey === tokens.includes("meta")
    && (event.key.toLowerCase() === last || event.code.toLowerCase() === `key${last}`);
}

function collectionForm(collection, afterCreate, parentId = state.collection) {
  if (collection?.locked) return;
  const blocked = new Set(collection ? [collection.id] : []);
  let added = true;
  while (added) {
    added = false;
    for (const item of state.collections) if (blocked.has(item.parent_id) && !blocked.has(item.id)) { blocked.add(item.id); added = true; }
  }
  const preselect = collection ? collection.parent_id : parentId;
  const options = state.collections.filter((item) => !item.locked && !blocked.has(item.id)).map((item) => `<option value="${escape(item.id)}" ${preselect === item.id ? "selected" : ""}>${escape(item.name)}</option>`).join("");
  const icon = collection?.icon || "";
  const iconButtons = [{ id: "", label: "Folder" }, ...collectionIcons].map(({ id, label }) => `
    <label class="collection-icon-choice">
      <input type="radio" name="icon" value="${escape(id)}"${icon === id ? " checked" : ""}>
      ${collectionIcon(id) || '<span class="folder-icon" aria-hidden="true"></span>'}
      <span>${escape(label)}</span>
    </label>`).join("");
  const form = dialog(collection ? "Edit collection" : "Create collection", `<form class="stack">${field("Name", "name", collection?.name, "required maxlength=200 autofocus")}<label>Parent collection<select name="parent_id"><option value="">My Library</option>${options}</select></label>
    <fieldset class="collection-icon-picker"><legend>Collection icon</legend><div class="collection-icon-options">${iconButtons}</div></fieldset>
    ${actions(collection ? "Save collection" : "Create collection")}
    ${collection ? '<div><button type="button" class="button quiet" data-remove-collection>Move collection to Trash</button></div>' : ""}</form>`).querySelector("form");
  form.querySelector("[data-remove-collection]")?.addEventListener("click", () => removeCollection(collection));
  listenForm(form, async (data) => {
    const name = String(data.get("name")).trim();
    if (!name) throw new Error("Enter a collection name.");
    const path = collection ? `/collections/${routeId(collection.id)}` : "/collections";
    const saved = await api(path, { method: collection ? "PATCH" : "POST", body: { name, parent_id: data.get("parent_id") || null, icon: data.get("icon") || null } });
    closeDialog();
    if (saved?.id && !collection && afterCreate) await afterCreate();
    else if (saved?.id && !collection) location.hash = `#collection/${routeId(saved.id)}`;
    else await loadLibrary();
    toast(collection ? "Collection saved." : "Collection created.");
  });
}

async function setCollectionRemoved(collection, removed) {
  try {
    await api(`/collections/${routeId(collection.id)}/removed`, { method: "PUT", body: {
      removed, expected_versions: collection.field_versions?.removed ?? [],
    } });
  } catch (error) {
    if ([400, 404, 409].includes(error.status)) await loadLibrary();
    throw error;
  }
  if (removed) closeDialog();
  await loadLibrary();
  toast(removed ? "Collection moved to Trash." : "Collection restored.");
}

function removeCollection(collection) {
  const form = dialog("Move collection to Trash", `<form class="stack">
    <p>Move ${escape(display(collection.name, "this collection"))} and its subcollections to Trash? Their papers stay in All Documents and in any other collections. Restore the collection from Trash to recover its folders and paper memberships.</p>
    ${actions("Move collection to Trash")}
  </form>`).querySelector("form");
  listenForm(form, () => setCollectionRemoved(collection, true));
}

function articleCollections(article) {
  if (!state.collections.length) return collectionForm(null, async () => {
    await loadLibrary();
    if (state.collections.length) articleCollections(article);
  });
  const membership = new Set((article.collection_ids || article.collections || []).map((item) => typeof item === "object" ? item.id : item));
  const branches = renderCollectionBranches(collectionChildren(), null, (item, _depth, hasChildren, _expanded, descendants) => {
    const id = escape(item.id);
    const name = escape(display(item.name, "Unnamed collection"));
    const group = `membership-children-${id}`;
    const toggle = hasChildren
      ? `<button type="button" class="tree-toggle" data-membership-toggle="${name}" aria-expanded="true" aria-controls="${group}" aria-label="Collapse ${name}">▾</button>`
      : '<span class="tree-spacer"></span>';
    return `<li><div class="membership-row">${toggle}
      <label><input name="collection" type="checkbox" value="${id}"${membership.has(item.id) ? " checked" : ""}${item.locked ? " disabled" : ""}>
      ${collectionIcon(item.icon) || '<span class="folder-icon" aria-hidden="true"></span>'}<span class="collection-name">${name}</span></label>
    </div>${hasChildren ? `<ul class="membership-tree" id="${group}">${descendants}</ul>` : ""}</li>`;
  });
  const form = dialog("Paper collections", `<form class="stack">
    <div class="membership-scroll"><ul class="membership-tree">${branches}</ul></div>
    ${actions("Save memberships")}
  </form>`).querySelector("form");
  form.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-membership-toggle]");
    if (!toggle) return;
    const group = byId(toggle.getAttribute("aria-controls"));
    const expanded = group.hidden;
    group.hidden = !expanded;
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.setAttribute("aria-label", `${expanded ? "Collapse" : "Expand"} ${toggle.dataset.membershipToggle}`);
    toggle.textContent = expanded ? "▾" : "▸";
  });
  listenForm(form, async (data) => {
    const selected = new Set(data.getAll("collection"));
    let updated;
    for (const collection of state.collections) {
      if (collection.locked) continue;
      const present = selected.has(collection.id);
      if (present !== membership.has(collection.id)) {
        updated = await api(`/collections/${routeId(collection.id)}/members/${routeId(article.id)}`, { method: "PUT", body: { present } });
      }
    }
    closeDialog();
    await changed(article.id, updated);
    toast("Collection memberships saved.");
  });
}

function addSelectedToCollection(papers) {
  if (papers.length < 2 || papers.some(articleReadOnly)) return;
  if (!state.collections.length) return collectionForm(null, async () => {
    await loadLibrary();
    if (state.collections.length) addSelectedToCollection(papers);
  });
  const available = state.collections.filter((item) => !item.locked);
  if (!available.length) return toast("Resolve a collection conflict or create a collection before filing papers.", true);
  const options = available.map((item) => `<option value="${escape(item.id)}"${state.collection === item.id ? " selected" : ""}>${escape(item.name)}</option>`).join("");
  const form = dialog("Add selected papers to collection", `<form class="stack">
    <p>${papers.length} papers selected</p>
    <label>Collection<select name="collection">${options}</select></label>
    ${actions("Add papers")}
  </form>`).querySelector("form");
  listenForm(form, (data) => addPapersToCollection(String(data.get("collection")), papers.map((article) => article.id), form));
}

async function addPapersToCollection(collection, articleIds, form = null) {
  await api(`/collections/${routeId(collection)}/members`, {
    method: "PUT", body: { article_ids: articleIds },
  });
  if (form?.isConnected) closeDialog();
  await loadLibrary();
  toast("Collection updated.");
}

function addSelectedTags(papers) {
  if (papers.length < 2 || state.view === "trash" || papers.some(articleReadOnly)) return;
  const form = dialog("Add tags", `<form class="stack">
    <p>${papers.length} papers selected</p>
    <label>Tags<textarea name="tags" rows="3" aria-describedby="selected-tags-hint" required autofocus></textarea></label>
    <p class="muted small" id="selected-tags-hint">Enter one tag per line or use commas or semicolons.</p>
    ${actions("Add tags")}
  </form>`).querySelector("form");
  listenForm(form, async (data) => {
    const tags = parseTags(data.get("tags"), /[,;\n]/);
    if (!tags.length) throw new Error("Enter at least one tag.");
    const { changed: count } = await api("/articles/tags", {
      method: "POST", body: { article_ids: papers.map((article) => article.id), tags },
    });
    if (form.isConnected) closeDialog();
    if (libraryViews.has(state.view)) await loadLibrary({ updateFacets: true });
    toast(count ? `Tags added to ${count} ${count === 1 ? "paper" : "papers"}.` : "The selected papers already have these tags.");
  });
}

function removeFromCollection(article, collection) {
  const form = dialog("Remove from collection", `<form class="stack"><p>Remove ${escape(friendlyArticle(article))} from ${escape(collection.name)}? The paper will stay in All Documents.</p>${actions("Remove from collection")}</form>`).querySelector("form");
  listenForm(form, async () => {
    const updated = await api(`/collections/${routeId(collection.id)}/members/${routeId(article.id)}`, {
      method: "PUT", body: { present: false },
    });
    closeDialog();
    await changed(article.id, updated);
    toast("Paper removed from the collection.");
  });
}

function mergeOptionLabel(paper) {
  const added = paperTime(paper.added_at);
  return [friendlyArticle(paper), paper.citation_key, mainPdf(paper)?.name,
    added === null ? "" : addedDate.format(added)].filter(Boolean).join(" · ");
}

function mergePaperSelection(papers, preferredPrimary) {
  if (papers.length < 2 || papers.some(articleReadOnly)) return;
  const options = papers.map((paper) => `<option value="${escape(paper.id)}"${paper.id === preferredPrimary ? " selected" : ""}>${escape(mergeOptionLabel(paper))}</option>`).join("");
  const content = dialog("Merge selected papers", `<form class="stack">
    <label>Keep this record<select name="primary">${options}</select></label>
    <p class="muted small">Elementley keeps the selected record’s metadata and citation key. The other records move to Trash and can be restored.</p>
    <div class="stack merge-preview" data-merge-preview aria-live="polite"></div>
    ${actions("Merge papers")}</form>`);
  const form = content.querySelector("form");
  const primaryInput = form.elements.namedItem("primary");
  const result = form.querySelector("[data-merge-preview]");
  const submit = form.querySelector('button[type="submit"]');
  let sequence = 0;
  let plan;

  const preview = async () => {
    const current = ++sequence;
    const primary = primaryInput.value;
    const sources = papers.filter((paper) => paper.id !== primary);
    submit.disabled = true;
    plan = null;
    result.textContent = "Reading file links…";
    try {
      const [data, ...locations] = await Promise.all([
        api("/articles/merge/preview", { method: "POST", body: { primary, sources: sources.map((paper) => paper.id) } }),
        ...sources.map((paper) => api(`/articles/${routeId(paper.id)}/local-files`).catch(() => null)),
      ]);
      if (current !== sequence || !form.isConnected) return;
      plan = data;
      const paths = Object.assign({}, ...locations.map((item) => item?.files || {}));
      const names = new Map(sources.map((paper) => [paper.id, mergeOptionLabel(paper)]));
      result.innerHTML = `
        <div><h3>Files from the other records</h3>
          ${data.attachments.length ? data.attachments.map((file) => `<div class="merge-file">
            <div><strong>${escape(file.name || "Untitled file")}</strong>
              <p class="muted small">${escape(names.get(file.article_id) || "")}</p>
              ${paths[file.id] ? `<p class="muted small mono">${escape(paths[file.id].path)}</p>` : ""}
              ${file.annotation_count ? `<p class="muted small">${file.annotation_count} saved ${file.annotation_count === 1 ? "annotation" : "annotations"}</p>` : ""}
            </div>
            <label>Action<select data-merge-file="${escape(file.id)}">
              ${file.action === "reuse" ? '<option value="reuse">Reuse identical file</option><option value="keep_separate">Keep separate copy</option>' : '<option value="add">Add this file</option>'}
              <option value="skip">Leave on source record</option>
            </select></label>
          </div>`).join("") : '<p class="muted small">No additional files are linked.</p>'}
        </div>
        ${data.collections.length ? `<p class="muted small">Collections after merge · ${data.collections.map((item) => escape(item.name)).join(", ")}</p>` : ""}`;
      submit.disabled = false;
    } catch (error) {
      if (current !== sequence || !form.isConnected) return;
      result.textContent = error.message;
    }
  };
  primaryInput.addEventListener("change", preview);
  preview();
  listenForm(form, async () => {
    if (!plan) throw new Error("Wait for the merge preview.");
    const primary = plan.primary.id;
    const sources = plan.sources.map((paper) => paper.id);
    const choices = Object.fromEntries([...result.querySelectorAll("[data-merge-file]")]
      .map((select) => [select.dataset.mergeFile, select.value]));
    try {
      const merged = await api("/articles/merge", { method: "POST", body: { primary, sources, choices, token: plan.token } });
      state.current = primary;
      state.selected = new Set([primary]);
      state.selectionAnchor = primary;
      closeDialog();
      await loadLibrary({ updateFacets: true });
      toast(merged.warnings?.[0] || `Merged ${sources.length + 1} papers.`, Boolean(merged.warnings?.length));
    } catch (error) {
      if (error.status === 409) await preview();
      throw error;
    }
  });
}

function paperContextMenu(event) {
  const row = event.target.closest("[data-article]");
  if (!row || event.target.closest("input, textarea, select, [contenteditable=true]")) return;
  const article = state.articles.find((paper) => paper.id === row.dataset.article);
  if (!article) return;
  if (!state.selected.has(article.id)) selectArticle(article.id);
  const papers = selectedPapers();
  const editable = papers.every((paper) => !articleReadOnly(paper));
  const options = [];
  const pdf = mainPdf(article);
  if (pdf) options.push({ label: pdf.available_offline === false ? "Download and open PDF" : "Open PDF", action: () => openMainPdf(article) });
  options.push({ label: papers.length > 1 ? "Copy citations" : "Copy citation", action: () => copyCitations(papers) },
    { label: "Copy as…", action: () => showCitationFormats(papers) });
  if (editable && papers.length > 1) {
    options.push({ label: "Add to collection…", action: () => addSelectedToCollection(papers) },
      { label: "Add tags…", action: () => addSelectedTags(papers) },
      { label: "Merge selected papers…", action: () => mergePaperSelection(papers, article.id) });
  } else if (papers.length === 1) {
    if (editable) options.push({ label: "Collections…", action: () => articleCollections(article) });
    if (editable || (article.trashed && !article.conflicts?.trashed)) {
      options.push({ label: article.trashed ? "Restore paper" : "Move to Trash…", action: () => changeTrash(article) });
    }
  }
  showContextMenu(event, row.querySelector(".paper-link") || row, options, "Paper actions");
}

function changeTrash(article) {
  if (trashChanging || !article || article.conflicts?.trashed || (!article.trashed && articleReadOnly(article))) return;
  if (article.trashed) {
    saveTrash(article, false).catch(report);
    return;
  }
  const form = dialog("Move to Trash", `<form class="stack"><p>Move ${escape(friendlyArticle(article))} to Trash? You can restore it later with its collections and attachments.</p>${actions("Move to Trash")}</form>`).querySelector("form");
  listenForm(form, () => saveTrash(article, true, form));
}

async function saveTrash(article, trashed, form) {
  trashChanging = true;
  const button = byId("toolbar-trash");
  button.disabled = true;
  const view = state.view;
  const collection = state.collection;
  try {
    const saved = await api(`/articles/${routeId(article.id)}/trash`, {
      method: "PUT", body: { trashed, expected_versions: article.field_versions?.trashed ?? [] },
    });
    if (form?.isConnected) closeDialog();
    await changed(article.id, saved);
    if (byId("reader").hidden && state.view === view && state.collection === collection) {
      (byId("article-list").querySelector('[aria-selected="true"] .paper-link') || byId("content")).focus();
    }
    toast(trashed ? "Paper moved to Trash." : "Paper restored.");
  } catch (error) {
    if (error.status !== 409) throw error;
    if (form?.isConnected) closeDialog();
    await changed(article.id);
    report(error);
  } finally {
    trashChanging = false;
    renderDetail();
  }
}

function pickImport(input) {
  if (importRunning) return;
  closeReader();
  byId(input).click();
}

function isPdfName(name) {
  return name.toLowerCase().endsWith(".pdf");
}

function selectedPdfs(files) {
  return Array.from(files).filter((file) => isPdfName(file.name))
    .map((file) => ({ file, path: file.webkitRelativePath || file.name }));
}

async function droppedPdfs(transfer) {
  const items = Array.from(transfer.items || []).filter((item) => item.kind === "file");
  if (!items.length) return { files: selectedPdfs(transfer.files) };
  const sources = items.map((item) => {
    const entry = (item.getAsEntry || item.webkitGetAsEntry)?.call(item);
    return entry ? { entry } : { file: item.getAsFile() };
  });
  const files = [];
  const scanFailures = [];
  async function visit(entry) {
    const path = (entry.fullPath || entry.name).replace(/^\//, "");
    try {
      if (entry.isFile && isPdfName(entry.name)) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        files.push({ file, path });
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        while (true) {
          const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
          if (!children.length) break;
          for (const child of children) await visit(child);
        }
      }
    } catch (error) {
      scanFailures.push(`${path}: ${error.message}`);
    }
  }
  for (const { entry, file } of sources) {
    if (entry) await visit(entry);
    else if (file && isPdfName(file.name)) files.push({ file, path: file.name });
  }
  return { files, scanFailures };
}

async function importFiles(selection, button = byId("import-button")) {
  if (importRunning) return;
  if (currentCollection()?.locked) return toast("Resolve the collection conflict before importing PDFs here.", true);
  const collection = state.collection;
  const startedInTrash = state.view === "trash";
  const buttons = [byId("import-button"), byId("import-folder-button")];
  const label = button.innerHTML;
  importRunning = true;
  for (const control of buttons) control.disabled = true;
  button.textContent = "Preparing import…";
  try {
    const { files, scanFailures = [] } = await selection;
    if (!files.length && !scanFailures.length) {
      toast("No PDFs found.", true);
      return;
    }
    let imported = 0;
    const failures = [...scanFailures];
    for (const [index, { file, path }] of files.entries()) {
      button.textContent = `Importing ${index + 1} of ${files.length}…`;
      const body = new FormData();
      body.append("file", file);
      if (collection) body.append("collection_id", collection);
      try { await api("/imports", { method: "POST", body }); imported++; }
      catch (error) { failures.push(`${path}: ${error.message}`); }
    }
    if (imported && startedInTrash && state.view === "trash") location.hash = "#library";
    else await loadLibrary();
    refreshStatus().catch(() => {});
    if (failures.length) {
      const summary = files.length ? `${imported} of ${files.length} imported.` : "No PDFs imported.";
      dialog("Import results", `<p>${summary}</p><ul class="log-list">${failures.map((item) => `<li>${escape(item)}</li>`).join("")}</ul>`);
    } else toast(`${imported} ${imported === 1 ? "PDF" : "PDFs"} imported.`);
  } finally {
    importRunning = false;
    for (const control of buttons) control.disabled = Boolean(currentCollection()?.locked);
    button.innerHTML = label;
  }
}

async function openView({ preserveReader = false } = {}) {
  const hash = location.hash.slice(1);
  const [view, raw] = hash.split("/");
  const selected = libraryViews.has(view) || ["conflicts", "activity", "settings"].includes(view) ? view : "library";
  let collection = null;
  if (selected === "collection" && raw) {
    try { collection = decodeURIComponent(raw); }
    catch { collection = null; }
  }
  state.view = selected;
  libraryPaintPending = false;
  if (!preserveReader) closeReader();
  state.collection = collection;
  state.current = null;
  state.selected.clear();
  state.selectionAnchor = null;
  const showingLibrary = libraryViews.has(selected);
  byId("library-view").hidden = !showingLibrary;
  byId("removed-collections").hidden = true;
  byId("collection-locked").hidden = true;
  const aux = byId("aux-view");
  aux.hidden = showingLibrary;
  for (const node of document.querySelectorAll("[data-view]")) {
    node.classList.toggle("active", node.dataset.view === selected);
    node.setAttribute("aria-current", node.dataset.view === selected ? "page" : "false");
  }
  renderCollectionTree();
  if (showingLibrary) {
    byId("page-title").textContent = libraryTitle();
    byId("edit-collection").hidden = !currentCollection() || currentCollection().locked;
    paperRows.clear();
    byId("article-list").innerHTML = '<p class="empty">Loading papers…</p>';
    renderDetail();
    await loadLibrary();
  } else {
    const name = { conflicts: "Conflicts", activity: "Activity", settings: "Settings" }[selected];
    aux.innerHTML = `<div class="page-heading"><h1 id="aux-title">${name}</h1></div><p class="muted">Loading…</p>`;
    try {
      if (selected === "settings") {
        state.settings = await api("/settings");
        if (state.view === selected) renderSettings(state.settings, aux, (settings) => { state.settings = settings; }, loadLibrary);
      } else {
        const status = await refreshStatus();
        if (selected === "conflicts" && state.view === selected) renderConflicts(status.conflicts || [], aux, openView);
      }
    } catch (error) {
      if (state.view === selected) aux.innerHTML = `<div class="page-heading"><h1 id="aux-title">${name}</h1></div><p class="error">${escape(error.message)}</p>`;
    }
  }
}

document.querySelector(".sidebar").addEventListener("click", (event) => {
  const view = event.target.closest("[data-view]");
  const collection = event.target.closest("[data-collection]");
  const toggle = event.target.closest("[data-toggle-collection]");
  if (toggle) {
    const id = toggle.dataset.toggleCollection;
    if (state.collapsedCollections.has(id)) state.collapsedCollections.delete(id);
    else state.collapsedCollections.add(id);
    renderCollectionTree();
    byId("collection-tree").querySelector(`[data-toggle-collection="${CSS.escape(id)}"]`)?.focus();
  } else if (view) location.hash = `#${view.dataset.view}`;
  else if (collection) location.hash = `#collection/${routeId(collection.dataset.collection)}`;
});
byId("topbar-views").addEventListener("click", (event) => {
  const view = event.target.closest("[data-view]");
  if (view) location.hash = `#${view.dataset.view}`;
});

function collectionContextMenu(event) {
  const button = event.target.closest("[data-collection]");
  const collection = button && state.collections.find((item) => item.id === button.dataset.collection);
  if (!collection) return;
  const entries = [{ label: "Open collection", action: () => { location.hash = `#collection/${routeId(collection.id)}`; } }];
  if (!collection.locked) {
    entries.push({ label: "Edit collection…", action: () => collectionForm(collection) },
      { label: "New subcollection…", action: () => collectionForm(null, null, collection.id) });
  }
  showContextMenu(event, button, entries, "Collection actions");
}

function setPaperDropRow(row) {
  if (paperDropRow === row) return;
  paperDropRow?.classList.remove("paper-drop-target");
  paperDropRow = row;
  paperDropRow?.classList.add("paper-drop-target");
}

function paperCollectionTarget(event) {
  if (!draggedPaperIds.length || !event.dataTransfer?.types.includes(paperDragType)) return null;
  const row = event.target.closest(".collection-row");
  const id = row?.querySelector("[data-collection]")?.dataset.collection;
  return state.collections.some((item) => item.id === id && !item.locked) ? { row, id } : null;
}

function clearPaperDrag() {
  draggedPaperIds = [];
  setPaperDropRow(null);
}

const collectionTree = byId("collection-tree");
collectionTree.addEventListener("dragover", (event) => {
  const target = paperCollectionTarget(event);
  setPaperDropRow(target?.row ?? null);
  if (!target) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "copy";
});
collectionTree.addEventListener("dragleave", (event) => {
  if (!paperDropRow?.contains(event.relatedTarget)) setPaperDropRow(null);
});
collectionTree.addEventListener("drop", (event) => {
  const target = paperCollectionTarget(event);
  if (!target) return;
  event.preventDefault();
  const articleIds = draggedPaperIds;
  clearPaperDrag();
  addPapersToCollection(target.id, articleIds).catch(report);
});
document.addEventListener("dragend", clearPaperDrag);
byId("article-list").addEventListener("dragstart", (event) => {
  clearPaperDrag();
  const row = event.target.closest("[data-article]");
  if (!row?.draggable || !event.dataTransfer) return;
  const id = row.dataset.article;
  const papers = state.selected.has(id) ? selectedPapers() : state.articles.filter((item) => item.id === id);
  if (!papers.length || papers.some(articleReadOnly)) {
    event.preventDefault();
    return;
  }
  draggedPaperIds = papers.map((item) => item.id);
  event.dataTransfer.setData(paperDragType, "1");
  event.dataTransfer.effectAllowed = "copy";
});
collectionTree.addEventListener("contextmenu", collectionContextMenu);
collectionTree.addEventListener("keydown", (event) => {
  if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) collectionContextMenu(event);
});
byId("collapse-collections").addEventListener("click", () => {
  const parents = new Set(state.collections.map((item) => item.parent_id));
  for (const item of state.collections) {
    if (parents.has(item.id)) state.collapsedCollections.add(item.id);
  }
  renderCollectionTree();
});
byId("article-list").addEventListener("click", (event) => {
  const sort = event.target.closest("[data-sort]");
  if (sort) {
    const key = sort.dataset.sort;
    const defaultDirection = ["favorite", "read", "format", "year", "added_at", "last_read_at"].includes(key) ? -1 : 1;
    const order = libraryOrder();
    const next = { key, direction: order.key === key ? -order.direction : defaultDirection };
    if (recentOrders.has(state.view)) recentOrders.set(state.view, next);
    else state.order = next;
    renderLibrary();
    byId("article-list").querySelector(`[data-sort="${key}"]`)?.focus();
    return;
  }
  const row = event.target.closest("[data-article]");
  if (!row) return;
  const status = event.target.closest("[data-paper-state]");
  if (status) {
    if (event.detail <= 1) changePaperState(state.articles.find((item) => item.id === row.dataset.article), status.dataset.paperState, status).catch(report);
    return;
  }
  const range = event.shiftKey;
  const toggle = event.ctrlKey || event.metaKey;
  if (event.detail <= 1 || (!range && !toggle)) selectArticle(row.dataset.article, { range, toggle });
});
byId("article-list").addEventListener("contextmenu", paperContextMenu);
byId("article-list").addEventListener("keydown", (event) => {
  if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
    paperContextMenu(event);
    return;
  }
  const row = event.target.closest("[data-article]");
  if (!row) return;
  const status = event.target.closest("[data-paper-state]");
  if (status && ["Enter", " ", "Delete"].includes(event.key)) return;
  if (event.key === " " && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
    event.preventDefault();
    if (!event.repeat) selectArticle(row.dataset.article, { toggle: true });
    return;
  }
  if (event.key === "Delete" && !event.repeat && !event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && state.view !== "trash") {
    event.preventDefault();
    if (state.current !== row.dataset.article || singleSelectedPaper()?.id !== row.dataset.article) return;
    changeTrash(getArticle());
    return;
  }
  if (event.key === "Enter") {
    event.preventDefault();
    selectArticle(row.dataset.article);
    const article = getArticle();
    openMainPdf(article);
    return;
  }
  if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    const buttons = [...row.querySelectorAll("[data-paper-state]:not(:disabled), .paper-link")];
    const position = buttons.indexOf(event.target) + (event.key === "ArrowLeft" ? -1 : 1);
    if (buttons[position]) {
      event.preventDefault();
      buttons[position].focus();
    }
    return;
  }
  const destinations = {
    ArrowUp: row.previousElementSibling, ArrowDown: row.nextElementSibling,
    Home: row.parentElement.firstElementChild, End: row.parentElement.lastElementChild,
  };
  if (!(event.key in destinations)) return;
  event.preventDefault();
  const target = destinations[event.key];
  if (!target) return;
  selectArticle(target.dataset.article, { range: event.shiftKey, toggle: event.shiftKey && (event.ctrlKey || event.metaKey) });
  const next = status && target.querySelector(`[data-paper-state="${status.dataset.paperState}"]:not(:disabled)`);
  (next || target.querySelector(".paper-link")).focus();
});
byId("article-list").addEventListener("dblclick", (event) => {
  if (event.shiftKey || event.ctrlKey || event.metaKey || event.target.closest("[data-paper-state]")) return;
  const row = event.target.closest("[data-article]");
  const article = row && state.articles.find((item) => item.id === row.dataset.article);
  openMainPdf(article);
});
byId("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  window.clearTimeout(searchTimer);
  searchTimer = null;
  for (const [key, value] of new FormData(event.target)) {
    const facet = `facet_${key}`;
    const input = event.target.elements.namedItem(key);
    if (input.dataset.facetFilter && value === state.filters[facet]) continue;
    state.filters[key] = String(value).trim();
    delete state.filters[facet];
  }
  loadLibrary();
});
byId("search").addEventListener("input", () => {
  window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(() => { searchTimer = null; loadLibrary(); }, 250);
});
byId("filters-button").addEventListener("click", (event) => {
  const panel = byId("filters");
  panel.hidden = !panel.hidden;
  event.currentTarget.setAttribute("aria-expanded", String(!panel.hidden));
});
byId("filters").addEventListener("input", (event) => { delete event.target.dataset.facetFilter; });
byId("clear-filters").addEventListener("click", () => {
  for (const input of byId("filters").querySelectorAll("input")) {
    input.value = "";
    delete input.dataset.facetFilter;
  }
  state.filters = {};
  loadLibrary();
});
byId("facet-kind").addEventListener("change", () => {
  byId("facet-search").value = "";
  renderFacets();
});
byId("facet-search").addEventListener("input", renderFacets);
byId("facet-values").addEventListener("click", (event) => {
  const button = event.target.closest("[data-facet]");
  if (!button) return;
  const key = byId("facet-kind").value;
  const facet = `facet_${key}`;
  const value = state.filters[facet] === button.dataset.facet ? "" : button.dataset.facet;
  state.filters[facet] = value;
  state.filters[key] = "";
  const input = byId("filters").elements.namedItem(key);
  input.value = value;
  input.dataset.facetFilter = value;
  loadLibrary();
});
byId("import-button").addEventListener("click", () => pickImport("import-files"));
byId("import-folder-button").addEventListener("click", () => pickImport("import-folder"));
byId("add-reference").addEventListener("click", addReference);
byId("add-selected-collection").addEventListener("click", () => addSelectedToCollection(selectedPapers()));
byId("add-selected-tags").addEventListener("click", () => addSelectedTags(selectedPapers()));
byId("merge-selected-papers").addEventListener("click", () => mergePaperSelection(selectedPapers(), state.current));
byId("toolbar-collection").addEventListener("click", () => { closeReader(); collectionForm(); });
byId("toolbar-open").addEventListener("click", () => openMainPdf(getArticle()));
byId("toolbar-trash").addEventListener("click", () => {
  const article = singleSelectedPaper();
  if (article?.id === state.current) changeTrash(article);
});
byId("edit-collection").addEventListener("click", () => {
  const collection = currentCollection();
  if (collection && !collection.locked) collectionForm(collection);
});
byId("removed-collections").addEventListener("click", (event) => {
  const button = event.target.closest("[data-restore-collection]");
  if (!button || button.disabled) return;
  const collection = state.removedCollections.find((item) => routeId(item.id) === button.dataset.restoreCollection);
  if (!collection?.can_restore) return;
  button.disabled = true;
  setCollectionRemoved(collection, false).catch(report).finally(() => { button.disabled = false; });
});
byId("toolbar-citation").addEventListener("click", () => copyCitations(selectedPapers()).catch(report));
byId("reader-citation").addEventListener("click", () => {
  const article = activeReaderArticle();
  if (article) copyCitations([article]).catch(report);
});
byId("toolbar-copy-as").addEventListener("click", () => showCitationFormats(selectedPapers()));
byId("reader-copy-as").addEventListener("click", () => {
  const article = activeReaderArticle();
  if (article) showCitationFormats([article]);
});
for (const [input, button] of [["import-files", "import-button"], ["import-folder", "import-folder-button"]]) {
  byId(input).addEventListener("change", (event) => {
    const files = selectedPdfs(event.target.files);
    event.target.value = "";
    importFiles({ files }, byId(button)).catch(report);
  });
}
byId("content").addEventListener("dragover", (event) => {
  if (event.dataTransfer.types.includes("Files")) { event.preventDefault(); event.dataTransfer.dropEffect = "copy"; }
});
byId("content").addEventListener("drop", (event) => {
  if (!event.dataTransfer.types.includes("Files")) return;
  event.preventDefault();
  if (!importRunning) importFiles(droppedPdfs(event.dataTransfer)).catch(report);
});
byId("new-collection").addEventListener("click", () => collectionForm());
byId("dialog-close").addEventListener("click", closeDialog);
byId("sync-button").addEventListener("click", async () => {
  const button = byId("sync-button");
  if (state.status.sync_state === "syncing" || button.hasAttribute("aria-busy")) {
    location.hash = "#activity";
    return;
  }
  button.setAttribute("aria-busy", "true");
  updateStatus({ ...state.status, sync_state: "syncing", sync_progress: null, error: null });
  try {
    await api("/sync", { method: "POST", body: {} });
    await statusRequest?.catch(() => {});
    const status = await refreshStatus();
    if (status.error) throw new Error(status.error);
    toast(status.sync_state === "syncing" ? "Synchronization started." : "Synchronization checked.");
  } catch (error) { updateStatus({ ...state.status, sync_state: "error", error: error.message }); report(error); }
  finally { button.removeAttribute("aria-busy"); }
});
document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.repeat || event.target.isContentEditable ||
      event.target.closest?.("input, textarea, select") || byId("dialog").open) return;
  const readerArticle = activeReaderArticle();
  if (!readerArticle && !byId("library-view").hidden && event.ctrlKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "f") {
    event.preventDefault();
    byId("search").focus();
    return;
  }
  if (readerArticle && window.getSelection()?.isCollapsed === false) return;
  if ((readerArticle || state.selected.size) && shortcutMatches(event)) {
    event.preventDefault();
    copyCitations(readerArticle ? [readerArticle] : selectedPapers()).catch(report);
  }
});
bindPanelSizing({
  layout: byId("library-workspace"), panel: byId("library-navigation"), handle: byId("library-navigation-resize"),
  toggle: byId("library-navigation-toggle"), key: "elementley.library.navigation", side: "left",
  min: 150, max: 420, start: 220, widthProperty: "--library-navigation-width", collapsedClass: "navigation-collapsed",
});
bindPanelSizing({
  layout: byId("library-grid"), panel: byId("article-detail"), handle: byId("article-detail-resize"),
  toggle: byId("article-detail-toggle"), key: "elementley.library.details", side: "right",
  min: 214, max: 640, start: 300, widthProperty: "--library-details-width", collapsedClass: "details-collapsed",
});
window.addEventListener("hashchange", () => openView().catch(report));
connectReaderInspector(renderPaperInspector, () => {
  if (libraryPaintPending && libraryViews.has(state.view)) paintLibrary();
  else renderDetail();
});
connectReaderAutoRead(markReadAfterProgress);
connectReaderHistory(rememberOpenedPdf);
const settingsReady = api("/settings").then((settings) => { state.settings = settings; }).catch(() => {});
connectReaderDefaults(async () => {
  await settingsReady;
  return state.settings;
});
openView().catch(report);
window.setInterval(() => {
  const live = !document.hidden && state.status.sync_state === "syncing";
  if (live || Date.now() - lastStatusPoll >= 7900) refreshStatus().catch(() => {});
}, 2000);

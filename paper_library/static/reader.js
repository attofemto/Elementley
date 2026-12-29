import { actions, api, byId, closeDialog, dialog, escape, listenForm, num, report, routeId, toast } from "./ui.js";
import { createPdfFind } from "./pdf-find.js";
import { displayPdfLinks, pdfLinkAt, pdfLocation, pdfOutlineTree, preservePdfAnchor, resolvePdfDestination, restorePdfLocation, scrollToPdfDestination } from "./pdf-navigation.js?v=db21ae56743c";
import { bindPanelSizing } from "./panel-sizing.js?v=a95a7633b8df";
import { createReaderLayouts } from "./reader-layouts.js?v=c0c8c8bb9fd7";
import { closeContextMenu, showContextMenu } from "./context-menu.js?v=cdca29390ddc";

const reader = byId("reader");
const sheet = byId("paper-page");
const message = byId("reader-message");
const passwordForm = byId("reader-password");
const passwordInput = byId("reader-password-value");
const passwordRetry = byId("reader-password-retry");
const cloudOpen = byId("reader-cloud-open");
const pageInput = byId("reader-page");
const scroll = byId("reader-scroll");
const zoomMode = byId("reader-zoom-mode");
const layoutMode = byId("reader-layout-mode");
const rotateLeft = byId("reader-rotate-left");
const rotateRight = byId("reader-rotate-right");
const panButton = byId("reader-pan");
const fullscreenButton = byId("reader-fullscreen");
const backButton = byId("reader-back");
const forwardButton = byId("reader-forward");
const highlightButton = byId("reader-highlight");
const annotationColor = byId("reader-annotation-color");
const selectionAction = byId("reader-selection-action");
const tabs = byId("document-tabs");
const workspace = document.querySelector(".workspace");
const panels = [byId("reader-area"), byId("reader-note")];
const sidebarButtons = reader.querySelectorAll("[data-reader-view]");
const readerBody = byId("reader-body");
bindPanelSizing({
  layout: readerBody, panel: byId("reader-inspector-panel"), handle: byId("reader-inspector-resize"),
  toggle: byId("reader-inspector-toggle"), key: "reader-inspector", side: "right",
  min: 165, max: 520, start: 280, widthProperty: "--reader-inspector-width", collapsedClass: "reader-inspector-collapsed",
});
const readerToolsSizing = bindPanelSizing({
  layout: readerBody, panel: byId("reader-tools-panel"), handle: byId("reader-tools-resize"),
  toggle: byId("reader-tools-toggle"), key: "reader-tools", side: "left",
  min: 140, max: 340, start: 174, widthProperty: "--reader-tools-width", collapsedClass: "reader-tools-collapsed",
});
const annotationPalette = new Map([
  ["Yellow", [1, .84, .23]],
  ["Green", [120 / 255, 207 / 255, 137 / 255]],
  ["Blue", [106 / 255, 174 / 255, 1]],
  ["Purple", [178 / 255, 147 / 255, 236 / 255]],
  ["Pink", [1, 143 / 255, 193 / 255]],
  ["Red", [1, 122 / 255, 118 / 255]],
  ["Orange", [1, 174 / 255, 101 / 255]],
  ["Grey", [173 / 255, 184 / 255, 199 / 255]],
].map(([label, rgb]) => [label.toLowerCase(), { label, rgb }]));
const yellow = annotationPalette.get("yellow").rgb;
const selectedAnnotationColor = connectAnnotationColor(annotationColor);
const zoomStep = .15;
const retainedPdfLimit = 3;
const openDocuments = new Map();
const recentDocuments = [];
let state;
let viewerModule;
let ticket = 0;
let tabSequence = 0;
let focusBeforeReader;
let updatePdfPassword;
let renderPaperPanel;
let renderLibraryPanel;
let markPaperRead;
let recordPdfOpen;
let readViewDefaults = () => ({});
let readingCheck;
let positionSave;
let panSelected = false;
let selectionPointer = null;
let selectionFrame;
let outlineDocument;
const pdfFind = createPdfFind({
  current: () => state,
  moveToPage: (page) => go(page),
  loadIndexedText: async (context, signal) => {
    if (!context.documentBase) return [];
    const response = await api(`${prefix(context.attachment)}/text?base=${routeId(context.documentBase)}`, { signal });
    return response.pages;
  },
  scroll,
});
const layouts = createReaderLayouts({
  scroll,
  singlePage: sheet,
  onPageChange(view) {
    if (isAlternateLayout(state) && !state.layoutPending) activateLayoutPage(state, view);
  },
  onLink(destination, page) {
    if (isAlternateLayout(state) && !state.layoutPending && state.page === page) followPdfLink(state, destination);
  },
  onTextReady(page, layer) {
    if (isAlternateLayout(state) && !state.layoutPending && state.page === page) pdfFind.pageReady(state, layer);
  },
  onError(error) {
    if (isAlternateLayout(state)) readerStatus(error.message);
  },
});

function isAlternateLayout(context) { return Boolean(context && context.layout !== "single"); }

function visiblePage(context) { return isAlternateLayout(context) ? context.layoutSheet : sheet; }

function readerLocation(context) {
  return isAlternateLayout(context) ? layouts.location() : pdfLocation(context, scroll);
}

function restoreReaderLocation(context, location) {
  return isAlternateLayout(context) ? layouts.restore(location) : restorePdfLocation(location);
}

function viewer() {
  if (!viewerModule) {
    viewerModule = import("/static/vendor/pdf.mjs").then((pdfjs) => {
      pdfjs.GlobalWorkerOptions.workerSrc = "/static/vendor/pdf.worker.mjs";
      return pdfjs;
    }).catch(() => {
      viewerModule = null;
      throw new Error("PDF.js assets are missing. Run the Elementley setup, then reopen the PDF.");
    });
  }
  return viewerModule;
}

function prefix(attachment = state?.attachment) {
  return `/attachments/${routeId(attachment.id)}`;
}

function pdfUrl(attachment, revision) {
  return `/api/v1${prefix(attachment)}/pdf${revision ? `?revision=${routeId(revision)}` : ""}`;
}

function readerStatus(text) { byId("reader-state").textContent = text; }

function colorChannels(rgb) {
  return (rgb || yellow).map((component) => Math.round(Math.max(0, Math.min(1, num(component))) * 255));
}

function colorCss(rgb, alpha = 1) {
  return `rgba(${colorChannels(rgb).join(", ")}, ${alpha})`;
}

function connectAnnotationColor(select, original = null) {
  const originalChannels = original && colorChannels(original).join();
  const match = original && [...annotationPalette].find(([, { rgb }]) => colorChannels(rgb).join() === originalChannels);
  const initial = original ? (match?.[0] ?? "original") : "yellow";
  if (initial === "original") select.add(new Option("Original color", initial));
  for (const [key, { label }] of annotationPalette) select.add(new Option(label, key));
  select.value = initial;
  const swatch = select.parentElement.querySelector(".annotation-color-swatch");
  const current = () => original && select.value === initial ? original : annotationPalette.get(select.value).rgb;
  const paint = () => { swatch.style.backgroundColor = colorCss(current()); };
  select.addEventListener("change", paint);
  paint();
  return current;
}

function articleTrashReadonly(article) {
  return article.trash_readonly ?? Boolean(article.trashed || article.conflicts?.trashed);
}

function readerReadonly(context) { return context.readonly || context.trashReadonly; }

function describeReaderAccess(context) {
  if (context.cloudUpdate) readerStatus("Read-only · The updated PDF is on the server.");
  else if (context.trashReadonly) readerStatus("Read-only until this paper is restored or its Trash conflict is resolved");
  else readerStatus(context.readonly ? "Read-only PDF" : "Changes save to this PDF");
}

function tabTitle(context) {
  if (context.attachment.role === "supplement" && context.attachment.name) return context.attachment.name;
  return context.article.title || context.attachment.name || "Untitled PDF";
}

export function connectReaderInspector(paperPanel, libraryPanel) {
  renderPaperPanel = paperPanel;
  renderLibraryPanel = libraryPanel;
}

export function activeReaderArticle() { return state?.article; }

export function connectReaderAutoRead(markRead) { markPaperRead = markRead; }
export function connectReaderHistory(onOpen) { recordPdfOpen = onOpen; }
export function connectReaderDefaults(getDefaults) { readViewDefaults = getDefaults; }

function checkReadingProgress(context) {
  const page = visiblePage(context);
  if (context.readVersionsAtOpen === null || context.article.read || context.trashReadonly ||
      context.article.conflicts?.read || context.waitForReadingGesture || document.hidden ||
      !context.document || !context.viewport || !page || page.hidden) return;
  const bounds = page.getBoundingClientRect();
  if (!bounds.height) return;
  const visibleThrough = (scroll.getBoundingClientRect().bottom - bounds.top) / bounds.height;
  const pageProgress = Math.max(0, Math.min(1, visibleThrough));
  const paperProgress = (context.page + pageProgress) / context.document.numPages;
  if (paperProgress > .6 && markPaperRead?.(context.article, context.readVersionsAtOpen)) {
    context.readVersionsAtOpen = null;
    window.clearInterval(readingCheck);
  }
}

function positionKey(base, { page, scale, top, left, zoom_mode = "fixed", rotation = 0 }) {
  return JSON.stringify([base, page, scale, top, left, zoom_mode, rotation]);
}

function saveReadingPosition(context) {
  const page = visiblePage(context);
  if (!context?.documentBase || !page || page.hidden || context.trashReadonly || !context.viewport ||
      context.renderedPage !== context.page || context.viewport.scale !== context.scale) return;
  const position = readerLocation(context);
  if (!position) return;
  const location = { ...position, zoom_mode: context.zoomMode, rotation: context.rotation };
  const base = context.documentBase;
  const key = positionKey(base, location);
  if (key === context.positionKey) return;
  const observed_at = Math.max(Date.now(), context.positionStamp + 1);
  context.positionStamp = observed_at;
  context.positionKey = key;
  api(`${prefix(context.attachment)}/reading-position`, {
    method: "PUT", body: { ...location, base, observed_at }, keepalive: true,
  }).catch(() => {
    if (context.positionStamp === observed_at && context.positionKey === key) context.positionKey = null;
  });
}

function queueReadingPosition(context) {
  window.clearTimeout(positionSave);
  positionSave = window.setTimeout(() => {
    if (state === context) saveReadingPosition(context);
  }, 400);
}

function restoreReadingPosition(context, base, defaults) {
  const explicitPage = context.openAtPage;
  context.openAtPage = undefined;
  if (context.documentBase !== base) {
    const saved = context.savedPosition?.base === base ? context.savedPosition : null;
    const location = saved || {
      page: 0, top: 0, left: 0, scale: Number(defaults.pdf_default_zoom_percent ?? 100) / 100,
      zoom_mode: defaults.pdf_default_zoom_mode ?? "fixed",
    };
    context.layout = defaults.pdf_default_layout ?? "single";
    context.layoutZoom.clear();
    context.layoutLocation = null;
    context.mode = panSelected && !isAlternateLayout(context) ? "pan" : null;
    context.page = explicitPage ?? location.page;
    context.scale = location.scale;
    context.zoomMode = location.zoom_mode || "fixed";
    context.rotation = location.rotation ?? 0;
    context.scrollTop = context.scrollLeft = 0;
    context.pageArrival = explicitPage === undefined && saved ? restoreReaderLocation(context, saved) : null;
    context.restoreScroll = true;
    context.waitForReadingGesture = Boolean(saved && explicitPage === undefined);
    context.positionStamp = saved?.observed_at ?? 0;
    context.positionKey = positionKey(base, location);
    context.navigation.back.length = 0;
    context.navigation.forward.length = 0;
    context.documentBase = base;
  } else if (explicitPage !== undefined) {
    context.page = explicitPage;
    context.scrollTop = context.scrollLeft = 0;
    context.layoutLocation = null;
    context.pageArrival = null;
    context.restoreScroll = true;
    context.waitForReadingGesture = false;
  }
}

function renderReaderInspector(context) {
  const view = context.sidebar;
  const article = { ...context.article, trash_readonly: context.trashReadonly };
  if (view === "details") renderPaperPanel(byId("reader-details"), article, view);
  if (view === "notes") renderReaderNotes(context);
  if (view === "files") {
    renderPaperPanel(byId("reader-paper-files"), article, view);
    renderReaderOutline(context);
  }
}

function renderReaderOutline(context) {
  if (context.sidebar !== "files") return;
  const panel = byId("reader-outline");
  const pdf = context.document;
  if (pdf && outlineDocument === pdf) return;
  outlineDocument = pdf;
  const status = document.createElement("p");
  status.className = "muted small";
  status.setAttribute("role", "status");
  status.textContent = pdf ? "Loading outline…" : "Open the PDF to see its outline.";
  panel.replaceChildren(status);
  if (!pdf) return;
  const visit = context.visit;
  pdf.getOutline().then((items) => {
    if (!isActive(context, visit) || context.document !== pdf) return;
    if (!items?.length) status.textContent = "No embedded outline.";
    else panel.replaceChildren(pdfOutlineTree(items, (destination) => followPdfLink(context, destination)));
  }).catch(() => {
    if (isActive(context, visit) && context.document === pdf) status.textContent = "Could not load the PDF outline.";
  });
}

function selectReaderSidebar(view) {
  state.sidebar = view;
  for (const button of sidebarButtons) {
    const active = button.dataset.readerView === view;
    button.setAttribute("aria-pressed", String(active));
    byId(button.getAttribute("aria-controls")).hidden = !active;
  }
  renderReaderInspector(state);
}

export function refreshReaderArticles(articles, duplicateKeys, trashReadonlyIds, changedTrashConflicts = [], refreshAttachments = false) {
  if (!openDocuments.size) return;
  const byArticle = new Map(articles.map((article) => [article.id, article]));
  const locked = trashReadonlyIds && new Set(trashReadonlyIds);
  const updatedConflicts = new Set(changedTrashConflicts);
  const reload = new Map();
  const retired = [];
  let titleChanged = false;
  for (const context of openDocuments.values()) {
    const previous = context.article;
    const incoming = byArticle.get(previous.id);
    const attachments = incoming?.attachments;
    const attachment = attachments?.find((item) => item.id === context.attachment.id && item.is_pdf !== false);
    if (attachments && !attachment) {
      retired.push(context);
      continue;
    }
    const trashReadonly = locked ? locked.has(previous.id)
      : incoming ? articleTrashReadonly(incoming) : context.trashReadonly;
    const accessChanged = trashReadonly !== context.trashReadonly;
    const refreshLifecycle = !incoming && (refreshAttachments || accessChanged || updatedConflicts.has(previous.id));
    const duplicateKey = duplicateKeys ? (duplicateKeys[previous.id] ?? null) : previous.duplicate_citation_key;
    if (!incoming && !refreshLifecycle && duplicateKey === previous.duplicate_citation_key) continue;
    const title = tabTitle(context);
    context.article = incoming || { ...previous, duplicate_citation_key: duplicateKey };
    if (attachment) context.attachment = attachment;
    context.trashReadonly = trashReadonly;
    if (refreshLifecycle) {
      if (!reload.has(previous.id)) reload.set(previous.id, []);
      reload.get(previous.id).push({ context, snapshot: context.article });
    }
    titleChanged ||= title !== tabTitle(context);
    if (context === state) {
      byId("reader-title").textContent = tabTitle(context);
      if (context.sidebar !== "notes" || accessChanged) renderReaderInspector(context);
      if (accessChanged) {
        if (trashReadonly && context.mode !== "pan") {
          context.mode = null;
          context.drawing?.marker.remove();
          context.drawing = null;
          clearTextSelection();
        }
        describeReaderAccess(context);
        controls();
      }
    }
  }
  if (retired.length) retireDocuments(retired);
  else if (titleChanged) renderTabs(tabs?.contains(document.activeElement) ? document.activeElement.id : undefined);
  for (const [id, snapshots] of reload) {
    api(`/articles/${routeId(id)}`).then((latest) => {
      if (snapshots.some(({ context, snapshot }) =>
        openDocuments.get(context.attachment.id) === context && context.article === snapshot)) {
        refreshReaderArticles([latest]);
      }
    }).catch(() => {});
  }
}

function renderTabs(focusId) {
  if (!tabs) return;
  const activeId = state?.tabId || "library-tab";
  const scrollLeft = tabs.scrollLeft;
  tabs.hidden = false;
  document.body.classList.add("has-document-tabs");
  workspace.id ||= "library-workspace";
  workspace.setAttribute("role", "tabpanel");
  workspace.setAttribute("aria-labelledby", "library-tab");
  tabs.setAttribute("role", "tablist");
  const fragment = document.createDocumentFragment();
  function addTab(label, tabId, panelId, context) {
    const wrapper = document.createElement("div");
    wrapper.className = "document-tab";
    wrapper.setAttribute("role", "presentation");
    const button = document.createElement("button");
    button.type = "button";
    button.id = tabId;
    button.className = "document-tab-label";
    button.textContent = label;
    button.title = label;
    button.setAttribute("role", "tab");
    button.setAttribute("aria-controls", panelId);
    button.setAttribute("aria-selected", String(tabId === activeId));
    button.tabIndex = tabId === activeId ? 0 : -1;
    button.addEventListener("click", () => {
      if (context) activateDocument(context, "tab").catch(report);
      else backToLibrary("tab");
    });
    wrapper.append(button);
    if (context) {
      button.setAttribute("aria-keyshortcuts", "Delete");
      const close = document.createElement("button");
      close.type = "button";
      close.className = "document-tab-close";
      close.textContent = "×";
      close.title = "Close PDF";
      close.setAttribute("aria-label", `Close ${label}`);
      close.tabIndex = -1;
      close.addEventListener("click", () => closeDocument(context).catch(report));
      wrapper.append(close);
    }
    fragment.append(wrapper);
  }
  addTab("My Library", "library-tab", workspace.id);
  for (const context of openDocuments.values()) addTab(tabTitle(context), context.tabId, reader.id, context);
  tabs.replaceChildren(fragment);
  tabs.scrollLeft = scrollLeft;
  if (focusId) focusTab(byId(focusId));
}

function focusTab(button) {
  if (!button) return;
  for (const item of tabs.querySelectorAll('[role="tab"]')) item.tabIndex = item === button ? 0 : -1;
  button.focus({ preventScroll: true });
  button.scrollIntoView({ block: "nearest", inline: "nearest" });
}

tabs?.addEventListener("keydown", (event) => {
  const all = [...tabs.querySelectorAll('[role="tab"]')];
  const index = all.indexOf(event.target);
  if (index < 0) return;
  const target = {
    ArrowLeft: (index + all.length - 1) % all.length, ArrowRight: (index + 1) % all.length,
    Home: 0, End: all.length - 1,
  }[event.key];
  if (target !== undefined) {
    event.preventDefault();
    focusTab(all[target]);
  } else if (event.key === "Delete") {
    const context = [...openDocuments.values()].find((item) => item.tabId === event.target.id);
    if (context) {
      event.preventDefault();
      closeDocument(context).catch(report);
    }
  }
});

export async function showReader(article, attachment, page) {
  let context = openDocuments.get(attachment.id);
  if (context) {
    if (state === context && context.document && attachment.base !== context.documentBase) deactivateDocument();
    Object.assign(context, { article, attachment, trashReadonly: articleTrashReadonly(article) });
    if (page !== undefined) {
      if (state === context && context.document) go(Math.trunc(num(page)));
      else context.openAtPage = Math.trunc(num(page));
    }
  } else {
    context = {
      article, attachment, page: 0, scale: 1, zoomMode: "fixed", layout: "single", rotation: 0, scrollTop: 0, scrollLeft: 0,
      layoutZoom: new Map(),
      openAtPage: page === undefined ? undefined : Math.trunc(num(page)),
      annotations: [], readonly: true, trashReadonly: articleTrashReadonly(article), mode: null, quads: [], drawing: null,
      navigation: { back: [], forward: [], links: [] },
      readVersionsAtOpen: article.read || attachment.role === "supplement" ? null : article.field_versions?.read ?? [],
      document: null, busy: false, sidebar: "details", tabId: `document-tab-${++tabSequence}`,
    };
    openDocuments.set(attachment.id, context);
  }
  await activateDocument(context, "reader");
}

function isActive(context, visit) {
  return state === context && context.visit === visit;
}

async function activateDocument(context, focus, { automatic = false } = {}) {
  if (state === context) {
    byId("reader-title").textContent = tabTitle(context);
    renderReaderInspector(context);
    renderTabs(focus === "tab" ? context.tabId : undefined);
    return;
  }
  if (!state && workspace.contains(document.activeElement)) focusBeforeReader = document.activeElement;
  deactivateDocument();
  const visit = Symbol();
  context.visit = visit;
  context.syncRefreshPending = false;
  context.syncReloadFailed = false;
  context.cloudUpdate = false;
  context.cloudOnly = context.attachment.available_offline === false;
  cloudOpen.hidden = true;
  context.readonly = true;
  context.mode = panSelected && !isAlternateLayout(context) ? "pan" : null;
  state = context;
  pdfFind.activate(context);
  const prior = recentDocuments.indexOf(context.attachment.id);
  if (prior !== -1) recentDocuments.splice(prior, 1);
  recentDocuments.push(context.attachment.id);
  workspace.inert = true;
  document.body.classList.add("reading-document");
  reader.setAttribute("role", "tabpanel");
  reader.removeAttribute("aria-modal");
  reader.setAttribute("aria-labelledby", context.tabId);
  reader.hidden = false;
  byId("reader-title").textContent = tabTitle(context);
  selectReaderSidebar(context.sidebar);
  byId("reader-download").href = pdfUrl(context.attachment);
  byId("reader-download").download = context.attachment.name || "paper.pdf";
  renderTabs(focus === "tab" ? context.tabId : undefined);
  if (focus === "reader") byId("reader-close").focus();
  readerStatus("Opening PDF…");
  message.textContent = "Loading page…";
  sheet.hidden = true;
  context.restoreScroll = true;
  if (context.readVersionsAtOpen !== null) readingCheck = window.setInterval(() => checkReadingProgress(context), 30_000);
  controls();
  const pdfViewer = viewer();
  pdfViewer.catch(() => {});
  const checked = await loadAnnotations(context, visit).catch((error) => {
    if (isActive(context, visit)) readerStatus(error.message);
    return false;
  });
  if (!isActive(context, visit)) return;
  if (checked && context.document && context.documentRevision === context.revision && context.documentBase === context.base) {
    await showLoadedPdf(context, context.document, visit);
  } else if (automatic && context.cloudOnly) {
    // Closing a tab can reveal another tab whose PDF changed on a different PC.
    releasePdf(context);
    controls();
    message.textContent = "This PDF is on the server. Download it to read it on this PC.";
    readerStatus("Cloud only");
    cloudOpen.hidden = false;
  } else {
    await openPdf(context, visit);
  }
}

function deactivateDocument(savePosition = true) {
  if (!state) return;
  const context = state;
  window.clearInterval(readingCheck);
  window.clearTimeout(positionSave);
  context.wheelZoom = null;
  finishPan(context);
  if (visiblePage(context) && !visiblePage(context).hidden && context.viewport) {
    if (savePosition) saveReadingPosition(context);
    rememberReaderScroll(context);
  }
  closeContextMenu();
  clearTextSelection();
  layouts.hide();
  pdfFind.suspend(context);
  state = null;
  context.visit = null;
  ticket++;
  clearPasswordPrompt();
  context.renderTask?.cancel();
  context.textLayer?.cancel();
  if (!context.document || !context.documentRevision || context.passwordProtected || !openDocuments.has(context.attachment.id)) {
    releasePdf(context);
  }
  context.navigation.links = [];
  context.navigation.request = null;
  outlineDocument = null;
  sheet.classList.remove("pdf-link-cursor");
  Object.assign(context, { renderTask: null, textLayer: null,
    viewport: null, pageSize: null, layoutSheet: null, layoutPending: null, layoutFitBounds: null,
    noteIndex: null, mode: null, drawing: null, quads: [] });
  reader.hidden = true;
  sheet.hidden = true;
  sheet.replaceChildren();
}

function backToLibrary(focus) {
  exitReaderFullscreen();
  deactivateDocument();
  workspace.inert = false;
  document.body.classList.remove("reading-document");
  renderLibraryPanel();
  renderTabs(focus === "tab" ? "library-tab" : undefined);
  if (focus === "tab" && tabs) return;
  if (focusBeforeReader?.isConnected) focusBeforeReader.focus();
  else byId("content").focus();
  focusBeforeReader = null;
}

export function closeReader() {
  if (state) backToLibrary("library");
}

async function closeDocument(context) {
  const id = context.attachment.id;
  openDocuments.delete(id);
  const prior = recentDocuments.indexOf(id);
  if (prior !== -1) recentDocuments.splice(prior, 1);
  if (state !== context) releasePdf(context);
  if (state === context && recentDocuments.length) {
    await activateDocument(openDocuments.get(recentDocuments.at(-1)), "tab", { automatic: true });
  } else if (state === context || !openDocuments.size) backToLibrary("tab");
  else renderTabs(state?.tabId || "library-tab");
}

function retireDocuments(contexts) {
  const focusedTab = tabs?.contains(document.activeElement) ? document.activeElement.id : undefined;
  const retiredActive = contexts.includes(state);
  for (const context of contexts) {
    const id = context.attachment.id;
    openDocuments.delete(id);
    const prior = recentDocuments.indexOf(id);
    if (prior !== -1) recentDocuments.splice(prior, 1);
    if (state !== context) releasePdf(context);
  }
  if (!retiredActive) {
    const focus = contexts.some((context) => context.tabId === focusedTab) ? state?.tabId || "library-tab" : focusedTab;
    renderTabs(focus);
    return;
  }
  deactivateDocument(false);
  const next = openDocuments.get(recentDocuments.at(-1));
  if (next) activateDocument(next, "tab", { automatic: true }).catch(report);
  else backToLibrary("tab");
}

function destroy(task) { if (task) task.destroy().catch(() => {}); }

function releasePdf(context) {
  destroy(context.loadingTask);
  context.loadingTask = context.document = context.documentRevision = null;
}

function trimRetainedPdfs() {
  const retained = recentDocuments.map((id) => openDocuments.get(id)).filter((context) => context?.document);
  for (const context of retained.slice(0, -retainedPdfLimit)) releasePdf(context);
}

async function loadAnnotations(context, visit = context.visit) {
  const request = Symbol();
  context.annotationRequest = request;
  const result = await api(`${prefix(context.attachment)}/annotations`);
  if (!isActive(context, visit) || context.annotationRequest !== request) return false;
  applyAnnotations(context, result);
  return true;
}

function annotationReadonly(context, result) {
  return Boolean(result.pdf_readonly ?? result.readonly ?? context.attachment.readonly);
}

function applyAnnotations(context, result) {
  context.cloudOnly = (result.available_offline ?? context.attachment.available_offline) === false;
  context.cloudUpdate = false;
  cloudOpen.hidden = true;
  context.annotations = result.annotations || [];
  context.readonly = context.cloudOnly || annotationReadonly(context, result);
  context.trashReadonly = result.trash_readonly ?? context.trashReadonly;
  context.base = result.base || context.attachment.base;
  context.savedPosition = result.reading_position;
  context.revision = result.revision;
  if (readerReadonly(context) && context.mode !== "pan") context.mode = null;
  byId("reader-download").href = pdfUrl(context.attachment, context.revision);
  describeReaderAccess(context);
  controls();
}

function canRefreshSyncedPdf(context) {
  const selection = document.getSelection();
  const ready = context.syncReloadFailed || (context.document && context.viewport && context.renderedPage === context.page);
  return ready && !context.busy &&
    !context.drawing && !context.pan && !context.quads.length && selectionPointer === null &&
    !(selectionOnPage(selection) && !selection.isCollapsed) && !byId("dialog").open;
}

export function refreshReaderAfterSync(changed = false) {
  const context = state;
  if (!context) return;
  if (changed) context.syncRefreshPending = true;
  if (context.syncRefreshPending && !context.syncRefreshChecking && canRefreshSyncedPdf(context)) {
    const visit = context.visit;
    refreshSyncedPdf(context, visit).catch(() => {
      if (isActive(context, visit)) context.syncRefreshPending = true;
    });
  }
}

async function refreshSyncedPdf(context, visit) {
  const annotationRequest = context.annotationRequest;
  context.syncRefreshPending = false;
  context.syncRefreshChecking = true;
  let reloading = false;
  try {
    const result = await api(`${prefix(context.attachment)}/annotations`);
    if (!isActive(context, visit)) return;
    if (context.annotationRequest !== annotationRequest || !canRefreshSyncedPdf(context)) {
      context.syncRefreshPending = true;
      return;
    }
    const sameBase = (result.base || context.attachment.base) === context.documentBase;
    if (result.available_offline === false) {
      // Keep the open revision visible. Sync alone must not download its replacement.
      context.cloudUpdate = true;
      context.readonly = true;
      if (context.mode !== "pan") context.mode = null;
      cloudOpen.hidden = false;
      describeReaderAccess(context);
      controls();
      if (context.sidebar === "notes") renderReaderNotes(context);
      return;
    }
    reloading = context.syncReloadFailed || !sameBase || result.revision !== context.revision;
    const accessChanged = context.cloudUpdate || annotationReadonly(context, result) !== context.readonly ||
      (result.trash_readonly ?? context.trashReadonly) !== context.trashReadonly;
    if (!reloading && !accessChanged) return;

    if (reloading) {
      // Keep scroll state on the same PDF. A different base restores its own saved position.
      if (sameBase && !context.syncReloadFailed) {
        rememberReaderScroll(context);
        context.restoreScroll = true;
      }
      context.busy = true;
      context.syncReloadFailed = false;
      context.viewport = null;
      sheet.hidden = true;
      message.textContent = "Loading page…";
    }
    applyAnnotations(context, result);
    if (reloading) {
      if (!(await openPdf(context, visit)) && isActive(context, visit)) {
        context.syncReloadFailed = true;
        context.syncRefreshPending = true;
      }
    } else if (context.sidebar === "notes") renderReaderNotes(context);
  } finally {
    context.syncRefreshChecking = false;
    if (reloading) {
      context.busy = false;
      if (isActive(context, visit)) controls();
    }
  }
}

function clearPasswordPrompt() {
  updatePdfPassword = null;
  passwordInput.value = "";
  passwordInput.removeAttribute("aria-invalid");
  passwordForm.hidden = true;
  passwordRetry.hidden = true;
}

function cancelPasswordPrompt() {
  const task = state.loadingTask;
  state.loadingTask = null;
  clearPasswordPrompt();
  destroy(task);
  message.textContent = "Password entry canceled. You can try again or download the PDF.";
  passwordRetry.hidden = false;
  passwordRetry.focus({ preventScroll: true });
}

async function openPdf(context, visit = context.visit) {
  try {
    await loadPdf(context, visit);
    return true;
  } catch (error) {
    if (isActive(context, visit)) {
      clearPasswordPrompt();
      if (context.cloudOnly) {
        message.textContent = "Could not open this PDF from the server. Check your connection and try again.";
        readerStatus("Download failed");
        cloudOpen.hidden = false;
      } else {
        message.textContent = error.message;
        readerStatus("Download PDF to open it in another reader.");
      }
    }
    return false;
  }
}

async function loadPdf(context, visit = context.visit) {
  const pdfjs = await viewer();
  if (!isActive(context, visit)) return;
  if (isAlternateLayout(context)) {
    if (context.viewport) rememberReaderScroll(context);
    layouts.hide();
    context.layoutSheet = null;
  }
  pdfFind.suspend(context);
  releasePdf(context);
  context.noteIndex = null;
  context.renderedPage = null;
  if (context.sidebar === "notes") renderReaderNotes(context);
  pdfFind.activate(context);
  clearPasswordPrompt();
  const revision = context.revision;
  const downloading = context.cloudOnly;
  if (downloading) {
    readerStatus("Downloading from the server…");
    message.textContent = "Saving this PDF on this PC…";
  }
  const task = pdfjs.getDocument({
    url: pdfUrl(context.attachment, revision),
    isEvalSupported: false,
    enableXfa: false,
    cMapUrl: "/static/vendor/cmaps/",
    cMapPacked: true,
    standardFontDataUrl: "/static/vendor/standard_fonts/",
    wasmUrl: "/static/vendor/wasm/",
    iccUrl: "/static/vendor/iccs/",
  });
  context.loadingTask = task;
  context.passwordProtected = false;
  task.onPassword = (update, reason) => {
    if (!isActive(context, visit) || context.loadingTask !== task) return;
    const incorrect = reason === pdfjs.PasswordResponses.INCORRECT_PASSWORD;
    context.passwordProtected = true;
    context.readonly = true;
    readerStatus("Read-only PDF");
    controls();
    updatePdfPassword = update;
    message.textContent = incorrect ? "Incorrect PDF password. Try again." : "Enter the password to open this read-only PDF.";
    passwordInput.setAttribute("aria-invalid", String(incorrect));
    passwordForm.hidden = false;
    scroll.scrollTop = 0;
    passwordInput.focus({ preventScroll: true });
  };
  let document;
  try {
    document = await task.promise;
  } catch (error) {
    if (!isActive(context, visit) || context.loadingTask !== task) return;
    throw error;
  }
  if (!isActive(context, visit) || context.loadingTask !== task) return;
  clearPasswordPrompt();
  if (downloading) {
    // The metadata preview cannot check signatures or embedded annotation IDs.
    // Read those from the verified copy before enabling annotation tools.
    const checked = await loadAnnotations(context, visit);
    if (!isActive(context, visit) || context.loadingTask !== task) return;
    if (!checked || context.cloudOnly || (revision && revision !== context.revision)) {
      throw new Error("The PDF changed while downloading. Reopen it to get the current version.");
    }
    if (context.passwordProtected) {
      context.readonly = true;
      describeReaderAccess(context);
    }
    if (context.attachment.base === context.base) context.attachment.available_offline = true;
    renderReaderInspector(context);
  }
  context.document = document;
  context.documentRevision = revision;
  trimRetainedPdfs();
  await showLoadedPdf(context, document, visit, downloading);
}

async function showLoadedPdf(context, document, visit, downloaded = false) {
  const base = context.base || context.attachment.base;
  const defaults = context.documentBase !== base ? await readViewDefaults() : null;
  if (!isActive(context, visit) || context.document !== document) return;
  restoreReadingPosition(context, base, defaults);
  context.page = Math.max(0, Math.min(document.numPages - 1, num(context.page)));
  pdfFind.activate(context);
  pageInput.max = document.numPages;
  renderReaderOutline(context);
  await renderPage();
  if (isActive(context, visit) && context.document === document && context.sidebar === "notes") renderReaderNotes(context);
  if (isActive(context, visit) && visiblePage(context) && !visiblePage(context).hidden &&
      !context.trashReadonly && context.recordedReadVisit !== visit) {
    context.recordedReadVisit = visit;
    recordPdfOpen?.(context.attachment.id, downloaded).catch(report);
  }
}

function controls() {
  if (!state) return;
  const total = state.document?.numPages || 0;
  const alternate = isAlternateLayout(state);
  const canEdit = total && !alternate && !readerReadonly(state) && !state.busy;
  backButton.disabled = !state.viewport || !state.navigation.back.length;
  forwardButton.disabled = !state.viewport || !state.navigation.forward.length;
  byId("reader-previous").disabled = !total || state.page <= 0;
  byId("reader-next").disabled = !total || state.page >= total - 1;
  byId("reader-zoom-out").disabled = !total || state.scale <= .5;
  byId("reader-zoom-in").disabled = !total || state.scale >= 2.5;
  zoomMode.disabled = !total;
  zoomMode.value = state.zoomMode;
  layoutMode.disabled = !total || state.busy || Boolean(state.drawing);
  layoutMode.value = state.layout;
  scroll.dataset.zoomMode = state.zoomMode;
  rotateLeft.disabled = rotateRight.disabled = !state.viewport || state.busy;
  panButton.disabled = !state.viewport || state.busy || alternate;
  panButton.setAttribute("aria-pressed", String(state.mode === "pan"));
  fullscreenButton.disabled = !document.fullscreenEnabled;
  pageInput.disabled = !total;
  pageInput.value = state.page + 1;
  byId("reader-page-count").textContent = total ? `of ${total}` : "";
  byId("reader-zoom").textContent = `${Math.round(state.scale * 100)}%`;
  annotationColor.disabled = !canEdit;
  byId("reader-layout-annotation-help").hidden = !alternate || readerReadonly(state);
  highlightButton.disabled = !canEdit || Boolean(state.mode);
  if (!canEdit) selectionAction.hidden = true;
  for (const [index, panel] of panels.entries()) {
    panel.disabled = !canEdit;
    panel.setAttribute("aria-pressed", String(state.mode === (index === 0 ? "area" : "note")));
  }
  sheet.classList.toggle("drawing", (state.mode === "area" || state.mode === "note") && Boolean(canEdit));
  sheet.classList.toggle("pan-tool", state.mode === "pan");
}

function fitScale({ width, height }, mode, fallback) {
  const style = getComputedStyle(scroll);
  const availableWidth = scroll.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const availableHeight = scroll.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
  if (availableWidth <= 0 || availableHeight <= 0 || width <= 0 || height <= 0) return fallback;
  const ratio = mode === "fit-page" ? Math.min(availableWidth / width, availableHeight / height)
    : availableWidth / width;
  return Math.max(.1, Math.min(2.5, Math.floor(ratio * 1000) / 1000));
}

function rememberReaderScroll(context) {
  if (isAlternateLayout(context)) context.layoutLocation = layouts.location();
  else {
    context.scrollTop = scroll.scrollTop;
    context.scrollLeft = scroll.scrollLeft;
  }
}

function activateLayoutPage(context, view) {
  if (!view) return;
  const { page, sheet: layoutSheet, viewport, scale, pageSize, textLayer } = view;
  if (context.page !== page || context.layoutSheet !== layoutSheet) pdfFind.pageLoading(context);
  Object.assign(context, { page, layoutSheet, viewport, scale, pageSize, renderedPage: page });
  if (textLayer) pdfFind.pageReady(context, textLayer);
  controls();
  queueReadingPosition(context);
}

function layoutFitBounds() { return `${scroll.clientWidth}×${scroll.clientHeight}`; }

async function renderAlternateLayout(context, pdfjs, current) {
  const layout = context.layout;
  const pdf = context.document;
  const arrive = context.pageArrival || (context.restoreScroll && context.layoutLocation
    ? layouts.restore(context.layoutLocation) : undefined);
  context.pageArrival = null;
  context.restoreScroll = false;
  context.layoutPending = current;
  context.layoutFitBounds = layoutFitBounds();
  try {
    const view = await layouts.show({ pdf, pdfjs, mode: layout, page: context.page, scale: context.scale,
      zoomMode: context.zoomMode, rotation: context.rotation, arrive });
    if (context === state && current === ticket && context.document === pdf && context.layout === layout && view) {
      message.textContent = "";
      activateLayoutPage(context, view);
    }
  } finally {
    if (context.layoutPending === current) context.layoutPending = null;
  }
}

async function renderPage() {
  if (!state?.document) return;
  const context = state;
  const visit = context.visit;
  const current = ++ticket;
  clearTextSelection();
  const pdfjs = await viewer();
  if (!isActive(context, visit) || current !== ticket) return;
  pdfFind.pageLoading(context);
  context.renderTask?.cancel();
  context.textLayer?.cancel();
  finishPan(context);
  context.drawing = null;
  context.renderedPage = null;
  context.viewport = null;
  controls();
  try {
    if (isAlternateLayout(context)) {
      await renderAlternateLayout(context, pdfjs, current);
      return;
    }
    layouts.hide();
    const page = await context.document.getPage(context.page + 1);
    if (current !== ticket || context !== state) return;
    const previousScale = context.scale;
    const rotation = (page.rotate + context.rotation) % 360;
    const { width, height } = page.getViewport({ scale: 1, rotation });
    context.pageSize = { width, height };
    if (context.zoomMode !== "fixed") context.scale = fitScale(context.pageSize, context.zoomMode, previousScale);
    const viewport = page.getViewport({ scale: context.scale, rotation });
    const canvas = document.createElement("canvas");
    const layer = document.createElement("div");
    layer.className = "textLayer";
    const outputScale = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.ceil(viewport.width * outputScale);
    canvas.height = Math.ceil(viewport.height * outputScale);
    canvas.style.width = `${viewport.width}px`;
    canvas.style.height = `${viewport.height}px`;
    sheet.style.width = `${viewport.width}px`;
    sheet.style.height = `${viewport.height}px`;
    sheet.style.setProperty("--scale-factor", String(viewport.scale));
    sheet.style.setProperty("--user-unit", String(viewport.userUnit || 1));
    sheet.style.setProperty("--total-scale-factor", "calc(var(--scale-factor) * var(--user-unit))");
    sheet.replaceChildren(canvas, layer);
    message.textContent = "";
    sheet.hidden = false;
    context.viewport = viewport;
    if (context.pageArrival) {
      const arrive = context.pageArrival;
      context.pageArrival = null;
      context.restoreScroll = false;
      arrive({ viewport, scroll, sheet });
    } else if (context.restoreScroll) {
      const ratio = viewport.scale / previousScale;
      scroll.scrollTop = context.scrollTop * ratio;
      scroll.scrollLeft = context.scrollLeft * ratio;
      context.restoreScroll = false;
    }
    const transform = outputScale === 1 ? null : [outputScale, 0, 0, outputScale, 0, 0];
    const renderTask = page.render({ canvas, canvasContext: canvas.getContext("2d"), viewport, transform });
    context.renderTask = renderTask;
    if (pdfjs.TextLayer) {
      const textLayer = new pdfjs.TextLayer({ textContentSource: page.streamTextContent(), container: layer, viewport });
      context.textLayer = textLayer;
      textLayer.render().then(() => {
        if (current === ticket && context === state) pdfFind.pageReady(context, textLayer);
      }).catch(() => {});
    }
    const [, embedded] = await Promise.all([renderTask.promise, page.getAnnotations({ intent: "display" }).catch(() => [])]);
    if (current === ticket && context === state) {
      displayAnnotations(context, embedded);
      context.renderedPage = context.page;
      queueReadingPosition(context);
    }
  } catch (error) {
    if (context === state && current === ticket && error.name !== "RenderingCancelledException") {
      message.textContent = error.message;
      sheet.hidden = true;
    }
  }
}

function annotationOnPage(context, annotation) { return annotation.page === context.page; }

function historyLocation(context) {
  const location = readerLocation(context) || { page: context.page, top: 0, left: 0, scale: context.scale };
  const { viewport } = context;
  const restore = (view) => restoreReaderLocation(context, location)(view);
  if (!viewport) return { page: location.page, restore };
  const anchor = preservePdfAnchor({ viewport, scroll, sheet: visiblePage(context) });
  return {
    page: location.page,
    restore: (view) => (view.viewport.rotation === viewport.rotation ? restore : anchor)(view),
  };
}

function jumpInPdf(context, page, target) {
  const previous = historyLocation(context);
  if (!go(page, { target })) return;
  context.navigation.back.push(previous);
  context.navigation.forward.length = 0;
  controls();
}

function movePdfHistory(direction) {
  const context = state;
  if (!context?.viewport) return;
  const history = context.navigation;
  const destination = history[direction].at(-1);
  if (!destination) return;
  const previous = historyLocation(context);
  if (!go(destination.page, { target: destination.restore })) return;
  history[direction].pop();
  history[direction === "back" ? "forward" : "back"].push(previous);
  controls();
}

function canFollowPdfLink(context) {
  return context === state && Boolean(context?.document && context.viewport && !context.mode && !context.busy);
}

async function followPdfLink(context, destination) {
  if (!canFollowPdfLink(context)) return;
  const { document, visit, viewport } = context;
  const request = Symbol();
  context.navigation.request = request;
  const location = await resolvePdfDestination(document, destination).catch(() => null);
  if (!isActive(context, visit) || !canFollowPdfLink(context) || context.document !== document ||
      context.viewport !== viewport || context.navigation.request !== request) return;
  context.navigation.request = null;
  if (!location) return toast("This PDF link has no available destination.", true);
  scroll.focus({ preventScroll: true });
  jumpInPdf(context, location.page, destinationArrival(context, location));
}

function destinationArrival(context, destination) {
  const arrive = scrollToPdfDestination(destination);
  return (view) => arrive({ ...view, pageRelative: isAlternateLayout(context) });
}

function jumpToEnteredPage() {
  if (!state?.viewport) return;
  const page = pageInput.valueAsNumber;
  if (Number.isInteger(page)) jumpInPdf(state, page - 1);
  else controls();
}

function displayAnnotations(context, embedded) {
  sheet.querySelectorAll(".annotation-overlay").forEach((item) => item.remove());
  sheet.classList.remove("pdf-link-cursor");
  sheet.querySelector(".pdf-links")?.remove();
  context.navigation.links = displayPdfLinks(sheet, context.viewport, embedded, (destination) => followPdfLink(context, destination));
  controls();
  const items = context.annotations.filter((item) => annotationOnPage(context, item));
  for (const annotation of items) {
    const native = embedded.find((item) => item.hasAppearance && matchesManaged(item, annotation));
    if (native) continue;
    if (annotation.type === "note") {
      if (annotation.rect?.length === 4) overlay(context.viewport, annotation.rect, annotation);
    } else if (annotation.quads?.length) {
      for (let position = 0; position < annotation.quads.length; position += 8) {
        overlay(context.viewport, enclosingRect(annotation.quads.slice(position, position + 8)), annotation);
      }
    } else if (annotation.rect?.length === 4) overlay(context.viewport, annotation.rect, annotation);
  }
}

function renderReaderNotes(context) {
  const list = byId("reader-annotations");
  const pdf = context.document;
  if (!pdf) {
    list.innerHTML = '<p class="muted small">Open the PDF to see its notes.</p>';
    return;
  }
  if (!context.noteIndex) {
    const index = { native: null, failed: false };
    context.noteIndex = index;
    const refresh = () => {
      if (state === context && context.document === pdf && context.noteIndex === index && context.sidebar === "notes") {
        renderReaderNotes(context);
      }
    };
    viewer().then(({ AnnotationType }) => pdf.getAnnotationsByType(new Set([AnnotationType.TEXT, AnnotationType.HIGHLIGHT])))
      .then((native) => { index.native = native || []; }, () => { index.failed = true; }).then(refresh);
  }
  const { native, failed } = context.noteIndex;
  const items = context.annotations.filter((item) => Number.isInteger(item.page));
  const managedByPage = new Map();
  for (const item of items) {
    if (!managedByPage.has(item.page)) managedByPage.set(item.page, []);
    managedByPage.get(item.page).push(item);
  }
  for (const item of native || []) {
    const page = item.pageIndex;
    if (!Number.isInteger(page) || managedByPage.get(page)?.some((annotation) => matchesManaged(item, annotation))) continue;
    items.push({ page, type: item.subtype === "Text" ? "note" : "highlight", rect: item.rect,
      text: item.contentsObj?.str, embedded: true,
      color: item.color?.length === 3 ? Array.from(item.color, (channel) => channel / 255) : null });
  }
  items.sort((first, second) => first.page - second.page);
  list.innerHTML = `${items.map((item, index) => {
    const label = `${item.embedded ? "Embedded " : ""}${item.type === "note" ? "Note" : "Highlight"}`;
    const page = item.page + 1;
    const swatch = item.color ? `<span class="annotation-color-swatch" style="background-color:${colorCss(item.color)}" aria-hidden="true"></span>` : "";
    const problem = item.conflicts?.data?.length;
    const actions = problem ? '<a href="#conflicts" class="small">Resolve conflicting edits</a>'
      : item.embedded || readerReadonly(context) ? ""
        : `<button class="button quiet" type="button" data-edit-note="${index}">Edit</button><button class="button quiet danger" type="button" data-delete-note="${index}">Delete</button>`;
    return `<article class="reader-annotation"><button type="button" class="inspector-note" data-reader-note="${index}"
      aria-label="Go to page ${page}" aria-describedby="reader-note-description-${index}"><span id="reader-note-description-${index}" class="reader-note-description">
      <strong>${swatch}${label} · Page ${page}</strong>${item.text ? `<span>${escape(item.text)}</span>` : ""}</span></button>
      ${actions}</article>`;
  }).join("")}`;
  if (failed) list.insertAdjacentHTML("beforeend", '<p class="warning small">Could not load embedded notes.</p>');
  else if (!native) list.insertAdjacentHTML("beforeend", '<p class="muted small" role="status">Loading embedded notes…</p>');
  else if (!items.length) list.innerHTML = '<p class="muted small">No notes or highlights in this PDF.</p>';
  for (const button of list.querySelectorAll("[data-reader-note]")) {
    button.addEventListener("click", () => {
      if (state !== context || !context.viewport || context.renderedPage !== context.page || context.busy || context.drawing) return;
      const { page, rect } = items[Number(button.dataset.readerNote)];
      const target = Array.isArray(rect) && rect.length === 4 && rect.every(Number.isFinite)
        ? destinationArrival(context, { mode: "FitR", coordinates: rect }) : undefined;
      if (context.mode && context.mode !== "pan") setMode(context.mode);
      jumpInPdf(context, page, target);
    });
  }
  for (const button of list.querySelectorAll("[data-edit-note]")) {
    button.addEventListener("click", () => editNote(items[Number(button.dataset.editNote)]));
  }
  for (const button of list.querySelectorAll("[data-delete-note]")) {
    button.addEventListener("click", () => deleteNote(items[Number(button.dataset.deleteNote)]));
  }
}

function matchesManaged(embedded, annotation) {
  if (annotation.pdf_ref) return embedded.id === annotation.pdf_ref;
  const subtype = annotation.type === "note" ? "Text" : "Highlight";
  return embedded.subtype === subtype && sameRect(embedded.rect, annotation.rect);
}

function sameRect(first, second) {
  return first?.length === 4 && second?.length === 4 && Array.from(first).every((point, index) => Math.abs(point - second[index]) < 1);
}

function overlay(viewport, pdfRect, annotation) {
  const [left, bottom, right, top] = pdfRect;
  const [x0, y0] = viewport.convertToViewportPoint(left, bottom);
  const [x1, y1] = viewport.convertToViewportPoint(right, top);
  const node = document.createElement("div");
  node.className = "annotation-overlay";
  node.style.left = `${Math.min(x0, x1)}px`;
  node.style.top = `${Math.min(y0, y1)}px`;
  if (annotation.type === "note") {
    node.classList.add("note");
    const [red, green, blue] = colorChannels(annotation.color);
    node.style.backgroundColor = colorCss(annotation.color);
    node.style.color = red * .299 + green * .587 + blue * .114 < 128 ? "white" : "#1c2633";
    node.textContent = "✎";
  } else {
    node.style.width = `${Math.abs(x1 - x0)}px`;
    node.style.height = `${Math.abs(y1 - y0)}px`;
    node.style.backgroundColor = colorCss(annotation.color, .37);
  }
  sheet.append(node);
}

function go(position, { fromBottom = false, target } = {}) {
  if (!state?.document || !Number.isInteger(position)) return false;
  const page = Math.max(0, Math.min(state.document.numPages - 1, position));
  if (page === state.page && !target) {
    controls();
    return false;
  }
  state.page = page;
  state.waitForReadingGesture = false;
  state.pageArrival = target || (isAlternateLayout(state) ? null : (({ scroll: viewportScroll }) => {
    viewportScroll.scrollTop = fromBottom ? viewportScroll.scrollHeight : 0;
  }));
  state.restoreScroll = false;
  state.layoutLocation = null;
  renderPage();
  return true;
}

function atPageEdge(direction) {
  return direction < 0 ? scroll.scrollTop <= 2
    : scroll.scrollTop + scroll.clientHeight >= scroll.scrollHeight - 2;
}

function canTurnPage(direction) {
  return state?.viewport && !state.drawing && !state.pan &&
    (direction < 0 ? state.page > 0 : state.page + 1 < state.document.numPages);
}

function pageByWheel(event) {
  if (event.shiftKey || event.altKey || event.metaKey || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
  if (event.ctrlKey) {
    if (state?.document) {
      event.preventDefault();
      zoomByWheel(event);
    }
    return;
  }
  if (event.isTrusted && state?.viewport) state.waitForReadingGesture = false;
  if (isAlternateLayout(state)) return;
  const direction = Math.sign(event.deltaY);
  if (!canTurnPage(direction) || !atPageEdge(direction)) return;
  event.preventDefault();
  if (event.timeStamp - (state.wheelTurnedAt ?? -Infinity) < 200) return;
  state.wheelTurnedAt = event.timeStamp;
  go(state.page + direction, { fromBottom: direction < 0 });
}

function zoomByWheel(event) {
  const { deltaMode, timeStamp } = event;
  const unit = deltaMode === WheelEvent.DOM_DELTA_LINE ? 3 : deltaMode === WheelEvent.DOM_DELTA_PAGE ? 1 : 100;
  const change = -event.deltaY;
  const previous = state.wheelZoom;
  const continues = previous?.mode === deltaMode && timeStamp - previous.time < 300
    && Math.sign(previous.delta) === Math.sign(change);
  const delta = change + (continues ? previous.delta : 0);
  const steps = Math.trunc(delta / unit);
  state.wheelZoom = { mode: deltaMode, delta: delta % unit, time: timeStamp };
  if (steps) zoom(steps * zoomStep, true);
}

function zoom(amount, preserveLocation = false) {
  if (!state?.document) return;
  const scale = Math.max(.5, Math.min(2.5, Math.round((state.scale + amount) * 100) / 100));
  if (scale === state.scale || (amount < 0 && scale > state.scale)) return;
  if (preserveLocation || isAlternateLayout(state)) keepZoomLocation(state);
  state.zoomMode = "fixed";
  state.scale = scale;
  renderPage();
}

function keepZoomLocation(context) {
  if (!context.viewport || context.pageArrival) return;
  const location = readerLocation(context);
  if (location) context.pageArrival = restoreReaderLocation(context, { ...location, scale: context.viewport.scale });
}

function changeZoomMode(mode) {
  if (!state?.document || state.zoomMode === mode) return;
  keepZoomLocation(state);
  state.zoomMode = mode;
  state.wheelZoom = null;
  if (mode === "fixed") state.scale = Math.max(.5, state.scale);
  renderPage();
}

function changeLayout(layout) {
  const context = state;
  if (!context?.document || context.layout === layout || context.busy || context.drawing) return;
  const location = readerLocation(context);
  finishPan(context);
  context.layoutZoom.set(context.layout, { scale: context.scale, zoomMode: context.zoomMode });
  const savedZoom = context.layoutZoom.get(layout);
  context.layout = layout;
  context.layoutSheet = null;
  context.mode = layout === "single" && panSelected ? "pan" : null;
  context.pageArrival = location ? restoreReaderLocation(context, location) : null;
  if (savedZoom) Object.assign(context, savedZoom);
  else if (layout === "two-page" && context.zoomMode === "fixed") context.zoomMode = "fit-width";
  context.restoreScroll = false;
  context.layoutLocation = null;
  context.layoutFitBounds = null;
  context.wheelZoom = null;
  describeReaderAccess(context);
  renderPage();
}

function refitPage() {
  if (!state?.viewport || !state.pageSize || state.zoomMode === "fixed" || state.drawing) return;
  if (isAlternateLayout(state) ? state.layoutFitBounds === layoutFitBounds()
      : fitScale(state.pageSize, state.zoomMode, state.scale) === state.scale) return;
  keepZoomLocation(state);
  renderPage();
}

function rotatePdf(degrees) {
  if (!state?.viewport || state.busy || state.drawing) return;
  state.pageArrival = preservePdfAnchor({ viewport: state.viewport, scroll, sheet: visiblePage(state) });
  state.rotation = (state.rotation + degrees + 360) % 360;
  renderPage();
}

function setMode(mode) {
  if (!state || state.busy || state.drawing || isAlternateLayout(state)) return;
  const active = state.mode === mode;
  if (!active && (!state.viewport || (mode !== "pan" && readerReadonly(state)))) return;
  clearTextSelection();
  finishPan(state);
  state.mode = active ? null : mode;
  panSelected = state.mode === "pan";
  if (state.mode === "note") readerStatus("Click a place on the page for your note.");
  else if (state.mode === "area") readerStatus("Drag a rectangle on the page.");
  else describeReaderAccess(state);
  controls();
}

function readerIsFullscreen() {
  return document.fullscreenElement === document.documentElement;
}

function exitReaderFullscreen() {
  if (readerIsFullscreen()) document.exitFullscreen().catch(report);
}

async function toggleReaderFullscreen() {
  if (readerIsFullscreen()) await document.exitFullscreen();
  else {
    await document.documentElement.requestFullscreen();
    if (!state) exitReaderFullscreen();
  }
}

function finishPan(context, pointer) {
  const pan = context?.pan;
  if (!pan || (pointer !== undefined && pan.pointer !== pointer)) return;
  context.pan = null;
  sheet.classList.remove("panning");
  if (sheet.hasPointerCapture(pan.pointer)) sheet.releasePointerCapture(pan.pointer);
}

function enclosingRect(quads) {
  const x = quads.filter((_value, index) => index % 2 === 0);
  const y = quads.filter((_value, index) => index % 2 === 1);
  return [Math.min(...x), Math.min(...y), Math.max(...x), Math.max(...y)];
}

const quadCornerOrder = [
  [0, 1, 2, 3], [1, 3, 0, 2], [3, 2, 1, 0], [2, 0, 3, 1],
];

function points({ viewport, rotation }, left, top, right, bottom) {
  const corners = [[left, top], [right, top], [left, bottom], [right, bottom]];
  // Keep the PDF's original reading orientation when saving the view's quadrilateral.
  return quadCornerOrder[rotation / 90].flatMap((corner) =>
    viewport.convertToPdfPoint(...corners[corner]).map((value) => Math.round(value * 1000) / 1000));
}

function pagePoint(event) {
  const limits = sheet.getBoundingClientRect();
  return [Math.min(limits.width, Math.max(0, event.clientX - limits.x)), Math.min(limits.height, Math.max(0, event.clientY - limits.y))];
}

function selectionOnPage(selection) {
  return selection?.rangeCount && [selection.anchorNode, selection.focusNode].every((node) =>
    node && (sheet.contains(node) || scroll.querySelector(".reader-layout")?.contains(node)));
}

function clearTextSelection() {
  if (state) state.quads = [];
  selectionPointer = null;
  selectionAction.hidden = true;
  const selection = document.getSelection();
  if (selectionOnPage(selection)) selection.removeAllRanges();
}

function canHighlightText() {
  return state?.viewport && !isAlternateLayout(state) && !sheet.hidden && !state.mode && !readerReadonly(state) && !state.busy;
}

function positionSelectionAction(textRect, bounds) {
  const gap = 7;
  selectionAction.hidden = false;
  const width = selectionAction.offsetWidth;
  const height = selectionAction.offsetHeight;
  if (bounds.right - bounds.left < width + gap * 2 || bounds.bottom - bounds.top < height + gap * 2) {
    selectionAction.hidden = true;
    return;
  }
  const left = Math.max(bounds.left + gap, Math.min(bounds.right - width - gap, (textRect.left + textRect.right - width) / 2));
  const below = textRect.bottom + gap;
  const top = below + height <= bounds.bottom - gap ? below : Math.max(bounds.top + gap, textRect.top - height - gap);
  Object.assign(selectionAction.style, { left: `${left}px`, top: `${top}px` });
}

function updateSelectionAction() {
  selectionFrame = undefined;
  const selection = document.getSelection();
  if (!canHighlightText() || !selectionOnPage(selection) || selection.isCollapsed || !selection.toString().trim()) {
    // Keep a valid selection available if the browser collapsed it when Tab moved focus to a highlight button.
    if (canHighlightText() && selection?.isCollapsed && [selectionAction, highlightButton].includes(document.activeElement)) return;
    if (state) state.quads = [];
    selectionAction.hidden = true;
    refreshReaderAfterSync();
    return;
  }
  const sheetRect = sheet.getBoundingClientRect();
  const view = scroll.getBoundingClientRect();
  const leftEdge = view.left + scroll.clientLeft;
  const topEdge = view.top + scroll.clientTop;
  const bounds = { left: Math.max(0, leftEdge), top: Math.max(0, topEdge),
    right: Math.min(document.documentElement.clientWidth, leftEdge + scroll.clientWidth),
    bottom: Math.min(document.documentElement.clientHeight, topEdge + scroll.clientHeight) };
  const quads = [];
  let visibleLine;
  for (const rect of selection.getRangeAt(0).getClientRects()) {
    const left = Math.max(0, rect.left - sheetRect.left);
    const right = Math.min(sheetRect.width, rect.right - sheetRect.left);
    const top = Math.max(0, rect.top - sheetRect.top);
    const bottom = Math.min(sheetRect.height, rect.bottom - sheetRect.top);
    if (right - left <= 1 || bottom - top <= 1) continue;
    quads.push(...points(state, left, top, right, bottom));
    const clipped = { left: Math.max(bounds.left, rect.left), right: Math.min(bounds.right, rect.right),
      top: Math.max(bounds.top, rect.top), bottom: Math.min(bounds.bottom, rect.bottom) };
    if (clipped.right > clipped.left && clipped.bottom > clipped.top) visibleLine = clipped;
  }
  state.quads = quads;
  if (visibleLine && selectionPointer === null) positionSelectionAction(visibleLine, bounds);
  else selectionAction.hidden = true;
}

function scheduleSelectionAction() {
  if (selectionFrame === undefined) selectionFrame = requestAnimationFrame(updateSelectionAction);
}

document.addEventListener("selectionchange", scheduleSelectionAction);
scroll.addEventListener("scroll", scheduleSelectionAction, { passive: true });
window.addEventListener("resize", scheduleSelectionAction);
sheet.addEventListener("pointermove", (event) => {
  const link = canFollowPdfLink(state) && !event.buttons && pdfLinkAt(state.navigation.links, sheet, event);
  sheet.classList.toggle("pdf-link-cursor", Boolean(link));
});
sheet.addEventListener("pointerleave", () => sheet.classList.remove("pdf-link-cursor"));
sheet.addEventListener("click", (event) => {
  if (!canFollowPdfLink(state) || event.detail === 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const selection = document.getSelection();
  if (selectionOnPage(selection) && !selection.isCollapsed) return;
  const link = pdfLinkAt(state.navigation.links, sheet, event);
  if (link) followPdfLink(state, link.destination);
});
sheet.addEventListener("pointerdown", (event) => {
  if (!canHighlightText() || event.button !== 0 || !event.isPrimary) return;
  selectionPointer = event.pointerId;
  selectionAction.hidden = true;
});
for (const type of ["pointerup", "pointercancel"]) window.addEventListener(type, (event) => {
  if (selectionPointer !== event.pointerId) return;
  selectionPointer = null;
  scheduleSelectionAction();
});

function saveTextHighlight(quads) {
  if (!canHighlightText()) return;
  if (!quads.length) return toast("Select text on the page, or choose Area highlight.");
  if (document.activeElement === selectionAction) scroll.focus({ preventScroll: true });
  clearTextSelection();
  save({ page: state.page, type: "highlight", rect: enclosingRect(quads), quads, color: selectedAnnotationColor(), text: "" }).catch(report);
}

function highlightSelection() { saveTextHighlight(state?.quads || []); }

function noteAtPoint(context, x, y) {
  const { viewport, page } = context;
  const left = Math.min(x, Math.max(0, viewport.width - 18));
  const top = Math.min(y, Math.max(0, viewport.height - 18));
  const rect = enclosingRect(points(context, left, top, Math.min(viewport.width, left + 18), Math.min(viewport.height, top + 18)));
  return { page, type: "note", rect, color: selectedAnnotationColor(), text: "" };
}

scroll.addEventListener("contextmenu", (event) => {
  const context = state;
  if (!context?.viewport || context.busy || context.drawing || context.pan ||
      !event.target.closest(".paper-page") || byId("dialog").open) return;
  const entries = [];
  const onSamePage = (action) => () => {
    if (context === state && context.viewport === viewport && !readerReadonly(context)) return action();
  };
  const { viewport } = context;
  if (canHighlightText()) {
    updateSelectionAction();
    const quads = context.quads.slice();
    if (quads.length) entries.push({ label: "Highlight selection", action: onSamePage(() => saveTextHighlight(quads)) });
    const hasPointer = event.clientX || event.clientY;
    const note = hasPointer ? noteAtPoint(context, ...pagePoint(event)) : null;
    entries.push({ label: "Add note", action: onSamePage(() => note ? editNote(note) : setMode("note")) });
  }
  if (context.navigation.back.length) entries.push({ label: "Back in PDF", action: () => movePdfHistory("back") });
  if (context.navigation.forward.length) entries.push({ label: "Forward in PDF", action: () => movePdfHistory("forward") });
  showContextMenu(event, scroll, entries, "PDF actions");
});

sheet.addEventListener("pointerdown", (event) => {
  if (!state?.viewport || !state.mode || state.busy || event.button !== 0 || !event.isPrimary) return;
  if (state.mode === "pan") {
    event.preventDefault();
    sheet.setPointerCapture(event.pointerId);
    state.pan = { pointer: event.pointerId, x: event.clientX, y: event.clientY,
      left: scroll.scrollLeft, top: scroll.scrollTop };
    sheet.classList.add("panning");
    return;
  }
  if (readerReadonly(state)) return;
  event.preventDefault();
  const [x, y] = pagePoint(event);
  if (state.mode === "note") {
    const note = noteAtPoint(state, x, y);
    setMode("note");
    editNote(note);
    return;
  }
  sheet.setPointerCapture(event.pointerId);
  const marker = document.createElement("div");
  marker.className = "draw-box";
  const color = selectedAnnotationColor();
  marker.style.backgroundColor = colorCss(color, .37);
  sheet.append(marker);
  state.drawing = { x, y, marker, color, pointer: event.pointerId };
});

sheet.addEventListener("pointermove", (event) => {
  if (state?.pan?.pointer === event.pointerId) {
    const { x, y, left, top } = state.pan;
    const dx = event.clientX - x;
    const dy = event.clientY - y;
    scroll.scrollLeft = left - dx;
    scroll.scrollTop = top - dy;
    if (event.isTrusted && (dx || dy)) state.waitForReadingGesture = false;
    return;
  }
  if (state?.drawing?.pointer !== event.pointerId) return;
  const { x, y, marker } = state.drawing;
  const [x1, y1] = pagePoint(event);
  Object.assign(marker.style, {
    left: `${Math.min(x, x1)}px`, top: `${Math.min(y, y1)}px`,
    width: `${Math.abs(x - x1)}px`, height: `${Math.abs(y - y1)}px`,
  });
});

function finishDrawing(event, cancelled = false) {
  if (state?.drawing?.pointer !== event.pointerId) return;
  const { x, y, marker, color } = state.drawing;
  const [x1, y1] = pagePoint(event);
  state.drawing = null;
  marker.remove();
  if (cancelled || Math.abs(x - x1) < 3 || Math.abs(y - y1) < 3) return;
  const quads = points(state, Math.min(x, x1), Math.min(y, y1), Math.max(x, x1), Math.max(y, y1));
  setMode("area");
  save({ page: state.page, type: "highlight", rect: enclosingRect(quads), quads, color, text: "" }).catch(report);
}

sheet.addEventListener("pointerup", finishDrawing);
sheet.addEventListener("pointercancel", (event) => finishDrawing(event, true));
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  sheet.addEventListener(type, (event) => finishPan(state, event.pointerId));
}

function editNote(annotation) {
  if (!state || readerReadonly(state) || state.busy) return;
  const context = state;
  const { visit, revision } = context;
  const heading = annotation.type === "highlight" ? "Edit highlight" : annotation.id ? "Edit note" : "Add note";
  const form = dialog(heading, `<form class="stack"><label>Note<textarea name="text" ${annotation.type === "note" ? "required" : ""} maxlength="8192" autofocus>${escape(annotation.text)}</textarea></label>
    <label>Annotation color<span class="annotation-color-field"><span class="annotation-color-swatch" aria-hidden="true"></span>
    <select name="color"></select></span></label>${actions("Save annotation")}</form>`).querySelector("form");
  const selectedColor = connectAnnotationColor(form.elements.color, annotation.color);
  listenForm(form, async (data) => {
    requireAnnotationDraft(context, visit, revision);
    const { id, page, type, quads, rect } = annotation;
    const text = String(data.get("text")).trim();
    if (type === "note" && !text) throw new Error("Enter a note before saving.");
    await save({ page, type, quads, rect, color: selectedColor(), text }, id, false, revision);
    closeDialog();
  });
}

function deleteNote(annotation) {
  if (!state || readerReadonly(state) || state.busy) return;
  const context = state;
  const { visit, revision } = context;
  const form = dialog("Delete annotation", `<form class="stack"><p>Remove this ${annotation.type === "note" ? "note" : "highlight"} from the managed PDF?</p>${actions("Delete annotation")}</form>`).querySelector("form");
  listenForm(form, async () => {
    requireAnnotationDraft(context, visit, revision);
    await save(null, annotation.id, true, revision);
    closeDialog();
  });
}

function requireAnnotationDraft(context, visit, revision) {
  if (!isActive(context, visit) || context.revision !== revision) {
    throw new Error("The PDF changed while this annotation was open. Close it and open the annotation again.");
  }
}

async function save(annotation, annotationId, remove = false, revision = state?.revision) {
  if (state?.trashReadonly) throw new Error("Restore this paper or resolve its Trash conflict before saving annotations.");
  if (!state || readerReadonly(state) || state.busy) return;
  const context = state;
  context.busy = true;
  controls();
  readerStatus("Saving to PDF…");
  const suffix = annotationId ? `/${routeId(annotationId)}` : "";
  const query = remove ? `?revision=${routeId(revision)}` : "";
  try {
    await api(`${prefix(context.attachment)}/annotations${suffix}${query}`, {
      method: remove ? "DELETE" : annotationId ? "PATCH" : "POST",
      body: remove ? undefined : { ...annotation, revision },
    });
    toast(remove ? "Annotation removed from the PDF." : "Annotation saved to the PDF.");
    if (state === context) {
      const visit = context.visit;
      await loadAnnotations(context, visit);
      if (isActive(context, visit)) await loadPdf(context, visit);
      if (isActive(context, visit)) {
        if (!annotationId) selectReaderSidebar("notes");
        readerStatus("Saved to this PDF");
      }
    }
  } catch (error) {
    if (state === context) {
      const stale = error.status === 409 || /PDF changed/i.test(error.message);
      readerStatus(stale ? "The PDF changed. Reopen or retry the edit." : "Check the save error.");
      if (stale) context.syncRefreshPending = true;
    }
    throw error;
  } finally {
    context.busy = false;
    if (state === context) {
      controls();
      refreshReaderAfterSync();
    }
  }
}

byId("reader-close").addEventListener("click", closeReader);
byId("dialog").addEventListener("close", () => refreshReaderAfterSync());
passwordForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!updatePdfPassword) return;
  const password = passwordInput.value;
  const update = updatePdfPassword;
  clearPasswordPrompt();
  message.textContent = "Opening read-only PDF…";
  scroll.focus({ preventScroll: true });
  update(password);
});
byId("reader-password-cancel").addEventListener("click", cancelPasswordPrompt);
cloudOpen.addEventListener("click", () => {
  const context = state;
  if (!context) return;
  deactivateDocument(false);
  activateDocument(context, "reader").catch(report);
});
passwordRetry.addEventListener("click", () => {
  if (!state) return;
  message.textContent = "Loading page…";
  openPdf(state);
});
for (const button of sidebarButtons) {
  button.addEventListener("click", () => selectReaderSidebar(button.dataset.readerView));
}
backButton.addEventListener("click", () => movePdfHistory("back"));
forwardButton.addEventListener("click", () => movePdfHistory("forward"));
byId("reader-previous").addEventListener("click", () => go(state.page - 1));
byId("reader-next").addEventListener("click", () => go(state.page + 1));
pageInput.addEventListener("change", jumpToEnteredPage);
pageInput.addEventListener("keydown", (event) => { if (event.key === "Enter") jumpToEnteredPage(); });
byId("reader-zoom-out").addEventListener("click", () => zoom(-zoomStep));
byId("reader-zoom-in").addEventListener("click", () => zoom(zoomStep));
zoomMode.addEventListener("change", () => changeZoomMode(zoomMode.value));
layoutMode.addEventListener("change", () => changeLayout(layoutMode.value));
new ResizeObserver(refitPage).observe(scroll);
rotateLeft.addEventListener("click", () => rotatePdf(-90));
rotateRight.addEventListener("click", () => rotatePdf(90));
panButton.addEventListener("click", () => setMode("pan"));
fullscreenButton.addEventListener("click", () => toggleReaderFullscreen().catch(report));
document.addEventListener("fullscreenchange", () => {
  const fullscreen = readerIsFullscreen();
  fullscreenButton.querySelector("span").textContent = fullscreen ? "Exit full screen" : "Full screen";
  fullscreenButton.querySelector("use").setAttribute("href", fullscreen ? "#reader-icon-compress" : "#reader-icon-expand");
});
for (const button of [highlightButton, selectionAction]) {
  button.addEventListener("pointerdown", (event) => event.preventDefault());
  button.addEventListener("click", highlightSelection);
}
byId("reader-area").addEventListener("click", () => setMode("area"));
byId("reader-note").addEventListener("click", () => setMode("note"));
scroll.addEventListener("wheel", pageByWheel, { passive: false });
scroll.addEventListener("scroll", () => { if (state?.viewport) queueReadingPosition(state); });
scroll.addEventListener("touchmove", (event) => {
  if (event.isTrusted && state?.viewport) state.waitForReadingGesture = false;
}, { passive: true });
window.addEventListener("pagehide", () => saveReadingPosition(state));
document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented) return;
  if (state && event.key === "Escape" && readerIsFullscreen() && !byId("dialog").open) {
    event.preventDefault();
    exitReaderFullscreen();
    return;
  }
  if (!byId("dialog").open) {
    if (state?.document && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey &&
        !event.isComposing && !event.repeat && event.key.toLowerCase() === "f") readerToolsSizing.setCollapsed(false);
    if (pdfFind.keyboard(event)) return;
  }
  if (state && event.key === "Escape" && !byId("dialog").open) {
    if (!passwordForm.hidden) cancelPasswordPrompt();
    else if (state.mode) setMode(state.mode);
    else if (state.quads.length) {
      if (document.activeElement === selectionAction) scroll.focus({ preventScroll: true });
      clearTextSelection();
    }
    else closeReader();
  }
  if (!state?.viewport || state.drawing || state.pan || byId("dialog").open || event.defaultPrevented) return;
  if (event.key !== "PageDown" && event.key !== "PageUp") return;
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
      event.target.closest("input, textarea, select, [contenteditable='true']")) return;
  const direction = event.key === "PageDown" ? 1 : -1;
  event.preventDefault();
  state.waitForReadingGesture = false;
  if (isAlternateLayout(state) || !atPageEdge(direction)) scroll.scrollTop += direction * scroll.clientHeight * 0.9;
  else if (canTurnPage(direction)) go(state.page + direction, { fromBottom: direction < 0 });
});

renderTabs();

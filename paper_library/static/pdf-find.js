import { byId } from "./ui.js";

const allMarks = "elementley-find";
const currentMark = "elementley-find-current";

function fold(text, offsets) {
  let result = "";
  let position = 0;
  for (const character of text) {
    for (const unit of character.normalize("NFKD").toLowerCase()) {
      if (unit === "\u00ad") continue;
      const value = unit.trim() ? unit : " ";
      if (value === " " && result.endsWith(" ")) continue;
      result += value;
      if (offsets) for (let i = 0; i < value.length; i++) offsets.push(position);
    }
    position += character.length;
  }
  return result;
}

function searchable(text, items = []) {
  const offsets = [];
  return { text, items, folded: fold(text, offsets), offsets };
}

async function pageText(pdf, index) {
  const page = await pdf.getPage(index + 1);
  const content = await page.getTextContent();
  let text = "";
  const items = [];
  for (const item of content.items) {
    if (typeof item.str !== "string") continue;
    const start = text.length;
    text += item.str;
    items.push({ start, end: text.length, value: item.str });
    if (item.hasEOL) text += "\n";
  }
  return searchable(text, items);
}

function occurrences(source, query, page, indexed = false) {
  const matches = [];
  let from = 0;
  while (from < source.folded.length) {
    const hit = source.folded.indexOf(query, from);
    if (hit === -1) break;
    from = hit + query.length;
    const start = source.offsets[hit];
    const last = source.offsets[from - 1];
    const end = last + String.fromCodePoint(source.text.codePointAt(last)).length;
    matches.push({ page, indexed, start, end });
  }
  return matches;
}

function rangeOf(match, model, layer) {
  const from = model.items.findIndex((item) => item.end > match.start);
  const to = model.items.findIndex((item) => item.end >= match.end);
  if (from < 0 || to < from) return null;
  const begin = layer.textDivs[from]?.firstChild;
  const finish = layer.textDivs[to]?.firstChild;
  if (begin?.nodeType !== Node.TEXT_NODE || finish?.nodeType !== Node.TEXT_NODE ||
      begin.data !== model.items[from].value || finish.data !== model.items[to].value) return null;
  const selection = document.createRange();
  selection.setStart(begin, match.start - model.items[from].start);
  selection.setEnd(finish, match.end - model.items[to].start);
  return selection;
}

function clearMarks() {
  globalThis.CSS?.highlights?.delete(allMarks);
  globalThis.CSS?.highlights?.delete(currentMark);
}

function revealRange(range, scroll) {
  const target = range.getBoundingClientRect();
  const view = scroll.getBoundingClientRect();
  const margin = 30;
  if (target.top < view.top + margin || target.bottom > view.bottom - margin) {
    scroll.scrollTop += target.top - view.top - scroll.clientHeight / 3;
  }
  if (target.left < view.left + margin || target.right > view.right - margin) {
    scroll.scrollLeft += target.left - view.left - margin;
  }
}

export function createPdfFind({ current, moveToPage, loadIndexedText, scroll }) {
  const toggle = byId("reader-find-toggle");
  const panel = byId("reader-find");
  const input = byId("reader-find-query");
  const previous = byId("reader-find-previous");
  const next = byId("reader-find-next");
  const close = byId("reader-find-close");
  const status = byId("reader-find-status");
  const contextLine = byId("reader-find-context");

  function record(context) {
    return context.find ??= {
      open: false, query: "", cursor: -1, matches: [], pageMatches: [], pages: new Map(),
    };
  }

  function cancel(find) {
    window.clearTimeout(find.timer);
    find.timer = undefined;
    find.request?.abort();
    find.request = null;
  }

  function display(context) {
    if (context !== current()) return;
    const find = record(context);
    const available = Boolean(context.document);
    panel.hidden = !available || !find.open;
    toggle.disabled = !available;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
    if (input.value !== find.query) input.value = find.query;
    previous.disabled = next.disabled = !find.matches.length || find.pending;
    const selected = find.matches[find.cursor];
    status.textContent = find.pending ? "Finding…" : selected ? `Showing match ${find.cursor + 1} of ${find.matches.length}`
      : find.query.trim() ? (find.unavailable ? "Search text unavailable" : "No matches") : "";
    contextLine.replaceChildren();
    contextLine.removeAttribute("title");
    if (!selected) return;
    const text = selected.indexed ? find.indexed.get(selected.page).text : find.pages.get(selected.page).text;
    const start = Math.max(0, selected.start - 42);
    const end = Math.min(text.length, selected.end + 65);
    const match = document.createElement("mark");
    match.textContent = text.slice(selected.start, selected.end);
    contextLine.append(`Page ${selected.page + 1}${selected.indexed ? " · Indexed text" : ""} · ${start ? "…" : ""}${text.slice(start, selected.start)}`,
      match, `${text.slice(selected.end, end)}${end < text.length ? "…" : ""}`);
    contextLine.title = contextLine.textContent;
    contextLine.scrollLeft = 0;
    const bounds = contextLine.getBoundingClientRect();
    const markBounds = match.getBoundingClientRect();
    if (markBounds.right > bounds.right) contextLine.scrollLeft = markBounds.left - bounds.left;
  }

  function paint(context) {
    if (context !== current()) return;
    clearMarks();
    const find = record(context);
    if (!find.open || find.layer?.page !== context.page) return;
    const model = find.pages.get(context.page);
    const selected = find.matches[find.cursor];
    const HighlightType = globalThis.Highlight;
    const ranges = HighlightType ? new HighlightType() : null;
    let activeRange;
    if (model) {
      for (const match of find.pageMatches[context.page] || []) {
        if (match.indexed) continue;
        const range = rangeOf(match, model, find.layer.layer);
        if (!range) continue;
        if (match === selected) activeRange = range;
        else ranges?.add(range);
      }
    }
    if (ranges?.size) globalThis.CSS?.highlights?.set(allMarks, ranges);
    if (activeRange && HighlightType) globalThis.CSS?.highlights?.set(currentMark, new HighlightType(activeRange));
    if (find.reveal === selected && selected?.page === context.page) {
      if (activeRange) revealRange(activeRange, scroll);
      find.reveal = null;
    }
  }

  function showMatch(context) {
    const find = record(context);
    const match = find.matches[find.cursor];
    display(context);
    if (!match) return;
    find.reveal = match;
    if (match.page === context.page) paint(context);
    else moveToPage(match.page);
  }

  async function search(context, reveal, preferred = -1) {
    const find = record(context);
    cancel(find);
    const query = fold(find.query).trim();
    if (!query || !context.document || !find.open) return;
    const pdf = context.document;
    const request = new AbortController();
    const stale = () => request.signal.aborted || context !== current() || context.document !== pdf;
    find.request = request;
    find.pending = true;
    find.unavailable = false;
    display(context);
    const matches = [];
    const pageMatches = [];
    let unavailable = false;
    for (let page = 0; page < pdf.numPages; page++) {
      let native = find.pages.get(page);
      if (!native) {
        native = await pageText(pdf, page).catch(() => null);
        if (stale()) return;
        if (native) find.pages.set(page, native);
      }
      const hits = native ? occurrences(native, query, page) : [];
      if (!native || native.text.replace(/\s/g, "").length < 20) {
        if (!find.indexed && !unavailable) {
          const indexed = await loadIndexedText(context, request.signal).catch(() => null);
          if (stale()) return;
          if (!indexed) unavailable = true;
          else find.indexed = new Map(indexed.map(({ page: index, text }) => [index, searchable(text)]));
        }
        const indexed = find.indexed?.get(page);
        if (indexed) for (const hit of occurrences(indexed, query, page, true).slice(hits.length)) hits.push(hit);
      }
      pageMatches[page] = hits;
      for (const hit of hits) matches.push(hit);
    }
    if (stale()) return;
    find.request = null;
    find.pending = false;
    find.unavailable = unavailable;
    find.matches = matches;
    find.pageMatches = pageMatches;
    find.cursor = preferred >= 0 ? Math.min(preferred, matches.length - 1) : matches.findIndex((hit) => hit.page >= context.page);
    if (find.cursor === -1 && matches.length) find.cursor = 0;
    if (reveal) showMatch(context);
    else { display(context); paint(context); }
  }

  function open(context) {
    const find = record(context);
    find.open = true;
    display(context);
    input.focus({ preventScroll: true });
    input.select();
    if (find.query.trim() && (find.pending || !find.matches.length)) search(context, true);
    else paint(context);
  }

  function hide(context) {
    const find = record(context);
    find.open = false;
    find.pending = false;
    find.reveal = null;
    cancel(find);
    display(context);
    clearMarks();
    scroll.focus({ preventScroll: true });
  }

  function step(context, direction) {
    const find = record(context);
    if (!find.matches.length) {
      if (find.timer !== undefined) search(context, true);
      return;
    }
    find.cursor = (find.cursor + direction + find.matches.length) % find.matches.length;
    showMatch(context);
  }

  toggle.addEventListener("click", () => { if (current()?.document) open(current()); });
  close.addEventListener("click", () => { if (current()) hide(current()); });
  previous.addEventListener("click", () => { if (current()) step(current(), -1); });
  next.addEventListener("click", () => { if (current()) step(current(), 1); });
  input.addEventListener("input", () => {
    const context = current();
    if (!context?.document) return;
    const find = record(context);
    cancel(find);
    find.query = input.value;
    find.pending = Boolean(fold(find.query).trim());
    find.unavailable = false;
    find.matches = [];
    find.pageMatches = [];
    find.cursor = -1;
    find.reveal = null;
    clearMarks();
    display(context);
    if (find.pending) find.timer = window.setTimeout(() => search(context, true), 160);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || !current()) return;
    event.preventDefault();
    step(current(), event.shiftKey ? -1 : 1);
  });

  return {
    activate(context) {
      const find = record(context);
      display(context);
      if (context.document && find.open && find.query.trim()) search(context, false, find.cursor);
    },
    suspend(context) {
      const find = record(context);
      cancel(find);
      Object.assign(find, { pending: false, matches: [], pageMatches: [], indexed: null, layer: null, reveal: null });
      find.pages.clear();
      clearMarks();
    },
    pageLoading(context) {
      const find = record(context);
      find.layer = null;
      if (find.reveal?.page !== context.page) find.reveal = null;
      clearMarks();
    },
    pageReady(context, layer) {
      record(context).layer = { page: context.page, layer };
      paint(context);
    },
    keyboard(event) {
      const context = current();
      if (!context?.document || event.defaultPrevented || event.isComposing) return false;
      const find = record(context);
      if (event.key === "Escape" && find.open) {
        event.preventDefault();
        hide(context);
        return true;
      }
      const key = event.key.toLowerCase();
      if ((!event.ctrlKey && !event.metaKey) || event.altKey || event.repeat) return false;
      if (key === "f" && !event.shiftKey) open(context);
      else if (key === "g" && find.open && find.query.trim()) step(context, event.shiftKey ? -1 : 1);
      else return false;
      event.preventDefault();
      return true;
    },
  };
}

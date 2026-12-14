import { displayPdfLinks } from "./pdf-navigation.js";

const PAGE_GAP = 16;
const CONCURRENT_PAGES = 4;
const CANVAS_PIXEL_LIMIT = 7_000_000;

function origin(scroll, element) {
  const pane = scroll.getBoundingClientRect();
  const bounds = element.getBoundingClientRect();
  return {
    top: bounds.top - pane.top - scroll.clientTop + scroll.scrollTop,
    left: bounds.left - pane.left - scroll.clientLeft + scroll.scrollLeft,
  };
}

function paneSize(scroll) {
  const style = getComputedStyle(scroll);
  return {
    left: parseFloat(style.paddingLeft), top: parseFloat(style.paddingTop),
    width: scroll.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight),
    height: scroll.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom),
  };
}

function unitViewport(page, rotation) {
  return page.getViewport({ scale: 1, rotation: (page.rotate + rotation + 360) % 360 });
}

function layoutScale(sizes, columns, pane, mode, fallback) {
  if (mode === "fixed" || pane.width <= 0 || pane.height <= 0) return fallback;
  const width = sizes.reduce((sum, size) => sum + size.width, (columns - sizes.length) * sizes[0].width);
  const height = Math.max(...sizes.map((size) => size.height));
  const byWidth = (pane.width - PAGE_GAP * (columns - 1)) / width;
  const fit = mode === "fit-page" ? Math.min(byWidth, pane.height / height) : byWidth;
  return Math.max(.1, Math.min(2.5, Math.floor(fit * 1000) / 1000));
}

function setSheetSize(sheet, viewport, scale) {
  sheet.style.width = `${viewport.width * scale}px`;
  sheet.style.height = `${viewport.height * scale}px`;
}

function noteMarkers(sheet, viewport, annotations) {
  for (const note of annotations) {
    if (note.subtype !== "Text" || note.hasAppearance || note.rect?.length !== 4 || !note.rect.every(Number.isFinite)) continue;
    const [left, bottom] = viewport.convertToViewportPoint(note.rect[0], note.rect[1]);
    const [right, top] = viewport.convertToViewportPoint(note.rect[2], note.rect[3]);
    const marker = document.createElement("span");
    marker.className = "annotation-overlay note";
    marker.style.left = `${Math.min(left, right)}px`;
    marker.style.top = `${Math.min(bottom, top)}px`;
    if (note.color?.length === 3) marker.style.backgroundColor = `rgb(${Array.from(note.color).join(" ")})`;
    marker.setAttribute("role", "img");
    marker.setAttribute("aria-label", note.contentsObj?.str || "PDF note");
    marker.textContent = "✎";
    sheet.append(marker);
  }
}

export function createReaderLayouts({ scroll, singlePage, onPageChange, onLink, onTextReady, onError }) {
  let live = null;
  let request = 0;
  let frame = 0;

  function view(record) {
    return { page: record.index, sheet: record.sheet, viewport: record.viewport, scale: record.viewport.scale,
             pageSize: record.size, textLayer: record.paint?.readyText ?? null };
  }

  function activate(owner, record) {
    if (live !== owner || !record.viewport || owner.active === record) return;
    owner.active = record;
    onPageChange?.(view(record));
  }

  function pin(owner, record) {
    owner.pin = { record, top: scroll.scrollTop, left: scroll.scrollLeft };
    activate(owner, record);
  }

  function release(owner, record) {
    const paint = record.paint;
    if (!paint) return;
    paint.task?.cancel();
    paint.textLayer?.cancel();
    if (paint.canvas) paint.canvas.width = paint.canvas.height = 0;
    record.paint = null;
    record.sheet.replaceChildren();
    owner.painted.delete(record);
  }

  function drop() {
    const owner = live;
    live = null;
    if (!owner) return;
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    for (const record of owner.painted) release(owner, record);
    owner.host.remove();
    delete scroll.dataset.readerLayout;
  }

  function schedule() {
    if (!live || frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (live) update(live);
    });
  }

  async function measure(owner, record) {
    const row = record.row;
    if (!row.measurement) {
      row.measurement = (async () => {
        const pages = await Promise.all(row.records.map(({ index }) => owner.pdf.getPage(index + 1)));
        if (live !== owner) return [];
        const sizes = pages.map((page) => unitViewport(page, owner.rotation));
        const scale = layoutScale(sizes, owner.columns, owner.pane, owner.zoomMode, owner.scale);
        const oldHeight = row.node.offsetHeight;
        const above = origin(scroll, row.node).top + oldHeight <= scroll.scrollTop;
        row.records.forEach((item, index) => {
          const { width, height, rotation } = sizes[index];
          item.size = { width, height };
          item.viewport = pages[index].getViewport({ scale, rotation });
          setSheetSize(item.sheet, item.viewport, 1);
        });
        if (above && row.node.offsetHeight !== oldHeight) {
          const pinned = owner.pin && owner.pin.top === scroll.scrollTop;
          scroll.scrollTop += row.node.offsetHeight - oldHeight;
          if (pinned) owner.pin.top = scroll.scrollTop;
        }
        return pages;
      })();
    }
    const pages = await row.measurement;
    return pages[record.index - row.records[0].index];
  }

  function paintPage(owner, record) {
    if (record.paint) return record.paint.done;
    if (record.failed) return Promise.resolve(false);
    const paint = {};
    record.paint = paint;
    owner.painted.add(record);
    owner.inFlight++;
    const current = () => live === owner && record.paint === paint;
    paint.done = (async () => {
      const pdfPage = await measure(owner, record);
      if (!current() || !pdfPage) return false;
      const { viewport, sheet } = record;
      const canvas = paint.canvas = document.createElement("canvas");
      const output = Math.min(window.devicePixelRatio || 1, 2,
        Math.sqrt(CANVAS_PIXEL_LIMIT / (viewport.width * viewport.height)), 8192 / Math.max(viewport.width, viewport.height));
      canvas.width = Math.max(1, Math.ceil(viewport.width * output));
      canvas.height = Math.max(1, Math.ceil(viewport.height * output));
      canvas.style.width = `${viewport.width}px`;
      canvas.style.height = `${viewport.height}px`;
      sheet.style.setProperty("--scale-factor", String(viewport.scale));
      sheet.style.setProperty("--user-unit", String(viewport.userUnit || 1));
      sheet.replaceChildren(canvas);
      const transform = output === 1 ? null : [output, 0, 0, output, 0, 0];
      paint.task = pdfPage.render({ canvas, canvasContext: canvas.getContext("2d"), viewport, transform });
      if (owner.pdfjs.TextLayer) {
        const layer = document.createElement("div");
        layer.className = "textLayer";
        sheet.append(layer);
        paint.textLayer = new owner.pdfjs.TextLayer({ textContentSource: pdfPage.streamTextContent(), container: layer, viewport });
        paint.textLayer.render().then(() => {
          if (!current()) return;
          paint.readyText = paint.textLayer;
          onTextReady?.(record.index, paint.readyText);
        }).catch(() => {});
      }
      const [, annotations] = await Promise.all([paint.task.promise, pdfPage.getAnnotations({ intent: "display" }).catch(() => [])]);
      if (!current()) return false;
      displayPdfLinks(sheet, viewport, annotations, (destination) => {
        pin(owner, record);
        onLink?.(destination, record.index);
      });
      noteMarkers(sheet, viewport, annotations);
      return true;
    })().catch((error) => {
      if (!current()) return false;
      release(owner, record);
      record.failed = true;
      const detail = document.createElement("p");
      detail.className = "reader-layout-error";
      detail.textContent = `Page ${record.index + 1} could not be displayed.`;
      record.sheet.append(detail);
      onError?.(error, record.index);
      return false;
    }).finally(() => {
      owner.inFlight--;
      if (live === owner) schedule();
    });
    return paint.done;
  }

  // Search placeholder positions without scanning all pages on every scroll event.
  function rowAt(owner, offset) {
    let first = 0;
    let last = owner.rows.length - 1;
    while (first < last) {
      const middle = Math.floor((first + last) / 2);
      const { offsetTop, offsetHeight } = owner.rows[middle].node;
      if (offset >= offsetTop + offsetHeight) first = middle + 1;
      else last = middle;
    }
    return first;
  }

  function visiblePage(owner, row) {
    const pane = horizontalPane();
    const widths = row.records.map(({ sheet }) => {
      const box = sheet.getBoundingClientRect();
      return Math.max(0, Math.min(box.right, pane.right) - Math.max(box.left, pane.left));
    });
    const current = row.records.indexOf(owner.active);
    const best = Math.max(...widths);
    if (current >= 0 && widths[current] >= best * .6) return row.records[current];
    return row.records[widths.indexOf(best)];
  }

  function horizontalPane() {
    const bounds = scroll.getBoundingClientRect();
    const left = bounds.left + scroll.clientLeft;
    return { left, right: left + scroll.clientWidth };
  }

  function update(owner) {
    const top = scroll.scrollTop - origin(scroll, owner.host).top;
    const height = scroll.clientHeight;
    const first = rowAt(owner, top - height * .7);
    const last = rowAt(owner, top + height * 1.7);
    if (owner.pin && (owner.pin.top !== scroll.scrollTop || owner.pin.left !== scroll.scrollLeft)) owner.pin = null;
    const current = owner.pin?.record ?? visiblePage(owner, owner.rows[rowAt(owner, top + height * .35)]);
    activate(owner, current);
    const selection = document.getSelection();
    for (const record of owner.painted) {
      if (record === current || (record.row.index >= first && record.row.index <= last)
          || record.sheet.contains(document.activeElement)
          || (selection && !selection.isCollapsed && (record.sheet.contains(selection.anchorNode)
              || record.sheet.contains(selection.focusNode)))) continue;
      release(owner, record);
    }
    const desired = [current];
    for (let index = first; index <= last; index++) desired.push(...owner.rows[index].records);
    for (const record of desired) {
      if (owner.inFlight >= CONCURRENT_PAGES) break;
      if (!record.paint && !record.failed) paintPage(owner, record);
    }
  }

  function createOwner(options, sizes, pane, fitKey) {
    const { pdf, pdfjs, mode, rotation, zoomMode } = options;
    const host = document.createElement("div");
    host.className = "reader-layout";
    host.style.setProperty("--reader-layout-gap", `${PAGE_GAP}px`);
    const columns = mode === "two-page" && pdf.numPages > 1 ? 2 : 1;
    const scale = layoutScale(sizes, columns, pane, zoomMode, options.scale);
    const owner = { pdf, pdfjs, mode, rotation, scale, fitKey, zoomMode, columns, pane, host,
                    rows: [], records: [], painted: new Set(), inFlight: 0 };
    for (let start = 0; start < pdf.numPages; start += columns) {
      const node = document.createElement("div");
      node.className = "reader-layout-row";
      const row = { index: owner.rows.length, node, records: [] };
      for (let index = start; index < Math.min(start + columns, pdf.numPages); index++) {
        const sheet = document.createElement("div");
        sheet.className = "paper-page reader-layout-page";
        sheet.dataset.pageNumber = index + 1;
        sheet.setAttribute("role", "group");
        sheet.setAttribute("aria-label", `Page ${index + 1}`);
        setSheetSize(sheet, sizes[index - start] ?? sizes[0], scale);
        row.records.push({ index, row, sheet });
        node.append(sheet);
      }
      owner.records.push(...row.records);
      owner.rows.push(row);
      host.append(node);
    }
    host.addEventListener("pointerdown", (event) => {
      const page = event.target.closest(".reader-layout-page");
      if (page) pin(owner, owner.records[Number(page.dataset.pageNumber) - 1]);
    });
    return owner;
  }

  function alignHorizontally(sheet, fraction = 0) {
    const bounds = sheet.getBoundingClientRect();
    const pane = horizontalPane();
    const visible = Math.min(bounds.right, pane.right) - Math.max(bounds.left, pane.left);
    if (visible < Math.max(1, fraction * Math.min(bounds.width, pane.right - pane.left))) {
      scroll.scrollLeft = origin(scroll, sheet).left - paneSize(scroll).left;
    }
  }

  async function show(options) {
    const { pdf, page, mode, zoomMode, scale, rotation, arrive } = options;
    const ticket = ++request;
    let pane = paneSize(scroll);
    const fitKey = () => zoomMode === "fixed" ? `fixed:${scale}` : `${zoomMode}:${pane.width}:${pane.height}`;
    if (!live || live.pdf !== pdf || live.mode !== mode || live.rotation !== rotation || live.fitKey !== fitKey()) {
      const start = mode === "two-page" ? page - page % 2 : page;
      const indices = mode === "two-page" && start + 1 < pdf.numPages ? [start, start + 1] : [start];
      const pages = await Promise.all(indices.map((index) => pdf.getPage(index + 1)));
      if (ticket !== request) return null;
      const sizes = pages.map((item) => unitViewport(item, rotation));
      drop();
      singlePage.hidden = true;
      scroll.dataset.readerLayout = mode;
      pane = paneSize(scroll);
      live = createOwner(options, sizes, pane, fitKey());
      scroll.append(live.host);
    }
    const owner = live;
    const record = owner.records[page];
    await measure(owner, record);
    if (ticket !== request || live !== owner) return null;
    singlePage.hidden = true;
    scroll.scrollTop = origin(scroll, record.sheet).top - pane.top;
    alignHorizontally(record.sheet, .65);
    arrive?.({ scroll, sheet: record.sheet, viewport: record.viewport });
    alignHorizontally(record.sheet);
    pin(owner, record);
    const ready = paintPage(owner, record);
    schedule();
    await ready;
    if (ticket !== request || live !== owner) return null;
    schedule();
    return view(record);
  }

  function location() {
    const record = live?.active;
    if (!record?.viewport) return null;
    const offset = origin(scroll, record.sheet);
    const pane = paneSize(scroll);
    return { page: record.index, top: Math.max(0, scroll.scrollTop - offset.top + pane.top),
             left: Math.max(0, scroll.scrollLeft - offset.left + pane.left), scale: record.viewport.scale };
  }

  function restore(saved) {
    return ({ sheet, viewport }) => {
      if (!saved) return;
      const offset = origin(scroll, sheet);
      const pane = paneSize(scroll);
      const ratio = viewport.scale / saved.scale;
      scroll.scrollTop = offset.top - pane.top + saved.top * ratio;
      if (saved.left > 0) scroll.scrollLeft = offset.left - pane.left + saved.left * ratio;
    };
  }

  scroll.addEventListener("scroll", schedule, { passive: true });
  return { show, location, restore, hide: () => { request++; drop(); } };
}

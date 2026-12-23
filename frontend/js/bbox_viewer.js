// Precision PDF page viewer with normalized [0, 1] bbox overlay and ResizeObserver tracking.

import { getPageImageUrl } from "./api.js";
import { clear, el } from "./dom.js";

export class BBoxPageViewer {
  constructor(hostEl) {
    this.hostEl = hostEl;
    this.resizeObserver = null;
    this.currentBoxes = [];
    this.imgEl = null;
    this.overlayEl = null;
    this._onWindowResize = () => this.renderBoxes();
    window.addEventListener("resize", this._onWindowResize);
  }

  destroy() {
    this._disconnectObserver();
    window.removeEventListener("resize", this._onWindowResize);
  }

  _disconnectObserver() {
    if (this.resizeObserver) {
      this.resizeObserver.disconnect();
      this.resizeObserver = null;
    }
  }

  showEmpty(message) {
    this._disconnectObserver();
    this.currentBoxes = [];
    this.imgEl = null;
    this.overlayEl = null;
    clear(this.hostEl);
    this.hostEl.appendChild(
      el("div", { className: "inspector-empty" }, [
        el("p", { className: "muted-text", text: message }),
      ])
    );
  }

  showFallback(title, bodyText) {
    this._disconnectObserver();
    this.currentBoxes = [];
    this.imgEl = null;
    this.overlayEl = null;
    clear(this.hostEl);
    this.hostEl.appendChild(
      el("div", { className: "bbox-fallback-box" }, [
        el("div", { className: "section-heading", text: title }),
        el("p", { text: bodyText }),
      ])
    );
  }

  /**
   * Render a PDF page PNG and overlay normalized [0, 1] bbox rectangles.
   * @param {Object} opts
   * @param {string} opts.docId
   * @param {number} opts.pageNum
   * @param {Array<{page:number,x0:number,y0:number,x1:number,y1:number}>} opts.bboxes
   * @param {string} [opts.label]
   */
  renderPage({ docId, pageNum, bboxes = [], label = "" }) {
    this._disconnectObserver();
    clear(this.hostEl);

    const safePage = Math.max(1, Number(pageNum || 1));
    const pageBoxes = (bboxes || []).filter(
      (b) =>
        b &&
        Number(b.page) === safePage &&
        Number.isFinite(Number(b.x0)) &&
        Number.isFinite(Number(b.y0)) &&
        Number.isFinite(Number(b.x1)) &&
        Number.isFinite(Number(b.y1)) &&
        Number(b.x1) > Number(b.x0) &&
        Number(b.y1) > Number(b.y0)
    );
    this.currentBoxes = pageBoxes;

    // Collect distinct pages available across bboxes for multi-page switching
    const distinctPages = Array.from(
      new Set((bboxes || []).map((b) => Number(b.page)).filter((p) => Number.isInteger(p) && p >= 1))
    ).sort((a, b) => a - b);

    const toolbarLeft = el("span", {
      className: "muted-mono tabular-nums",
      text: `${label ? `${label} · ` : ""}第 ${safePage} 页 · ${pageBoxes.length} 处高亮框`,
    });

    const toolbarRight = el("div", { className: "row-actions" });
    if (distinctPages.length > 1) {
      for (const p of distinctPages) {
        const btn = el("button", {
          type: "button",
          className: p === safePage ? "btn btn-primary btn-xs" : "btn btn-outline btn-xs",
          text: `P${p}`,
          onClick: () => this.renderPage({ docId, pageNum: p, bboxes, label }),
        });
        toolbarRight.appendChild(btn);
      }
    }

    const toolbar = el("div", { className: "bbox-toolbar" }, [toolbarLeft, toolbarRight]);
    const overlay = el("div", { className: "bbox-overlay-layer" });
    const img = el("img", {
      className: "bbox-image",
      alt: `文档第 ${safePage} 页原页图像`,
      src: getPageImageUrl(docId, safePage),
    });

    const stage = el("div", { className: "bbox-stage" }, [img, overlay]);
    this.imgEl = img;
    this.overlayEl = overlay;

    img.addEventListener("load", () => {
      this.renderBoxes();
      if (typeof ResizeObserver !== "undefined") {
        this.resizeObserver = new ResizeObserver(() => this.renderBoxes());
        this.resizeObserver.observe(img);
      }
    });

    img.addEventListener("error", () => {
      this.showFallback(
        "无法加载 PDF 原页图像",
        "该文档可能为非 PDF 格式（Word/Excel），或原页渲染暂不可用。"
      );
    });

    this.hostEl.appendChild(toolbar);
    this.hostEl.appendChild(stage);
  }

  renderBoxes() {
    if (!this.imgEl || !this.overlayEl) return;
    const width = this.imgEl.clientWidth;
    const height = this.imgEl.clientHeight;
    clear(this.overlayEl);
    if (!width || !height || !this.currentBoxes.length) return;

    let firstBoxEl = null;
    for (const box of this.currentBoxes) {
      const x0 = Math.max(0, Math.min(1, Number(box.x0)));
      const y0 = Math.max(0, Math.min(1, Number(box.y0)));
      const x1 = Math.max(0, Math.min(1, Number(box.x1)));
      const y1 = Math.max(0, Math.min(1, Number(box.y1)));
      if (x1 <= x0 || y1 <= y0) continue;

      const rect = el("div", { className: "bbox-rect" });
      rect.style.left = `${(x0 * width).toFixed(2)}px`;
      rect.style.top = `${(y0 * height).toFixed(2)}px`;
      rect.style.width = `${((x1 - x0) * width).toFixed(2)}px`;
      rect.style.height = `${((y1 - y0) * height).toFixed(2)}px`;
      this.overlayEl.appendChild(rect);
      if (!firstBoxEl) firstBoxEl = rect;
    }

    if (firstBoxEl && typeof firstBoxEl.scrollIntoView === "function") {
      firstBoxEl.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }
}

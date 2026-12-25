import {
  deleteDocument,
  fetchHealth,
  getDocumentAudits,
  getDocumentLineage,
  getReviewDetail,
  getTrace,
  indexDocument,
  listDocuments,
  listReviews,
  listTraces,
  rejectReview,
  resolveReview,
  retryDocument,
  streamChat,
  uploadDocument,
} from "./api.js";
import { BBoxPageViewer } from "./bbox_viewer.js";
import {
  clear,
  el,
  formatBytes,
  formatMs,
  formatTime,
  showToast,
  statusBadgeClass,
} from "./dom.js";

const STAGE_LABELS = {
  planning: "规划路由",
  tool_calling: "调用工具",
  retrieving: "混合检索",
  reranking: "重排打分",
  generating: "生成回答",
  verifying: "引用核验",
};

const PRESET_QUESTIONS = [
  {
    label: "跨源：台账+占比+分部依据",
    mode: "auto",
    question:
      "查台账里 2024 年食品业和电商业的营业收入，用计算器算一下食品业营收占比，再查原文说明这两大报告分部的划分依据",
  },
  {
    label: "审计意见与机构溯源",
    mode: "auto",
    question: "南方黑芝麻 2024 年年报的审计机构和审计意见类型是什么？",
  },
  {
    label: "分部营收表格核对",
    mode: "auto",
    question: "2024 年食品业和电商业的营业收入分别是多少？",
  },
  {
    label: "库外拒答（Python GIL）",
    mode: "auto",
    question: "Python 中 asyncio 的事件循环和 GIL 有什么关系？",
  },
  {
    label: "库内陷阱拒答（广东省）",
    mode: "auto",
    question: "南方黑芝麻 2024 年在广东省的营业收入具体是多少？",
  },
];

const state = {
  activeView: "chat",
  chatMode: "auto",
  isStreaming: false,
  abortController: null,
  documents: [],
  reviews: [],
  selectedReviewId: null,
  traces: [],
  activeTraceId: null,
  latestCitations: [],
  activeCiteKey: null,
  pollTimer: null,
  pendingDeleteDocId: null,
};

let chatBBoxViewer = null;
let reviewBBoxViewer = null;

// ==================== Initialization ====================
document.addEventListener("DOMContentLoaded", () => {
  chatBBoxViewer = new BBoxPageViewer(document.getElementById("chat-bbox-host"));
  reviewBBoxViewer = new BBoxPageViewer(document.getElementById("review-bbox-host"));

  bindNavigation();
  bindChatControls();
  bindReviewControls();
  bindDocumentControls();
  renderPresets();

  void bootstrapData();
});

async function bootstrapData() {
  await Promise.all([checkHealth(), refreshDocuments(), refreshReviews(), refreshTraceHistory()]);
}

async function checkHealth() {
  const pill = document.getElementById("health-indicator");
  const label = pill.querySelector(".health-label");
  try {
    const res = await fetchHealth();
    pill.classList.remove("is-err");
    pill.classList.add("is-ok");
    label.textContent = res && res.status === "ok" ? "服务正常" : "在线";
  } catch {
    pill.classList.remove("is-ok");
    pill.classList.add("is-err");
    label.textContent = "连接异常";
  }
}

// ==================== Topbar & Inspector Navigation ====================
function bindNavigation() {
  for (const btn of document.querySelectorAll(".nav-tab")) {
    btn.addEventListener("click", () => {
      switchView(btn.dataset.view);
    });
  }

  for (const tab of document.querySelectorAll(".inspector-tab")) {
    tab.addEventListener("click", () => {
      switchInspectorTab(tab.dataset.inspectorTab);
    });
  }

  document.getElementById("btn-open-traces").addEventListener("click", () => {
    switchView("chat");
    switchInspectorTab("trace");
    void refreshTraceHistory();
  });
}

function switchView(viewName) {
  state.activeView = viewName;
  for (const btn of document.querySelectorAll(".nav-tab")) {
    const active = btn.dataset.view === viewName;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  for (const pane of document.querySelectorAll(".view-pane")) {
    pane.classList.toggle("is-active", pane.id === `view-${viewName}`);
  }
  if (viewName === "review") {
    void refreshReviews();
  } else if (viewName === "documents") {
    void refreshDocuments();
  }
}

function switchInspectorTab(tabName) {
  for (const btn of document.querySelectorAll(".inspector-tab")) {
    const active = btn.dataset.inspectorTab === tabName;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }
  document.getElementById("inspector-source").classList.toggle("is-active", tabName === "source");
  document.getElementById("inspector-trace").classList.toggle("is-active", tabName === "trace");
}

// ==================== Chat & SSE Streaming ====================
function renderPresets() {
  const host = document.getElementById("preset-list");
  clear(host);
  for (const preset of PRESET_QUESTIONS) {
    const btn = el(
      "button",
      {
        type: "button",
        className: "preset-chip",
        title: preset.question,
        onClick: () => {
          setChatMode(preset.mode);
          const input = document.getElementById("chat-input");
          input.value = preset.question;
          void handleSendChat(preset.question);
        },
      },
      [
        el("span", { className: "preset-mode-tag", text: preset.mode.toUpperCase() }),
        el("span", { text: preset.label }),
      ]
    );
    host.appendChild(btn);
  }
}

function setChatMode(mode) {
  state.chatMode = mode === "rag" || mode === "agent" ? mode : "auto";
  for (const btn of document.querySelectorAll(".mode-btn")) {
    const active = btn.dataset.mode === state.chatMode;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-checked", String(active));
  }
}

function bindChatControls() {
  for (const btn of document.querySelectorAll(".mode-btn")) {
    btn.addEventListener("click", () => setChatMode(btn.dataset.mode));
  }

  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-input");
  form.addEventListener("submit", (evt) => {
    evt.preventDefault();
    const q = input.value.trim();
    if (!q) return;
    void handleSendChat(q);
  });

  input.addEventListener("keydown", (evt) => {
    if (evt.key === "Enter" && !evt.shiftKey) {
      evt.preventDefault();
      const q = input.value.trim();
      if (q && !state.isStreaming) {
        void handleSendChat(q);
      }
    }
  });

  document.getElementById("btn-stop-stream").addEventListener("click", () => {
    if (state.abortController) {
      state.abortController.abort();
    }
  });

  document.getElementById("btn-clear-chat").addEventListener("click", () => {
    if (state.isStreaming && state.abortController) {
      state.abortController.abort();
    }
    const container = document.getElementById("chat-messages");
    clear(container);
    container.appendChild(
      el("div", { className: "empty-state", id: "chat-empty-state" }, [
        el("h2", { className: "empty-title", text: "会话已清空" }),
        el("p", {
          className: "empty-desc",
          text: "点击上方预置示例问题，或输入新问题开始跨源问答。",
        }),
      ])
    );
    state.latestCitations = [];
    state.activeCiteKey = null;
    document.getElementById("citation-selector-bar").hidden = true;
    document.getElementById("citation-meta-card").hidden = true;
    chatBBoxViewer.showEmpty("点击回答中已核验的 [C#] 角标，在此加载来源 PDF 原页与 bbox 高亮框。");
  });

  document.getElementById("trace-history-select").addEventListener("change", (evt) => {
    const traceId = evt.target.value;
    if (traceId) {
      void loadAndRenderTrace(traceId);
    }
  });

  document.getElementById("btn-refresh-traces").addEventListener("click", () => {
    void refreshTraceHistory();
  });
}

function createAssistantTurnUI(container) {
  const stageBar = el("div", { className: "stage-bar" });
  const toolWrap = el("div", { className: "tool-calls-wrap", hidden: true });
  const refusalSlot = el("div", { hidden: true });
  const answerEl = el("div", { className: "answer-body" });
  const sqlSlot = el("div", { hidden: true });
  const footerEl = el("div", { className: "msg-footer", hidden: true });

  const card = el("div", { className: "msg-assistant" }, [
    stageBar,
    toolWrap,
    refusalSlot,
    answerEl,
    sqlSlot,
    footerEl,
  ]);
  const row = el("div", { className: "msg-row" }, [card]);
  container.appendChild(row);
  container.scrollTop = container.scrollHeight;

  return {
    row,
    card,
    stageBar,
    toolWrap,
    refusalSlot,
    answerEl,
    sqlSlot,
    footerEl,
    stages: [],
    rawText: "",
    citationsMap: new Map(),
    citationsList: [],
    sqlResults: [],
    traceInfo: null,
  };
}

function renderStageBar(turn, activeStage, completedAll = false) {
  clear(turn.stageBar);
  for (let i = 0; i < turn.stages.length; i += 1) {
    const st = turn.stages[i];
    const isLast = i === turn.stages.length - 1;
    const cls =
      completedAll || !isLast
        ? "stage-pill is-done"
        : st === activeStage
          ? "stage-pill is-active"
          : "stage-pill";
    turn.stageBar.appendChild(
      el("span", {
        className: cls,
        text: STAGE_LABELS[st] || st,
      })
    );
  }
}

function appendToolCallCard(turn, toolEv) {
  turn.toolWrap.hidden = false;
  const statusCls = statusBadgeClass(toolEv.status);
  const body = el("div", { className: "tool-card-body", hidden: true });

  if (toolEv.sql_preview) {
    body.appendChild(el("div", { className: "muted-text", text: "SQL 预览：" }));
    body.appendChild(el("pre", { text: toolEv.sql_preview }));
  } else {
    body.appendChild(el("div", { text: toolEv.summary || "工具执行完成" }));
  }

  const badges = [
    el("span", { className: statusCls, text: toolEv.status || "OK" }),
    el("span", { className: "muted-mono tabular-nums", text: formatMs(toolEv.latency_ms) }),
  ];
  if (toolEv.blocked_by_guard) {
    badges.unshift(el("span", { className: "status-badge is-err", text: "护栏拦截" }));
  } else if (toolEv.row_count !== null && toolEv.row_count !== undefined) {
    badges.unshift(
      el("span", {
        className: "muted-mono tabular-nums",
        text: toolEv.tool_name === "doc_search" ? `${toolEv.row_count} 片段` : `${toolEv.row_count} 行`,
      })
    );
  }

  const header = el(
    "div",
    {
      className: "tool-card-header",
      onClick: () => {
        body.hidden = !body.hidden;
      },
    },
    [
      el("div", { className: "tool-card-left" }, [
        el("span", { className: "muted-mono", text: `#${toolEv.step || 1}` }),
        el("span", { className: "tool-name", text: toolEv.tool_name || "tool" }),
        el("span", { className: "tool-summary", text: toolEv.summary || "" }),
      ]),
      el("div", { className: "tool-card-right" }, badges),
    ]
  );

  turn.toolWrap.appendChild(el("div", { className: "tool-card" }, [header, body]));
}

/**
 * Safely render markdown-like text with interactive [C#] citation buttons.
 * Zero innerHTML: every text segment and inline element is built via DOM nodes.
 */
function renderAnswerWithCitations(turn, finalized) {
  clear(turn.answerEl);
  const text = turn.rawText || "";
  if (!text) return;

  const lines = text.split(/\r?\n/);
  let currentList = null;

  const flushList = () => {
    if (currentList) {
      turn.answerEl.appendChild(currentList);
      currentList = null;
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushList();
      continue;
    }
    if (/^-{3,}$/.test(trimmed)) {
      flushList();
      continue;
    }
    const headingMatch = trimmed.match(/^#{1,4}\s*(.+)$/);
    if (headingMatch) {
      flushList();
      const h = el("div", { className: "answer-heading" });
      appendInlineSegments(h, headingMatch[1], turn, finalized);
      turn.answerEl.appendChild(h);
      continue;
    }
    const bulletMatch = trimmed.match(/^(?:[-*]|\d+\.)\s+(.+)$/);
    if (bulletMatch) {
      if (!currentList) {
        currentList = el("ul", { className: "answer-list" });
      }
      const li = el("li");
      appendInlineSegments(li, bulletMatch[1], turn, finalized);
      currentList.appendChild(li);
      continue;
    }
    flushList();
    const p = el("p");
    appendInlineSegments(p, trimmed, turn, finalized);
    turn.answerEl.appendChild(p);
  }
  flushList();
}

function appendInlineSegments(parent, lineText, turn, finalized, allowBold = true) {
  // Split out citations [C1] / [C1, C2], inline `code`, and **bold** safely without swallowing [C#]
  const tokenRe = allowBold
    ? /(\[\s*C\d+(?:\s*[,，]\s*C\d+)*\s*\]|`[^`]+`|\*\*[^*]+\*\*)/gi
    : /(\[\s*C\d+(?:\s*[,，]\s*C\d+)*\s*\]|`[^`]+`)/gi;
  let lastIndex = 0;
  let match = tokenRe.exec(lineText);

  while (match !== null) {
    if (match.index > lastIndex) {
      parent.appendChild(document.createTextNode(lineText.slice(lastIndex, match.index)));
    }
    const tok = match[0];
    if (tok.startsWith("[")) {
      const keys = [];
      const keyRe = /C(\d+)/gi;
      let km = keyRe.exec(tok);
      while (km !== null) {
        keys.push(`C${Number(km[1])}`);
        km = keyRe.exec(tok);
      }
      for (const citeKey of keys) {
        parent.appendChild(buildCitationChip(citeKey, turn, finalized));
      }
    } else if (tok.startsWith("`") && tok.endsWith("`")) {
      parent.appendChild(el("code", { className: "inline-code", text: tok.slice(1, -1) }));
    } else if (allowBold && tok.startsWith("**") && tok.endsWith("**")) {
      const strong = el("strong");
      appendInlineSegments(strong, tok.slice(2, -2), turn, finalized, false);
      parent.appendChild(strong);
    } else {
      parent.appendChild(document.createTextNode(tok));
    }
    lastIndex = tokenRe.lastIndex;
    match = tokenRe.exec(lineText);
  }

  if (lastIndex < lineText.length) {
    parent.appendChild(document.createTextNode(lineText.slice(lastIndex)));
  }
}

function buildCitationChip(citeKey, turn, finalized) {
  const item = turn.citationsMap.get(citeKey);
  if (!finalized) {
    return el("span", { className: "cite-btn is-pending", text: `[${citeKey}]` });
  }
  if (item && item.verified) {
    return el("button", {
      type: "button",
      className:
        state.activeCiteKey === citeKey ? "cite-btn is-verified is-selected" : "cite-btn is-verified",
      text: `[${citeKey}]`,
      title: `已核验（P${item.page_num || "?"}，点击查看原页定位）`,
      onClick: () => inspectCitation(item, turn.citationsList),
    });
  }
  const reason = (item && item.drop_reason) || "未通过流尾确定性核验";
  return el("button", {
    type: "button",
    className: "cite-btn is-dropped",
    text: `[${citeKey}]`,
    title: `未通过核验：${reason}`,
    onClick: () => {
      if (item) {
        inspectCitation(item, turn.citationsList);
      } else {
        showToast(`引用 [${citeKey}] 未在核验证据池中`, "err");
      }
    },
  });
}

function renderSqlSnapshots(turn) {
  clear(turn.sqlSlot);
  if (!turn.sqlResults || !turn.sqlResults.length) {
    turn.sqlSlot.hidden = true;
    return;
  }
  turn.sqlSlot.hidden = false;

  for (let i = 0; i < turn.sqlResults.length; i += 1) {
    const snap = turn.sqlResults[i];
    const details = el("details", { className: "disclosure", open: i === 0 });
    details.appendChild(
      el("summary", {}, [
        el("span", {
          text: `SQL 查询快照 #${i + 1}${snap.intent ? ` · ${snap.intent}` : ""}`,
        }),
        el("span", {
          className: "muted-mono tabular-nums",
          text: `${snap.row_count} 行${snap.truncated ? " (已钳位)" : ""}`,
        }),
      ])
    );

    const body = el("div", { className: "disclosure-body" });
    body.appendChild(el("code", { className: "sql-preview-code", text: snap.sql || "" }));

    if (snap.columns && snap.columns.length && snap.rows && snap.rows.length) {
      const table = el("table", { className: "mini-table" });
      const theadRow = el("tr");
      for (const col of snap.columns) {
        theadRow.appendChild(el("th", { text: col }));
      }
      table.appendChild(el("thead", {}, [theadRow]));

      const tbody = el("tbody");
      for (const row of snap.rows) {
        const tr = el("tr");
        for (const col of snap.columns) {
          const val = row[col];
          tr.appendChild(el("td", { text: val === null || val === undefined ? "NULL" : String(val) }));
        }
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      body.appendChild(el("div", { className: "mini-table-wrap" }, [table]));
    } else {
      body.appendChild(el("div", { className: "muted-text", text: "查询返回 0 行记录。" }));
    }

    details.appendChild(body);
    turn.sqlSlot.appendChild(details);
  }
}

function renderTurnFooter(turn, citationsPayload, tracePayload) {
  clear(turn.footerEl);
  turn.footerEl.hidden = false;

  const routeType = (tracePayload && tracePayload.route_type) || "RAG_ONLY";
  const left = el("div", { className: "msg-metrics" }, [
    el("span", { className: statusBadgeClass(routeType), text: routeType }),
    el("span", { text: `耗时 ${formatMs(tracePayload && tracePayload.latency_ms)}` }),
    el("span", { text: `TTFT ${formatMs(tracePayload && tracePayload.ttft_ms)}` }),
  ]);

  const usage = tracePayload && tracePayload.token_usage;
  if (usage && usage.total_tokens !== undefined) {
    left.appendChild(el("span", { text: `Tokens ${usage.total_tokens}` }));
  }
  if (citationsPayload) {
    left.appendChild(
      el("span", {
        text: `引用 ${citationsPayload.verified_count || 0}通/${citationsPayload.dropped_count || 0}拦`,
      })
    );
  }
  const routerDecision = tracePayload && tracePayload.router_decision;
  if (routerDecision && routerDecision.path) {
    left.appendChild(
      el("span", {
        className: "status-badge",
        title: routerDecision.reason || "",
        text: routerDecision.path === "slow" ? "路由:慢路径 Agent" : "路由:快路径 RAG",
      })
    );
  }
  if (tracePayload && tracePayload.fuse_triggered) {
    left.appendChild(
      el("span", {
        className: "status-badge is-warn",
        text: `熔断:${tracePayload.fuse_triggered}`,
      })
    );
  }

  const right = el("div", { className: "row-actions" });
  if (tracePayload && tracePayload.trace_id) {
    right.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-outline btn-xs",
        text: `Trace ${String(tracePayload.trace_id).slice(0, 8)}`,
        onClick: () => {
          switchInspectorTab("trace");
          void loadAndRenderTrace(tracePayload.trace_id);
        },
      })
    );
  }

  turn.footerEl.appendChild(left);
  turn.footerEl.appendChild(right);
}

async function handleSendChat(question) {
  if (state.isStreaming) return;

  const empty = document.getElementById("chat-empty-state");
  if (empty) empty.remove();

  const container = document.getElementById("chat-messages");
  const docFilterVal = document.getElementById("chat-doc-filter").value;
  const catFilterVal = document.getElementById("chat-cat-filter").value;

  const userRow = el("div", { className: "msg-row" }, [
    el("div", { className: "msg-user", text: question }),
    el("div", {
      className: "msg-user-meta",
      text: `mode=${state.chatMode}${catFilterVal ? ` · category=${catFilterVal}` : ""}`,
    }),
  ]);
  container.appendChild(userRow);

  const turn = createAssistantTurnUI(container);
  const input = document.getElementById("chat-input");
  const sendBtn = document.getElementById("btn-send-chat");
  const stopBtn = document.getElementById("btn-stop-stream");
  const hint = document.getElementById("chat-stream-hint");

  input.value = "";
  state.isStreaming = true;
  state.abortController = new AbortController();
  sendBtn.disabled = true;
  stopBtn.hidden = false;
  hint.textContent = "流式处理中……";

  const payload = {
    question,
    mode: state.chatMode,
    doc_ids: docFilterVal ? [docFilterVal] : null,
    doc_category: catFilterVal || null,
  };

  let citationsEv = null;
  let traceEv = null;

  try {
    const streamMeta = await streamChat(payload, {
      signal: state.abortController.signal,
      onEvent: (eventName, data) => {
        if (eventName === "stage") {
          const st = data && data.stage;
          if (st && turn.stages[turn.stages.length - 1] !== st) {
            turn.stages.push(st);
          }
          renderStageBar(turn, st, false);
          hint.textContent = `阶段：${STAGE_LABELS[st] || st}`;
        } else if (eventName === "tool_call") {
          appendToolCallCard(turn, data);
        } else if (eventName === "delta") {
          turn.rawText += (data && data.content) || "";
          renderAnswerWithCitations(turn, false);
        } else if (eventName === "citations") {
          citationsEv = data;
          turn.citationsList = Array.isArray(data.citations) ? data.citations : [];
          turn.citationsMap = new Map(turn.citationsList.map((c) => [c.cite_key, c]));
          if (Array.isArray(data.sql_results) && data.sql_results.length) {
            turn.sqlResults = data.sql_results;
            renderSqlSnapshots(turn);
          }
          if (data.is_refused) {
            turn.refusalSlot.hidden = false;
            clear(turn.refusalSlot);
            const layerLabel =
              data.refusal_layer === "LAYER1_RERANK_GATE"
                ? "Layer 1 · Rerank 阈值短路拒答（生成 LLM 调用 0 次）"
                : "Layer 2 · 证据不足拒答（[UNANSWERABLE]）";
            turn.refusalSlot.appendChild(
              el("div", { className: "refusal-banner" }, [
                el("span", { className: "status-badge is-warn", text: data.refusal_layer || "REFUSED" }),
                el("span", { text: layerLabel }),
              ])
            );
          }
          renderAnswerWithCitations(turn, true);
          state.latestCitations = turn.citationsList;
          const firstVerified = turn.citationsList.find((c) => c.verified);
          if (firstVerified) {
            inspectCitation(firstVerified, turn.citationsList, { autoSwitch: false });
          } else if (turn.citationsList.length) {
            renderCitationSelectorBar(turn.citationsList);
          }
        } else if (eventName === "trace") {
          traceEv = data;
          turn.traceInfo = data;
          if (Array.isArray(data.sql_results) && data.sql_results.length && !turn.sqlResults.length) {
            turn.sqlResults = data.sql_results;
            renderSqlSnapshots(turn);
          }
          renderStageBar(turn, null, true);
          renderTurnFooter(turn, citationsEv, traceEv);
          const badge = document.getElementById("trace-tab-badge");
          badge.hidden = false;
          badge.textContent = data.route_type || "TRACE";
          if (data.trace_id) {
            state.activeTraceId = data.trace_id;
            void refreshTraceHistory(data.trace_id);
          }
        } else if (eventName === "error") {
          const msg = (data && data.message) || "流式问答发生错误";
          turn.refusalSlot.hidden = false;
          clear(turn.refusalSlot);
          turn.refusalSlot.appendChild(
            el("div", { className: "alert-box is-err", text: `错误：${msg}` })
          );
          showToast(msg, "err");
        }
        container.scrollTop = container.scrollHeight;
      },
    });
    if (streamMeta && streamMeta.receivedError) {
      hint.textContent = "异常";
    } else if (!streamMeta || !streamMeta.receivedDone) {
      const eofMsg = "连接中断：流式响应在完成前意外断开（未收到 done 事件），内容可能不完整，请重试。";
      hint.textContent = "连接中断";
      turn.refusalSlot.hidden = false;
      clear(turn.refusalSlot);
      turn.refusalSlot.appendChild(el("div", { className: "alert-box is-err", text: eofMsg }));
      showToast("流式连接意外中断，请重试", "err");
    } else {
      hint.textContent = "完成";
    }
  } catch (err) {
    if (err && err.name === "AbortError") {
      hint.textContent = "已中断";
      showToast("已中断当前流式请求");
    } else {
      const msg = (err && err.message) || "请求失败";
      hint.textContent = "异常";
      turn.refusalSlot.hidden = false;
      clear(turn.refusalSlot);
      turn.refusalSlot.appendChild(el("div", { className: "alert-box is-err", text: msg }));
      showToast(msg, "err");
    }
  } finally {
    state.isStreaming = false;
    state.abortController = null;
    sendBtn.disabled = false;
    stopBtn.hidden = true;
  }
}

// ==================== Source Citation Inspector ====================
function renderCitationSelectorBar(citations) {
  const bar = document.getElementById("citation-selector-bar");
  clear(bar);
  if (!citations || !citations.length) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  bar.appendChild(el("span", { className: "subbar-label", text: "本轮引用" }));
  for (const item of citations) {
    const isSel = state.activeCiteKey === item.cite_key;
    const cls = item.verified
      ? isSel
        ? "cite-btn is-verified is-selected"
        : "cite-btn is-verified"
      : "cite-btn is-dropped";
    bar.appendChild(
      el("button", {
        type: "button",
        className: cls,
        text: `[${item.cite_key}]${item.page_num ? ` P${item.page_num}` : ""}`,
        onClick: () => inspectCitation(item, citations),
      })
    );
  }
}

function inspectCitation(item, allCitations = [], { autoSwitch = true } = {}) {
  state.activeCiteKey = item.cite_key;
  if (autoSwitch) {
    switchInspectorTab("source");
  }
  renderCitationSelectorBar(allCitations.length ? allCitations : [item]);

  const metaCard = document.getElementById("citation-meta-card");
  metaCard.hidden = false;
  clear(metaCard);

  const badge = item.verified
    ? el("span", { className: "status-badge is-ok", text: "核验通过" })
    : el("span", { className: "status-badge is-err", text: "已拦截" });

  metaCard.appendChild(
    el("div", { className: "citation-meta-row" }, [
      el("strong", {
        text: `[${item.cite_key}] ${item.file_name || "未知来源文档"}`,
      }),
      badge,
    ])
  );

  const scoreText =
    item.fuzzy_score !== null && item.fuzzy_score !== undefined
      ? Number(item.fuzzy_score).toFixed(3)
      : "—";
  metaCard.appendChild(
    el("div", { className: "citation-meta-row muted-mono tabular-nums" }, [
      el("span", { text: `章节：${item.section_title || "正文"}` }),
      el("span", { text: `P${item.page_num || "—"} · fuzzy=${scoreText}` }),
    ])
  );

  if (!item.verified && item.drop_reason) {
    metaCard.appendChild(
      el("div", { className: "alert-box is-err", text: `拦截原因：${item.drop_reason}` })
    );
  }

  if (item.quote) {
    metaCard.appendChild(el("div", { className: "citation-quote-preview", text: item.quote }));
  }

  const hasBbox = Array.isArray(item.bbox) && item.bbox.length > 0;
  if (item.doc_id && hasBbox) {
    const targetPage = Number(item.bbox[0].page || item.page_num || 1);
    chatBBoxViewer.renderPage({
      docId: item.doc_id,
      pageNum: targetPage,
      bboxes: item.bbox,
      label: `[${item.cite_key}]`,
    });
  } else if (item.doc_id && item.page_num && item.section_title !== "结构化台账摘要") {
    chatBBoxViewer.renderPage({
      docId: item.doc_id,
      pageNum: item.page_num,
      bboxes: [],
      label: `[${item.cite_key}]`,
    });
  } else {
    chatBBoxViewer.showFallback(
      `[${item.cite_key}] 无固定页面坐标（${item.section_title || "摘要/流式文档"}）`,
      item.quote || "该引用来自结构化台账摘要或无版面坐标文档（Word/Excel）。"
    );
  }
}

// ==================== Full-Chain Trace Debugger ====================
async function refreshTraceHistory(selectTraceId = null) {
  const sel = document.getElementById("trace-history-select");
  try {
    const res = await listTraces({ limit: 30 });
    state.traces = res.items || [];
    clear(sel);
    if (!state.traces.length) {
      sel.appendChild(el("option", { value: "", text: "暂无 Trace 记录" }));
      return;
    }
    for (const item of state.traces) {
      const label = `[${item.route_type}] ${item.question.slice(0, 26)} (${formatMs(item.latency_ms)})`;
      sel.appendChild(el("option", { value: item.trace_id, text: label }));
    }
    const target = selectTraceId || state.activeTraceId || state.traces[0].trace_id;
    sel.value = target;
    await loadAndRenderTrace(target);
  } catch (err) {
    showToast(`加载 Trace 列表失败：${err.message}`, "err");
  }
}

async function loadAndRenderTrace(traceId) {
  const host = document.getElementById("trace-detail-container");
  clear(host);
  host.appendChild(el("div", { className: "muted-text", text: "加载 Trace 详情中……" }));
  try {
    const trace = await getTrace(traceId);
    state.activeTraceId = trace.trace_id;
    const sel = document.getElementById("trace-history-select");
    if (sel.value !== trace.trace_id) {
      sel.value = trace.trace_id;
    }
    renderTraceDetail(host, trace);
  } catch (err) {
    clear(host);
    host.appendChild(el("div", { className: "alert-box is-err", text: err.message }));
  }
}

function renderTraceDetail(host, trace) {
  clear(host);
  const usage = trace.token_usage || {};
  const sqlDbg = trace.sql_debug || {};
  const retDbg = trace.retrieval_debug || {};
  const citDbg = trace.citation_debug || {};

  // Header & question
  host.appendChild(
    el("div", { className: "kv-card" }, [
      el("div", { className: "citation-meta-row" }, [
        el("span", { className: statusBadgeClass(trace.route_type), text: trace.route_type }),
        el("span", { className: "muted-mono tabular-nums", text: formatTime(trace.created_at) }),
      ]),
      el("div", {
        className: "muted-mono",
        text: `trace_id: ${trace.trace_id}`,
        style: "margin-top:4px;overflow-wrap:anywhere;",
      }),
      el("p", { text: trace.question, style: "margin-top:5px;font-weight:500;" }),
    ])
  );

  // KPI Grid
  const kpi = el("div", { className: "kpi-grid" }, [
    kpiCard("端到端耗时", formatMs(trace.latency_ms)),
    kpiCard(
      "Tokens (in/out)",
      `${usage.prompt_tokens || 0} / ${usage.completion_tokens || 0} (${usage.total_tokens || 0})`
    ),
    kpiCard(
      "最高 Rerank 分",
      retDbg.top_rerank_score !== null && retDbg.top_rerank_score !== undefined
        ? Number(retDbg.top_rerank_score).toFixed(4)
        : "—"
    ),
    kpiCard(
      "Agent 步数 / 熔断",
      sqlDbg.steps_used !== undefined
        ? `${sqlDbg.steps_used} 步 · ${sqlDbg.fuse_triggered || "无熔断"}`
        : "RAG 模式"
    ),
  ]);
  host.appendChild(kpi);

  // 1. Retrieval & Rerank Debug Disclosure
  const retDetails = el("details", { className: "disclosure", open: true });
  retDetails.appendChild(
    el("summary", {}, [
      el("span", { text: "检索与重排明细 (retrieval_debug)" }),
      el("span", {
        className: "muted-mono tabular-nums",
        text:
          retDbg.doc_search_calls !== undefined
            ? `${retDbg.doc_search_calls} 次检索`
            : `D:${retDbg.dense_hits || 0} B:${retDbg.bm25_hits || 0}`,
      }),
    ])
  );
  const retBody = el("div", { className: "disclosure-body" });
  const candidates = collectTraceCandidates(retDbg);
  if (candidates.length) {
    const tbl = el("table", { className: "mini-table" });
    tbl.appendChild(
      el("thead", {}, [
        el("tr", {}, [
          el("th", { text: "块" }),
          el("th", { text: "页" }),
          el("th", { text: "Dense" }),
          el("th", { text: "BM25" }),
          el("th", { text: "RRF" }),
          el("th", { text: "Rerank" }),
        ]),
      ])
    );
    const tbody = el("tbody");
    for (const c of candidates) {
      tbody.appendChild(
        el("tr", {}, [
          el("td", { text: `${c.cite_key || "—"} (${c.chunk_type || ""})` }),
          el("td", { text: `P${c.page_num || "—"}` }),
          el("td", { text: fmtOptNum(c.dense_score, 3) }),
          el("td", { text: fmtOptNum(c.bm25_score, 2) }),
          el("td", { text: fmtOptNum(c.rrf_score, 4) }),
          el("td", { text: fmtOptNum(c.rerank_score, 4) }),
        ])
      );
    }
    tbl.appendChild(tbody);
    retBody.appendChild(el("div", { className: "mini-table-wrap" }, [tbl]));
  } else {
    retBody.appendChild(
      el("div", {
        className: "muted-text",
        text: retDbg.refusal_reason ? `检索短路原因：${retDbg.refusal_reason}` : "本次无文档检索候选。",
      })
    );
  }
  retDetails.appendChild(retBody);
  host.appendChild(retDetails);

  // 2. SQL Attempts & Calc Results Disclosure
  const attempts = Array.isArray(sqlDbg.sql_attempts) ? sqlDbg.sql_attempts : [];
  const calcs = Array.isArray(sqlDbg.calc_results) ? sqlDbg.calc_results : [];
  const sqlDetails = el("details", {
    className: "disclosure",
    open: attempts.length > 0 || calcs.length > 0,
  });
  sqlDetails.appendChild(
    el("summary", {}, [
      el("span", { text: "SQL 执行与自修复轨迹 (sql_debug)" }),
      el("span", {
        className: "muted-mono tabular-nums",
        text: `${attempts.length} 次 SQL · ${calcs.length} 次计算`,
      }),
    ])
  );
  const sqlBody = el("div", { className: "disclosure-body" });
  if (attempts.length) {
    for (const att of attempts) {
      const box = el("div", { className: "kv-card", style: "margin-bottom:6px;" }, [
        el("div", { className: "citation-meta-row" }, [
          el("span", {
            className: "muted-mono",
            text: `Attempt #${att.attempt} · ${att.row_count || 0} 行 · ${formatMs(att.latency_ms)}`,
          }),
          el("span", {
            className: statusBadgeClass(att.blocked_by_guard ? "BLOCKED" : att.status),
            text: att.blocked_by_guard ? "AST 护栏拦截" : att.status,
          }),
        ]),
        el("code", {
          className: "sql-preview-code",
          style: "margin-top:5px;margin-bottom:0;",
          text: att.rewritten_sql || att.raw_sql || "",
        }),
      ]);
      if (att.error) {
        box.appendChild(
          el("div", {
            className: "doc-err-note",
            style: "max-width:none;white-space:normal;margin-top:4px;",
            text: `报错：${att.error}`,
          })
        );
      }
      sqlBody.appendChild(box);
    }
  }
  if (calcs.length) {
    for (const c of calcs) {
      sqlBody.appendChild(
        el("div", { className: "kv-card", style: "margin-bottom:6px;" }, [
          el("div", { className: "muted-mono", text: `safe_calc: ${c.expression}` }),
          el("div", {
            className: "kv-card-value",
            text: c.ok
              ? `= ${c.result}${c.formatted_percent ? ` (${c.formatted_percent})` : ""}`
              : `拦截：${c.error}`,
          }),
        ])
      );
    }
  }
  if (!attempts.length && !calcs.length) {
    sqlBody.appendChild(el("div", { className: "muted-text", text: "本次问答未触发 SQL 或计算器工具。" }));
  }
  sqlDetails.appendChild(sqlBody);
  host.appendChild(sqlDetails);

  // 3. Citation Verification Disclosure
  const citList = Array.isArray(citDbg.citations) ? citDbg.citations : [];
  const citDetails = el("details", { className: "disclosure", open: citList.length > 0 });
  citDetails.appendChild(
    el("summary", {}, [
      el("span", { text: "引用核验明细 (citation_debug)" }),
      el("span", {
        className: "muted-mono tabular-nums",
        text: `${citDbg.verified_count || 0}通 / ${citDbg.dropped_count || 0}拦`,
      }),
    ])
  );
  const citBody = el("div", { className: "disclosure-body" });
  if (citDbg.sentence_total_count !== undefined) {
    citBody.appendChild(
      el("div", {
        className: "muted-mono",
        style: "margin-bottom:6px;",
        text: `句级原始核验：${citDbg.sentence_verified_count || 0} 通 / ${citDbg.sentence_dropped_count || 0} 拦`,
      })
    );
  }
  if (citList.length) {
    const tbl = el("table", { className: "mini-table" });
    tbl.appendChild(
      el("thead", {}, [
        el("tr", {}, [
          el("th", { text: "角标" }),
          el("th", { text: "页码" }),
          el("th", { text: "Fuzzy" }),
          el("th", { text: "状态 / 原因" }),
        ]),
      ])
    );
    const tbody = el("tbody");
    for (const c of citList) {
      tbody.appendChild(
        el("tr", {}, [
          el("td", { text: c.cite_key }),
          el("td", { text: c.page_num ? `P${c.page_num}` : "—" }),
          el("td", { text: fmtOptNum(c.fuzzy_score, 3) }),
          el("td", { text: c.verified ? "PASS" : c.drop_reason || "DROPPED" }),
        ])
      );
    }
    tbl.appendChild(tbody);
    citBody.appendChild(el("div", { className: "mini-table-wrap" }, [tbl]));
  } else {
    citBody.appendChild(
      el("div", {
        className: "muted-text",
        text: citDbg.is_refused
          ? `拒答层级：${citDbg.refusal_layer || "REFUSED"}`
          : "无引用角标核验项。",
      })
    );
  }
  citDetails.appendChild(citBody);
  host.appendChild(citDetails);
}

function collectTraceCandidates(retDbg) {
  if (Array.isArray(retDbg.candidates) && retDbg.candidates.length) {
    return retDbg.candidates;
  }
  if (Array.isArray(retDbg.searches)) {
    const merged = [];
    for (const s of retDbg.searches) {
      if (Array.isArray(s.candidates)) {
        merged.push(...s.candidates);
      }
    }
    return merged;
  }
  return [];
}

function kpiCard(label, value) {
  return el("div", { className: "kpi-card" }, [
    el("div", { className: "kpi-label", text: label }),
    el("div", { className: "kpi-value tabular-nums", text: value }),
  ]);
}

function fmtOptNum(val, digits) {
  if (val === null || val === undefined) return "—";
  const n = Number(val);
  return Number.isFinite(n) ? n.toFixed(digits) : "—";
}

// ==================== View 2: Human-in-the-Loop Review Workbench ====================
function bindReviewControls() {
  document.getElementById("review-status-filter").addEventListener("change", () => {
    void refreshReviews();
  });
  document.getElementById("review-tier-filter").addEventListener("change", () => {
    void refreshReviews();
  });
  document.getElementById("btn-refresh-reviews").addEventListener("click", () => {
    void refreshReviews();
  });
}

async function refreshReviews() {
  const statusVal = document.getElementById("review-status-filter").value;
  const tierVal = document.getElementById("review-tier-filter").value;
  try {
    const [filtered, openAll] = await Promise.all([
      listReviews({ status: statusVal, triggerTier: tierVal, limit: 100 }),
      listReviews({ status: "OPEN", limit: 1 }),
    ]);

    const openBadge = document.getElementById("nav-review-badge");
    const openCount = Number(openAll.total || 0);
    openBadge.textContent = String(openCount);
    openBadge.hidden = openCount === 0;
    openBadge.classList.toggle("has-alert", openCount > 0);

    state.reviews = filtered.items || [];
    renderReviewQueueList();

    if (state.reviews.length) {
      const stillExists = state.reviews.some((r) => r.id === state.selectedReviewId);
      const nextId = stillExists ? state.selectedReviewId : state.reviews[0].id;
      await selectReviewItem(nextId);
    } else {
      state.selectedReviewId = null;
      document.getElementById("review-source-meta").textContent = "无匹配复核项";
      document.getElementById("review-quote-box").hidden = true;
      document.getElementById("review-sync-badge").hidden = true;
      reviewBBoxViewer.showEmpty("当前筛选条件下没有待处理复核记录。");
      const detailBody = document.getElementById("review-detail-body");
      clear(detailBody);
      detailBody.appendChild(
        el("div", { className: "inspector-empty" }, [
          el("p", { className: "muted-text", text: "可切换状态筛选查看已修正或已作废的历史复核项。" }),
        ])
      );
    }
  } catch (err) {
    showToast(`加载复核队列失败：${err.message}`, "err");
  }
}

function renderReviewQueueList() {
  const host = document.getElementById("review-queue-list");
  clear(host);
  if (!state.reviews.length) {
    host.appendChild(
      el("div", { className: "inspector-empty" }, [
        el("p", { className: "muted-text", text: "队列为空" }),
      ])
    );
    return;
  }

  for (const item of state.reviews) {
    const tierShort =
      item.trigger_tier === "TIER1_RULE"
        ? "T1"
        : item.trigger_tier === "TIER2_GROUNDING"
          ? "T2"
          : "T3";
    const card = el(
      "button",
      {
        type: "button",
        className:
          item.id === state.selectedReviewId ? "review-item-card is-selected" : "review-item-card",
        onClick: () => void selectReviewItem(item.id),
      },
      [
        el("div", { className: "review-item-top" }, [
          el("span", { className: "review-field-name", text: item.field_name }),
          el("span", { className: statusBadgeClass(item.trigger_tier), text: tierShort }),
        ]),
        el("div", {
          className: "review-item-val",
          text: `原值: ${item.raw_value || "—"} → ${item.extracted_value || "NULL"}`,
        }),
        el("div", { className: "review-item-top" }, [
          el("span", { className: "muted-mono", text: item.target_table }),
          el("span", { className: statusBadgeClass(item.status), text: item.status }),
        ]),
      ]
    );
    host.appendChild(card);
  }
}

async function selectReviewItem(reviewId) {
  state.selectedReviewId = reviewId;
  renderReviewQueueList();

  const body = document.getElementById("review-detail-body");
  clear(body);
  body.appendChild(el("div", { className: "muted-text", text: "加载复核详情与血缘……" }));

  try {
    const detail = await getReviewDetail(reviewId);
    const rev = detail.review;
    let audits = [];
    try {
      const aRes = await getDocumentAudits(rev.doc_id);
      audits = (aRes.items || []).filter((a) => a.review_id === rev.id);
    } catch {
      audits = [];
    }
    renderReviewSplitPanes(detail, audits);
  } catch (err) {
    clear(body);
    body.appendChild(el("div", { className: "alert-box is-err", text: err.message }));
  }
}

function renderReviewSplitPanes(detail, matchingAudits) {
  const rev = detail.review;
  const sourceMeta = document.getElementById("review-source-meta");
  const quoteBox = document.getElementById("review-quote-box");
  const syncBadge = document.getElementById("review-sync-badge");

  // Left Pane: PDF page + evidence_bbox
  const bboxes = Array.isArray(rev.evidence_bbox) ? rev.evidence_bbox : [];
  if (bboxes.length) {
    const pageNum = Number(bboxes[0].page || 1);
    sourceMeta.textContent = `doc ${String(rev.doc_id).slice(0, 8)} · P${pageNum} · ${bboxes.length} 框`;
    reviewBBoxViewer.renderPage({
      docId: rev.doc_id,
      pageNum,
      bboxes,
      label: rev.field_name,
    });
  } else {
    sourceMeta.textContent = `doc ${String(rev.doc_id).slice(0, 8)} · P1 (无 bbox)`;
    reviewBBoxViewer.renderPage({
      docId: rev.doc_id,
      pageNum: 1,
      bboxes: [],
      label: rev.field_name,
    });
  }

  if (rev.evidence_quote) {
    quoteBox.hidden = false;
    clear(quoteBox);
    quoteBox.appendChild(el("div", { className: "section-heading", text: "原文证据摘录 (evidence_quote)" }));
    quoteBox.appendChild(el("p", { className: "muted-text", text: rev.evidence_quote }));
  } else {
    quoteBox.hidden = true;
  }

  // Sync badge from audit_logs
  if (matchingAudits.length) {
    const synced = matchingAudits.every((a) => a.vector_synced);
    syncBadge.hidden = false;
    syncBadge.className = synced ? "status-badge is-ok" : "status-badge is-warn";
    syncBadge.textContent = synced ? "向量已热同步" : "待向量热同步";
  } else {
    syncBadge.hidden = true;
  }

  // Right Pane: Alert + Compare + Form + Ledger + Lineage
  const body = document.getElementById("review-detail-body");
  clear(body);

  const alertCls = rev.trigger_tier === "TIER1_RULE" ? "alert-box is-err" : "alert-box";
  body.appendChild(
    el("div", { className: alertCls }, [
      el("div", { className: "citation-meta-row" }, [
        el("strong", { text: `${rev.trigger_tier} · ${rev.field_name}` }),
        el("span", {
          className: "muted-mono tabular-nums",
          text: `fuzzy=${fmtOptNum(rev.fuzzy_score, 3)} · ocr=${fmtOptNum(rev.ocr_score, 3)}`,
        }),
      ]),
      el("div", { text: rev.trigger_reason }),
    ])
  );

  body.appendChild(
    el("div", { className: "compare-grid" }, [
      el("div", { className: "kv-card" }, [
        el("div", { className: "kv-card-label", text: "原文提取值 (raw_value)" }),
        el("div", { className: "kv-card-value", text: rev.raw_value || "NULL" }),
      ]),
      el("div", { className: "kv-card" }, [
        el("div", { className: "kv-card-label", text: "清洗标准化值 (extracted_value)" }),
        el("div", { className: "kv-card-value", text: rev.extracted_value || "NULL" }),
      ]),
    ])
  );

  // Action Form (for OPEN items) or Resolution Summary
  if (rev.status === "OPEN") {
    const valInput = el("input", {
      type: "text",
      className: "input-sm mono",
      value: rev.extracted_value || rev.raw_value || "",
      placeholder: "输入合规标准值（提交后将重跑 YAML 清洗与规则校验）",
    });
    const noteInput = el("input", {
      type: "text",
      className: "input-sm",
      placeholder: "复核备注（可选）",
    });
    const opInput = el("input", {
      type: "text",
      className: "input-sm",
      value: "reviewer_ops",
      placeholder: "复核人标识",
    });
    const formErrorSlot = el("div", { hidden: true });

    const btnResolve = el("button", {
      type: "submit",
      className: "btn btn-primary btn-sm",
      text: "确认修正并回写 (Resolve)",
    });
    const btnReject = el("button", {
      type: "button",
      className: "btn btn-danger-outline btn-sm",
      text: "作废此项 (Reject)",
      onClick: async () => {
        formErrorSlot.hidden = true;
        btnResolve.disabled = true;
        btnReject.disabled = true;
        try {
          const actionRes = await rejectReview(rev.id, {
            reviewerNote: noteInput.value.trim(),
            operator: opInput.value.trim() || "reviewer_ops",
          });
          showToast(
            `已作废 · 文档状态 ${actionRes.document_status} · 剩余待审 ${actionRes.remaining_open_reviews}`,
            "ok"
          );
          await Promise.all([refreshReviews(), refreshDocuments()]);
        } catch (err) {
          clear(formErrorSlot);
          formErrorSlot.hidden = false;
          formErrorSlot.appendChild(
            el("div", { className: "alert-box is-err", text: `提交失败（${err.status || ""}）：${err.message}` })
          );
        } finally {
          btnResolve.disabled = false;
          btnReject.disabled = false;
        }
      },
    });

    const form = el(
      "form",
      {
        className: "review-form",
        onSubmit: async (evt) => {
          evt.preventDefault();
          formErrorSlot.hidden = true;
          const resolvedValue = valInput.value.trim();
          if (!resolvedValue) {
            clear(formErrorSlot);
            formErrorSlot.hidden = false;
            formErrorSlot.appendChild(
              el("div", { className: "alert-box is-err", text: "修正值不能为空" })
            );
            return;
          }
          btnResolve.disabled = true;
          btnReject.disabled = true;
          try {
            const actionRes = await resolveReview(rev.id, {
              resolvedValue,
              reviewerNote: noteInput.value.trim(),
              operator: opInput.value.trim() || "reviewer_ops",
            });
            const syncMsg = actionRes.audit_log && actionRes.audit_log.vector_synced
              ? "向量已热同步"
              : "已落审计日志";
            showToast(
              `修正成功 · 文档状态 ${actionRes.document_status} · ${syncMsg}`,
              "ok"
            );
            await Promise.all([refreshReviews(), refreshDocuments()]);
          } catch (err) {
            clear(formErrorSlot);
            formErrorSlot.hidden = false;
            formErrorSlot.appendChild(
              el("div", {
                className: "alert-box is-err",
                text: `校验未通过（HTTP ${err.status || "?"}）：${err.message}`,
              })
            );
          } finally {
            btnResolve.disabled = false;
            btnReject.disabled = false;
          }
        },
      },
      [
        el("div", { className: "form-field" }, [
          el("label", { className: "form-label", text: "人工确认 / 修正值 (resolved_value)" }),
          valInput,
        ]),
        el("div", { className: "form-row-2" }, [
          el("div", { className: "form-field" }, [
            el("label", { className: "form-label", text: "复核备注" }),
            noteInput,
          ]),
          el("div", { className: "form-field" }, [
            el("label", { className: "form-label", text: "复核人 (operator)" }),
            opInput,
          ]),
        ]),
        formErrorSlot,
        el("div", { className: "form-actions" }, [btnResolve, btnReject]),
      ]
    );
    body.appendChild(form);
  } else {
    body.appendChild(
      el("div", { className: "alert-box is-ok" }, [
        el("strong", { text: `处理状态：${rev.status}` }),
        el("div", {
          text: `最终值：${rev.resolved_value || "—"} · 备注：${rev.reviewer_note || "无"} · 时间：${formatTime(rev.resolved_at)}`,
        }),
      ])
    );
  }

  // Ledger Snapshot
  if (detail.ledger_snapshot && Object.keys(detail.ledger_snapshot).length) {
    const snapSection = el("div");
    snapSection.appendChild(
      el("div", { className: "section-heading", text: `当前台账快照 (${rev.target_table})` })
    );
    const tbl = el("table", { className: "mini-table" });
    const tbody = el("tbody");
    for (const [k, v] of Object.entries(detail.ledger_snapshot)) {
      if (k === "field_evidence" || k === "id" || k === "source_doc_id") continue;
      tbody.appendChild(
        el("tr", {}, [
          el("th", { text: k, style: "width:34%;" }),
          el("td", { text: v === null || v === undefined ? "NULL" : String(v) }),
        ])
      );
    }
    tbl.appendChild(tbody);
    snapSection.appendChild(el("div", { className: "mini-table-wrap" }, [tbl]));
    body.appendChild(snapSection);
  }

  // Field Cleaning Lineage
  const lineageSection = el("div");
  lineageSection.appendChild(
    el("div", {
      className: "section-heading",
      text: `字段清洗血缘 (${(detail.lineage_logs || []).length} 条)`,
    })
  );
  if (detail.lineage_logs && detail.lineage_logs.length) {
    lineageSection.appendChild(buildLineageTable(detail.lineage_logs));
  } else {
    lineageSection.appendChild(el("div", { className: "muted-text", text: "暂无关联清洗血缘记录。" }));
  }
  body.appendChild(lineageSection);
}

function buildLineageTable(logs) {
  const tbl = el("table", { className: "mini-table" });
  tbl.appendChild(
    el("thead", {}, [
      el("tr", {}, [
        el("th", { text: "字段" }),
        el("th", { text: "Raw → Cleaned" }),
        el("th", { text: "规则管道" }),
        el("th", { text: "状态" }),
      ]),
    ])
  );
  const tbody = el("tbody");
  for (const log of logs) {
    const rulesCell = el("td");
    for (const r of log.applied_rules || []) {
      rulesCell.appendChild(el("span", { className: "rule-chip", text: r }));
    }
    if (log.error_reason) {
      rulesCell.appendChild(
        el("div", {
          className: "doc-err-note",
          style: "max-width:none;white-space:normal;",
          text: log.error_reason,
        })
      );
    }
    tbody.appendChild(
      el("tr", {}, [
        el("td", { className: "mono", text: log.field_name }),
        el("td", { text: `${log.raw_value || "NULL"} → ${log.cleaned_value || "NULL"}` }),
        rulesCell,
        el("td", {}, [el("span", { className: statusBadgeClass(log.status), text: log.status })]),
      ])
    );
  }
  tbl.appendChild(tbody);
  return el("div", { className: "mini-table-wrap" }, [tbl]);
}

// ==================== View 3: Document Library ====================
function bindDocumentControls() {
  const fileInput = document.getElementById("upload-file-input");
  const fileLabel = document.getElementById("upload-file-label");
  fileInput.addEventListener("change", () => {
    const f = fileInput.files && fileInput.files[0];
    fileLabel.textContent = f ? `${f.name} (${formatBytes(f.size)})` : "选择 PDF / DOCX / XLSX 文件";
  });

  document.getElementById("upload-form").addEventListener("submit", async (evt) => {
    evt.preventDefault();
    const f = fileInput.files && fileInput.files[0];
    if (!f) {
      showToast("请先选择要上传的 PDF / Word / Excel 文件", "err");
      return;
    }
    const cat = document.getElementById("upload-category-select").value;
    const submitBtn = document.getElementById("btn-upload-submit");
    submitBtn.disabled = true;
    try {
      const res = await uploadDocument(f, cat);
      if (res.deduplicated) {
        showToast(`SHA-256 命中去重：复用已有文档（状态 ${res.status}）`, "ok");
      } else {
        showToast(`上传成功：${res.file_name} 已进入异步处理队列`, "ok");
      }
      fileInput.value = "";
      fileLabel.textContent = "选择 PDF / DOCX / XLSX 文件";
      await refreshDocuments();
    } catch (err) {
      showToast(`上传失败（HTTP ${err.status || "?"}）：${err.message}`, "err");
    } finally {
      submitBtn.disabled = false;
    }
  });

  document.getElementById("docs-status-filter").addEventListener("change", () => {
    void refreshDocuments();
  });
  document.getElementById("docs-category-filter").addEventListener("change", () => {
    void refreshDocuments();
  });
  document.getElementById("btn-refresh-docs").addEventListener("click", () => {
    void refreshDocuments();
  });
}

async function refreshDocuments() {
  const statusVal = document.getElementById("docs-status-filter").value;
  const catVal = document.getElementById("docs-category-filter").value;
  try {
    const [filtered, allRes] = await Promise.all([
      listDocuments({ status: statusVal, docCategory: catVal, limit: 100 }),
      listDocuments({ limit: 100 }),
    ]);

    state.documents = filtered.items || [];
    const allDocs = allRes.items || [];
    document.getElementById("nav-doc-badge").textContent = String(allRes.total || 0);

    populateChatDocFilter(allDocs);
    renderDocumentsTable();
    scheduleAutoPoll(allDocs);
  } catch (err) {
    showToast(`加载文档列表失败：${err.message}`, "err");
  }
}

function populateChatDocFilter(allDocs) {
  const sel = document.getElementById("chat-doc-filter");
  const prev = sel.value;
  clear(sel);
  sel.appendChild(el("option", { value: "", text: "全部已索引文档" }));
  for (const doc of allDocs) {
    if (doc.status === "INDEXED") {
      sel.appendChild(el("option", { value: doc.id, text: doc.file_name }));
    }
  }
  sel.value = prev;
}

function scheduleAutoPoll(allDocs) {
  if (state.pollTimer) {
    window.clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  const activeStatuses = new Set(["PENDING", "PARSING", "PARSED", "EXTRACTING", "INDEXING"]);
  if (allDocs.some((d) => activeStatuses.has(d.status))) {
    state.pollTimer = window.setTimeout(() => {
      void refreshDocuments();
      void refreshReviews();
    }, 2500);
  }
}

function renderDocumentsTable() {
  const tbody = document.getElementById("docs-table-body");
  clear(tbody);
  if (!state.documents.length) {
    tbody.appendChild(
      el("tr", {}, [
        el("td", { colspan: "8", className: "table-empty", text: "当前无匹配文档记录" }),
      ])
    );
    return;
  }

  for (const doc of state.documents) {
    const nameCell = el("td", {}, [
      el("div", { className: "doc-name-cell", title: doc.file_name, text: doc.file_name }),
    ]);
    if (doc.error_message) {
      nameCell.appendChild(
        el("div", { className: "doc-err-note", title: doc.error_message, text: doc.error_message })
      );
    }

    const actions = el("div", { className: "row-actions" });

    if (doc.status === "FAILED") {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "btn btn-outline btn-xs",
          text: "重试",
          onClick: async () => {
            try {
              await retryDocument(doc.id);
              showToast(`已触发重试：${doc.file_name}`, "ok");
              await refreshDocuments();
            } catch (err) {
              showToast(`重试失败：${err.message}`, "err");
            }
          },
        })
      );
    }

    if (doc.status === "EXTRACTED" || doc.status === "INDEXED") {
      actions.appendChild(
        el("button", {
          type: "button",
          className: "btn btn-outline btn-xs",
          text: doc.status === "INDEXED" ? "重建索引" : "建索引",
          onClick: async (evt) => {
            const btn = evt.currentTarget;
            btn.disabled = true;
            try {
              const res = await indexDocument(doc.id);
              showToast(`索引完成：${res.indexed_chunks} 个切片已写入`, "ok");
              await refreshDocuments();
            } catch (err) {
              showToast(`建索引失败：${err.message}`, "err");
            } finally {
              btn.disabled = false;
            }
          },
        })
      );
    }

    actions.appendChild(
      el("button", {
        type: "button",
        className: "btn btn-ghost btn-xs",
        text: "血缘/审计",
        onClick: () => void openDocumentDrawer(doc),
      })
    );

    const isConfirming = state.pendingDeleteDocId === doc.id;
    actions.appendChild(
      el("button", {
        type: "button",
        className: isConfirming ? "btn btn-danger-outline btn-xs" : "btn btn-ghost btn-xs",
        text: isConfirming ? "确认删除?" : "删除",
        onClick: async () => {
          if (state.pendingDeleteDocId !== doc.id) {
            state.pendingDeleteDocId = doc.id;
            renderDocumentsTable();
            window.setTimeout(() => {
              if (state.pendingDeleteDocId === doc.id) {
                state.pendingDeleteDocId = null;
                renderDocumentsTable();
              }
            }, 4000);
            return;
          }
          state.pendingDeleteDocId = null;
          try {
            await deleteDocument(doc.id);
            showToast(`已原子删除文档及索引：${doc.file_name}`, "ok");
            await Promise.all([refreshDocuments(), refreshReviews()]);
          } catch (err) {
            showToast(`删除失败：${err.message}`, "err");
          }
        },
      })
    );

    tbody.appendChild(
      el("tr", {}, [
        nameCell,
        el("td", {}, [el("span", { className: "status-badge", text: doc.doc_category })]),
        el("td", {}, [el("span", { className: statusBadgeClass(doc.status), text: doc.status })]),
        el("td", { className: "num-col", text: String(doc.page_count) }),
        el("td", { className: "num-col", text: String(doc.chunk_count) }),
        el("td", { className: "num-col", text: formatBytes(doc.file_size_bytes) }),
        el("td", { className: "muted-mono", text: formatTime(doc.updated_at) }),
        el("td", { className: "actions-col" }, [actions]),
      ])
    );
  }
}

async function openDocumentDrawer(doc) {
  document.getElementById("docs-drawer-title").textContent = doc.file_name;
  document.getElementById("docs-drawer-sub").textContent = `${doc.status} · ${doc.page_count} 页`;
  const host = document.getElementById("docs-drawer-body");
  clear(host);
  host.appendChild(el("div", { className: "muted-text", text: "加载清洗血缘与审计轨迹……" }));

  try {
    const [linRes, audRes] = await Promise.all([
      getDocumentLineage(doc.id),
      getDocumentAudits(doc.id),
    ]);
    clear(host);

    const linSection = el("div");
    linSection.appendChild(
      el("div", { className: "section-heading", text: `字段清洗血缘 (${linRes.total || 0})` })
    );
    if (linRes.items && linRes.items.length) {
      linSection.appendChild(buildLineageTable(linRes.items));
    } else {
      linSection.appendChild(el("div", { className: "muted-text", text: "该文档暂无结构化清洗血缘。" }));
    }
    host.appendChild(linSection);

    const audSection = el("div");
    audSection.appendChild(
      el("div", { className: "section-heading", text: `人工复核审计记录 (${audRes.total || 0})` })
    );
    if (audRes.items && audRes.items.length) {
      const tbl = el("table", { className: "mini-table" });
      tbl.appendChild(
        el("thead", {}, [
          el("tr", {}, [
            el("th", { text: "字段" }),
            el("th", { text: "变更" }),
            el("th", { text: "复核人" }),
            el("th", { text: "热同步" }),
          ]),
        ])
      );
      const tbody = el("tbody");
      for (const a of audRes.items) {
        tbody.appendChild(
          el("tr", {}, [
            el("td", { className: "mono", text: a.field_name }),
            el("td", { text: `${a.before_value || "NULL"} → ${a.after_value || "NULL"}` }),
            el("td", { text: a.operator }),
            el("td", {}, [
              el("span", {
                className: a.vector_synced ? "status-badge is-ok" : "status-badge is-warn",
                text: a.vector_synced ? "TRUE" : "FALSE",
              }),
            ]),
          ])
        );
      }
      tbl.appendChild(tbody);
      audSection.appendChild(el("div", { className: "mini-table-wrap" }, [tbl]));
    } else {
      audSection.appendChild(el("div", { className: "muted-text", text: "暂无人工复核审计记录。" }));
    }
    host.appendChild(audSection);
  } catch (err) {
    clear(host);
    host.appendChild(el("div", { className: "alert-box is-err", text: err.message }));
  }
}

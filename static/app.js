(() => {
  "use strict";

  const HISTORY_KEY = "fts5_conversations_v1";
  const HISTORY_OPEN_KEY = "fts5_history_open";
  const MAX_CONVS = 40;
  const $ = (id) => document.getElementById(id);

  const state = {
    theme: localStorage.getItem("fts5_theme") || "dark",
    profiles: [],
    selectedProfile: localStorage.getItem("fts5_profile") || "support",
    threadId: localStorage.getItem("fts5_thread_id") || newId(),
    authRequired: false,
    accessCode: localStorage.getItem("fts5_access_code") || "",
    adminAuthRequired: false,
    webUploadEnabled: true,
    maxUploadMb: 25,
    adminCode: sessionStorage.getItem("fts5_admin_code") || "",
    adminUnlocked: false,
    llmStatus: { status: "checking", model: "", provider: "", latencyMs: null, detail: "Проверка подключения к LLM..." },
    llmChecking: false,
    historyOpen: window.innerWidth >= 1024 ? localStorage.getItem(HISTORY_OPEN_KEY) !== "false" : false,
    inspectorOpen: window.innerWidth >= 1280,
    conversations: [],
    confirmClearHistory: false,
    clearTimer: null,
    isStreaming: false,
    streamingStatusText: "Маршрутизация запроса...",
    abortController: null,
    messages: [],
    liveTrace: [],
    inspectedMsgId: null,
    loadedDocIds: [],
    lastMetrics: { stepCount: 0, latencyMs: 0, tokens: 0, fromCache: false },
    docCache: {},
    activeDoc: null,
    adminPromise: null,
  };

  function newId() {
    return crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1048576).toFixed(1)} MB`;
  }

  function formatRelativeTime(ts) {
    if (!ts) return "";
    const min = Math.floor((Date.now() - ts) / 60000);
    if (min < 1) return "Только что";
    if (min < 60) return `${min} мин`;
    const d = new Date(ts);
    const now = new Date();
    if (d.toDateString() === now.toDateString()) {
      return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
    }
    const yest = new Date(now);
    yest.setDate(now.getDate() - 1);
    return d.toDateString() === yest.toDateString()
      ? "Вчера"
      : d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
  }

  function getCachedDoc(docId) {
    return state.docCache[`${state.selectedProfile}:${docId}`] || null;
  }

  function formatInlineAnswer(text) {
    let safe = escapeHtml(text || "");
    safe = safe.replace(/`([^`\n]+)`/g, (_m, c) => `<code class="sh-inline-code">${c}</code>`);
    safe = safe.replace(/\*\*([^*\n]+)\*\*/g, (_m, b) => `<strong>${b}</strong>`);
    safe = safe.replace(/\[#(\d+)\]/g, (_m, id) => {
      const cached = getCachedDoc(id);
      const t = cached ? ` title="${escapeHtml(cached.title)}"` : "";
      return `<button type="button" class="sh-citation" data-doc-id="${id}"${t}>#${id}</button>`;
    });
    return safe;
  }

  function renderAnswer(text) {
    const norm = String(text || "").replace(/\r\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    if (!norm) return "";
    const blocks = [];
    let listType = null;
    let listItems = [];
    let para = [];

    const flushPara = () => {
      if (!para.length) return;
      blocks.push(`<p>${para.map(formatInlineAnswer).join("<br>")}</p>`);
      para = [];
    };
    const flushList = () => {
      if (!listType || !listItems.length) return;
      blocks.push(`<${listType}>${listItems.map((i) => `<li>${formatInlineAnswer(i)}</li>`).join("")}</${listType}>`);
      listType = null;
      listItems = [];
    };

    for (const raw of norm.split("\n")) {
      const line = raw.trim();
      if (!line) {
        flushPara();
        flushList();
        continue;
      }
      const ul = line.match(/^[-•*]\s+(.+)$/);
      const ol = line.match(/^\d+[.)]\s+(.+)$/);
      if (ul) {
        flushPara();
        if (listType && listType !== "ul") flushList();
        listType = "ul";
        listItems.push(ul[1]);
      } else if (ol) {
        flushPara();
        if (listType && listType !== "ol") flushList();
        listType = "ol";
        listItems.push(ol[1]);
      } else {
        flushList();
        para.push(line);
      }
    }
    flushPara();
    flushList();
    return blocks.join("");
  }

  function traceToolName(ev) {
    if (!ev) return "step";
    if (ev.event === "search") return ev.data?.use_catalog ? "list_catalog" : "search_fts5";
    if (ev.event === "read_docs") return "get_documents";
    if (ev.event === "done") return "verify_answer";
    if (ev.event === "error") return "error";
    return ev.node || "langgraph";
  }

  function renderTraceItems(trace) {
    return (trace || []).map((ev) => {
      const tool = escapeHtml(traceToolName(ev));
      const detail = escapeHtml(ev.detail || "");
      const ids = Array.isArray(ev.data?.doc_ids) ? ev.data.doc_ids : [];
      const chips = ids.map((id) => `<button type="button" class="sh-citation" data-doc-id="${id}">#${id}</button>`).join("");
      return `<div class="trace-step"><span class="trace-tool">${tool}</span><span class="grow">${detail} ${chips}</span></div>`;
    }).join("");
  }

  function loadConversations() {
    try {
      const parsed = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
      state.conversations = Array.isArray(parsed)
        ? parsed.filter((c) => c && typeof c.id === "string" && Array.isArray(c.messages) && c.messages.length > 0)
            .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
            .slice(0, MAX_CONVS)
        : [];
    } catch {
      state.conversations = [];
    }
  }

  function saveConversations() {
    let list = [...state.conversations].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)).slice(0, MAX_CONVS);
    while (list.length > 0) {
      try {
        localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
        state.conversations = list;
        return;
      } catch {
        if (list.length === 1) return;
        list = list.slice(0, -1);
      }
    }
    localStorage.removeItem(HISTORY_KEY);
    state.conversations = [];
  }

  function deriveTitle(msgs) {
    const first = (msgs || []).find((m) => m && m.role === "user" && m.text?.trim());
    if (!first) return "Без названия";
    const clean = first.text.trim().replace(/\s+/g, " ");
    return clean.length > 56 ? `${clean.slice(0, 56)}…` : clean;
  }

  function persistCurrentThread() {
    if (!state.messages.length) return;
    const snap = state.messages.map((m) => ({ ...m, copied: false }));
    const entry = {
      id: state.threadId,
      title: deriveTitle(snap),
      profile: state.selectedProfile,
      updatedAt: Date.now(),
      messages: snap,
      loadedDocIds: [...state.loadedDocIds],
      lastMetrics: { ...state.lastMetrics },
    };
    state.conversations = [entry, ...state.conversations.filter((c) => c.id !== state.threadId)];
    saveConversations();
    renderHistory();
  }

  function applySnapshot(conv) {
    state.threadId = conv.id;
    localStorage.setItem("fts5_thread_id", state.threadId);
    if (conv.profile) {
      state.selectedProfile = conv.profile;
      localStorage.setItem("fts5_profile", state.selectedProfile);
    }
    state.messages = (conv.messages || []).map((m) => ({ ...m, copied: false }));
    state.loadedDocIds = Array.isArray(conv.loadedDocIds) ? [...conv.loadedDocIds] : [];
    state.lastMetrics = conv.lastMetrics ? { ...conv.lastMetrics } : { stepCount: 0, latencyMs: 0, tokens: 0, fromCache: false };
    const lastA = [...state.messages].reverse().find((m) => m.role === "assistant" && m.trace?.length);
    state.liveTrace = lastA ? [...lastA.trace] : [];
    state.inspectedMsgId = lastA ? lastA.id : null;
    const cits = state.messages.flatMap((m) => (Array.isArray(m.citations) ? m.citations : []));
    if (cits.length) prefetchCitations([...new Set(cits)]);
    renderAll();
    scrollToBottom(false);
  }

  function resetThreadView() {
    stopStreaming();
    state.threadId = newId();
    localStorage.setItem("fts5_thread_id", state.threadId);
    state.messages = [];
    state.liveTrace = [];
    state.inspectedMsgId = null;
    state.loadedDocIds = [];
    state.lastMetrics = { stepCount: 0, latencyMs: 0, tokens: 0, fromCache: false };
    renderAll();
  }

  function updateDrawers() {
    const hs = $("historySidebar");
    const is = $("inspectorSidebar");
    const bd = $("drawerBackdrop");
    hs.classList.toggle("is-closed", !state.historyOpen);
    is.classList.toggle("is-closed", !state.inspectorOpen);
    const overlay = (window.innerWidth < 1024 && state.historyOpen) || (window.innerWidth < 1280 && state.inspectorOpen);
    bd.hidden = !overlay;
  }

  function renderHeaderAndComposer() {
    const st = state.llmStatus;
    const dot = $("llmDot");
    dot.className = `dot ${st.status === "active" ? "dot-ok" : st.status === "checking" || st.status === "unconfigured" ? "dot-warn" : "dot-err"}`;
    let label = "Недоступна";
    if (state.llmChecking && st.status === "checking") label = "Проверка...";
    else if (st.status === "active") label = st.latencyMs !== null ? `Активна · ${Math.round(st.latencyMs)} ms` : "Активна";
    else if (st.status === "unconfigured") label = "Нет ключа";
    else if (st.status === "auth_error") label = "Ошибка ключа";
    $("llmLabel").textContent = label;
    $("btnLlmStatus").title = `${st.model || "LLM"} (${st.provider || "API"}): ${st.detail || ""}`;

    $("loadedDocsBadge").textContent = String(state.loadedDocIds.length);
    $("contextPill").textContent = `В контексте: ${state.loadedDocIds.length} док.`;
    $("btnAuth").hidden = !state.authRequired;
    $("btnTheme").textContent = state.theme === "dark" ? "☀️" : "🌙";

    const showKb = state.webUploadEnabled;
    $("btnOpenKb").hidden = !showKb;
    $("btnQuickKb").hidden = !showKb;
    $("kbStatusDot").className = `dot ${!state.adminAuthRequired || state.adminUnlocked ? "dot-ok" : "dot-warn"}`;

    const sel = $("profileSelect");
    const profs = state.profiles.length ? state.profiles : [{ id: state.selectedProfile, title: state.selectedProfile, doc_count: 0 }];
    sel.innerHTML = profs.map((p) => {
      const n = p.doc_count ? ` (${p.doc_count})` : "";
      return `<option value="${escapeHtml(p.id)}">${escapeHtml((p.title || p.id) + n)}</option>`;
    }).join("");
    sel.value = state.selectedProfile;

    const userTurns = state.messages.filter((m) => m.role === "user").length;
    const topicBar = $("topicBar");
    topicBar.hidden = state.messages.length === 0;
    topicBar.classList.toggle("is-long", userTurns >= 3);
    $("topicSummary").textContent = userTurns >= 3
      ? `В треде ${userTurns} вопросов · Если сменили тему, начните новый диалог`
      : `Текущая тема · ${userTurns} вопр. · В кэше ${state.loadedDocIds.length} док.`;

    $("btnSend").hidden = state.isStreaming;
    $("btnStopComposer").hidden = !state.isStreaming;
    $("btnSend").disabled = state.isStreaming || !$("promptInput").value.trim();
  }

  function renderHistory() {
    const list = $("historyList");
    $("btnClearHistory").hidden = state.conversations.length === 0;
    $("btnClearHistory").textContent = state.confirmClearHistory ? "Подтвердить очистку" : "Очистить историю";

    if (!state.conversations.length) {
      list.innerHTML = `<div class="sh-text-muted" style="padding:1rem 0.5rem;font-size:0.76rem;text-align:center;">История пуста.<br>Диалоги сохраняются локально в браузере.</div>`;
      return;
    }

    list.innerHTML = state.conversations.map((c) => {
      const active = c.id === state.threadId ? " is-active" : "";
      return `<div class="hist-item${active}" data-conv-id="${escapeHtml(c.id)}">
        <div class="grow" style="min-width:0;">
          <div class="hist-title truncate">${escapeHtml(c.title || "Диалог")}</div>
          <div class="hist-meta">${escapeHtml(c.profile || "")} · ${escapeHtml(formatRelativeTime(c.updatedAt))}</div>
        </div>
        <button type="button" class="sh-btn sh-btn-ghost sh-btn-icon hist-del" data-del-conv="${escapeHtml(c.id)}" title="Удалить диалог" aria-label="Удалить">✕</button>
      </div>`;
    }).join("");
  }

  function statusBadgeHtml(msg) {
    if (msg.status === "ANSWER") return `<span class="sh-badge sh-badge-success">Ответ подтверждён</span>`;
    if (msg.status === "NOT_FOUND") return `<span class="sh-badge sh-badge-warning">Не найдено в БЗ</span>`;
    if (msg.status === "ABORTED") return `<span class="sh-badge">Остановлено</span>`;
    return "";
  }

  function renderMessages() {
    $("emptyState").hidden = state.messages.length > 0 || state.isStreaming;
    const list = $("messageList");

    list.innerHTML = state.messages.map((msg) => {
      if (msg.role === "user") {
        return `<div class="msg-user-wrap fade-slide-in"><div class="msg-user">${escapeHtml(msg.text)}</div></div>`;
      }
      if (msg.role === "error") {
        return `<div class="sh-card msg-error fade-slide-in"><div><strong>Ошибка:</strong> ${escapeHtml(msg.text)}</div>${msg.userQuery ? `<div style="margin-top:0.45rem;"><button type="button" class="sh-btn sh-btn-secondary sh-btn-sm" data-action="retry-msg" data-msg-id="${escapeHtml(msg.id)}">Повторить</button></div>` : ""}</div>`;
      }

      const traceSummary = msg.fromCache
        ? `Ответ из кэша диалога${msg.latencyMs ? ` · ${Math.round(msg.latencyMs)} ms` : ""}`
        : `Поиск (${msg.stepCount || 0}/3 шага)${msg.latencyMs ? ` · ${Math.round(msg.latencyMs)} ms` : ""}`;
      const traceToggle = (msg.trace?.length || msg.fromCache)
        ? `<button type="button" class="trace-toggle" data-action="toggle-trace" data-msg-id="${escapeHtml(msg.id)}">${msg.traceOpen ? "▾" : "▸"} ${escapeHtml(traceSummary)}</button>`
        : "";
      const traceBody = msg.traceOpen && msg.trace?.length
        ? `<div class="sh-muted trace-list">${renderTraceItems(msg.trace)}</div>`
        : "";

      const conflict = msg.conflictNote
        ? `<div class="conflict-box"><strong>Противоречие в документах:</strong> ${escapeHtml(msg.conflictNote)}</div>`
        : "";

      const notFound = msg.status === "NOT_FOUND" && msg.triedQueries?.length
        ? `<div class="notfound-box"><div class="sh-text-muted" style="margin-bottom:0.3rem;">Проверенные запросы:</div><div class="row wrap">${msg.triedQueries.map((q) => `<span class="tried-chip">${escapeHtml(q)}</span>`).join("")}</div></div>`
        : "";

      const cits = Array.isArray(msg.citations) ? msg.citations : [];
      const sourcesHtml = cits.length ? `<div>
        <button type="button" class="trace-toggle" data-action="toggle-sources" data-msg-id="${escapeHtml(msg.id)}">${msg.sourcesOpen !== false ? "▾" : "▸"} Источники (${cits.length})</button>
        ${msg.sourcesOpen !== false ? `<div class="sources-row">${cits.map((id) => {
          const d = getCachedDoc(id);
          const lbl = d?.title ? `#${id} ${d.title}` : `Документ #${id}`;
          return `<button type="button" class="source-chip" data-doc-id="${id}"><span class="font-mono" style="font-weight:600;">#${id}</span><span class="truncate">${escapeHtml(lbl.replace(`#${id} `, ""))}</span></button>`;
        }).join("")}</div>` : ""}
      </div>` : "";

      return `<article class="sh-card msg-assistant fade-slide-in">
        <div class="msg-head">${statusBadgeHtml(msg)}${traceToggle}</div>
        ${traceBody}
        ${conflict}
        <div class="sh-answer-body">${renderAnswer(msg.text)}</div>
        ${notFound}
        ${sourcesHtml}
        <div class="msg-actions">
          <button type="button" class="sh-btn sh-btn-ghost sh-btn-sm" data-action="copy-msg" data-msg-id="${escapeHtml(msg.id)}">${msg.copied ? "✓ Скопировано" : "Копировать"}</button>
          ${msg.userQuery ? `<button type="button" class="sh-btn sh-btn-ghost sh-btn-sm" data-action="retry-msg" data-msg-id="${escapeHtml(msg.id)}">Повторить</button>` : ""}
          <button type="button" class="sh-btn sh-btn-ghost sh-btn-sm" data-action="inspect-msg" data-msg-id="${escapeHtml(msg.id)}">Trace</button>
        </div>
      </article>`;
    }).join("");

    const live = $("liveStreamCard");
    live.hidden = !state.isStreaming;
    if (state.isStreaming) {
      $("liveStatusText").textContent = state.streamingStatusText;
      const lt = $("liveTraceList");
      lt.hidden = !state.liveTrace.length;
      lt.innerHTML = renderTraceItems(state.liveTrace);
    }
  }

  function renderInspector() {
    let metrics = state.lastMetrics;
    let trace = state.liveTrace;
    if (!state.isStreaming && state.inspectedMsgId) {
      const found = state.messages.find((m) => m.id === state.inspectedMsgId);
      if (found) {
        metrics = { stepCount: found.stepCount || 0, latencyMs: found.latencyMs || 0, tokens: found.tokens || 0, fromCache: Boolean(found.fromCache) };
        if (Array.isArray(found.trace)) trace = found.trace;
      }
    }

    $("inspectorMetrics").innerHTML = [
      ["Шаги поиска", metrics.fromCache ? "Кэш" : `${metrics.stepCount || 0} / 3`],
      ["Задержка", metrics.latencyMs ? `${Math.round(metrics.latencyMs)} ms` : "—"],
      ["Токены", metrics.tokens ? String(metrics.tokens) : "—"],
      ["Документы", String(state.loadedDocIds.length)],
    ].map(([k, v]) => `<div class="sh-card metric-card"><div class="metric-k">${k}</div><div class="metric-v tabular-nums">${escapeHtml(v)}</div></div>`).join("");

    const st = state.llmStatus;
    const dotCls = st.status === "active" ? "dot-ok" : st.status === "checking" || st.status === "unconfigured" ? "dot-warn" : "dot-err";
    $("inspectorLlmCard").innerHTML = `<div class="row-between">
      <div class="row truncate"><span class="dot ${dotCls}"></span><strong class="truncate">${escapeHtml(st.model || "LLM")}</strong></div>
      <button type="button" id="btnRefreshLlm" class="sh-btn sh-btn-ghost sh-btn-sm">${state.llmChecking ? "..." : "Обновить"}</button>
    </div>
    <div class="sh-text-muted" style="margin-top:0.25rem;">${escapeHtml(st.provider || "API")} · ${escapeHtml(st.detail || "")}</div>`;
    $("btnRefreshLlm").addEventListener("click", () => checkLlmStatus(true));

    $("inspectorTraceList").innerHTML = trace.length
      ? renderTraceItems(trace)
      : `<div class="sh-text-muted" style="font-size:0.74rem;">Отправьте запрос, чтобы увидеть трассировку FTS5 + LangGraph.</div>`;

    $("inspectorDocsList").innerHTML = state.loadedDocIds.length
      ? state.loadedDocIds.map((id) => {
          const d = getCachedDoc(id);
          return `<button type="button" class="doc-rail-item" data-doc-id="${id}"><div class="row-between"><span class="font-mono" style="font-weight:600;">#${id}</span><span class="sh-text-muted truncate">${escapeHtml(d?.category || "")}</span></div>${d?.title ? `<div class="truncate" style="margin-top:0.15rem;">${escapeHtml(d.title)}</div>` : ""}</button>`;
        }).join("")
      : `<div class="sh-text-muted" style="font-size:0.74rem;">Открытых документов в треде пока нет.</div>`;

    $("inspectorFooter").innerHTML = `<div class="truncate">Thread: <span class="font-mono">${escapeHtml(state.threadId)}</span></div><div>Профиль: <strong>${escapeHtml(state.selectedProfile)}</strong></div>`;
  }

  function renderAll() {
    updateDrawers();
    renderHeaderAndComposer();
    renderHistory();
    renderMessages();
    renderInspector();
  }

  function scrollToBottom(smooth = true) {
    requestAnimationFrame(() => {
      const feed = $("messageFeed");
      if (!feed) return;
      feed.scrollTo({ top: feed.scrollHeight, behavior: smooth ? "smooth" : "auto" });
      $("btnScrollBottom").hidden = true;
    });
  }

  async function loadHealthAndProfiles() {
    try {
      const [hRes, pRes] = await Promise.all([fetch("/health"), fetch("/api/profiles")]);
      if (hRes.ok) {
        const h = await hRes.json();
        state.authRequired = Boolean(h.auth_required);
        state.adminAuthRequired = Boolean(h.admin_auth_required);
        state.webUploadEnabled = h.web_upload_enabled !== false;
        state.maxUploadMb = h.max_upload_mb || 25;
        if (h.llm_model) state.llmStatus.model = h.llm_model;
        if (h.llm_provider) state.llmStatus.provider = h.llm_provider;
        if (!state.adminAuthRequired) state.adminUnlocked = true;
        else if (state.adminCode) await verifyStoredAdminCode();
        if (!localStorage.getItem("fts5_profile") && h.default_profile) state.selectedProfile = h.default_profile;
      }
      if (pRes.ok) {
        state.profiles = await pRes.json();
        if (state.profiles.length && !state.profiles.some((p) => p.id === state.selectedProfile)) {
          state.selectedProfile = state.profiles[0].id;
        }
      }
    } catch (err) {
      console.error("Failed to load health/profiles:", err);
    }
    renderAll();
  }

  function adminHeaders(extra = {}) {
    const h = { ...extra };
    if (state.adminCode) h["X-Admin-Code"] = state.adminCode;
    return h;
  }

  async function verifyStoredAdminCode() {
    try {
      const res = await fetch("/api/admin/verify", { method: "POST", headers: adminHeaders() });
      state.adminUnlocked = res.ok;
      if (!res.ok) {
        state.adminCode = "";
        sessionStorage.removeItem("fts5_admin_code");
      }
    } catch {
      state.adminUnlocked = false;
    }
  }

  async function checkLlmStatus(forceRefresh = false) {
    if (state.llmChecking) return;
    state.llmChecking = true;
    renderHeaderAndComposer();
    try {
      const res = await fetch(forceRefresh ? "/api/llm/status?refresh=true" : "/api/llm/status");
      if (res.ok) {
        const d = await res.json();
        state.llmStatus = {
          status: d.status || "unreachable",
          model: d.model || state.llmStatus.model || "",
          provider: d.provider || state.llmStatus.provider || "",
          latencyMs: typeof d.latency_ms === "number" ? d.latency_ms : null,
          detail: d.detail || "",
        };
      }
    } catch {
      state.llmStatus = { ...state.llmStatus, status: "unreachable", detail: "Не удалось проверить статус LLM." };
    } finally {
      state.llmChecking = false;
      renderHeaderAndComposer();
      renderInspector();
    }
  }

  async function prefetchCitations(docIds) {
    await Promise.all((docIds || []).slice(0, 5).map(async (did) => {
      const key = `${state.selectedProfile}:${did}`;
      if (state.docCache[key]) return;
      try {
        const res = await fetch(`/api/documents/${encodeURIComponent(state.selectedProfile)}/${did}`);
        if (res.ok) state.docCache[key] = await res.json();
      } catch {
        // Prefetch is best-effort for richer source labels.
      }
    }));
    renderMessages();
    renderInspector();
  }

  async function openDocument(docId) {
    const dlg = $("docModal");
    const key = `${state.selectedProfile}:${docId}`;
    state.activeDoc = state.docCache[key] || null;
    renderDocModal(state.activeDoc ? "" : "loading");
    if (!dlg.open) dlg.showModal();
    if (state.activeDoc) return;
    try {
      const res = await fetch(`/api/documents/${encodeURIComponent(state.selectedProfile)}/${docId}`);
      if (!res.ok) throw new Error(`Документ #${docId} не найден (HTTP ${res.status})`);
      state.activeDoc = await res.json();
      state.docCache[key] = state.activeDoc;
      renderDocModal("");
    } catch (err) {
      renderDocModal(err instanceof Error ? err.message : String(err));
    }
  }

  function renderDocModal(status) {
    const d = state.activeDoc;
    $("docModalId").textContent = d ? `#${d.id}` : "Загрузка";
    const cats = d?.categories?.length ? d.categories : d?.category ? [d.category] : [];
    $("docModalCats").innerHTML = cats.map((c) => `<span class="sh-badge">${escapeHtml(c)}</span>`).join("");
    $("docModalTitle").textContent = d ? d.title : status === "loading" ? "Загрузка документа..." : "Ошибка";
    $("docModalUpdated").textContent = d?.updated_at ? `Обновлён: ${d.updated_at}` : "";
    $("btnEditDoc").hidden = !(d && state.webUploadEnabled);
    $("btnCopyDoc").disabled = !d;
    $("btnCopyDoc").textContent = "Копировать текст";

    if (status === "loading") {
      $("docModalBody").innerHTML = `<div class="sh-text-muted">Читаем полный текст документа...</div>`;
    } else if (status) {
      $("docModalBody").innerHTML = `<div class="alert-err">${escapeHtml(status)}</div>`;
    } else if (d) {
      const tags = d.tags ? `<div class="sh-text-muted" style="margin-top:0.75rem;font-size:0.74rem;">Теги: ${escapeHtml(d.tags)}</div>` : "";
      $("docModalBody").innerHTML = `<pre class="doc-pre">${escapeHtml(d.body)}</pre>${tags}`;
    }
  }

  function stopStreaming() {
    if (state.abortController) {
      state.abortController.abort();
      state.abortController = null;
    }
  }

  async function sendMessage() {
    const input = $("promptInput");
    const text = input.value.trim();
    if (!text || state.isStreaming) return;

    const msgId = `msg-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    state.messages.push({ id: `${msgId}-u`, role: "user", text });
    persistCurrentThread();
    input.value = "";
    input.style.height = "auto";

    state.isStreaming = true;
    state.streamingStatusText = "Загрузка профиля и маршрутизация...";
    state.liveTrace = [];
    state.inspectedMsgId = null;
    state.abortController = new AbortController();
    renderAll();
    scrollToBottom();

    let finalized = false;
    try {
      const headers = { "Content-Type": "application/json" };
      if (state.accessCode) headers["X-Access-Code"] = state.accessCode;
      const res = await fetch("/api/chat/stream", {
        method: "POST",
        headers,
        signal: state.abortController.signal,
        body: JSON.stringify({ message: text, thread_id: state.threadId, profile: state.selectedProfile }),
      });

      if (res.status === 401) {
        $("accessCodeInput").value = state.accessCode;
        $("authModal").showModal();
        throw new Error("Требуется действительный код доступа (X-Access-Code).");
      }
      if (!res.ok || !res.body) throw new Error((await res.text()) || `HTTP ${res.status}`);

      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";

        for (const raw of parts) {
          if (!raw.trim()) continue;
          let evName = "message";
          const dataLines = [];
          for (const line of raw.split("\n")) {
            if (line.startsWith("event:")) evName = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (!dataLines.length) continue;
          const payload = JSON.parse(dataLines.join("\n"));

          if (evName === "done") {
            const trace = payload.trace?.length ? payload.trace : [...state.liveTrace];
            state.liveTrace = trace;
            state.loadedDocIds = payload.loaded_doc_ids || [];
            const totalTokens = payload.usage?.total_tokens || 0;
            state.lastMetrics = {
              stepCount: payload.step_count || 0,
              latencyMs: payload.latency_ms || 0,
              tokens: totalTokens,
              fromCache: Boolean(payload.from_cache),
            };
            const aId = `${msgId}-a`;
            state.inspectedMsgId = aId;
            state.messages.push({
              id: aId,
              role: "assistant",
              userQuery: text,
              text: payload.answer || "",
              status: payload.status,
              citations: payload.citations || [],
              conflictNote: payload.conflict_note || null,
              triedQueries: payload.tried_queries || [],
              fromCache: Boolean(payload.from_cache),
              stepCount: payload.step_count || 0,
              latencyMs: payload.latency_ms || 0,
              tokens: totalTokens,
              trace,
              traceOpen: false,
              sourcesOpen: true,
              copied: false,
            });
            prefetchCitations(payload.citations || []);
            finalized = true;
          } else if (evName === "error") {
            throw new Error(payload.detail || "Ошибка выполнения графа.");
          } else {
            state.liveTrace.push(payload);
            state.streamingStatusText = payload.detail || "Выполняю шаг поиска...";
            renderMessages();
            renderInspector();
            scrollToBottom();
          }
        }
      }
    } catch (err) {
      if (err?.name === "AbortError") {
        if (!finalized) {
          state.messages.push({
            id: `${msgId}-aborted`, role: "assistant", userQuery: text,
            text: "Запрос остановлен пользователем.", status: "ABORTED", citations: [],
            trace: [...state.liveTrace], traceOpen: state.liveTrace.length > 0, sourcesOpen: false,
          });
        }
      } else {
        state.messages.push({ id: `${msgId}-err`, role: "error", userQuery: text, text: err instanceof Error ? err.message : String(err) });
      }
    } finally {
      state.isStreaming = false;
      state.abortController = null;
      persistCurrentThread();
      renderAll();
      scrollToBottom();
    }
  }

  async function openKbModal(tab = "files", editDocId = null) {
    if (!state.webUploadEnabled) return;
    if (!window.__fts5Admin) {
      if (!state.adminPromise) {
        state.adminPromise = new Promise((resolve, reject) => {
          const s = document.createElement("script");
          s.src = "/static/admin.js?v=2";
          s.onload = () => resolve();
          s.onerror = () => reject(new Error("Не удалось загрузить модуль управления БЗ"));
          document.head.appendChild(s);
        });
      }
      try {
        await state.adminPromise;
      } catch (err) {
        state.adminPromise = null;
        alert(err.message);
        return;
      }
    }
    window.__fts5Admin.open(tab, editDocId);
  }

  function bindEvents() {
    $("btnHistory").addEventListener("click", () => {
      state.historyOpen = !state.historyOpen;
      if (window.innerWidth >= 1024) localStorage.setItem(HISTORY_OPEN_KEY, String(state.historyOpen));
      updateDrawers();
    });
    $("btnCloseHistory").addEventListener("click", () => { state.historyOpen = false; updateDrawers(); });
    $("btnInspector").addEventListener("click", () => { state.inspectorOpen = !state.inspectorOpen; updateDrawers(); });
    $("btnCloseInspector").addEventListener("click", () => { state.inspectorOpen = false; updateDrawers(); });
    $("drawerBackdrop").addEventListener("click", () => {
      if (window.innerWidth < 1024) state.historyOpen = false;
      if (window.innerWidth < 1280) state.inspectorOpen = false;
      updateDrawers();
    });
    window.addEventListener("resize", () => { updateDrawers(); });

    const startNew = () => {
      stopStreaming();
      persistCurrentThread();
      resetThreadView();
      if (window.innerWidth < 1024) { state.historyOpen = false; updateDrawers(); }
    };
    $("btnNewChat").addEventListener("click", startNew);
    $("btnNewChatSide").addEventListener("click", startNew);
    $("btnNewTopic").addEventListener("click", startNew);

    $("btnTheme").addEventListener("click", () => {
      state.theme = state.theme === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", state.theme);
      localStorage.setItem("fts5_theme", state.theme);
      renderHeaderAndComposer();
    });
    $("btnLlmStatus").addEventListener("click", () => checkLlmStatus(true));

    $("btnAuth").addEventListener("click", () => { $("accessCodeInput").value = state.accessCode; $("authModal").showModal(); });
    $("btnCloseAuth").addEventListener("click", () => $("authModal").close());
    $("btnCancelAuth").addEventListener("click", () => $("authModal").close());
    $("authForm").addEventListener("submit", (e) => {
      e.preventDefault();
      state.accessCode = $("accessCodeInput").value.trim();
      localStorage.setItem("fts5_access_code", state.accessCode);
      $("authModal").close();
    });

    $("btnOpenKb").addEventListener("click", () => openKbModal("files"));
    $("btnQuickKb").addEventListener("click", () => openKbModal("files"));

    $("btnClearHistory").addEventListener("click", () => {
      if (!state.confirmClearHistory) {
        state.confirmClearHistory = true;
        renderHistory();
        clearTimeout(state.clearTimer);
        state.clearTimer = setTimeout(() => { state.confirmClearHistory = false; renderHistory(); }, 3500);
        return;
      }
      clearTimeout(state.clearTimer);
      state.confirmClearHistory = false;
      state.conversations = [];
      localStorage.removeItem(HISTORY_KEY);
      resetThreadView();
    });

    $("historyList").addEventListener("click", (e) => {
      const del = e.target.closest("[data-del-conv]");
      if (del) {
        const cid = del.getAttribute("data-del-conv");
        state.conversations = state.conversations.filter((c) => c.id !== cid);
        saveConversations();
        if (cid === state.threadId) resetThreadView();
        else renderHistory();
        return;
      }
      const item = e.target.closest("[data-conv-id]");
      if (!item) return;
      const cid = item.getAttribute("data-conv-id");
      if (cid !== state.threadId) {
        stopStreaming();
        persistCurrentThread();
        const target = state.conversations.find((c) => c.id === cid);
        if (target) applySnapshot(target);
      }
      if (window.innerWidth < 1024) { state.historyOpen = false; updateDrawers(); }
    });

    $("profileSelect").addEventListener("change", (e) => {
      const next = e.target.value;
      if (state.messages.length) {
        const prev = localStorage.getItem("fts5_profile") || next;
        state.selectedProfile = prev;
        persistCurrentThread();
      }
      state.selectedProfile = next;
      localStorage.setItem("fts5_profile", next);
      resetThreadView();
    });

    const promptInput = $("promptInput");
    promptInput.addEventListener("input", () => {
      promptInput.style.height = "auto";
      promptInput.style.height = `${Math.min(promptInput.scrollHeight, 160)}px`;
      $("btnSend").disabled = state.isStreaming || !promptInput.value.trim();
    });
    promptInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });
    $("btnSend").addEventListener("click", sendMessage);
    $("btnStopStream").addEventListener("click", stopStreaming);
    $("btnStopComposer").addEventListener("click", stopStreaming);

    $("messageFeed").addEventListener("scroll", (e) => {
      const el = e.target;
      $("btnScrollBottom").hidden = el.scrollHeight - el.scrollTop - el.clientHeight <= 120;
    });
    $("btnScrollBottom").addEventListener("click", () => scrollToBottom(true));

    const handleDocOrAction = (e) => {
      const docBtn = e.target.closest("[data-doc-id]");
      if (docBtn) {
        const docId = Number(docBtn.getAttribute("data-doc-id"));
        if (Number.isFinite(docId)) openDocument(docId);
        return;
      }
      const actBtn = e.target.closest("[data-action]");
      if (!actBtn) return;
      const act = actBtn.getAttribute("data-action");
      const msg = state.messages.find((m) => m.id === actBtn.getAttribute("data-msg-id"));
      if (!msg) return;
      if (act === "toggle-trace") { msg.traceOpen = !msg.traceOpen; renderMessages(); }
      else if (act === "toggle-sources") { msg.sourcesOpen = msg.sourcesOpen === false; renderMessages(); }
      else if (act === "copy-msg") {
        navigator.clipboard.writeText(msg.text).then(() => {
          msg.copied = true; renderMessages();
          setTimeout(() => { msg.copied = false; renderMessages(); }, 1500);
        });
      } else if (act === "retry-msg" && msg.userQuery && !state.isStreaming) {
        promptInput.value = msg.userQuery;
        sendMessage();
      } else if (act === "inspect-msg") {
        state.inspectedMsgId = msg.id;
        state.inspectorOpen = true;
        updateDrawers();
        renderInspector();
      }
    };
    $("messageList").addEventListener("click", handleDocOrAction);
    $("liveTraceList").addEventListener("click", handleDocOrAction);
    $("inspectorSidebar").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-doc-id]");
      if (btn) openDocument(Number(btn.getAttribute("data-doc-id")));
    });

    $("btnCloseDoc").addEventListener("click", () => $("docModal").close());
    $("btnCopyDoc").addEventListener("click", async () => {
      if (!state.activeDoc) return;
      await navigator.clipboard.writeText(state.activeDoc.body);
      $("btnCopyDoc").textContent = "✓ Скопировано";
      setTimeout(() => { $("btnCopyDoc").textContent = "Копировать текст"; }, 1500);
    });
    $("btnEditDoc").addEventListener("click", () => {
      const id = state.activeDoc?.id;
      $("docModal").close();
      if (id) openKbModal("records", id);
    });

    ["docModal", "authModal", "kbModal"].forEach((id) => {
      $(id).addEventListener("click", (e) => {
        if (e.target === e.currentTarget) e.currentTarget.close();
      });
    });
  }

  window.__fts5App = {
    state,
    escapeHtml,
    formatBytes,
    adminHeaders,
    verifyStoredAdminCode,
    loadHealthAndProfiles,
    renderHeaderAndComposer,
    selectProfileAndReset(profile) {
      state.selectedProfile = profile;
      localStorage.setItem("fts5_profile", profile);
      resetThreadView();
    },
    invalidateDocCache(profile, id) {
      delete state.docCache[`${profile}:${id}`];
    },
  };

  localStorage.setItem("fts5_thread_id", state.threadId);
  loadConversations();
  const active = state.conversations.find((c) => c.id === state.threadId);
  if (active) applySnapshot(active);
  bindEvents();
  renderAll();
  loadHealthAndProfiles().then(() => checkLlmStatus(false));
})();

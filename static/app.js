function agenticSearchApp() {
  const HISTORY_STORAGE_KEY = "fts5_conversations_v1";
  const HISTORY_OPEN_KEY = "fts5_history_open";
  const MAX_SAVED_CONVERSATIONS = 40;

  return {
    theme: localStorage.getItem("fts5_theme") || "dark",
    profiles: [],
    selectedProfile: localStorage.getItem("fts5_profile") || "support",
    threadId:
      localStorage.getItem("fts5_thread_id") ||
      (crypto.randomUUID ? crypto.randomUUID() : String(Date.now())),
    authRequired: false,
    accessCode: localStorage.getItem("fts5_access_code") || "",
    accessCodeDraft: "",

    adminAuthRequired: false,
    webUploadEnabled: true,
    maxUploadMb: 25,
    adminCode: sessionStorage.getItem("fts5_admin_code") || "",
    adminCodeDraft: "",
    showAdminCode: false,
    adminUnlocked: false,
    adminAuthError: "",
    adminVerifying: false,

    llmStatus: {
      status: "checking",
      model: "",
      provider: "",
      latencyMs: null,
      detail: "Проверка подключения к LLM...",
      checkedAt: "",
    },
    llmChecking: false,

    kbTab: "files",
    kbProfile: localStorage.getItem("fts5_profile") || "support",
    kbNewProfileMode: false,
    kbNewProfileInput: "",
    kbDragOver: false,
    kbSelectedFiles: [],
    kbOverwrite: false,
    kbDefaultCategory: "",
    kbUploading: false,
    kbUploadError: "",
    kbImportResults: null,
    kbSources: [],
    kbSourcesLoading: false,
    kbDeleteConfirm: "",

    kbDocs: [],
    kbDocsTotal: 0,
    kbDocsCategories: [],
    kbDocsLoading: false,
    kbDocsError: "",
    kbDocsQuery: "",
    kbDocsCategory: "",
    kbDocsLimit: 25,
    kbDocsOffset: 0,
    kbDocsTimer: null,
    kbDocEditorOpen: false,
    kbDocForm: {
      id: null,
      title: "",
      categoriesText: "",
      tags: "",
      body: "",
      source_file: "manual",
      updated_at: "",
    },
    kbDocSaving: false,
    kbDocSaved: false,
    kbDocError: "",
    kbDocDeleteConfirm: false,
    pendingEditDocId: null,

    skillExists: false,
    skillPath: "",
    skillContent: "",
    skillLoading: false,
    skillSaving: false,
    skillSaved: false,
    skillError: "",
    skillNotes: "",
    skillGenerating: false,
    skillGenStats: "",

    adminSessions: [],
    adminSessionsTotal: 0,
    adminSessionsTotalTurns: 0,
    adminSessionsNotFoundTurns: 0,
    adminLogsProfiles: [],
    adminLogsQuery: "",
    adminLogsProfile: "",
    adminLogsChannel: "",
    adminLogsStatus: "",
    adminLogsLimit: 25,
    adminLogsOffset: 0,
    adminLogsLoading: false,
    adminLogsError: "",
    adminLogsTimer: null,
    adminSelectedSession: null,
    adminSessionDetailLoading: false,
    adminSessionDetailOpen: false,

    historyOpen:
      typeof window !== "undefined"
        ? window.innerWidth >= 1024
          ? localStorage.getItem(HISTORY_OPEN_KEY) !== "false"
          : false
        : true,
    conversations: [],
    confirmClearHistory: false,
    clearHistoryTimer: null,

    inspectorOpen: typeof window !== "undefined" ? window.innerWidth >= 1280 : true,
    showScrollToBottom: false,

    draft: "",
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
    activeDocProfile: null,
    docLoading: false,
    docError: "",
    copiedDoc: false,

    async init() {
      document.documentElement.setAttribute("data-theme", this.theme);
      localStorage.setItem("fts5_thread_id", this.threadId);
      this.loadConversations();
      this.restoreActiveConversation();
      await this.loadHealthAndProfiles();
      // Probe live LLM connectivity without blocking initial UI render.
      this.checkLlmStatus(false);
    },

    loadConversations() {
      try {
        const raw = localStorage.getItem(HISTORY_STORAGE_KEY);
        if (!raw) {
          this.conversations = [];
          return;
        }
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) {
          this.conversations = [];
          return;
        }
        this.conversations = parsed
          .filter(
            (c) =>
              c &&
              typeof c.id === "string" &&
              Array.isArray(c.messages) &&
              c.messages.length > 0
          )
          .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
          .slice(0, MAX_SAVED_CONVERSATIONS);
      } catch (err) {
        console.error("Failed to load conversation history:", err);
        this.conversations = [];
      }
    },

    saveConversationsToStorage() {
      let list = [...this.conversations]
        .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
        .slice(0, MAX_SAVED_CONVERSATIONS);

      while (list.length > 0) {
        try {
          localStorage.setItem(HISTORY_STORAGE_KEY, JSON.stringify(list));
          this.conversations = list;
          return;
        } catch (err) {
          // Trim oldest threads if localStorage quota is tight.
          if (list.length === 1) {
            console.error("Failed to persist conversation:", err);
            return;
          }
          list = list.slice(0, -1);
        }
      }
      localStorage.removeItem(HISTORY_STORAGE_KEY);
      this.conversations = [];
    },

    deriveThreadTitle(messages) {
      const firstUser = (messages || []).find(
        (m) => m && m.role === "user" && typeof m.text === "string" && m.text.trim()
      );
      if (!firstUser) return "Без названия";
      const clean = firstUser.text.trim().replace(/\s+/g, " ");
      return clean.length > 56 ? `${clean.slice(0, 56)}…` : clean;
    },

    persistCurrentThread() {
      if (!this.messages || this.messages.length === 0) return;

      const snapshotMessages = this.messages.map((m) => ({
        ...m,
        copied: false,
      }));
      const entry = {
        id: this.threadId,
        title: this.deriveThreadTitle(snapshotMessages),
        profile: this.selectedProfile,
        updatedAt: Date.now(),
        messages: snapshotMessages,
        loadedDocIds: [...this.loadedDocIds],
        lastMetrics: { ...this.lastMetrics },
      };

      const remaining = this.conversations.filter((c) => c.id !== this.threadId);
      this.conversations = [entry, ...remaining];
      this.saveConversationsToStorage();
    },

    restoreActiveConversation() {
      const existing = this.conversations.find((c) => c.id === this.threadId);
      if (!existing) return;
      this.applyConversationSnapshot(existing);
    },

    applyConversationSnapshot(conv) {
      this.threadId = conv.id;
      localStorage.setItem("fts5_thread_id", this.threadId);

      if (conv.profile) {
        this.selectedProfile = conv.profile;
        localStorage.setItem("fts5_profile", this.selectedProfile);
      }

      this.messages = (conv.messages || []).map((m) => ({
        ...m,
        copied: false,
      }));
      this.loadedDocIds = Array.isArray(conv.loadedDocIds) ? [...conv.loadedDocIds] : [];
      this.lastMetrics = conv.lastMetrics
        ? { ...conv.lastMetrics }
        : { stepCount: 0, latencyMs: 0, tokens: 0, fromCache: false };

      const lastAssistant = [...this.messages]
        .reverse()
        .find((m) => m.role === "assistant" && Array.isArray(m.trace) && m.trace.length);
      this.liveTrace = lastAssistant ? [...lastAssistant.trace] : [];
      this.inspectedMsgId = lastAssistant ? lastAssistant.id : null;
      this.showScrollToBottom = false;
      this.scrollToBottom(false);

      const allCitations = this.messages.flatMap((m) =>
        Array.isArray(m.citations) ? m.citations : []
      );
      if (allCitations.length > 0) {
        this.prefetchCitations([...new Set(allCitations)]);
      }
    },

    toggleHistory() {
      this.historyOpen = !this.historyOpen;
      if (typeof window !== "undefined" && window.innerWidth >= 1024) {
        localStorage.setItem(HISTORY_OPEN_KEY, String(this.historyOpen));
      }
    },

    selectConversation(convId) {
      if (!convId || convId === this.threadId) {
        if (typeof window !== "undefined" && window.innerWidth < 1024) {
          this.historyOpen = false;
        }
        return;
      }
      this.stopStreaming();
      this.persistCurrentThread();

      const target = this.conversations.find((c) => c.id === convId);
      if (target) {
        this.applyConversationSnapshot(target);
      }
      if (typeof window !== "undefined" && window.innerWidth < 1024) {
        this.historyOpen = false;
      }
    },

    deleteConversation(convId) {
      this.conversations = this.conversations.filter((c) => c.id !== convId);
      if (this.conversations.length === 0) {
        localStorage.removeItem(HISTORY_STORAGE_KEY);
      } else {
        this.saveConversationsToStorage();
      }

      if (convId === this.threadId) {
        this.resetThreadView();
      }
    },

    requestClearHistory() {
      if (!this.confirmClearHistory) {
        this.confirmClearHistory = true;
        if (this.clearHistoryTimer) clearTimeout(this.clearHistoryTimer);
        this.clearHistoryTimer = setTimeout(() => {
          this.confirmClearHistory = false;
        }, 3500);
        return;
      }

      if (this.clearHistoryTimer) clearTimeout(this.clearHistoryTimer);
      this.confirmClearHistory = false;
      this.conversations = [];
      localStorage.removeItem(HISTORY_STORAGE_KEY);
      this.resetThreadView();
    },

    formatRelativeTime(ts) {
      if (!ts) return "";
      const diffMs = Date.now() - ts;
      const diffMin = Math.floor(diffMs / 60000);
      if (diffMin < 1) return "Только что";
      if (diffMin < 60) return `${diffMin} мин`;

      const date = new Date(ts);
      const now = new Date();
      const sameDay = date.toDateString() === now.toDateString();
      if (sameDay) {
        return date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      }
      const yesterday = new Date(now);
      yesterday.setDate(now.getDate() - 1);
      if (date.toDateString() === yesterday.toDateString()) {
        return "Вчера";
      }
      return date.toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
    },

    resetThreadView() {
      this.stopStreaming();
      this.threadId = crypto.randomUUID
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random()}`;
      localStorage.setItem("fts5_thread_id", this.threadId);
      this.messages = [];
      this.liveTrace = [];
      this.inspectedMsgId = null;
      this.loadedDocIds = [];
      this.lastMetrics = { stepCount: 0, latencyMs: 0, tokens: 0, fromCache: false };
      this.showScrollToBottom = false;
    },

    toggleTheme() {
      this.theme = this.theme === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", this.theme);
      localStorage.setItem("fts5_theme", this.theme);
    },

    async loadHealthAndProfiles() {
      try {
        const [healthRes, profRes] = await Promise.all([
          fetch("/health"),
          fetch("/api/profiles"),
        ]);
        if (healthRes.ok) {
          const health = await healthRes.json();
          this.authRequired = Boolean(health.auth_required);
          this.adminAuthRequired = Boolean(health.admin_auth_required);
          this.webUploadEnabled = health.web_upload_enabled !== false;
          this.maxUploadMb = health.max_upload_mb || 25;
          if (health.llm_model) {
            this.llmStatus.model = health.llm_model;
          }
          if (health.llm_provider) {
            this.llmStatus.provider = health.llm_provider;
          }
          if (!this.adminAuthRequired) {
            this.adminUnlocked = true;
          } else if (this.adminCode) {
            await this.verifyStoredAdminCode();
          }
          if (!localStorage.getItem("fts5_profile") && health.default_profile) {
            this.selectedProfile = health.default_profile;
          }
        }
        if (profRes.ok) {
          this.profiles = await profRes.json();
          if (
            this.profiles.length > 0 &&
            !this.profiles.some((p) => p.id === this.selectedProfile)
          ) {
            this.selectedProfile = this.profiles[0].id;
          }
        }
      } catch (err) {
        console.error("Failed to load profiles:", err);
      }
    },

    currentProfileMeta() {
      return this.profiles.find((p) => p.id === this.selectedProfile) || null;
    },

    onProfileChange() {
      const nextProfile = this.selectedProfile;
      if (this.messages.length > 0) {
        const previousProfile = localStorage.getItem("fts5_profile") || nextProfile;
        this.selectedProfile = previousProfile;
        this.persistCurrentThread();
        this.selectedProfile = nextProfile;
      }
      localStorage.setItem("fts5_profile", this.selectedProfile);
      this.resetThreadView();
    },

    newQuestion() {
      this.stopStreaming();
      this.persistCurrentThread();
      this.resetThreadView();
      if (typeof window !== "undefined" && window.innerWidth < 1024) {
        this.historyOpen = false;
      }
    },

    useStarter(text) {
      if (this.isStreaming) return;
      this.draft = text;
      this.sendMessage();
    },

    autoGrow(el) {
      el.style.height = "auto";
      el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
    },

    escapeHtml(str) {
      return String(str)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#39;");
    },

    formatInlineAnswer(text) {
      let safe = this.escapeHtml(text || "");

      // Inline code spans: `code`
      safe = safe.replace(/`([^`\n]+)`/g, (_m, code) => {
        return `<code class="sh-inline-code">${code}</code>`;
      });

      // Bold text: **text**
      safe = safe.replace(/\*\*([^*\n]+)\*\*/g, (_m, bold) => {
        return `<strong class="font-semibold">${bold}</strong>`;
      });

      // Inline Citation pills: [#123]
      safe = safe.replace(/\[#(\d+)\]/g, (_m, id) => {
        const cached = this.getCachedDoc(id);
        const titleAttr = cached ? ` title="${this.escapeHtml(cached.title)}"` : "";
        return `<button type="button" class="sh-citation" data-doc-id="${id}"${titleAttr}>#${id}</button>`;
      });

      return safe;
    },

    renderAnswer(text) {
      const normalized = String(text || "")
        .replace(/\r\n/g, "\n")
        .replace(/\n{3,}/g, "\n\n")
        .trim();
      if (!normalized) return "";

      const lines = normalized.split("\n");
      const blocks = [];
      let listType = null;
      let listItems = [];
      let paragraphLines = [];

      const flushParagraph = () => {
        if (!paragraphLines.length) return;
        const joined = paragraphLines.map((l) => this.formatInlineAnswer(l)).join("<br>");
        blocks.push(`<p>${joined}</p>`);
        paragraphLines = [];
      };

      const flushList = () => {
        if (!listType || !listItems.length) return;
        const itemsHtml = listItems
          .map((item) => `<li>${this.formatInlineAnswer(item)}</li>`)
          .join("");
        blocks.push(`<${listType}>${itemsHtml}</${listType}>`);
        listType = null;
        listItems = [];
      };

      for (const rawLine of lines) {
        const line = rawLine.trim();
        if (!line) {
          flushParagraph();
          flushList();
          continue;
        }
        const ulMatch = line.match(/^[-•*]\s+(.+)$/);
        const olMatch = line.match(/^\d+[.)]\s+(.+)$/);
        if (ulMatch) {
          flushParagraph();
          if (listType && listType !== "ul") flushList();
          listType = "ul";
          listItems.push(ulMatch[1]);
        } else if (olMatch) {
          flushParagraph();
          if (listType && listType !== "ol") flushList();
          listType = "ol";
          listItems.push(olMatch[1]);
        } else {
          flushList();
          paragraphLines.push(line);
        }
      }
      flushParagraph();
      flushList();
      return blocks.join("");
    },

    userTurnCount() {
      return this.messages.filter((m) => m.role === "user").length;
    },

    handleMessageClick(event) {
      const pill = event.target.closest("[data-doc-id]");
      if (pill) {
        const docId = Number(pill.getAttribute("data-doc-id"));
        if (Number.isFinite(docId)) {
          this.openDocument(docId);
        }
      }
    },

    onFeedScroll(event) {
      const el = event.target;
      const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
      this.showScrollToBottom = distanceFromBottom > 120;
    },

    scrollToBottom(smooth = true) {
      this.$nextTick(() => {
        const feed = document.getElementById("messageFeed");
        if (!feed) return;
        feed.scrollTo({
          top: feed.scrollHeight,
          behavior: smooth ? "smooth" : "auto",
        });
        this.showScrollToBottom = false;
      });
    },

    traceToolName(ev) {
      if (!ev) return "step";
      if (ev.event === "search") {
        if (ev.data && ev.data.use_catalog) return "list_catalog";
        return "search_fts5";
      }
      if (ev.event === "read_docs") return "get_documents";
      if (ev.event === "done") return "verify_answer";
      if (ev.event === "error") return "error";
      return ev.node || "langgraph";
    },

    chainSummaryText(msg) {
      if (msg.fromCache) {
        return `Ответ из кэша диалога${msg.latencyMs ? ` · ${Math.round(msg.latencyMs)} ms` : ""}`;
      }
      const steps = msg.stepCount || 0;
      const ms = msg.latencyMs ? ` · ${Math.round(msg.latencyMs)} ms` : "";
      return `Поиск (${steps}/3 шага)${ms}`;
    },

    inspectedTrace() {
      if (this.isStreaming) return this.liveTrace;
      if (this.inspectedMsgId) {
        const found = this.messages.find((m) => m.id === this.inspectedMsgId);
        if (found && Array.isArray(found.trace)) return found.trace;
      }
      return this.liveTrace;
    },

    inspectedMetrics() {
      if (!this.isStreaming && this.inspectedMsgId) {
        const found = this.messages.find((m) => m.id === this.inspectedMsgId);
        if (found) {
          return {
            stepCount: found.stepCount || 0,
            latencyMs: found.latencyMs || 0,
            tokens: found.tokens || 0,
            fromCache: Boolean(found.fromCache),
          };
        }
      }
      return this.lastMetrics;
    },

    inspectMessage(msg) {
      if (!msg || !msg.id) return;
      this.inspectedMsgId = msg.id;
      this.inspectorOpen = true;
    },

    async copyMessage(msg) {
      if (!msg || !msg.text) return;
      try {
        await navigator.clipboard.writeText(msg.text);
        msg.copied = true;
        setTimeout(() => {
          msg.copied = false;
        }, 1600);
      } catch (err) {
        console.error("Clipboard copy failed:", err);
      }
    },

    retryMessage(msg) {
      if (this.isStreaming || !msg || !msg.userQuery) return;
      this.draft = msg.userQuery;
      this.sendMessage();
    },

    stopStreaming() {
      if (this.abortController) {
        this.abortController.abort();
        this.abortController = null;
      }
    },

    async sendMessage() {
      const text = this.draft.trim();
      if (!text || this.isStreaming) return;

      const msgId = `msg-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      this.messages.push({ id: `${msgId}-u`, role: "user", text });
      this.persistCurrentThread();
      this.draft = "";
      const inputEl = document.getElementById("promptInput");
      if (inputEl) inputEl.style.height = "auto";

      this.isStreaming = true;
      this.streamingStatusText = "Загрузка профиля и маршрутизация...";
      this.liveTrace = [];
      this.inspectedMsgId = null;
      this.abortController = new AbortController();
      this.scrollToBottom();

      let finalized = false;

      try {
        const headers = { "Content-Type": "application/json" };
        if (this.accessCode) headers["X-Access-Code"] = this.accessCode;

        const response = await fetch("/api/chat/stream", {
          method: "POST",
          headers,
          signal: this.abortController.signal,
          body: JSON.stringify({
            message: text,
            thread_id: this.threadId,
            profile: this.selectedProfile,
          }),
        });

        if (response.status === 401) {
          this.openAuthModal();
          throw new Error("Требуется действительный код доступа (X-Access-Code).");
        }
        if (!response.ok || !response.body) {
          const errText = await response.text();
          throw new Error(errText || `HTTP ${response.status}`);
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });

          const chunks = buffer.split("\n\n");
          buffer = chunks.pop() || "";

          for (const rawEvent of chunks) {
            if (!rawEvent.trim()) continue;
            let eventName = "message";
            const dataLines = [];
            for (const line of rawEvent.split("\n")) {
              if (line.startsWith("event:")) {
                eventName = line.slice(6).trim();
              } else if (line.startsWith("data:")) {
                dataLines.push(line.slice(5).trim());
              }
            }
            if (!dataLines.length) continue;
            const payload = JSON.parse(dataLines.join("\n"));

            if (eventName === "done") {
              this.applyFinalResponse(payload, text, msgId);
              finalized = true;
            } else if (eventName === "error") {
              throw new Error(payload.detail || "Ошибка выполнения графа.");
            } else {
              this.liveTrace.push(payload);
              this.streamingStatusText = payload.detail || "Выполняю шаг поиска...";
              this.scrollToBottom();
            }
          }
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          if (!finalized) {
            this.messages.push({
              id: `${msgId}-aborted`,
              role: "assistant",
              userQuery: text,
              text: "Запрос остановлен пользователем.",
              status: "ABORTED",
              citations: [],
              conflictNote: null,
              triedQueries: [],
              fromCache: false,
              stepCount: 0,
              latencyMs: 0,
              tokens: 0,
              trace: [...this.liveTrace],
              traceOpen: this.liveTrace.length > 0,
              sourcesOpen: false,
              copied: false,
            });
          }
        } else {
          this.messages.push({
            id: `${msgId}-err`,
            role: "error",
            userQuery: text,
            text: err instanceof Error ? err.message : String(err),
          });
        }
      } finally {
        this.isStreaming = false;
        this.abortController = null;
        this.persistCurrentThread();
        this.scrollToBottom();
      }
    },

    applyFinalResponse(resp, userQuery, msgId) {
      const trace =
        Array.isArray(resp.trace) && resp.trace.length
          ? resp.trace
          : [...this.liveTrace];
      this.liveTrace = trace;
      this.loadedDocIds = resp.loaded_doc_ids || [];

      const totalTokens = resp.usage?.total_tokens || 0;
      this.lastMetrics = {
        stepCount: resp.step_count || 0,
        latencyMs: resp.latency_ms || 0,
        tokens: totalTokens,
        fromCache: Boolean(resp.from_cache),
      };

      const assistantId = `${msgId}-a`;
      this.inspectedMsgId = assistantId;

      this.messages.push({
        id: assistantId,
        role: "assistant",
        userQuery,
        text: resp.answer || "",
        status: resp.status,
        citations: resp.citations || [],
        conflictNote: resp.conflict_note || null,
        triedQueries: resp.tried_queries || [],
        fromCache: Boolean(resp.from_cache),
        stepCount: resp.step_count || 0,
        latencyMs: resp.latency_ms || 0,
        tokens: totalTokens,
        trace,
        traceOpen: false,
        sourcesOpen: true,
        copied: false,
      });

      this.prefetchCitations(resp.citations || []);
    },

    getCachedDoc(docId) {
      return this.docCache[`${this.selectedProfile}:${docId}`] || null;
    },

    async prefetchCitations(docIds) {
      const ids = (docIds || []).slice(0, 5);
      await Promise.all(
        ids.map(async (did) => {
          const key = `${this.selectedProfile}:${did}`;
          if (this.docCache[key]) return;
          try {
            const res = await fetch(
              `/api/documents/${encodeURIComponent(this.selectedProfile)}/${did}`
            );
            if (res.ok) {
              this.docCache[key] = await res.json();
            }
          } catch {
            // Prefetch is best-effort for richer source labels.
          }
        })
      );
    },

    async openDocument(docId, profileOverride = null) {
      const targetProfile = profileOverride || this.selectedProfile;
      const dialog = document.getElementById("docModal");
      const key = `${targetProfile}:${docId}`;
      const cached = this.docCache[key];

      this.docError = "";
      this.copiedDoc = false;
      this.activeDocProfile = targetProfile;

      if (cached) {
        this.activeDoc = cached;
        this.docLoading = false;
        if (dialog && !dialog.open) dialog.showModal();
        return;
      }

      this.activeDoc = null;
      this.docLoading = true;
      if (dialog && !dialog.open) dialog.showModal();

      try {
        const res = await fetch(
          `/api/documents/${encodeURIComponent(targetProfile)}/${docId}`
        );
        if (!res.ok) {
          throw new Error(`Документ #${docId} не найден (HTTP ${res.status})`);
        }
        const doc = await res.json();
        this.docCache[key] = doc;
        this.activeDoc = doc;
      } catch (err) {
        this.docError = err instanceof Error ? err.message : String(err);
      } finally {
        this.docLoading = false;
      }
    },

    closeDocModal() {
      const dialog = document.getElementById("docModal");
      if (dialog && dialog.open) dialog.close();
    },

    async copyDocBody() {
      if (!this.activeDoc) return;
      await navigator.clipboard.writeText(this.activeDoc.body);
      this.copiedDoc = true;
      setTimeout(() => {
        this.copiedDoc = false;
      }, 1600);
    },

    openAuthModal() {
      this.accessCodeDraft = this.accessCode;
      const dialog = document.getElementById("authModal");
      if (dialog && !dialog.open) dialog.showModal();
    },

    closeAuthModal() {
      const dialog = document.getElementById("authModal");
      if (dialog && dialog.open) dialog.close();
    },

    saveAccessCode() {
      this.accessCode = this.accessCodeDraft.trim();
      localStorage.setItem("fts5_access_code", this.accessCode);
      this.closeAuthModal();
    },

    async checkLlmStatus(forceRefresh = false) {
      if (this.llmChecking) return;
      this.llmChecking = true;
      try {
        const url = forceRefresh ? "/api/llm/status?refresh=true" : "/api/llm/status";
        const res = await fetch(url);
        if (res.ok) {
          const data = await res.json();
          this.llmStatus = {
            status: data.status || "unreachable",
            model: data.model || this.llmStatus.model || "",
            provider: data.provider || this.llmStatus.provider || "",
            latencyMs: typeof data.latency_ms === "number" ? data.latency_ms : null,
            detail: data.detail || "",
            checkedAt: data.checked_at || "",
          };
        }
      } catch {
        this.llmStatus = {
          ...this.llmStatus,
          status: "unreachable",
          detail: "Не удалось проверить статус LLM.",
        };
      } finally {
        this.llmChecking = false;
      }
    },

    llmStatusLabel() {
      const st = this.llmStatus.status;
      if (this.llmChecking && st === "checking") return "Проверка...";
      if (st === "active") {
        return this.llmStatus.latencyMs !== null
          ? `Активна · ${Math.round(this.llmStatus.latencyMs)} ms`
          : "Активна";
      }
      if (st === "unconfigured") return "Нет ключа";
      if (st === "auth_error") return "Ошибка ключа";
      return "Недоступна";
    },

    llmDotClass() {
      const st = this.llmStatus.status;
      if (st === "active") return "bg-emerald-500";
      if (st === "checking" || st === "unconfigured") return "bg-amber-400";
      return "bg-rose-500";
    },

    adminHeaders(extra = {}) {
      const headers = { ...extra };
      if (this.adminCode) {
        headers["X-Admin-Code"] = this.adminCode;
      }
      return headers;
    },

    async verifyStoredAdminCode() {
      try {
        const res = await fetch("/api/admin/verify", {
          method: "POST",
          headers: this.adminHeaders(),
        });
        this.adminUnlocked = res.ok;
        if (!res.ok) {
          this.adminCode = "";
          sessionStorage.removeItem("fts5_admin_code");
        }
      } catch {
        this.adminUnlocked = false;
      }
    },

    async submitAdminLogin() {
      const code = this.adminCodeDraft.trim();
      if (!code) {
        this.adminAuthError = "Введите пароль администратора.";
        return;
      }
      this.adminVerifying = true;
      this.adminAuthError = "";
      try {
        const res = await fetch("/api/admin/verify", {
          method: "POST",
          headers: { "X-Admin-Code": code },
        });
        if (!res.ok) {
          if (res.status === 429) {
            const data = await res.json().catch(() => null);
            this.adminAuthError = data?.detail || "Слишком много попыток. Попробуйте позже.";
          } else if (res.status === 403) {
            this.adminAuthError = "Управление БЗ отключено на сервере.";
          } else {
            this.adminAuthError = "Неверный пароль администратора.";
          }
          return;
        }
        this.adminCode = code;
        sessionStorage.setItem("fts5_admin_code", code);
        this.adminCodeDraft = "";
        this.showAdminCode = false;
        this.adminUnlocked = true;
        await this.refreshKbProfileData();
      } catch (err) {
        this.adminAuthError = err instanceof Error ? err.message : String(err);
      } finally {
        this.adminVerifying = false;
      }
    },

    logoutAdmin() {
      this.adminCode = "";
      this.adminCodeDraft = "";
      sessionStorage.removeItem("fts5_admin_code");
      if (this.adminAuthRequired) {
        this.adminUnlocked = false;
      }
      this.kbSources = [];
      this.skillContent = "";
      this.kbDocs = [];
      this.kbDocsTotal = 0;
      this.kbDocEditorOpen = false;
      this.pendingEditDocId = null;
      this.adminSessions = [];
      this.adminSessionsTotal = 0;
      this.adminSessionsTotalTurns = 0;
      this.adminSessionsNotFoundTurns = 0;
      this.adminSelectedSession = null;
      this.adminSessionDetailOpen = false;
    },

    async openKbModal(tab = "files", editDocId = null) {
      if (!this.webUploadEnabled) return;
      this.kbTab = tab;
      this.kbProfile = this.selectedProfile || "support";
      this.kbNewProfileMode = false;
      this.kbNewProfileInput = "";
      this.kbUploadError = "";
      this.skillError = "";
      this.skillSaved = false;
      this.kbDeleteConfirm = "";
      this.kbDocsError = "";
      this.kbDocError = "";
      this.kbDocSaved = false;
      this.pendingEditDocId = editDocId;

      const dialog = document.getElementById("kbModal");
      if (dialog && !dialog.open) dialog.showModal();

      if (!this.adminAuthRequired) {
        this.adminUnlocked = true;
      } else if (this.adminCode && !this.adminUnlocked) {
        await this.verifyStoredAdminCode();
      }

      if (this.adminAuthRequired && !this.adminUnlocked) {
        this.showAdminCode = false;
        this.$nextTick(() => {
          const input = document.getElementById("adminCodeInput");
          if (input) input.focus();
        });
      }

      if (this.adminUnlocked) {
        await this.refreshKbProfileData();
      }
    },

    async openEditDocumentFromModal(docId) {
      const targetProfile = this.activeDocProfile || this.selectedProfile || "support";
      this.closeDocModal();
      await this.openKbModal("records", docId);
      if (this.kbProfile !== targetProfile) {
        this.kbProfile = targetProfile;
        this.pendingEditDocId = docId;
        if (this.adminUnlocked) {
          await this.refreshKbProfileData();
        }
      }
    },

    closeKbModal() {
      this.pendingEditDocId = null;
      const dialog = document.getElementById("kbModal");
      if (dialog && dialog.open) dialog.close();
    },

    async onKbProfileChange() {
      this.kbNewProfileMode = false;
      this.kbImportResults = null;
      this.kbUploadError = "";
      this.skillError = "";
      this.skillSaved = false;
      this.skillGenStats = "";
      this.kbDeleteConfirm = "";
      this.kbDocsOffset = 0;
      this.kbDocsQuery = "";
      this.kbDocsCategory = "";
      this.pendingEditDocId = null;
      await this.refreshKbProfileData();
    },

    startNewKbProfile() {
      this.kbNewProfileMode = true;
      this.kbNewProfileInput = "";
      this.kbImportResults = null;
      this.kbUploadError = "";
      this.kbSources = [];
      this.kbDocs = [];
      this.kbDocsTotal = 0;
      this.kbDocsCategories = [];
      this.startNewKbDoc();
      this.skillExists = false;
      this.skillContent = "";
      this.skillGenStats = "";
    },

    confirmNewKbProfile() {
      const clean = this.kbNewProfileInput
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .replace(/^-+|-+$/g, "");
      if (!clean) {
        this.kbUploadError = "Введите имя профиля латиницей (a-z, 0-9, -, _).";
        return;
      }
      this.kbProfile = clean;
      this.kbNewProfileMode = false;
      this.kbUploadError = "";
      this.refreshKbProfileData();
    },

    async refreshKbProfileData() {
      if (!this.adminUnlocked || !this.kbProfile) return;
      const tasks = [this.loadKbSources(), this.loadProfileSkill()];
      if (this.kbTab === "records" || this.pendingEditDocId !== null) {
        tasks.push(this.loadKbDocuments(true));
      }
      if (this.kbTab === "logs") {
        tasks.push(this.loadAdminSessions(true));
      }
      await Promise.all(tasks);
      if (this.pendingEditDocId !== null) {
        await this.openAdminRecordById(this.pendingEditDocId);
        this.pendingEditDocId = null;
      }
    },

    handleKbDrop(event) {
      this.kbDragOver = false;
      const dropped = Array.from(event.dataTransfer?.files || []);
      this.appendKbFiles(dropped);
    },

    handleKbFileInput(event) {
      const picked = Array.from(event.target?.files || []);
      this.appendKbFiles(picked);
      event.target.value = "";
    },

    appendKbFiles(fileList) {
      this.kbUploadError = "";
      const allowed = [".xlsx", ".xlsm", ".csv", ".pdf", ".docx", ".md", ".txt", ".jsonl"];
      const next = [...this.kbSelectedFiles];
      for (const file of fileList) {
        const lower = file.name.toLowerCase();
        const validExt = allowed.some((ext) => lower.endsWith(ext));
        if (!validExt) {
          this.kbUploadError = `Неподдерживаемый формат файла: ${file.name}`;
          continue;
        }
        if (file.size > this.maxUploadMb * 1024 * 1024) {
          this.kbUploadError = `Файл "${file.name}" превышает лимит ${this.maxUploadMb} МБ.`;
          continue;
        }
        const dup = next.some((f) => f.name === file.name && f.size === file.size);
        if (!dup) next.push(file);
      }
      this.kbSelectedFiles = next;
    },

    removeKbFile(idx) {
      this.kbSelectedFiles = this.kbSelectedFiles.filter((_, i) => i !== idx);
    },

    formatBytes(bytes) {
      if (!bytes) return "0 B";
      if (bytes < 1024) return `${bytes} B`;
      if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
      return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    },

    async uploadKbFiles() {
      if (this.kbUploading || this.kbSelectedFiles.length === 0) return;
      if (this.kbNewProfileMode && this.kbNewProfileInput.trim()) {
        this.confirmNewKbProfile();
      }
      const targetProfile = this.kbProfile.trim();
      if (!/^[a-zA-Z0-9_-]+$/.test(targetProfile)) {
        this.kbUploadError = "Имя профиля должно состоять из латинских букв, цифр, - или _.";
        return;
      }

      this.kbUploading = true;
      this.kbUploadError = "";
      this.kbImportResults = null;

      try {
        const formData = new FormData();
        for (const file of this.kbSelectedFiles) {
          formData.append("files", file);
        }
        formData.append("overwrite", String(Boolean(this.kbOverwrite)));
        formData.append("default_category", this.kbDefaultCategory.trim());

        const res = await fetch(
          `/api/profiles/${encodeURIComponent(targetProfile)}/import`,
          {
            method: "POST",
            headers: this.adminHeaders(),
            body: formData,
          }
        );

        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Сессия администратора истекла. Введите пароль снова.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка загрузки (HTTP ${res.status})`);
        }

        const data = await res.json();
        this.kbImportResults = data;
        this.kbSelectedFiles = [];
        this.kbOverwrite = false;

        await Promise.all([this.loadHealthAndProfiles(), this.loadKbSources()]);
        this.selectedProfile = targetProfile;
        localStorage.setItem("fts5_profile", targetProfile);
      } catch (err) {
        this.kbUploadError = err instanceof Error ? err.message : String(err);
      } finally {
        this.kbUploading = false;
      }
    },

    async loadKbSources() {
      if (!this.adminUnlocked || !this.kbProfile) return;
      this.kbSourcesLoading = true;
      try {
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/sources`,
          { headers: this.adminHeaders() }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          return;
        }
        if (res.ok) {
          this.kbSources = await res.json();
        }
      } catch (err) {
        console.error("Failed to load sources:", err);
      } finally {
        this.kbSourcesLoading = false;
      }
    },

    async removeKbSource(sourceFile) {
      if (this.kbDeleteConfirm !== sourceFile) {
        this.kbDeleteConfirm = sourceFile;
        setTimeout(() => {
          if (this.kbDeleteConfirm === sourceFile) this.kbDeleteConfirm = "";
        }, 3500);
        return;
      }
      this.kbDeleteConfirm = "";
      try {
        const url = `/api/profiles/${encodeURIComponent(this.kbProfile)}/sources?source_file=${encodeURIComponent(sourceFile)}`;
        const res = await fetch(url, {
          method: "DELETE",
          headers: this.adminHeaders(),
        });
        if (res.ok) {
          await Promise.all([this.loadKbSources(), this.loadHealthAndProfiles()]);
        }
      } catch (err) {
        this.kbUploadError = err instanceof Error ? err.message : String(err);
      }
    },

    async loadProfileSkill() {
      if (!this.adminUnlocked || !this.kbProfile) return;
      this.skillLoading = true;
      this.skillError = "";
      try {
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/skill`,
          { headers: this.adminHeaders() }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          return;
        }
        if (res.ok) {
          const data = await res.json();
          this.skillExists = Boolean(data.exists);
          this.skillPath = data.path || "";
          this.skillContent = data.content || "";
        }
      } catch (err) {
        this.skillError = err instanceof Error ? err.message : String(err);
      } finally {
        this.skillLoading = false;
      }
    },

    async generateProfileSkillWithAI() {
      if (this.skillGenerating || !this.kbProfile) return;
      this.skillGenerating = true;
      this.skillError = "";
      this.skillSaved = false;
      this.skillGenStats = "";
      try {
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/skill/generate`,
          {
            method: "POST",
            headers: this.adminHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ user_notes: this.skillNotes }),
          }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка генерации (HTTP ${res.status})`);
        }
        const data = await res.json();
        this.skillContent = data.content || "";
        const tok = data.usage?.total_tokens || 0;
        this.skillGenStats = `Черновик создан по ${data.sampled_docs} док.${tok ? ` · ${tok} tok` : ""}. Проверьте и нажмите «Сохранить».`;
      } catch (err) {
        this.skillError = err instanceof Error ? err.message : String(err);
      } finally {
        this.skillGenerating = false;
      }
    },

    async saveProfileSkill() {
      if (this.skillSaving || !this.skillContent.trim() || !this.kbProfile) return;
      this.skillSaving = true;
      this.skillError = "";
      this.skillSaved = false;
      try {
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/skill`,
          {
            method: "PUT",
            headers: this.adminHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ content: this.skillContent }),
          }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка сохранения (HTTP ${res.status})`);
        }
        const data = await res.json();
        this.skillExists = Boolean(data.exists);
        this.skillPath = data.path || "";
        this.skillSaved = true;
        await this.loadHealthAndProfiles();
        setTimeout(() => {
          this.skillSaved = false;
        }, 2500);
      } catch (err) {
        this.skillError = err instanceof Error ? err.message : String(err);
      } finally {
        this.skillSaving = false;
      }
    },

    useKbProfileInChat() {
      if (this.kbProfile) {
        this.selectedProfile = this.kbProfile;
        localStorage.setItem("fts5_profile", this.selectedProfile);
        this.resetThreadView();
      }
      this.closeKbModal();
    },

    searchKbDocumentsDebounced() {
      clearTimeout(this.kbDocsTimer);
      this.kbDocsTimer = setTimeout(() => {
        this.loadKbDocuments(true);
      }, 240);
    },

    async loadKbDocuments(resetOffset = false) {
      if (!this.adminUnlocked || !this.kbProfile) return;
      if (resetOffset) this.kbDocsOffset = 0;
      this.kbDocsLoading = true;
      this.kbDocsError = "";
      try {
        const params = new URLSearchParams({
          limit: String(this.kbDocsLimit),
          offset: String(this.kbDocsOffset),
        });
        if (this.kbDocsQuery.trim()) params.set("q", this.kbDocsQuery.trim());
        if (this.kbDocsCategory.trim()) params.set("category", this.kbDocsCategory.trim());
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/documents?${params.toString()}`,
          { headers: this.adminHeaders() }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка загрузки записей (HTTP ${res.status})`);
        }
        const data = await res.json();
        this.kbDocs = Array.isArray(data.items) ? data.items : [];
        this.kbDocsTotal = Number(data.total || 0);
        this.kbDocsCategories = Array.isArray(data.categories) ? data.categories : [];
        if (this.kbDocForm.id) {
          const match = this.kbDocs.find((d) => d.id === this.kbDocForm.id);
          if (match) this.selectKbDoc(match, false);
        } else if (this.kbDocs.length > 0 && !this.kbDocEditorOpen && !this.kbDocForm.title) {
          this.selectKbDoc(this.kbDocs[0], false);
        }
      } catch (err) {
        this.kbDocsError = err instanceof Error ? err.message : String(err);
      } finally {
        this.kbDocsLoading = false;
      }
    },

    async openAdminRecordById(docId) {
      const existing = this.kbDocs.find((d) => d.id === docId);
      if (existing) {
        this.selectKbDoc(existing, true);
        return;
      }
      this.kbDocsQuery = String(docId);
      this.kbDocsCategory = "";
      await this.loadKbDocuments(true);
      const loaded = this.kbDocs.find((d) => d.id === docId) || this.kbDocs[0];
      if (loaded) {
        this.selectKbDoc(loaded, true);
      }
    },

    selectKbDoc(doc, openMobileEditor = true) {
      const cats = Array.isArray(doc.categories) && doc.categories.length
        ? doc.categories
        : String(doc.category || "").split(",").map((s) => s.trim()).filter(Boolean);
      this.kbDocForm = {
        id: doc.id,
        title: doc.title || "",
        categoriesText: cats.join("\n"),
        tags: doc.tags || "",
        body: doc.body || "",
        source_file: doc.source_file || "manual",
        updated_at: doc.updated_at || "",
      };
      this.kbDocSaved = false;
      this.kbDocError = "";
      this.kbDocDeleteConfirm = false;
      if (openMobileEditor) this.kbDocEditorOpen = true;
    },

    startNewKbDoc() {
      this.kbDocForm = {
        id: null,
        title: "",
        categoriesText: this.kbDocsCategory || "",
        tags: "",
        body: "",
        source_file: "manual",
        updated_at: "",
      };
      this.kbDocSaved = false;
      this.kbDocError = "";
      this.kbDocDeleteConfirm = false;
      this.kbDocEditorOpen = true;
    },

    addCategoryChipToForm(cat) {
      const current = this.kbDocForm.categoriesText
        .split(/[\n,;]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!current.some((c) => c.toLowerCase() === cat.toLowerCase())) {
        current.push(cat);
        this.kbDocForm.categoriesText = current.join("\n");
      }
    },

    async saveKbDoc() {
      if (this.kbDocSaving || !this.kbProfile) return;
      const title = this.kbDocForm.title.trim();
      const body = this.kbDocForm.body.trim();
      if (!title || !body) {
        this.kbDocError = "Заполните заголовок/вопрос и текст ответа.";
        return;
      }
      const categories = this.kbDocForm.categoriesText
        .split(/[\n,;]+/)
        .map((s) => s.trim())
        .filter(Boolean);

      this.kbDocSaving = true;
      this.kbDocError = "";
      this.kbDocSaved = false;
      try {
        const isEdit = this.kbDocForm.id !== null;
        const url = isEdit
          ? `/api/profiles/${encodeURIComponent(this.kbProfile)}/documents/${this.kbDocForm.id}`
          : `/api/profiles/${encodeURIComponent(this.kbProfile)}/documents`;
        const res = await fetch(url, {
          method: isEdit ? "PUT" : "POST",
          headers: this.adminHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({
            title,
            body,
            categories,
            category: categories.join(", "),
            tags: this.kbDocForm.tags.trim(),
            source_file: this.kbDocForm.source_file.trim() || "manual",
          }),
        });
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка сохранения (HTTP ${res.status})`);
        }
        const saved = await res.json();
        delete this.docCache[`${this.kbProfile}:${saved.id}`];
        this.selectKbDoc(saved, true);
        this.kbDocSaved = true;
        setTimeout(() => {
          this.kbDocSaved = false;
        }, 2500);
        await Promise.all([
          this.loadKbDocuments(false),
          this.loadHealthAndProfiles(),
          this.loadKbSources(),
        ]);
      } catch (err) {
        this.kbDocError = err instanceof Error ? err.message : String(err);
      } finally {
        this.kbDocSaving = false;
      }
    },

    async deleteKbDoc() {
      const targetId = this.kbDocForm.id;
      if (targetId === null || !this.kbProfile) return;
      if (!this.kbDocDeleteConfirm) {
        this.kbDocDeleteConfirm = true;
        setTimeout(() => {
          if (this.kbDocForm.id === targetId) this.kbDocDeleteConfirm = false;
        }, 3500);
        return;
      }
      this.kbDocDeleteConfirm = false;
      this.kbDocError = "";
      try {
        const res = await fetch(
          `/api/profiles/${encodeURIComponent(this.kbProfile)}/documents/${targetId}`,
          {
            method: "DELETE",
            headers: this.adminHeaders(),
          }
        );
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка удаления (HTTP ${res.status})`);
        }
        delete this.docCache[`${this.kbProfile}:${targetId}`];
        this.startNewKbDoc();
        this.kbDocEditorOpen = false;
        await Promise.all([
          this.loadKbDocuments(false),
          this.loadHealthAndProfiles(),
          this.loadKbSources(),
        ]);
      } catch (err) {
        this.kbDocError = err instanceof Error ? err.message : String(err);
      }
    },

    formatIsoDateTime(isoStr) {
      if (!isoStr) return "";
      const date = new Date(isoStr);
      if (Number.isNaN(date.getTime())) return String(isoStr);
      return date.toLocaleString("ru-RU", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
    },

    searchAdminSessionsDebounced() {
      clearTimeout(this.adminLogsTimer);
      this.adminLogsTimer = setTimeout(() => {
        this.loadAdminSessions(true);
      }, 240);
    },

    async loadAdminSessions(resetOffset = false) {
      if (!this.adminUnlocked) return;
      if (resetOffset) this.adminLogsOffset = 0;
      this.adminLogsLoading = true;
      this.adminLogsError = "";
      try {
        const params = new URLSearchParams({
          limit: String(this.adminLogsLimit),
          offset: String(this.adminLogsOffset),
        });
        if (this.adminLogsQuery.trim()) params.set("q", this.adminLogsQuery.trim());
        if (this.adminLogsProfile.trim()) params.set("profile", this.adminLogsProfile.trim());
        if (this.adminLogsChannel.trim()) params.set("channel", this.adminLogsChannel.trim());
        if (this.adminLogsStatus.trim()) params.set("status", this.adminLogsStatus.trim());
        const res = await fetch(`/api/admin/sessions?${params.toString()}`, {
          headers: this.adminHeaders(),
        });
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка загрузки логов (HTTP ${res.status})`);
        }
        const data = await res.json();
        this.adminSessions = Array.isArray(data.items) ? data.items : [];
        this.adminSessionsTotal = Number(data.total || 0);
        this.adminSessionsTotalTurns = Number(data.total_turns || 0);
        this.adminSessionsNotFoundTurns = Number(data.not_found_turns || 0);
        this.adminLogsProfiles = Array.isArray(data.profiles) ? data.profiles : [];

        if (this.adminSelectedSession?.thread_id) {
          const stillVisible = this.adminSessions.some(
            (s) => s.thread_id === this.adminSelectedSession.thread_id
          );
          if (stillVisible) {
            await this.selectAdminSession(this.adminSelectedSession.thread_id, false);
          } else if (this.adminSessions.length > 0) {
            await this.selectAdminSession(this.adminSessions[0].thread_id, false);
          } else {
            this.adminSelectedSession = null;
          }
        } else if (this.adminSessions.length > 0) {
          await this.selectAdminSession(this.adminSessions[0].thread_id, false);
        }
      } catch (err) {
        this.adminLogsError = err instanceof Error ? err.message : String(err);
      } finally {
        this.adminLogsLoading = false;
      }
    },

    async selectAdminSession(threadId, openMobileDetail = true) {
      if (!this.adminUnlocked || !threadId) return;
      this.adminSessionDetailLoading = true;
      this.adminLogsError = "";
      if (openMobileDetail) this.adminSessionDetailOpen = true;
      try {
        const res = await fetch(`/api/admin/sessions/${encodeURIComponent(threadId)}`, {
          headers: this.adminHeaders(),
        });
        if (res.status === 401) {
          this.adminUnlocked = false;
          throw new Error("Требуется авторизация администратора.");
        }
        if (!res.ok) {
          const data = await res.json().catch(() => null);
          throw new Error(data?.detail || `Ошибка загрузки сессии (HTTP ${res.status})`);
        }
        this.adminSelectedSession = await res.json();
      } catch (err) {
        this.adminLogsError = err instanceof Error ? err.message : String(err);
      } finally {
        this.adminSessionDetailLoading = false;
      }
    },
  };
}

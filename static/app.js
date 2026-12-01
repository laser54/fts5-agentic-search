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
    docLoading: false,
    docError: "",
    copiedDoc: false,

    followUpSuggestions: [
      "Какие есть исключения?",
      "Суммируй условия по пунктам",
      "Какие документы нужны от клиента?",
    ],

    async init() {
      document.documentElement.setAttribute("data-theme", this.theme);
      localStorage.setItem("fts5_thread_id", this.threadId);
      this.loadConversations();
      this.restoreActiveConversation();
      await this.loadHealthAndProfiles();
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

    renderAnswer(text) {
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

    async openDocument(docId) {
      const dialog = document.getElementById("docModal");
      const key = `${this.selectedProfile}:${docId}`;
      const cached = this.docCache[key];

      this.docError = "";
      this.copiedDoc = false;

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
          `/api/documents/${encodeURIComponent(this.selectedProfile)}/${docId}`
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
  };
}

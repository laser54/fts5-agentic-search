function agenticSearchApp() {
  return {
    theme: localStorage.getItem("fts5_theme") || "dark",
    activeTab: "chat",
    profiles: [],
    selectedProfile: localStorage.getItem("fts5_profile") || "support",
    threadId:
      localStorage.getItem("fts5_thread_id") ||
      (crypto.randomUUID ? crypto.randomUUID() : String(Date.now())),
    authRequired: false,
    accessCode: localStorage.getItem("fts5_access_code") || "",
    accessCodeDraft: "",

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

    evalData: null,

    starterPrompts: [
      {
        title: "Прямой вопрос по срокам",
        tag: "FTS5 + BM25",
        query: "В какой срок можно вернуть товар надлежащего качества?",
      },
      {
        title: "Запрос с опечаткой",
        tag: "Trigram fallback",
        query: "Возврат подарочного сертефиката",
      },
      {
        title: "Разговорный сленг",
        tag: "Skill rewrite",
        query: "Клиент потерял квитанцию, как оформить возврат без чека?",
      },
      {
        title: "Сложное условие / B2B",
        tag: "Verify thresholds",
        query: "Работает ли правило 14 дней для юридических лиц?",
      },
    ],

    followUpSuggestions: [
      "Какие есть исключения?",
      "Суммируй условия по пунктам",
      "Какие документы нужны от клиента?",
    ],

    async init() {
      document.documentElement.setAttribute("data-theme", this.theme);
      localStorage.setItem("fts5_thread_id", this.threadId);
      await this.loadHealthAndProfiles();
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
      localStorage.setItem("fts5_profile", this.selectedProfile);
      this.newQuestion();
    },

    newQuestion() {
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

    async switchToEvals() {
      this.activeTab = "evals";
      if (!this.evalData) await this.loadLatestEval();
    },

    async loadLatestEval() {
      try {
        const res = await fetch("/api/evals/latest");
        if (res.ok) this.evalData = await res.json();
      } catch (err) {
        console.error("Failed to load evals:", err);
      }
    },

    formatPct(val) {
      if (typeof val !== "number") return "—";
      return `${(val * 100).toFixed(1)}%`;
    },
  };
}

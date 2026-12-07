(() => {
  "use strict";

  const app = window.__fts5App;
  const st = app.state;
  const esc = app.escapeHtml;
  const dlg = document.getElementById("kbModal");
  const ALLOWED_EXT = [".xlsx", ".xlsm", ".csv", ".pdf", ".docx", ".md", ".txt", ".jsonl"];

  const adm = {
    tab: "files",
    profile: st.selectedProfile || "support",
    newProfMode: false,
    newProfName: "",
    showCode: false,
    authErr: "",
    verifying: false,
    files: [],
    overwrite: false,
    defCat: "",
    uploading: false,
    uploadErr: "",
    importRes: null,
    sources: [],
    srcLoading: false,
    delSrcConfirm: "",
    docs: [],
    docsTotal: 0,
    docsCats: [],
    docsLoading: false,
    docsErr: "",
    docsQuery: "",
    docsCat: "",
    docsOffset: 0,
    docsLimit: 25,
    docsTimer: null,
    editorOpen: false,
    pendingDocId: null,
    form: { id: null, title: "", catsText: "", tags: "", body: "", source_file: "manual", updated_at: "" },
    docSaving: false,
    docSaved: false,
    docErr: "",
    docDelConfirm: false,
    skillExists: false,
    skillPath: "",
    skillContent: "",
    skillLoading: false,
    skillSaving: false,
    skillSaved: false,
    skillErr: "",
    skillNotes: "",
    skillGen: false,
    skillStats: "",
  };

  function handle401(res) {
    if (res.status !== 401) return false;
    st.adminUnlocked = false;
    st.adminCode = "";
    sessionStorage.removeItem("fts5_admin_code");
    app.renderHeaderAndComposer();
    render();
    return true;
  }

  function resetForm(doc = null) {
    const cats = doc ? (doc.categories?.length ? doc.categories : String(doc.category || "").split(",").map((s) => s.trim()).filter(Boolean)) : [];
    adm.form = doc
      ? { id: doc.id, title: doc.title || "", catsText: cats.join("\n"), tags: doc.tags || "", body: doc.body || "", source_file: doc.source_file || "manual", updated_at: doc.updated_at || "" }
      : { id: null, title: "", catsText: adm.docsCat || "", tags: "", body: "", source_file: "manual", updated_at: "" };
    adm.docSaved = false;
    adm.docErr = "";
    adm.docDelConfirm = false;
  }

  async function loadSources() {
    if (!st.adminUnlocked || !adm.profile) return;
    adm.srcLoading = true;
    render();
    try {
      const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/sources`, { headers: app.adminHeaders() });
      if (handle401(res)) return;
      if (res.ok) adm.sources = await res.json();
    } finally {
      adm.srcLoading = false;
      render();
    }
  }

  async function loadDocs(resetOffset = false) {
    if (!st.adminUnlocked || !adm.profile) return;
    if (resetOffset) adm.docsOffset = 0;
    adm.docsLoading = true;
    adm.docsErr = "";
    render();
    try {
      const p = new URLSearchParams({ limit: String(adm.docsLimit), offset: String(adm.docsOffset) });
      if (adm.docsQuery.trim()) p.set("q", adm.docsQuery.trim());
      if (adm.docsCat.trim()) p.set("category", adm.docsCat.trim());
      const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/documents?${p}`, { headers: app.adminHeaders() });
      if (handle401(res)) return;
      if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
      const d = await res.json();
      adm.docs = Array.isArray(d.items) ? d.items : [];
      adm.docsTotal = Number(d.total || 0);
      adm.docsCats = Array.isArray(d.categories) ? d.categories : [];
      if (adm.form.id) {
        const match = adm.docs.find((x) => x.id === adm.form.id);
        if (match) resetForm(match);
      } else if (adm.docs.length && !adm.editorOpen && !adm.form.title) {
        resetForm(adm.docs[0]);
      }
    } catch (err) {
      adm.docsErr = err.message || String(err);
    } finally {
      adm.docsLoading = false;
      render();
    }
  }

  async function openRecordById(docId) {
    let hit = adm.docs.find((d) => d.id === docId);
    if (!hit) {
      adm.docsQuery = String(docId);
      adm.docsCat = "";
      await loadDocs(true);
      hit = adm.docs.find((d) => d.id === docId) || adm.docs[0];
    }
    if (hit) {
      resetForm(hit);
      adm.editorOpen = true;
      render();
    }
  }

  async function loadSkill() {
    if (!st.adminUnlocked || !adm.profile) return;
    adm.skillLoading = true;
    adm.skillErr = "";
    render();
    try {
      const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/skill`, { headers: app.adminHeaders() });
      if (handle401(res)) return;
      if (res.ok) {
        const d = await res.json();
        adm.skillExists = Boolean(d.exists);
        adm.skillPath = d.path || "";
        adm.skillContent = d.content || "";
      }
    } catch (err) {
      adm.skillErr = err.message || String(err);
    } finally {
      adm.skillLoading = false;
      render();
    }
  }

  async function refreshProfileData() {
    if (!st.adminUnlocked || !adm.profile) return;
    const tasks = [loadSources(), loadSkill()];
    if (adm.tab === "records" || adm.pendingDocId !== null) tasks.push(loadDocs(true));
    await Promise.all(tasks);
    if (adm.pendingDocId !== null) {
      const id = adm.pendingDocId;
      adm.pendingDocId = null;
      await openRecordById(id);
    }
  }

  function addFiles(list) {
    adm.uploadErr = "";
    for (const f of list) {
      const low = f.name.toLowerCase();
      if (!ALLOWED_EXT.some((ext) => low.endsWith(ext))) { adm.uploadErr = `Неподдерживаемый формат: ${f.name}`; continue; }
      if (f.size > st.maxUploadMb * 1048576) { adm.uploadErr = `Файл "${f.name}" больше ${st.maxUploadMb} МБ`; continue; }
      if (!adm.files.some((x) => x.name === f.name && x.size === f.size)) adm.files.push(f);
    }
    render();
  }

  async function uploadFiles() {
    if (adm.uploading || !adm.files.length) return;
    if (adm.newProfMode && adm.newProfName.trim()) {
      const clean = adm.newProfName.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
      if (clean) { adm.profile = clean; adm.newProfMode = false; }
    }
    if (!/^[a-zA-Z0-9_-]+$/.test(adm.profile)) {
      adm.uploadErr = "Имя профиля: только латиница, цифры, - и _.";
      return render();
    }
    adm.uploading = true;
    adm.uploadErr = "";
    adm.importRes = null;
    render();
    try {
      const fd = new FormData();
      adm.files.forEach((f) => fd.append("files", f));
      fd.append("overwrite", String(Boolean(adm.overwrite)));
      fd.append("default_category", adm.defCat.trim());
      const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/import`, { method: "POST", headers: app.adminHeaders(), body: fd });
      if (handle401(res)) throw new Error("Сессия администратора истекла.");
      if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
      adm.importRes = await res.json();
      adm.files = [];
      adm.overwrite = false;
      await Promise.all([app.loadHealthAndProfiles(), loadSources()]);
      app.selectProfileAndReset(adm.profile);
    } catch (err) {
      adm.uploadErr = err.message || String(err);
    } finally {
      adm.uploading = false;
      render();
    }
  }

  async function saveDoc() {
    if (adm.docSaving || !adm.profile) return;
    const title = adm.form.title.trim();
    const body = adm.form.body.trim();
    if (!title || !body) { adm.docErr = "Заполните заголовок и текст ответа."; return render(); }
    const categories = adm.form.catsText.split(/[\n,;]+/).map((s) => s.trim()).filter(Boolean);
    adm.docSaving = true;
    adm.docErr = "";
    adm.docSaved = false;
    render();
    try {
      const isEdit = adm.form.id !== null;
      const url = isEdit
        ? `/api/profiles/${encodeURIComponent(adm.profile)}/documents/${adm.form.id}`
        : `/api/profiles/${encodeURIComponent(adm.profile)}/documents`;
      const res = await fetch(url, {
        method: isEdit ? "PUT" : "POST",
        headers: app.adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          title, body, categories, category: categories.join(", "),
          tags: adm.form.tags.trim(), source_file: adm.form.source_file.trim() || "manual",
        }),
      });
      if (handle401(res)) throw new Error("Требуется авторизация администратора.");
      if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
      const saved = await res.json();
      app.invalidateDocCache(adm.profile, saved.id);
      resetForm(saved);
      adm.editorOpen = true;
      adm.docSaved = true;
      setTimeout(() => { adm.docSaved = false; render(); }, 2500);
      await Promise.all([loadDocs(false), app.loadHealthAndProfiles(), loadSources()]);
    } catch (err) {
      adm.docErr = err.message || String(err);
    } finally {
      adm.docSaving = false;
      render();
    }
  }

  async function deleteDoc() {
    const id = adm.form.id;
    if (id === null || !adm.profile) return;
    if (!adm.docDelConfirm) {
      adm.docDelConfirm = true;
      render();
      setTimeout(() => { if (adm.form.id === id) { adm.docDelConfirm = false; render(); } }, 3500);
      return;
    }
    adm.docDelConfirm = false;
    try {
      const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/documents/${id}`, { method: "DELETE", headers: app.adminHeaders() });
      if (handle401(res)) throw new Error("Требуется авторизация администратора.");
      if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
      app.invalidateDocCache(adm.profile, id);
      resetForm(null);
      adm.editorOpen = false;
      await Promise.all([loadDocs(false), app.loadHealthAndProfiles(), loadSources()]);
    } catch (err) {
      adm.docErr = err.message || String(err);
      render();
    }
  }

  function renderGate() {
    dlg.innerHTML = `<div class="dlg-head">
      <div><h2 style="margin:0;font-size:0.98rem;">Управление базой знаний</h2><div class="sh-text-muted" style="font-size:0.75rem;">Доступ защищён паролем администратора</div></div>
      <button type="button" id="admClose" class="sh-btn sh-btn-ghost sh-btn-icon">✕</button>
    </div>
    <form id="admLoginForm" class="dlg-body" style="max-width:420px;margin:1rem auto;width:100%;">
      <div class="field">
        <label class="field-label" for="adminCodeInput">Пароль администратора (ADMIN_ACCESS_CODE)</label>
        <div class="row">
          <input id="adminCodeInput" type="${adm.showCode ? "text" : "password"}" class="input grow" autocomplete="current-password" placeholder="Введите пароль">
          <button type="button" id="admToggleVis" class="sh-btn sh-btn-secondary">${adm.showCode ? "Скрыть" : "Показать"}</button>
        </div>
      </div>
      ${adm.authErr ? `<div class="alert-err" style="margin-top:0.65rem;">${esc(adm.authErr)}</div>` : ""}
      <div class="row" style="justify-content:flex-end;margin-top:0.9rem;">
        <button type="submit" class="sh-btn sh-btn-primary" ${adm.verifying ? "disabled" : ""}>${adm.verifying ? "Проверка..." : "Войти"}</button>
      </div>
    </form>`;

    dlg.querySelector("#admClose").onclick = () => dlg.close();
    dlg.querySelector("#admToggleVis").onclick = () => { adm.showCode = !adm.showCode; render(); };
    dlg.querySelector("#admLoginForm").onsubmit = async (e) => {
      e.preventDefault();
      const code = dlg.querySelector("#adminCodeInput").value.trim();
      if (!code) { adm.authErr = "Введите пароль администратора."; return render(); }
      adm.verifying = true;
      adm.authErr = "";
      render();
      try {
        const res = await fetch("/api/admin/verify", { method: "POST", headers: { "X-Admin-Code": code } });
        if (!res.ok) {
          const d = await res.json().catch(() => null);
          adm.authErr = res.status === 429 ? (d?.detail || "Слишком много попыток.") : res.status === 403 ? "Управление БЗ отключено на сервере." : "Неверный пароль администратора.";
          return;
        }
        st.adminCode = code;
        sessionStorage.setItem("fts5_admin_code", code);
        st.adminUnlocked = true;
        app.renderHeaderAndComposer();
        await refreshProfileData();
      } catch (err) {
        adm.authErr = err.message || String(err);
      } finally {
        adm.verifying = false;
        render();
      }
    };
  }

  function renderFilesTab() {
    const queue = adm.files.length ? `<div class="row wrap" style="margin-top:0.6rem;">${adm.files.map((f, i) => `<span class="chip">${esc(f.name)} (${app.formatBytes(f.size)}) <button type="button" data-rm-file="${i}" style="border:0;background:none;cursor:pointer;padding:0;">✕</button></span>`).join("")}</div>` : "";
    const rep = adm.importRes ? `<div class="alert-ok" style="margin-top:0.65rem;">Импортировано записей: <strong>${adm.importRes.total_imported ?? adm.importRes.imported ?? 0}</strong>${Array.isArray(adm.importRes.results) ? ` (${adm.importRes.results.map((r) => `${esc(r.filename)}: ${r.imported}`).join(", ")})` : ""}</div>` : "";
    const rows = adm.sources.length
      ? adm.sources.map((s) => `<tr><td class="font-mono">${esc(s.source_file)}</td><td class="tabular-nums">${s.doc_count}</td><td><button type="button" class="sh-btn sh-btn-sm ${adm.delSrcConfirm === s.source_file ? "sh-btn-danger" : "sh-btn-ghost"}" data-del-src="${esc(s.source_file)}">${adm.delSrcConfirm === s.source_file ? "Точно удалить?" : "Удалить"}</button></td></tr>`).join("")
      : `<tr><td colspan="3" class="sh-text-muted">${adm.srcLoading ? "Загрузка..." : "Загруженных источников пока нет."}</td></tr>`;

    return `<div id="admDropzone" class="sh-dropzone">
      <div style="font-weight:500;">Перетащите файлы сюда или нажмите для выбора</div>
      <div class="sh-text-muted" style="font-size:0.74rem;margin-top:0.25rem;">Поддерживаются: .xlsx, .xlsm, .csv, .pdf, .docx, .md, .txt, .jsonl (до ${st.maxUploadMb} МБ)</div>
      <input id="admFileInput" type="file" multiple hidden accept=".xlsx,.xlsm,.csv,.pdf,.docx,.md,.txt,.jsonl">
    </div>
    ${queue}
    <div class="row wrap" style="margin-top:0.75rem;">
      <input id="admDefCat" class="input" style="max-width:240px;" placeholder="Категория по умолчанию" value="${esc(adm.defCat)}">
      <label class="row" style="font-size:0.78rem;cursor:pointer;"><input id="admOverwrite" type="checkbox" ${adm.overwrite ? "checked" : ""}> Перезаписать профиль</label>
      <button id="admUploadBtn" type="button" class="sh-btn sh-btn-primary" ${adm.uploading || !adm.files.length ? "disabled" : ""}>${adm.uploading ? "Загрузка..." : "Загрузить в БЗ"}</button>
    </div>
    ${adm.uploadErr ? `<div class="alert-err" style="margin-top:0.65rem;">${esc(adm.uploadErr)}</div>` : ""}
    ${rep}
    <h3 style="margin:1.1rem 0 0.4rem;font-size:0.84rem;">Источники профиля</h3>
    <table class="src-table"><thead><tr><th>Файл</th><th>Записей</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
  }

  function renderRecordsTab() {
    const items = adm.docs.map((d) => `<button type="button" class="kb-item${adm.form.id === d.id ? " is-selected" : ""}" data-pick-doc="${d.id}">
      <div class="row-between"><span class="font-mono" style="font-size:0.72rem;font-weight:600;">#${d.id}</span><span class="sh-text-muted truncate" style="font-size:0.7rem;">${esc(d.category || "Без категории")}</span></div>
      <div class="truncate" style="font-size:0.78rem;font-weight:500;margin-top:0.15rem;">${esc(d.title)}</div>
    </button>`).join("");

    const catOpts = [`<option value="">Все категории</option>`].concat(adm.docsCats.map((c) => `<option value="${esc(c)}"${adm.docsCat === c ? " selected" : ""}>${esc(c)}</option>`)).join("");
    const chips = adm.docsCats.slice(0, 12).map((c) => `<button type="button" class="chip" data-add-cat="${esc(c)}">+ ${esc(c)}</button>`).join("");
    const endIdx = Math.min(adm.docsOffset + adm.docs.length, adm.docsTotal);

    return `<div class="kb-grid${adm.editorOpen ? " kb-mobile-editor" : ""}">
      <div class="kb-list">
        <div class="row"><input id="admDocsQ" class="input grow" placeholder="Поиск по #id, заголовку, тексту..." value="${esc(adm.docsQuery)}"><button id="admNewDoc" type="button" class="sh-btn sh-btn-primary sh-btn-sm">+ Новая</button></div>
        <select id="admDocsCat" class="select">${catOpts}</select>
        ${adm.docsErr ? `<div class="alert-err">${esc(adm.docsErr)}</div>` : ""}
        <div class="kb-items thin-scroll">${adm.docsLoading ? `<div class="sh-text-muted" style="padding:0.5rem;">Загрузка...</div>` : (items || `<div class="sh-text-muted" style="padding:0.5rem;">Ничего не найдено</div>`)}</div>
        <div class="row-between" style="font-size:0.74rem;padding-top:0.25rem;">
          <span class="sh-text-muted tabular-nums">${adm.docsTotal ? `${adm.docsOffset + 1}–${endIdx} из ${adm.docsTotal}` : "0"}</span>
          <div class="row">
            <button id="admPrev" type="button" class="sh-btn sh-btn-secondary sh-btn-sm" ${adm.docsOffset <= 0 ? "disabled" : ""}>←</button>
            <button id="admNext" type="button" class="sh-btn sh-btn-secondary sh-btn-sm" ${adm.docsOffset + adm.docsLimit >= adm.docsTotal ? "disabled" : ""}>→</button>
          </div>
        </div>
      </div>
      <div class="kb-editor">
        <div class="row-between wrap">
          <div class="row">
            <button id="admMobileBack" type="button" class="sh-btn sh-btn-secondary sh-btn-sm kb-mobile-back">← Список</button>
            <strong style="font-size:0.86rem;">${adm.form.id ? `Запись #${adm.form.id}` : "Новая запись"}</strong>
          </div>
          ${adm.form.updated_at ? `<span class="sh-text-muted" style="font-size:0.72rem;">Обновлена: ${esc(adm.form.updated_at)}</span>` : ""}
        </div>
        <div class="field"><label class="field-label">Заголовок / вопрос</label><input id="fTitle" class="input" value="${esc(adm.form.title)}"></div>
        <div class="field"><label class="field-label">Категории (каждая с новой строки или через запятую)</label><textarea id="fCats" class="textarea" style="min-height:3.6rem;">${esc(adm.form.catsText)}</textarea></div>
        ${chips ? `<div class="row wrap">${chips}</div>` : ""}
        <div class="row wrap">
          <div class="field grow"><label class="field-label">Теги</label><input id="fTags" class="input" value="${esc(adm.form.tags)}"></div>
          <div class="field grow"><label class="field-label">Источник (source_file)</label><input id="fSource" class="input" value="${esc(adm.form.source_file)}"></div>
        </div>
        <div class="field"><label class="field-label">Текст документа / ответа</label><textarea id="fBody" class="textarea" style="min-height:9rem;">${esc(adm.form.body)}</textarea></div>
        ${adm.docErr ? `<div class="alert-err">${esc(adm.docErr)}</div>` : ""}
        ${adm.docSaved ? `<div class="alert-ok">Сохранено и проиндексировано в FTS5.</div>` : ""}
        <div class="row-between wrap">
          ${adm.form.id ? `<button id="admDelDoc" type="button" class="sh-btn sh-btn-danger sh-btn-sm">${adm.docDelConfirm ? "Подтвердить удаление" : "Удалить запись"}</button>` : `<span></span>`}
          <button id="admSaveDoc" type="button" class="sh-btn sh-btn-primary" ${adm.docSaving ? "disabled" : ""}>${adm.docSaving ? "Сохранение..." : "Сохранить запись"}</button>
        </div>
      </div>
    </div>`;
  }

  function renderSkillTab() {
    return `<div class="row-between wrap" style="margin-bottom:0.65rem;">
      <div class="row wrap"><span class="sh-badge ${adm.skillExists ? "sh-badge-success" : "sh-badge-warning"}">${adm.skillExists ? "SKILL.md активен" : "Не создан"}</span><span class="font-mono sh-text-muted" style="font-size:0.74rem;">${esc(adm.skillPath)}</span></div>
      ${adm.skillStats ? `<span class="sh-text-muted" style="font-size:0.75rem;">${esc(adm.skillStats)}</span>` : ""}
    </div>
    <div class="row wrap" style="margin-bottom:0.65rem;">
      <input id="admSkillNotes" class="input grow" placeholder="Пожелания для ИИ (термины, категории, правила)..." value="${esc(adm.skillNotes)}">
      <button id="admGenSkill" type="button" class="sh-btn sh-btn-secondary" ${adm.skillGen ? "disabled" : ""}>${adm.skillGen ? "Генерация..." : "Сгенерировать ИИ"}</button>
    </div>
    <textarea id="admSkillText" class="textarea font-mono" style="min-height:280px;font-size:0.78rem;">${esc(adm.skillLoading ? "Загрузка..." : adm.skillContent)}</textarea>
    ${adm.skillErr ? `<div class="alert-err" style="margin-top:0.6rem;">${esc(adm.skillErr)}</div>` : ""}
    ${adm.skillSaved ? `<div class="alert-ok" style="margin-top:0.6rem;">SKILL.md сохранён.</div>` : ""}
    <div class="row" style="justify-content:flex-end;margin-top:0.7rem;">
      <button id="admSaveSkill" type="button" class="sh-btn sh-btn-primary" ${adm.skillSaving ? "disabled" : ""}>${adm.skillSaving ? "Сохранение..." : "Сохранить SKILL.md"}</button>
    </div>`;
  }

  function render() {
    const activeEl = dlg.contains(document.activeElement) ? document.activeElement : null;
    const focusId = activeEl?.id || "";
    const selStart = activeEl && typeof activeEl.selectionStart === "number" ? activeEl.selectionStart : null;
    const selEnd = activeEl && typeof activeEl.selectionEnd === "number" ? activeEl.selectionEnd : null;

    if (st.adminAuthRequired && !st.adminUnlocked) return renderGate();

    const profs = [...new Set([...st.profiles.map((p) => p.id), adm.profile].filter(Boolean))];
    const profCtrl = adm.newProfMode
      ? `<div class="row"><input id="admNewProfIn" class="input" style="width:150px;" placeholder="имя_профиля" value="${esc(adm.newProfName)}"><button id="admNewProfOk" type="button" class="sh-btn sh-btn-primary sh-btn-sm">OK</button><button id="admNewProfCancel" type="button" class="sh-btn sh-btn-ghost sh-btn-sm">✕</button></div>`
      : `<div class="row"><select id="admProfSel" class="select select-sm">${profs.map((p) => `<option value="${esc(p)}"${p === adm.profile ? " selected" : ""}>${esc(p)}</option>`).join("")}</select><button id="admNewProfBtn" type="button" class="sh-btn sh-btn-secondary sh-btn-sm">+ Новый</button></div>`;

    const body = adm.tab === "files" ? renderFilesTab() : adm.tab === "records" ? renderRecordsTab() : renderSkillTab();

    dlg.innerHTML = `<div class="dlg-head">
      <div class="row wrap grow">
        <strong style="font-size:0.95rem;">Управление БЗ</strong>
        ${profCtrl}
        <button id="admUseChat" type="button" class="sh-btn sh-btn-outline sh-btn-sm">В чат</button>
      </div>
      <div class="row">
        ${st.adminAuthRequired ? `<button id="admLogout" type="button" class="sh-btn sh-btn-ghost sh-btn-sm">Выйти</button>` : ""}
        <button id="admClose" type="button" class="sh-btn sh-btn-ghost sh-btn-icon">✕</button>
      </div>
    </div>
    <div class="kb-tabs">
      ${[["files", "Файлы и источники"], ["records", "Записи БД"], ["skill", "Скилл (SKILL.md)"]].map(([k, t]) => `<button type="button" class="kb-tab${adm.tab === k ? " is-active" : ""}" data-tab="${k}">${t}</button>`).join("")}
    </div>
    <div class="dlg-body thin-scroll">${body}</div>`;

    bindEvents();
    if (focusId) {
      const nextEl = dlg.querySelector(`#${focusId}`);
      if (nextEl) {
        nextEl.focus();
        if (selStart !== null && typeof nextEl.setSelectionRange === "function") {
          nextEl.setSelectionRange(selStart, selEnd ?? selStart);
        }
      }
    }
  }

  function bindEvents() {
    dlg.querySelector("#admClose").onclick = () => { adm.pendingDocId = null; dlg.close(); };
    dlg.querySelector("#admUseChat").onclick = () => { if (adm.profile) app.selectProfileAndReset(adm.profile); dlg.close(); };
    const logoutBtn = dlg.querySelector("#admLogout");
    if (logoutBtn) logoutBtn.onclick = () => {
      st.adminCode = "";
      sessionStorage.removeItem("fts5_admin_code");
      if (st.adminAuthRequired) st.adminUnlocked = false;
      adm.sources = []; adm.docs = []; adm.skillContent = "";
      app.renderHeaderAndComposer();
      render();
    };

    const sel = dlg.querySelector("#admProfSel");
    if (sel) {
      sel.onchange = (e) => { adm.profile = e.target.value; adm.docsQuery = ""; adm.docsCat = ""; adm.docsOffset = 0; adm.importRes = null; refreshProfileData(); };
      dlg.querySelector("#admNewProfBtn").onclick = () => { adm.newProfMode = true; adm.newProfName = ""; render(); };
    } else {
      dlg.querySelector("#admNewProfIn").oninput = (e) => { adm.newProfName = e.target.value; };
      dlg.querySelector("#admNewProfCancel").onclick = () => { adm.newProfMode = false; render(); };
      dlg.querySelector("#admNewProfOk").onclick = () => {
        const clean = adm.newProfName.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
        if (!clean) { adm.uploadErr = "Введите имя профиля латиницей (a-z, 0-9, -, _)."; return render(); }
        adm.profile = clean; adm.newProfMode = false; adm.uploadErr = "";
        refreshProfileData();
      };
    }

    dlg.querySelectorAll("[data-tab]").forEach((b) => {
      b.onclick = () => {
        adm.tab = b.getAttribute("data-tab");
        if (adm.tab === "records" && !adm.docs.length) loadDocs(true);
        else render();
      };
    });

    if (adm.tab === "files") {
      const dz = dlg.querySelector("#admDropzone");
      const fi = dlg.querySelector("#admFileInput");
      dz.onclick = () => fi.click();
      dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("sh-dropzone-active"); };
      dz.ondragleave = () => dz.classList.remove("sh-dropzone-active");
      dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove("sh-dropzone-active"); addFiles([...(e.dataTransfer?.files || [])]); };
      fi.onchange = (e) => { addFiles([...(e.target.files || [])]); e.target.value = ""; };
      dlg.querySelectorAll("[data-rm-file]").forEach((b) => { b.onclick = () => { adm.files.splice(Number(b.dataset.rmFile), 1); render(); }; });
      dlg.querySelector("#admDefCat").oninput = (e) => { adm.defCat = e.target.value; };
      dlg.querySelector("#admOverwrite").onchange = (e) => { adm.overwrite = e.target.checked; };
      dlg.querySelector("#admUploadBtn").onclick = uploadFiles;
      dlg.querySelectorAll("[data-del-src]").forEach((b) => {
        b.onclick = async () => {
          const sf = b.dataset.delSrc;
          if (adm.delSrcConfirm !== sf) {
            adm.delSrcConfirm = sf; render();
            setTimeout(() => { if (adm.delSrcConfirm === sf) { adm.delSrcConfirm = ""; render(); } }, 3500);
            return;
          }
          adm.delSrcConfirm = "";
          const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/sources?source_file=${encodeURIComponent(sf)}`, { method: "DELETE", headers: app.adminHeaders() });
          if (handle401(res)) return;
          if (res.ok) await Promise.all([loadSources(), app.loadHealthAndProfiles()]);
        };
      });
    } else if (adm.tab === "records") {
      const q = dlg.querySelector("#admDocsQ");
      q.oninput = (e) => {
        adm.docsQuery = e.target.value;
        clearTimeout(adm.docsTimer);
        adm.docsTimer = setTimeout(() => loadDocs(true), 240);
      };
      dlg.querySelector("#admDocsCat").onchange = (e) => { adm.docsCat = e.target.value; loadDocs(true); };
      dlg.querySelector("#admNewDoc").onclick = () => { resetForm(null); adm.editorOpen = true; render(); };
      dlg.querySelector("#admMobileBack").onclick = () => { adm.editorOpen = false; render(); };
      dlg.querySelector("#admPrev").onclick = () => { adm.docsOffset = Math.max(0, adm.docsOffset - adm.docsLimit); loadDocs(false); };
      dlg.querySelector("#admNext").onclick = () => { adm.docsOffset += adm.docsLimit; loadDocs(false); };
      dlg.querySelectorAll("[data-pick-doc]").forEach((b) => {
        b.onclick = () => {
          const d = adm.docs.find((x) => x.id === Number(b.dataset.pickDoc));
          if (d) { resetForm(d); adm.editorOpen = true; render(); }
        };
      });
      dlg.querySelectorAll("[data-add-cat]").forEach((b) => {
        b.onclick = () => {
          const cur = adm.form.catsText.split(/[\n,;]+/).map((s) => s.trim()).filter(Boolean);
          if (!cur.some((c) => c.toLowerCase() === b.dataset.addCat.toLowerCase())) cur.push(b.dataset.addCat);
          adm.form.catsText = cur.join("\n");
          render();
        };
      });
      dlg.querySelector("#fTitle").oninput = (e) => { adm.form.title = e.target.value; };
      dlg.querySelector("#fCats").oninput = (e) => { adm.form.catsText = e.target.value; };
      dlg.querySelector("#fTags").oninput = (e) => { adm.form.tags = e.target.value; };
      dlg.querySelector("#fSource").oninput = (e) => { adm.form.source_file = e.target.value; };
      dlg.querySelector("#fBody").oninput = (e) => { adm.form.body = e.target.value; };
      dlg.querySelector("#admSaveDoc").onclick = saveDoc;
      const delBtn = dlg.querySelector("#admDelDoc");
      if (delBtn) delBtn.onclick = deleteDoc;
    } else {
      dlg.querySelector("#admSkillNotes").oninput = (e) => { adm.skillNotes = e.target.value; };
      dlg.querySelector("#admSkillText").oninput = (e) => { adm.skillContent = e.target.value; };
      dlg.querySelector("#admGenSkill").onclick = async () => {
        if (adm.skillGen) return;
        adm.skillGen = true; adm.skillErr = ""; adm.skillSaved = false; adm.skillStats = ""; render();
        try {
          const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/skill/generate`, {
            method: "POST", headers: app.adminHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ user_notes: adm.skillNotes }),
          });
          if (handle401(res)) throw new Error("Требуется авторизация администратора.");
          if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
          const d = await res.json();
          adm.skillContent = d.content || "";
          adm.skillStats = `Черновик создан по ${d.sampled_docs} док.${d.usage?.total_tokens ? ` · ${d.usage.total_tokens} tok` : ""}`;
        } catch (err) { adm.skillErr = err.message || String(err); }
        finally { adm.skillGen = false; render(); }
      };
      dlg.querySelector("#admSaveSkill").onclick = async () => {
        if (adm.skillSaving || !adm.skillContent.trim()) return;
        adm.skillSaving = true; adm.skillErr = ""; adm.skillSaved = false; render();
        try {
          const res = await fetch(`/api/profiles/${encodeURIComponent(adm.profile)}/skill`, {
            method: "PUT", headers: app.adminHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({ content: adm.skillContent }),
          });
          if (handle401(res)) throw new Error("Требуется авторизация администратора.");
          if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || `HTTP ${res.status}`);
          const d = await res.json();
          adm.skillExists = Boolean(d.exists); adm.skillPath = d.path || ""; adm.skillSaved = true;
          setTimeout(() => { adm.skillSaved = false; render(); }, 2500);
          await app.loadHealthAndProfiles();
        } catch (err) { adm.skillErr = err.message || String(err); }
        finally { adm.skillSaving = false; render(); }
      };
    }
  }

  window.__fts5Admin = {
    async open(tab = "files", editDocId = null) {
      adm.tab = tab;
      adm.profile = st.selectedProfile || "support";
      adm.newProfMode = false;
      adm.uploadErr = "";
      adm.skillErr = "";
      adm.docsErr = "";
      adm.docErr = "";
      adm.pendingDocId = editDocId;
      render();
      if (!dlg.open) dlg.showModal();

      if (!st.adminAuthRequired) st.adminUnlocked = true;
      else if (st.adminCode && !st.adminUnlocked) await app.verifyStoredAdminCode();

      if (st.adminUnlocked) await refreshProfileData();
      else render();
    },
  };
})();

"""Ultra-lightweight server-rendered HTML UI (/lite & /lite/diag) with zero external assets."""

from __future__ import annotations

import html
import re
from urllib.parse import quote

from app.schemas import ChatResponse, DocumentRecord, ProfileInfo

_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_CITE_RE = re.compile(r"\[#(\d+)\]")

_LITE_CSS = """
:root{color-scheme:dark;--bg:#09090b;--card:#111115;--m:#18181b;--fg:#fafafa;--mt:#a1a1aa;
--bd:rgba(255,255,255,.12);--ok:#10b981;--warn:#fbbf24;--err:#fb7185}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 system-ui,-apple-system,sans-serif}
a{color:#5eead4;text-decoration:none}a:hover{text-decoration:underline}
.hd{border-bottom:1px solid var(--bd);padding:10px 14px;display:flex;flex-wrap:wrap;
align-items:center;justify-content:space-between;gap:8px;background:var(--card)}
.brand{font-weight:600;font-size:14px;color:var(--fg)}
.links{display:flex;gap:10px;font-size:12px;flex-wrap:wrap}
.wrap{max-width:740px;margin:0 auto;padding:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px;
margin-bottom:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}
textarea,select,input[type=password]{width:100%;background:var(--m);color:var(--fg);
border:1px solid var(--bd);border-radius:8px;padding:8px 10px;font:inherit}
select{width:auto;min-width:130px}
button{background:var(--fg);color:var(--bg);border:0;border-radius:8px;padding:8px 16px;
font:600 13px/1 system-ui,sans-serif;cursor:pointer}
.btn-o{background:var(--m);color:var(--fg);border:1px solid var(--bd);padding:5px 10px;
border-radius:7px;font-size:12px;display:inline-block}
.muted{color:var(--mt);font-size:12px}
.q{background:var(--m);border:1px solid var(--bd);border-radius:10px;padding:9px 12px;
margin-bottom:10px;font-size:14px}
.ans p{margin:0 0 6px}.ans ul,.ans ol{margin:4px 0 8px;padding-left:20px}
.cite{display:inline-block;padding:1px 6px;border-radius:99px;background:var(--m);
border:1px solid var(--bd);font:600 12px/1.3 ui-monospace,monospace;color:var(--fg)}
.code{background:var(--m);border:1px solid var(--bd);border-radius:4px;padding:1px 4px;
font:12px ui-monospace,monospace}
.badge{display:inline-block;font-size:11px;padding:2px 7px;border-radius:99px;
border:1px solid var(--bd);margin-right:6px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.err{color:var(--err)}
details{margin-top:8px;font-size:12px;color:var(--mt)}summary{cursor:pointer}
pre{white-space:pre-wrap;word-break:break-word;background:var(--m);padding:10px;
border-radius:8px;border:1px solid var(--bd);font:13px/1.45 ui-monospace,monospace}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{border:1px solid var(--bd);padding:6px 8px;text-align:left}
""".strip()


def _format_lite_inline(text: str, profile: str) -> str:
    safe = html.escape(text)
    safe = _INLINE_CODE_RE.sub(r'<code class="code">\1</code>', safe)
    safe = _BOLD_RE.sub(r"<strong>\1</strong>", safe)
    encoded_profile = quote(profile, safe="")

    def _cite_repl(match: re.Match[str]) -> str:
        doc_id = match.group(1)
        return f'<a class="cite" href="/lite/doc/{encoded_profile}/{doc_id}">#{doc_id}</a>'

    return _CITE_RE.sub(_cite_repl, safe)


def _format_lite_answer(text: str, profile: str) -> str:
    normalized = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n")).strip()
    if not normalized:
        return ""
    blocks: list[str] = []
    list_tag: str | None = None
    items: list[str] = []
    para: list[str] = []

    def flush_para() -> None:
        if para:
            blocks.append(f"<p>{'<br>'.join(_format_lite_inline(x, profile) for x in para)}</p>")
            para.clear()

    def flush_list() -> None:
        nonlocal list_tag
        if list_tag and items:
            li_html = "".join(f"<li>{_format_lite_inline(it, profile)}</li>" for it in items)
            blocks.append(f"<{list_tag}>{li_html}</{list_tag}>")
            items.clear()
        list_tag = None

    for raw in normalized.splitlines():
        line = raw.strip()
        if not line:
            flush_para()
            flush_list()
            continue
        ul_m = re.match(r"^[-•*]\s+(.+)$", line)
        ol_m = re.match(r"^\d+[.)]\s+(.+)$", line)
        if ul_m:
            flush_para()
            if list_tag and list_tag != "ul":
                flush_list()
            list_tag = "ul"
            items.append(ul_m.group(1))
        elif ol_m:
            flush_para()
            if list_tag and list_tag != "ol":
                flush_list()
            list_tag = "ol"
            items.append(ol_m.group(1))
        else:
            flush_list()
            para.append(line)

    flush_para()
    flush_list()
    return "".join(blocks)


def render_lite_page(
    *,
    profiles: list[ProfileInfo],
    active_profile: str,
    thread_id: str,
    auth_required: bool,
    access_code: str = "",
    query: str = "",
    response: ChatResponse | None = None,
    error_text: str = "",
) -> str:
    """Render an ultra-light (<5 KB gzip) zero-framework search UI at /lite."""
    opts: list[str] = []
    seen_active = False
    for prof in profiles:
        sel = " selected" if prof.id == active_profile else ""
        if prof.id == active_profile:
            seen_active = True
        opts.append(
            f'<option value="{html.escape(prof.id)}"{sel}>'
            f"{html.escape(prof.id)} ({prof.doc_count})</option>"
        )
    if not seen_active:
        opts.append(
            f'<option value="{html.escape(active_profile)}" selected>'
            f"{html.escape(active_profile)}</option>"
        )
    options_html = "".join(opts)

    auth_input = ""
    if auth_required:
        auth_input = (
            f'<input type="password" name="access_code" value="{html.escape(access_code)}" '
            'placeholder="Код доступа (X-Access-Code)" autocomplete="current-password" />'
        )

    result_block = ""
    if error_text:
        result_block = f'<div class="card err">{html.escape(error_text)}</div>'
    elif response is not None:
        status_cls = "ok" if response.status == "ANSWER" else "err"
        status_lbl = "Подтверждено по БЗ" if response.status == "ANSWER" else "NOT_FOUND"
        conflict_html = ""
        if response.conflict_note:
            note_html = _format_lite_inline(response.conflict_note, active_profile)
            conflict_html = (
                f'<div class="card warn"><strong>Расхождение:</strong> {note_html}</div>'
            )
        answer_html = _format_lite_answer(response.answer, active_profile)
        trace_lines = "".join(
            f"<li><code>{html.escape(ev.node)}</code>: {html.escape(ev.detail)}</li>"
            for ev in response.trace
        )
        queries_html = ", ".join(html.escape(q) for q in response.tried_queries) or "—"
        result_block = f"""
<div class="q">{html.escape(query)}</div>
<div class="card">
  <div style="margin-bottom:8px">
    <span class="badge {status_cls}">{status_lbl}</span>
    <span class="muted">шаги: {response.step_count}/3 · {round(response.latency_ms)} ms</span>
  </div>
  {conflict_html}
  <div class="ans">{answer_html}</div>
  <details>
    <summary>Трассировка и запросы</summary>
    <div style="margin-top:6px">Запросы: {queries_html}</div>
    <ul>{trace_lines}</ul>
  </details>
</div>"""

    new_url = f"/lite?profile={quote(active_profile, safe='')}"
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>FTS5 Agentic · Lite</title>
  <style>{_LITE_CSS}</style>
</head>
<body>
  <header class="hd">
    <span class="brand">FTS5 Agentic · Lite</span>
    <div class="links">
      <a class="btn-o" href="{new_url}">+ Новая тема</a>
      <a class="btn-o" href="/lite/diag">Диагностика сети</a>
      <a class="btn-o" href="/">Полная версия</a>
    </div>
  </header>
  <main class="wrap">
    {result_block}
    <form class="card" method="post" action="/lite">
      <input type="hidden" name="thread_id" value="{html.escape(thread_id)}" />
      <label class="muted" for="msg">Вопрос по базе знаний</label>
      <textarea id="msg" name="message" rows="2" required
                placeholder="Введите вопрос или уточнение..."></textarea>
      <div class="row">{auth_input}</div>
      <div class="row" style="justify-content:space-between">
        <div class="row" style="margin-top:0">
          <select name="profile" aria-label="Профиль">{options_html}</select>
          <span class="muted">1 диалог = 1 тема</span>
        </div>
        <button type="submit">Найти</button>
      </div>
    </form>
  </main>
  <script>
    const m=document.getElementById('msg');
    m?.addEventListener('keydown',(e)=>{{if(e.key==='Enter'&&!e.shiftKey){{e.preventDefault();m.form?.submit();}}}});
  </script>
</body>
</html>"""


def render_lite_doc_page(profile: str, doc: DocumentRecord) -> str:
    """Render an ultra-light single-document viewer page for /lite/doc/..."""
    back_url = f"/lite?profile={quote(profile, safe='')}"
    tags_html = (
        f'<div class="muted" style="margin:6px 0">Теги: {html.escape(doc.tags)}</div>'
        if doc.tags
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>#{doc.id} · {html.escape(doc.title)}</title>
  <style>{_LITE_CSS}</style>
</head>
<body>
  <header class="hd">
    <span class="brand">Документ #{doc.id}</span>
    <div class="links">
      <a class="btn-o" href="javascript:history.back()">← Назад</a>
      <a class="btn-o" href="{back_url}">Новый поиск</a>
    </div>
  </header>
  <main class="wrap">
    <div class="card">
      <div class="muted" style="margin-bottom:6px">
        Профиль: {html.escape(profile)} · Категория: {html.escape(doc.category)}
      </div>
      <h2 style="margin:0 0 8px;font-size:17px">{html.escape(doc.title)}</h2>
      {tags_html}
      <pre>{html.escape(doc.body)}</pre>
      <div class="muted">Обновлено: {html.escape(doc.updated_at)}</div>
    </div>
  </main>
</body>
</html>"""


def render_lite_diag_page() -> str:
    """Render a zero-dependency network cutoff probe (/lite/diag)."""
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Диагностика сети · FTS5 Agentic</title>
  <style>{_LITE_CSS}</style>
</head>
<body>
  <header class="hd">
    <span class="brand">Диагностика сети (порог КБ)</span>
    <div class="links">
      <a class="btn-o" href="/lite">← К поиску Lite</a>
    </div>
  </header>
  <main class="wrap">
    <div class="card">
      <p style="margin:0 0 10px" class="muted">
        Проверяет, на каком объёме ответа (в КБ без gzip) соединение обрывается на мобильной сети.
      </p>
      <button id="runBtn" type="button">Запустить тест (4–48 КБ)</button>
      <table style="margin-top:12px">
        <thead><tr><th>Тест</th><th>Статус</th><th>Байт</th><th>Время</th></tr></thead>
        <tbody id="rows"><tr><td colspan="4" class="muted">Нажмите кнопку выше</td></tr></tbody>
      </table>
      <details>
        <summary>Ручные ссылки (если JS заблокирован)</summary>
        <div class="row">
          <a class="btn-o" href="/health">/health</a>
          <a class="btn-o" href="/api/diag/chunk?kb=4">4 КБ</a>
          <a class="btn-o" href="/api/diag/chunk?kb=12">12 КБ</a>
          <a class="btn-o" href="/api/diag/chunk?kb=16">16 КБ</a>
          <a class="btn-o" href="/api/diag/chunk?kb=24">24 КБ</a>
          <a class="btn-o" href="/api/diag/chunk?kb=32">32 КБ</a>
        </div>
      </details>
    </div>
  </main>
  <script>
    const btn=document.getElementById('runBtn'),tb=document.getElementById('rows');
    async function probe(name,url){{
      const ac=new AbortController(),t=setTimeout(()=>ac.abort(),6000),t0=performance.now();
      try{{
        const r=await fetch(url,{{cache:'no-store',signal:ac.signal}});
        const txt=await r.text();
        return {{
          name,ok:r.ok?'OK':'HTTP '+r.status,
          bytes:txt.length,ms:Math.round(performance.now()-t0)
        }};
      }}catch(e){{
        const msg=e.name==='AbortError'?'TIMEOUT (>6s)':'ERR: '+e.message;
        return {{name,ok:msg,bytes:0,ms:Math.round(performance.now()-t0)}};
      }}finally{{clearTimeout(t);}}
    }}
    btn?.addEventListener('click',async()=>{{
      btn.disabled=true;tb.innerHTML='';
      const sizes=[4,8,12,16,20,24,32,48];
      const list=[['/health','/health'],...sizes.map(k=>[k+' КБ','/api/diag/chunk?kb='+k])];
      for(const [n,u] of list){{
        const res=await probe(n,u);
        const cls=res.ok==='OK'?'ok':'err';
        tb.insertAdjacentHTML(
          'beforeend',
          `<tr><td>${{res.name}}</td><td class="${{cls}}">${{res.ok}}</td>`
          +`<td>${{res.bytes}}</td><td>${{res.ms}} ms</td></tr>`
        );
      }}
      btn.disabled=false;
    }});
  </script>
</body>
</html>"""

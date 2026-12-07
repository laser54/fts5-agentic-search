"""Ultra-lightweight server-rendered documentation portal mounted at /docs."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path

import markdown


@dataclass(frozen=True, slots=True)
class DocsPageSpec:
    """Metadata describing one documentation page served under /docs."""

    slug: str
    title: str
    filename: str
    section: str


DOCS_PAGES: tuple[DocsPageSpec, ...] = (
    DocsPageSpec("", "О проекте", "index.md", "Обзор"),
    DocsPageSpec("user-guide", "Пользователю", "user-guide.md", "Руководство"),
    DocsPageSpec("admin-guide", "Администрирование БЗ", "admin-guide.md", "Руководство"),
    DocsPageSpec("technologies", "Технологии", "technologies.md", "Технический стек"),
    DocsPageSpec("architecture", "Архитектура", "architecture.md", "Технический стек"),
    DocsPageSpec("evals", "Golden Eval", "evals.md", "Качество"),
    DocsPageSpec("deployment", "Установка и деплой", "deployment.md", "Эксплуатация"),
)

_PAGES_BY_SLUG: dict[str, DocsPageSpec] = {page.slug: page for page in DOCS_PAGES}
_SLUG_BY_FILENAME: dict[str, str] = {page.filename: page.slug for page in DOCS_PAGES}

_RENDER_CACHE: dict[tuple[str, int], tuple[str, str]] = {}

_DOC_LINK_RE = re.compile(r'href="([^"#]+?\.md)(#[^"]*)?"')
_ASSET_SRC_RE = re.compile(r'(src|href)="assets/([^"]+)"')
_IMG_TAG_RE = re.compile(r"<img\b(?![^>]*\bloading=)")

_PORTAL_CSS = """
:root,[data-theme="dark"]{
  color-scheme:dark;--bg:#09090b;--card:#111115;--muted:#18181b;
  --fg:#fafafa;--fg-m:#a1a1aa;--bd:rgba(255,255,255,.1);--bd-s:rgba(255,255,255,.18);
  --ac:#14b8a6;--ac-fg:#042f2e;--code:#141419;
  --tip-bg:rgba(20,184,166,.1);--tip-bd:rgba(20,184,166,.35);
}
[data-theme="light"]{
  color-scheme:light;--bg:#fff;--card:#f8fafc;--muted:#f4f4f5;
  --fg:#09090b;--fg-m:#52525b;--bd:#e4e4e7;--bd-s:#d4d4d8;
  --ac:#0f766e;--ac-fg:#fff;--code:#f4f4f5;
  --tip-bg:rgba(15,118,110,.08);--tip-bd:rgba(15,118,110,.28);
}
*{box-sizing:border-box}
html,body{
  margin:0;padding:0;background:var(--bg);color:var(--fg);
  font:15px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased;
}
a{color:var(--ac);text-decoration:none}
a:hover{text-decoration:underline}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:.86em}
.hd{
  position:sticky;top:0;z-index:30;height:54px;border-bottom:1px solid var(--bd);
  background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(10px);
  display:flex;align-items:center;justify-content:space-between;gap:12px;padding:0 16px;
}
.hd-l,.hd-r{display:flex;align-items:center;gap:10px;min-width:0}
.brand{
  display:flex;align-items:center;gap:8px;color:var(--fg);
  font-weight:600;font-size:14px;text-decoration:none;white-space:nowrap;
}
.brand-dot{
  width:24px;height:24px;border-radius:7px;background:var(--fg);color:var(--bg);
  display:inline-flex;align-items:center;justify-content:center;
  font-size:11px;font-weight:700;font-family:ui-monospace,monospace;
}
.btn{
  display:inline-flex;align-items:center;gap:6px;height:32px;padding:0 11px;
  border-radius:8px;border:1px solid var(--bd-s);background:var(--muted);color:var(--fg);
  font-size:12px;font-weight:500;cursor:pointer;text-decoration:none;white-space:nowrap;
}
.btn:hover{border-color:var(--fg-m);text-decoration:none}
.menu-btn{display:none}
.wrap{
  max-width:1320px;margin:0 auto;display:grid;
  grid-template-columns:250px minmax(0,1fr) 220px;gap:28px;padding:24px 20px 48px;
}
.sb{position:sticky;top:76px;align-self:start;max-height:calc(100vh - 96px);overflow:auto}
.filter{
  width:100%;height:34px;padding:0 10px;border-radius:8px;
  border:1px solid var(--bd);background:var(--card);color:var(--fg);
  font-size:12px;margin-bottom:12px;
}
.sec{
  font-size:11px;font-weight:600;text-transform:uppercase;
  letter-spacing:.06em;color:var(--fg-m);margin:14px 8px 6px;
}
.nav-a{
  display:block;padding:7px 10px;border-radius:8px;font-size:13px;
  color:var(--fg-m);text-decoration:none;margin-bottom:2px;
}
.nav-a:hover{background:var(--muted);color:var(--fg);text-decoration:none}
.nav-a.on{background:var(--muted);color:var(--fg);font-weight:600;border-left:2px solid var(--ac)}
.main{min-width:0;max-width:820px}
.main h1{
  font-size:clamp(1.65rem,2.6vw,2.1rem);line-height:1.2;
  margin:0 0 14px;letter-spacing:-.02em;
}
.main h2{font-size:1.3rem;margin:28px 0 10px;padding-top:14px;border-top:1px solid var(--bd)}
.main h3{font-size:1.05rem;margin:20px 0 8px}
.main p{margin:0 0 12px}
.main ul,.main ol{margin:0 0 14px;padding-left:22px}
.main li+li{margin-top:4px}
.main hr{border:0;border-top:1px solid var(--bd);margin:24px 0}
.main pre{
  position:relative;background:var(--code);border:1px solid var(--bd);
  border-radius:10px;padding:12px 14px;overflow-x:auto;margin:12px 0 16px;line-height:1.5;
}
.main :not(pre)>code{
  background:var(--code);border:1px solid var(--bd);border-radius:5px;padding:1px 5px;
}
.copy-btn{
  position:absolute;top:8px;right:8px;font-size:11px;padding:3px 8px;border-radius:6px;
  border:1px solid var(--bd);background:var(--bg);color:var(--fg-m);cursor:pointer;
}
.copy-btn:hover{color:var(--fg)}
.main table{
  width:100%;border-collapse:collapse;margin:14px 0 18px;
  font-size:13.5px;display:block;overflow-x:auto;
}
.main th,.main td{border:1px solid var(--bd);padding:8px 10px;text-align:left;vertical-align:top}
.main th{background:var(--muted);font-weight:600}
.doc-shot,.doc-diagram{
  display:block;max-width:100%;height:auto;border-radius:12px;
  border:1px solid var(--bd-s);box-shadow:0 14px 34px -18px rgba(0,0,0,.5);margin:14px 0 18px;
}
.doc-shot-mobile{max-width:340px;margin-left:auto;margin-right:auto}
.doc-cta{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 18px}
.doc-btn{
  display:inline-flex;align-items:center;padding:8px 14px;border-radius:9px;
  border:1px solid var(--bd-s);background:var(--muted);color:var(--fg);
  font-size:13px;font-weight:500;text-decoration:none;
}
.doc-btn-primary{background:var(--fg);color:var(--bg);border-color:transparent}
.doc-btn:hover{opacity:.9;text-decoration:none}
.doc-cards{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));
  gap:12px;margin:14px 0 18px;
}
.doc-card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px 16px}
.doc-card h3{margin:0 0 6px;font-size:14.5px}
.doc-card p{margin:0;font-size:13px;color:var(--fg-m)}
.admonition{
  background:var(--tip-bg);border:1px solid var(--tip-bd);border-radius:10px;
  padding:12px 14px;margin:14px 0 16px;font-size:13.5px;
}
.admonition-title{font-weight:600;margin:0 0 4px!important}
.admonition p:last-child{margin:0}
.toc{
  position:sticky;top:76px;align-self:start;font-size:12px;
  border-left:1px solid var(--bd);padding-left:14px;
}
.toc-t{
  font-size:11px;font-weight:600;text-transform:uppercase;
  letter-spacing:.06em;color:var(--fg-m);margin-bottom:8px;
}
.toc ul{list-style:none;margin:0;padding:0}
.toc li{margin:4px 0}
.toc ul ul{padding-left:10px}
.toc a{color:var(--fg-m)}
.toc a:hover{color:var(--fg)}
.pager{
  display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;
  margin-top:32px;padding-top:16px;border-top:1px solid var(--bd);
}
.pager a{
  flex:1;min-width:180px;padding:10px 14px;border:1px solid var(--bd);
  border-radius:10px;background:var(--card);color:var(--fg);text-decoration:none;
}
.pager a:hover{border-color:var(--bd-s)}
.pager small{display:block;font-size:11px;color:var(--fg-m)}
@media (max-width:1120px){.wrap{grid-template-columns:230px minmax(0,1fr)}.toc{display:none}}
@media (max-width:820px){
  .wrap{grid-template-columns:1fr;padding:16px 14px 36px}
  .menu-btn{display:inline-flex}
  .sb{
    display:none;position:fixed;inset:54px auto 0 0;width:270px;
    background:var(--bg);border-right:1px solid var(--bd);padding:14px;z-index:40;max-height:none;
  }
  .sb.open{display:block}
}
"""

_PORTAL_JS = """
(()=>{
  const root=document.documentElement;
  const saved=localStorage.getItem('fts5_theme');
  if(saved==='light'||saved==='dark')root.setAttribute('data-theme',saved);
  document.getElementById('themeBtn')?.addEventListener('click',()=>{
    const next=root.getAttribute('data-theme')==='light'?'dark':'light';
    root.setAttribute('data-theme',next);
    localStorage.setItem('fts5_theme',next);
  });
  const sb=document.getElementById('sidebar');
  document.getElementById('menuBtn')?.addEventListener('click',()=>sb?.classList.toggle('open'));
  document.getElementById('navFilter')?.addEventListener('input',(e)=>{
    const q=e.target.value.trim().toLowerCase();
    sb?.querySelectorAll('.nav-a').forEach((a)=>{
      a.style.display=a.textContent.toLowerCase().includes(q)?'block':'none';
    });
  });
  document.querySelectorAll('.main pre').forEach((pre)=>{
    const btn=document.createElement('button');
    btn.type='button';btn.className='copy-btn';btn.textContent='Копировать';
    btn.addEventListener('click',async()=>{
      const code=pre.querySelector('code')?.innerText||pre.innerText;
      await navigator.clipboard?.writeText(code).catch(()=>{});
      btn.textContent='Готово';setTimeout(()=>btn.textContent='Копировать',1500);
    });
    pre.appendChild(btn);
  });
})();
"""


def _page_href(slug: str) -> str:
    return "/docs" if not slug else f"/docs/{slug}"


def _rewrite_markdown_html(raw_html: str) -> str:
    def replace_md_href(match: re.Match[str]) -> str:
        target = match.group(1).lstrip("./")
        anchor = match.group(2) or ""
        if target in _SLUG_BY_FILENAME:
            return f'href="{_page_href(_SLUG_BY_FILENAME[target])}{anchor}"'
        return match.group(0)

    rewritten = _DOC_LINK_RE.sub(replace_md_href, raw_html)
    rewritten = _ASSET_SRC_RE.sub(r'\1="/docs/assets/\2"', rewritten)
    return _IMG_TAG_RE.sub('<img loading="lazy" decoding="async"', rewritten)


def _render_markdown_cached(md_path: Path) -> tuple[str, str]:
    mtime_ns = md_path.stat().st_mtime_ns
    key = (str(md_path.resolve()), mtime_ns)
    cached = _RENDER_CACHE.get(key)
    if cached is not None:
        return cached

    raw_md = md_path.read_text(encoding="utf-8")
    md = markdown.Markdown(
        extensions=[
            "tables",
            "fenced_code",
            "toc",
            "admonition",
            "attr_list",
            "md_in_html",
        ],
        extension_configs={"toc": {"toc_depth": "2-3"}},
    )
    body_html = _rewrite_markdown_html(md.convert(raw_md))
    toc_html = str(getattr(md, "toc", "") or "")
    _RENDER_CACHE[key] = (body_html, toc_html)
    return body_html, toc_html


def render_docs_page(docs_dir: Path, slug: str) -> str | None:
    """Render a full standalone HTML page for /docs or /docs/{slug}; None if missing."""
    clean_slug = slug.strip("/")
    spec = _PAGES_BY_SLUG.get(clean_slug)
    if spec is None:
        return None
    md_path = docs_dir / spec.filename
    if not md_path.exists():
        return None

    body_html, toc_html = _render_markdown_cached(md_path)

    nav_chunks: list[str] = []
    last_section = ""
    for item in DOCS_PAGES:
        if item.section != last_section:
            nav_chunks.append(f'<div class="sec">{html.escape(item.section)}</div>')
            last_section = item.section
        cls = "nav-a on" if item.slug == spec.slug else "nav-a"
        nav_chunks.append(
            f'<a class="{cls}" href="{_page_href(item.slug)}">{html.escape(item.title)}</a>'
        )
    nav_html = "\n".join(nav_chunks)

    idx = DOCS_PAGES.index(spec)
    prev_link = ""
    next_link = ""
    if idx > 0:
        prev_spec = DOCS_PAGES[idx - 1]
        prev_link = (
            f'<a href="{_page_href(prev_spec.slug)}">'
            f'<small>← Назад</small>{html.escape(prev_spec.title)}</a>'
        )
    if idx + 1 < len(DOCS_PAGES):
        next_spec = DOCS_PAGES[idx + 1]
        next_link = (
            f'<a href="{_page_href(next_spec.slug)}" style="text-align:right">'
            f'<small>Далее →</small>{html.escape(next_spec.title)}</a>'
        )

    toc_block = (
        f'<aside class="toc"><div class="toc-t">На странице</div>{toc_html}</aside>'
        if "<li" in toc_html
        else ""
    )

    page_title = f"{html.escape(spec.title)} — Документация FTS5 Agentic"
    return f"""<!DOCTYPE html>
<html lang="ru" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{page_title}</title>
  <style>{_PORTAL_CSS}</style>
</head>
<body>
  <header class="hd">
    <div class="hd-l">
      <button id="menuBtn" class="btn menu-btn" type="button" aria-label="Меню">☰</button>
      <a class="brand" href="/docs">
        <span class="brand-dot">F5</span>
        <span>FTS5 Agentic · Документация</span>
      </a>
    </div>
    <div class="hd-r">
      <a class="btn" href="/">← Открыть поиск</a>
      <a class="btn" href="https://github.com/laser54/fts5-agentic-search"
         target="_blank" rel="noopener noreferrer">GitHub ↗</a>
      <button id="themeBtn" class="btn" type="button" title="Сменить тему">Тема</button>
    </div>
  </header>
  <div class="wrap">
    <aside id="sidebar" class="sb">
      <input id="navFilter" class="filter" type="search" placeholder="Фильтр разделов..." />
      <nav aria-label="Разделы документации">{nav_html}</nav>
    </aside>
    <main class="main">
      {body_html}
      <div class="pager">{prev_link}{next_link}</div>
    </main>
    {toc_block}
  </div>
  <script>{_PORTAL_JS}</script>
</body>
</html>
"""

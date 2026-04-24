#!/usr/bin/env python3
"""
obsidian_to_html.py — Export Obsidian vault notes to a self-contained HTML file
with an interactive D3.js force graph and Obsidian-style note reader panel.

Usage:
    python obsidian_to_html.py --root <note_or_folder> --vault <vault_root> [--depth 2] [--output out.html] [--offline]
"""
import argparse
import json
import re
import sys
from pathlib import Path
from html import escape
from collections import deque
from urllib.request import urlopen, Request
from urllib.error import URLError

# ---------------------------------------------------------------------------
# Markdown parsing helpers
# ---------------------------------------------------------------------------

WIKILINK_RE = re.compile(r'\[\[([^\]|#\n]+?)(?:#[^\]|]*)?' r'(?:\|([^\]\n]+))?\]\]')
FRONTMATTER_RE = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.DOTALL)


def parse_frontmatter(text):
    m = FRONTMATTER_RE.match(text)
    if m:
        body = text[m.end():]
        try:
            import yaml
            fm = yaml.safe_load(m.group(1)) or {}
            return fm, body.strip()
        except Exception:
            return {}, body.strip()
    return {}, text.strip()


def extract_wikilinks(text):
    return [(m.group(1).strip(), (m.group(2) or m.group(1)).strip())
            for m in WIKILINK_RE.finditer(text)]


def _minimal_md_to_html(text):
    """Basic markdown → HTML (stdlib only)."""
    lines = []
    in_code = False
    in_list = False
    in_ol = False

    for line in text.split('\n'):
        if line.startswith('```'):
            if in_code:
                lines.append('</code></pre>')
                in_code = False
            else:
                lang = escape(line[3:].strip())
                lines.append(f'<pre><code class="language-{lang}">' if lang else '<pre><code>')
                in_code = True
            continue
        if in_code:
            lines.append(escape(line))
            continue

        hm = re.match(r'^(#{1,6})\s+(.+)$', line)
        if hm:
            if in_list: lines.append('</ul>'); in_list = False
            if in_ol:   lines.append('</ol>'); in_ol = False
            lvl = len(hm.group(1))
            lines.append(f'<h{lvl}>{_inline(hm.group(2))}</h{lvl}>')
            continue

        if re.match(r'^(-{3,}|\*{3,}|_{3,})$', line.strip()):
            lines.append('<hr>')
            continue

        if line.startswith('> '):
            lines.append(f'<blockquote>{_inline(line[2:])}</blockquote>')
            continue

        bm = re.match(r'^[\-\*\+] (.+)$', line)
        if bm:
            if in_ol: lines.append('</ol>'); in_ol = False
            if not in_list: lines.append('<ul>'); in_list = True
            lines.append(f'<li>{_inline(bm.group(1))}</li>')
            continue

        om = re.match(r'^\d+\. (.+)$', line)
        if om:
            if in_list: lines.append('</ul>'); in_list = False
            if not in_ol: lines.append('<ol>'); in_ol = True
            lines.append(f'<li>{_inline(om.group(1))}</li>')
            continue

        if in_list: lines.append('</ul>'); in_list = False
        if in_ol:   lines.append('</ol>'); in_ol = False

        if not line.strip():
            lines.append('')
            continue
        lines.append(f'<p>{_inline(line)}</p>')

    if in_list: lines.append('</ul>')
    if in_ol:   lines.append('</ol>')
    if in_code: lines.append('</code></pre>')
    return '\n'.join(lines)


def _inline(text):
    text = escape(text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\*(.+?)\*',     r'<em>\1</em>',         text)
    text = re.sub(r'`(.+?)`',       r'<code>\1</code>',     text)
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)
    return text


def markdown_to_html(text, note_ids):
    """Convert markdown to HTML, then replace [[wikilinks]] with clickable buttons.

    We convert markdown FIRST so the wikilink brackets pass through unchanged
    (no markdown parser understands [[...]] syntax), then apply wikilink regex
    on the resulting HTML. This avoids placeholder/markdown conflicts.
    """
    try:
        import mistune
        html_body = mistune.html(text)
    except ImportError:
        try:
            import markdown as md_lib
            html_body = md_lib.markdown(text, extensions=['tables', 'fenced_code'])
        except ImportError:
            html_body = _minimal_md_to_html(text)

    def replace_wikilink(m):
        target = m.group(1).strip()
        display = (m.group(2) or target).strip()
        nid = note_ids.get(target.lower())
        if nid:
            return (f'<button class="wikilink" data-note-id="{escape(nid)}">'
                    f'{escape(display)}</button>')
        return f'<span class="wikilink-broken">{escape(display)}</span>'

    return WIKILINK_RE.sub(replace_wikilink, html_body)


# ---------------------------------------------------------------------------
# Vault traversal
# ---------------------------------------------------------------------------

FOLDER_COLORS = {
    'work':      '#4f8ef7',
    'knowledge': '#34d399',
    'research':  '#fb923c',
    'projects':  '#e879f9',
    'archive':   '#94a3b8',
}
DEFAULT_COLOR = '#a78bfa'


def get_color(path: Path, vault_root: Path) -> str:
    try:
        rel = path.relative_to(vault_root)
        top = rel.parts[0].lower() if len(rel.parts) > 1 else ''
        return FOLDER_COLORS.get(top, DEFAULT_COLOR)
    except ValueError:
        return DEFAULT_COLOR


def build_index(vault_root: Path) -> dict:
    index = {}
    for p in vault_root.rglob('*.md'):
        key = p.stem.lower()
        if key in index:
            print(f'  Warning: duplicate note name "{p.stem}" ({index[key]} vs {p}) — first found wins.', file=sys.stderr)
        else:
            index[key] = p
    return index


def build_graph(root_path: Path, vault_root: Path, max_depth: int, exclude_patterns: list = None, isolate: bool = False):
    exclude_patterns = exclude_patterns or []
    index = build_index(vault_root)
    start_files = list(root_path.glob('*.md')) if root_path.is_dir() else [root_path]

    nodes = {}
    edges = []
    note_ids = {}
    queue = deque((f, 0) for f in start_files)
    queued = {f.stem for f in start_files}

    while queue:
        path, depth = queue.popleft()
        nid = path.stem
        if nid in nodes:
            continue
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except Exception:
            continue

        _, body = parse_frontmatter(text)
        note_ids[path.stem.lower()] = nid

        is_root = False
        if depth == 0:
            if root_path.is_file() and path == root_path:
                is_root = True
            elif root_path.is_dir():
                stem_lower = nid.lower()
                if any(k in stem_lower for k in ['index', 'home', 'project', 'context', 'overview', 'readme']):
                    is_root = True

        nodes[nid] = {
            'id':    nid,
            'label': nid.replace('_', ' '),
            'color': get_color(path, vault_root),
            'group': path.parent.name,
            'depth': depth,
            'is_root': is_root,
            '_body': body,
        }

        can_traverse = True
        if isolate:
            if root_path.is_dir():
                try:
                    path.relative_to(root_path)
                except ValueError:
                    can_traverse = False
            else:
                if path != root_path:
                    can_traverse = False

        if can_traverse and (max_depth == 0 or depth < max_depth):
            for target, _ in extract_wikilinks(body):
                # Normalize: if target has a path separator (e.g. "Research/Market/SENAMA"),
                # strip to just the filename stem so we can find it in the flat index.
                target_stem = Path(target.replace('/', '\\').replace('\\', '/')).stem
                tp = index.get(target_stem.lower())
                if tp:
                    # Skip excluded nodes
                    if any(ex.strip() and ex.strip().lower() in tp.stem.lower() for ex in exclude_patterns):
                        continue

                    # Isolate mode: we ALWAYS add nodes directly linked from root-folder notes.
                    # But for external nodes (outside root), we don't traverse THEIR links.
                    # can_traverse already controls whether we followed links FROM this note;
                    # the external node itself will have can_traverse=False when processed.
                    if tp.stem not in queued:
                        queued.add(tp.stem)
                        queue.append((tp, depth + 1))
                    edges.append({'source': nid, 'target': tp.stem})

    for nid, node in nodes.items():
        node['html'] = markdown_to_html(node.pop('_body'), note_ids)

    seen = set()
    clean_edges = []
    for e in edges:
        if e['source'] not in nodes or e['target'] not in nodes:
            continue
        if e['source'] == e['target']:
            continue
        key = tuple(sorted([e['source'], e['target']]))
        if key not in seen:
            seen.add(key)
            clean_edges.append(e)

    return nodes, clean_edges


# ---------------------------------------------------------------------------
# D3.js fetching
# ---------------------------------------------------------------------------

D3_CDN = 'https://d3js.org/d3.v7.min.js'
D3_MIRRORS = [
    'https://cdn.jsdelivr.net/npm/d3@7/dist/d3.min.js',
    'https://unpkg.com/d3@7/dist/d3.min.js',
]


def fetch_d3() -> str | None:
    headers = {'User-Agent': 'Mozilla/5.0 (compatible; obsidian-export/2.0)'}
    for url in [D3_CDN] + D3_MIRRORS:
        try:
            print(f'  Fetching D3.js from {url.split("/")[2]}...')
            with urlopen(Request(url, headers=headers), timeout=15) as r:
                js = r.read().decode('utf-8')
                print(f'  D3.js embedded ({len(js)//1024} KB)')
                return js
        except (URLError, Exception) as e:
            print(f'  Could not fetch from {url.split("/")[2]}: {e}')
    print('  Warning: all mirrors failed, falling back to CDN link')
    return None


# ---------------------------------------------------------------------------
# HTML template  (uses .replace() with sentinel tokens — no .format())
# ---------------------------------------------------------------------------

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE__</title>
<style>
/* ─── Reset & tokens ─────────────────────────────────────────── */
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

:root {
  --bg:       #0b0b0b;
  --panel:    #101010;
  --s1:       #161616;
  --s2:       #1c1c1c;
  --s3:       #222;
  --b1:       #1a1a1a;
  --b2:       #262626;
  --b3:       #333;
  --tx:       #f0f0f0;
  --tx2:      #888;
  --tx3:      #444;
  --accent:   #7c5aed;
  --accent-l: #a78bfa;
  --link:     #6ea8fe;
  --radius:   8px;
}

body {
  font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
  background: var(--bg);
  color: var(--tx);
  height: 100vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}

/* ─── Topbar ─────────────────────────────────────────────────── */
.topbar {
  height: 48px;
  min-height: 48px;
  background: var(--panel);
  border-bottom: 1px solid var(--b1);
  display: flex;
  align-items: center;
  padding: 0 16px;
  gap: 12px;
  z-index: 20;
}

@keyframes pulseWave {
  0% { transform: scale(1); opacity: 0.6; }
  100% { transform: scale(3.5); opacity: 0; }
}
.pulse-wave {
  animation: pulseWave 2s infinite cubic-bezier(0.215, 0.61, 0.355, 1);
  fill: transparent;
  pointer-events: none;
}
.pulse-wave:nth-child(2) {
  animation-delay: 1s;
}

.logo {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  text-decoration: none;
}
.logo-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--tx);
  letter-spacing: -0.15px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 260px;
}

.tb-sep { width: 1px; height: 16px; background: var(--b3); flex-shrink: 0; }

.app-name {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: var(--tx2);
  flex-shrink: 0;
  font-family: 'JetBrains Mono', 'Fira Code', monospace, inherit;
}
.tb-doc {
  font-size: 12.5px;
  color: var(--tx2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 280px;
  flex-shrink: 1;
}
.tb-stats {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 11px;
  color: var(--tx3);
  flex-shrink: 0;
}
.tb-stat { display: flex; align-items: center; gap: 4px; }

/* ─── Workspace ──────────────────────────────────────────────── */
.workspace { display: flex; flex: 1; overflow: hidden; min-height: 0; }

/* ─── Graph panel ────────────────────────────────────────────── */
#graph-panel {
  width: 54%;
  min-width: 300px;
  flex-shrink: 0;
  position: relative;
  background: var(--bg);
  overflow: hidden;
}
#graph-svg { width: 100%; height: 100%; display: block; }

/* graph controls */
.gc {
  position: absolute;
  bottom: 16px;
  right: 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  z-index: 5;
}
.gc-btn {
  width: 28px; height: 28px;
  background: rgba(16,16,16,.9);
  border: 1px solid var(--b3);
  border-radius: 6px;
  color: var(--tx2);
  font-size: 14px;
  font-family: inherit;
  font-weight: 500;
  cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  transition: border-color .12s, color .12s;
  backdrop-filter: blur(4px);
  user-select: none;
}
.gc-btn:hover { border-color: var(--tx2); color: var(--tx); }
.gc-btn.on { border-color: var(--tx2); color: var(--tx); }

/* legend */
.gl {
  position: absolute;
  bottom: 16px;
  left: 14px;
  display: flex;
  flex-direction: column;
  gap: 5px;
  z-index: 5;
}
.gl-item { display: flex; align-items: center; gap: 6px; font-size: 10.5px; color: var(--tx3); }
.gl-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }

/* floating search button */
.fsb {
  position: absolute;
  top: 14px;
  left: 14px;
  width: 34px; height: 34px;
  background: rgba(16,16,16,.88);
  border: 1px solid var(--b3);
  border-radius: 8px;
  color: var(--tx2);
  cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  transition: border-color .12s, color .12s, background .12s;
  backdrop-filter: blur(6px);
  z-index: 8;
}
.fsb:hover { border-color: var(--tx2); color: var(--tx); background: rgba(30,30,30,.95); }
.fsb.open  { border-color: var(--tx); color: var(--tx); background: rgba(30,30,30,.98); }

/* search overlay on graph */
.sp {
  position: absolute;
  top: 14px;
  left: 56px;
  width: 300px;
  background: rgba(14,14,14,.97);
  border: 1px solid var(--b3);
  border-radius: 10px;
  z-index: 9;
  display: none;
  flex-direction: column;
  backdrop-filter: blur(12px);
  box-shadow: 0 16px 40px rgba(0,0,0,.6);
  overflow: hidden;
}
.sp.open { display: flex; animation: fadeUp .15s ease; }

.sp-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--b2);
}
.sp-head svg { color: var(--tx3); flex-shrink: 0; }
#sp-input {
  flex: 1;
  background: none;
  border: none;
  outline: none;
  font: inherit;
  font-size: 13px;
  color: var(--tx);
  caret-color: var(--tx);
}
#sp-input::placeholder { color: var(--tx3); }
.sp-close {
  background: none; border: none;
  color: var(--tx3); font-size: 16px; cursor: pointer; line-height: 1;
  padding: 0 2px;
  transition: color .1s;
}
.sp-close:hover { color: var(--tx); }

.sp-results {
  max-height: 320px;
  overflow-y: auto;
}
.sp-results::-webkit-scrollbar { width: 3px; }
.sp-results::-webkit-scrollbar-thumb { background: var(--b3); border-radius: 3px; }

.sp-empty {
  padding: 20px 14px;
  font-size: 12px;
  color: var(--tx3);
  text-align: center;
}
.sp-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 9px 14px;
  font-size: 12.5px;
  cursor: pointer;
  border-bottom: 1px solid var(--b1);
  gap: 10px;
  transition: background .1s;
}
.sp-item:hover { background: var(--s2); }
.sp-item:last-child { border-bottom: none; }
.sp-item-name { color: var(--tx); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.sp-item-count {
  font-size: 11px;
  font-weight: 600;
  color: var(--tx3);
  background: var(--s3);
  border-radius: 100px;
  padding: 1px 7px;
  white-space: nowrap;
  flex-shrink: 0;
}

/* highlight mark */
mark.hl {
  background: rgba(251,191,36,.28);
  color: #fde68a;
  border-radius: 2px;
  padding: 0 1px;
  outline: 1px solid rgba(251,191,36,.35);
}
mark.hl.current {
  background: rgba(251,191,36,.55);
  color: #fff;
  outline-color: rgba(251,191,36,.7);
}

/* ─── Resizer ────────────────────────────────────────────────── */
.resizer {
  width: 3px;
  background: var(--b1);
  cursor: col-resize;
  flex-shrink: 0;
  z-index: 10;
  transition: background .15s;
}
.resizer:hover, .resizer.dragging { background: var(--b3); }

/* ─── Note panel ─────────────────────────────────────────────── */
#note-panel {
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  min-width: 0;
  background: var(--panel);
  border-left: 1px solid var(--b1);
}

/* note header */
.nh {
  padding: 14px 24px 12px;
  border-bottom: 1px solid var(--b1);
  flex-shrink: 0;
}
.nh-crumb {
  font-size: 10.5px;
  color: var(--tx3);
  margin-bottom: 5px;
  display: flex;
  align-items: center;
  gap: 4px;
}
.nh-title {
  font-size: 18px;
  font-weight: 700;
  color: var(--tx);
  letter-spacing: -0.4px;
  line-height: 1.25;
}
.nh-meta {
  display: flex;
  align-items: center;
  gap: 7px;
  margin-top: 10px;
  flex-wrap: wrap;
}
.badge {
  font-size: 10.5px;
  padding: 2px 8px;
  border-radius: 100px;
  background: var(--s2);
  border: 1px solid var(--b2);
  color: var(--tx2);
  display: flex; align-items: center; gap: 4px;
  white-space: nowrap;
}

/* note content */
#note-content {
  flex: 1;
  overflow-y: auto;
  padding: 28px 32px 56px;
  background: var(--panel);
  scroll-behavior: smooth;
}
#note-content::-webkit-scrollbar { width: 4px; }
#note-content::-webkit-scrollbar-thumb { background: var(--b3); border-radius: 4px; }
#note-content::-webkit-scrollbar-thumb:hover { background: var(--tx3); }

/* ─── Markdown body ──────────────────────────────────────────── */
.md { max-width: 720px; font-size: 14.5px; line-height: 1.82; color: var(--tx); }

.md h1 {
  font-size: 1.85em; font-weight: 800; letter-spacing: -.5px;
  color: #fff; margin: 0 0 .65em; line-height: 1.2;
}
.md h2 {
  font-size: 1.3em; font-weight: 700; letter-spacing: -.25px;
  color: #ebebeb; margin: 1.6em 0 .5em;
  padding-bottom: .35em; border-bottom: 1px solid var(--b2);
}
.md h3 { font-size: 1.1em; font-weight: 600; color: #d8d8d8; margin: 1.3em 0 .4em; }
.md h4, .md h5, .md h6 { font-size: 1em; font-weight: 600; color: var(--tx2); margin: 1em 0 .3em; }

.md p { margin: .65em 0; }
.md ul, .md ol { margin: .5em 0 .5em 1.5em; }
.md li { margin: .28em 0; }
.md li::marker { color: var(--tx3); }
.md strong { color: #fff; font-weight: 700; }
.md em { color: var(--tx2); font-style: italic; }

.md a { color: var(--link); text-decoration: none; }
.md a:hover { text-decoration: underline; }

.md code {
  background: var(--s2);
  border: 1px solid var(--b2);
  padding: 1px 5px;
  border-radius: 4px;
  font-size: .84em;
  font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', 'Consolas', monospace;
  color: #c0c0c0;
}
.md pre {
  background: #080808;
  border: 1px solid var(--b2);
  border-top: 2px solid var(--b3);
  border-radius: var(--radius);
  padding: 16px 18px;
  margin: 1em 0;
  overflow-x: auto;
}
.md pre code {
  background: none; border: none; padding: 0;
  color: #d0d0d0; font-size: .875em; line-height: 1.7;
}

.md blockquote {
  border-left: 2px solid var(--b3);
  margin: 1em 0;
  padding: 8px 18px;
  color: var(--tx2);
  font-style: italic;
}

.md table { border-collapse: collapse; width: 100%; margin: 1em 0; }
.md th {
  background: var(--s2); border: 1px solid var(--b2);
  padding: 8px 13px; font-size: 11.5px; font-weight: 600;
  color: var(--tx2); text-align: left;
  text-transform: uppercase; letter-spacing: .4px;
}
.md td { border: 1px solid var(--b1); padding: 8px 13px; font-size: 13.5px; }
.md tr:nth-child(even) td { background: rgba(255,255,255,.02); }

.md hr { border: none; border-top: 1px solid var(--b2); margin: 1.8em 0; }
.md img { max-width: 100%; border-radius: 6px; margin: .5em 0; }

/* ─── Wikilinks ──────────────────────────────────────────────── */
.wikilink {
  background: none;
  border: none;
  padding: 0 1px;
  font: inherit;
  font-size: inherit;
  color: var(--tx2);
  cursor: pointer;
  border-bottom: 1px solid var(--b3);
  border-radius: 2px;
  transition: color .1s, border-color .1s, background .1s;
  line-height: inherit;
}
.wikilink:hover {
  color: var(--tx);
  border-bottom-color: var(--tx3);
  background: var(--s2);
}
.wikilink-broken {
  color: var(--tx3);
  font-style: italic;
  text-decoration: line-through;
}

/* ─── Placeholder ────────────────────────────────────────────── */
.placeholder {
  display: flex; flex-direction: column;
  align-items: center; justify-content: center;
  height: 100%; gap: 16px; text-align: center; padding: 40px;
  animation: fadeUp .3s ease;
}
.placeholder svg { opacity: .12; }
.placeholder h3 { font-size: 14.5px; font-weight: 600; color: var(--tx2); }
.placeholder p { font-size: 12.5px; color: var(--tx3); max-width: 220px; line-height: 1.65; }

/* ─── Tooltip ────────────────────────────────────────────────── */
.tip {
  position: fixed;
  background: var(--s3);
  border: 1px solid var(--b3);
  border-radius: var(--radius);
  padding: 8px 12px;
  font-size: 12px;
  pointer-events: none;
  opacity: 0;
  transition: opacity .1s;
  z-index: 200;
  box-shadow: 0 8px 24px rgba(0,0,0,.6);
  max-width: 220px;
  word-break: break-word;
}
.tip-name { color: var(--tx); font-weight: 600; font-size: 12.5px; }
.tip-sub  { color: var(--tx3); font-size: 10.5px; margin-top: 2px; }

/* ─── Animations ─────────────────────────────────────────────── */
@keyframes fadeUp { from { opacity:0; transform:translateY(6px); } to { opacity:1; transform:none; } }
@keyframes slideIn { from { opacity:0; transform:translateX(8px); } to { opacity:1; transform:none; } }
.anim { animation: slideIn .18s ease; }
</style>
</head>
<body>

<!-- ── Topbar ───────────────────────────────────────────────── -->
<div class="topbar">
  <span class="app-name">OBSIDIAN EXPORT</span>
  <div class="tb-sep"></div>
  <span class="tb-doc">__TITLE__</span>
  <div class="tb-stats">
    <span class="tb-stat">__NOTE_COUNT__ notes</span>
    <span class="tb-stat">__EDGE_COUNT__ links</span>
  </div>
</div>

<!-- ── Workspace ─────────────────────────────────────────────── -->
<div class="workspace">

  <div id="graph-panel">
    <svg id="graph-svg"></svg>

    <!-- floating search -->
    <button class="fsb" id="fsb" onclick="toggleSearch()" title="Search notes">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
        <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
      </svg>
    </button>

    <div class="sp" id="sp">
      <div class="sp-head">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
        </svg>
        <input id="sp-input" type="text" placeholder="Search all notes…" oninput="liveSearch(this.value)" autocomplete="off">
        <button class="sp-close" onclick="closeSearch()">✕</button>
      </div>
      <div id="sp-results"></div>
    </div>

    <div class="gc">
      <button class="gc-btn" onclick="zoomIn()"  title="Zoom In">+</button>
      <button class="gc-btn" onclick="zoomOut()" title="Zoom Out">−</button>
      <button class="gc-btn" onclick="zoomFit()" title="Center Graph" style="font-size:10px">⊡</button>
      <button class="gc-btn on" id="lbl-btn" onclick="toggleLabels()" title="Labels" style="font-size:9px;font-weight:700;letter-spacing:.5px">Aa</button>
    </div>

    <div class="gl" id="gl"></div>
  </div>

  <div class="resizer" id="resizer"></div>

  <div id="note-panel">
    <div class="nh" id="nh">
      <div class="nh-crumb" id="nh-crumb">Vault</div>
      <div class="nh-title" id="nh-title">Select a note</div>
      <div class="nh-meta"  id="nh-meta"></div>
    </div>

    <div id="note-content">
      <div class="placeholder">
        <svg width="80" height="80" viewBox="0 0 80 80" fill="none">
          <circle cx="40" cy="13" r="7"   fill="white"/>
          <circle cx="13" cy="60" r="6"   fill="white"/>
          <circle cx="67" cy="60" r="6"   fill="white"/>
          <circle cx="40" cy="40" r="5.5" fill="white"/>
          <circle cx="25" cy="30" r="3.5" fill="white"/>
          <circle cx="55" cy="30" r="3.5" fill="white"/>
          <line x1="40" y1="13" x2="13" y2="60" stroke="white" stroke-width="1.5"/>
          <line x1="40" y1="13" x2="67" y2="60" stroke="white" stroke-width="1.5"/>
          <line x1="40" y1="13" x2="40" y2="40" stroke="white" stroke-width="1.5"/>
          <line x1="13" y1="60" x2="40" y2="40" stroke="white" stroke-width="1.5"/>
          <line x1="67" y1="60" x2="40" y2="40" stroke="white" stroke-width="1.5"/>
          <line x1="25" y1="30" x2="40" y2="13" stroke="white" stroke-width="1"/>
          <line x1="55" y1="30" x2="40" y2="13" stroke="white" stroke-width="1"/>
          <line x1="25" y1="30" x2="40" y2="40" stroke="white" stroke-width="1"/>
          <line x1="55" y1="30" x2="40" y2="40" stroke="white" stroke-width="1"/>
        </svg>
        <h3>Explore the Graph</h3>
        <p>Click a node to read its content. Drag to rearrange, scroll to zoom.</p>
      </div>
    </div>
  </div>
</div>

<div class="tip" id="tip">
  <div class="tip-name" id="tip-name"></div>
  <div class="tip-sub"  id="tip-sub"></div>
</div>

__D3_SCRIPT__

<script>
/* ── Data ──────────────────────────────────────────────────── */
const G = __GRAPH_JSON__;
const byId = {};
G.nodes.forEach(n => { byId[n.id] = n; });

// degree
const deg = {};
G.edges.forEach(e => {
  deg[e.source] = (deg[e.source] || 0) + 1;
  deg[e.target] = (deg[e.target] || 0) + 1;
});
const r = d => Math.max(7, Math.min(24, 8 + Math.sqrt(deg[d.id] || 0) * 2.4));

/* ── State ─────────────────────────────────────────────────── */
let sim, svgSel, root, zB;
let arcs, circles, haloes, labels;
let selId = null, showLbls = true, isDragging = false;

/* ── Legend ────────────────────────────────────────────────── */
function buildLegend(nodes) {
  const groups = {};
  nodes.forEach(n => {
    const k = n.group || '—';
    if (!groups[k]) groups[k] = { color: n.color, n: 0 };
    groups[k].n++;
  });
  const el = document.getElementById('gl');
  Object.entries(groups)
    .sort((a, b) => b[1].n - a[1].n)
    .slice(0, 8)
    .forEach(([name, v]) => {
      const d = document.createElement('div');
      d.className = 'gl-item';
      d.innerHTML =
        `<span class="gl-dot" style="background:${v.color}"></span>` +
        `${name}<span style="opacity:.4;margin-left:3px">${v.n}</span>`;
      el.appendChild(d);
    });
}

/* ── Graph init ────────────────────────────────────────────── */
function init() {
  const panel = document.getElementById('graph-panel');
  const W = panel.clientWidth, H = panel.clientHeight;

  svgSel = d3.select('#graph-svg').attr('viewBox', `0 0 ${W} ${H}`);
  const defs = svgSel.append('defs');

  // Glow filters
  const f1 = defs.append('filter').attr('id','gn').attr('x','-80%').attr('y','-80%').attr('width','260%').attr('height','260%');
  f1.append('feGaussianBlur').attr('in','SourceGraphic').attr('stdDeviation','3.5').attr('result','b');
  const m1 = f1.append('feMerge');
  m1.append('feMergeNode').attr('in','b');
  m1.append('feMergeNode').attr('in','SourceGraphic');

  const f2 = defs.append('filter').attr('id','gs').attr('x','-120%').attr('y','-120%').attr('width','340%').attr('height','340%');
  f2.append('feGaussianBlur').attr('in','SourceGraphic').attr('stdDeviation','8').attr('result','b');
  const m2 = f2.append('feMerge');
  m2.append('feMergeNode').attr('in','b');
  m2.append('feMergeNode').attr('in','SourceGraphic');

  // Directional arrow marker
  defs.append('marker')
    .attr('id', 'arrow')
    .attr('viewBox', '0 -5 10 10')
    .attr('refX', 22)
    .attr('refY', 0)
    .attr('markerWidth', 4)
    .attr('markerHeight', 4)
    .attr('orient', 'auto')
    .append('path')
    .attr('fill', '#666')
    .attr('d', 'M0,-5L10,0L0,5');

  root = svgSel.append('g');
  zB = d3.zoom().scaleExtent([0.05, 10]).on('zoom', e => root.attr('transform', e.transform));
  svgSel.call(zB);

  const nodes = G.nodes.map(n => ({ ...n }));
  const links = G.edges.map(e => ({ ...e }));
  const n = nodes.length;
  // Physics tuned for radial spread
  const dist  = Math.max(90, Math.min(180, 2200 / Math.sqrt(n)));
  const chg   = Math.max(-900, -35 * Math.sqrt(n) - 150);

  sim = d3.forceSimulation(nodes)
    .force('link',      d3.forceLink(links).id(d => d.id).distance(dist).strength(0.35))
    .force('charge',    d3.forceManyBody().strength(chg).theta(0.85))
    .force('center',    d3.forceCenter(W / 2, H / 2))
    .force('collision', d3.forceCollide(d => r(d) + 15))
    .alphaDecay(0.022);

  // ── Links ──
  arcs = root.append('g').selectAll('path').data(links).join('path')
    .attr('fill', 'none')
    .attr('stroke', d => byId[d.source.id || d.source]?.color || '#fff')
    .attr('stroke-width', 1.2)
    .attr('stroke-opacity', 0.22)
    .attr('marker-end', 'url(#arrow)');

  const tip     = document.getElementById('tip');
  const tipName = document.getElementById('tip-name');
  const tipSub  = document.getElementById('tip-sub');

  // ── Node groups ──
  const nodeG = root.append('g').selectAll('g').data(nodes).join('g')
    .style('cursor', 'pointer')
    .call(d3.drag()
      .on('start', (e, d) => { isDragging = true; if (!e.active) sim.alphaTarget(.3).restart(); d.fx = d.x; d.fy = d.y; })
      .on('drag',  (e, d) => { d.fx = e.x; d.fy = e.y; })
      .on('end',   (e, d) => { isDragging = false; if (!e.active) sim.alphaTarget(0); d.fx = null; d.fy = null; }))
    .on('click', (e, d) => { e.stopPropagation(); openNote(d.id); })
    .on('mouseover', (e, d) => {
      if (isDragging) return;
      const conn = new Set([d.id]);
      links.forEach(l => {
        const s = l.source.id || l.source, t = l.target.id || l.target;
        if (s === d.id) conn.add(t);
        if (t === d.id) conn.add(s);
      });
      const lc = deg[d.id] || 0;
      tip.style.opacity = '1';
      tipName.textContent = d.label;
      tipSub.textContent  = `${d.group || ''}${lc ? '  ·  ' + lc + ' link' + (lc !== 1 ? 's' : '') : ''}`;
      // fade unconnected
      arcs.attr('stroke-opacity', l => {
        const s = l.source.id || l.source, t = l.target.id || l.target;
        return (s === d.id || t === d.id) ? 0.85 : 0.04;
      }).attr('stroke-width', l => {
        const s = l.source.id || l.source, t = l.target.id || l.target;
        return (s === d.id || t === d.id) ? 2 : 1.2;
      });
      circles.attr('opacity', nd => conn.has(nd.id) ? 1 : .12);
      haloes .attr('opacity', nd => conn.has(nd.id) ? .18 : 0);
      labels .attr('opacity', nd => (conn.has(nd.id) && showLbls) ? 1 : .04);
    })
    .on('mousemove', e => {
      if (isDragging) return;
      tip.style.left = (e.clientX + 14) + 'px';
      tip.style.top  = (e.clientY - 10) + 'px';
    })
    .on('mouseout', () => {
      if (isDragging) return;
      tip.style.opacity = '0';
      arcs.attr('stroke-opacity', 0.22).attr('stroke-width', 1.2);
      circles.attr('opacity', 1);
      haloes .attr('opacity', .12);
      labels .attr('opacity', showLbls ? 1 : 0);
    });

  // outer halo (visual only)
  haloes = nodeG.append('circle')
    .attr('r', d => r(d) + 6)
    .attr('fill', d => d.color)
    .attr('opacity', .12)
    .style('pointer-events', 'none');

  // main circle — solid color base with glow
  circles = nodeG.append('circle')
    .attr('r', r)
    .attr('fill', d => d.color)
    .attr('stroke', d => d.color)
    .attr('stroke-width', 1.5)
    .attr('stroke-opacity', 0.4)
    .attr('filter', 'url(#gn)')
    .style('pointer-events', 'none');

  nodeG.each(function(d) {
    if (d.is_root) {
      d3.select(this).append('circle')
        .attr('r', r(d))
        .attr('stroke', d.color)
        .attr('stroke-width', 2)
        .attr('class', 'pulse-wave');
      d3.select(this).append('circle')
        .attr('r', r(d))
        .attr('stroke', d.color)
        .attr('stroke-width', 2)
        .attr('class', 'pulse-wave');
    }
  });

  // orb highlight — small white circle offset top-left → sphere lighting illusion
  nodeG.append('circle')
    .attr('r', d => r(d) * 0.42)
    .attr('cx', d => -r(d) * 0.22)
    .attr('cy', d => -r(d) * 0.22)
    .attr('fill', 'rgba(255,255,255,0.22)')
    .style('pointer-events', 'none');

  // label — white, readable
  labels = nodeG.append('text')
    .text(d => d.label.length > 26 ? d.label.slice(0, 24) + '…' : d.label)
    .attr('dy', d => r(d) + 14)
    .attr('text-anchor', 'middle')
    .attr('fill', '#c8c8c8')
    .attr('font-size', '10.5px')
    .attr('font-family', 'Inter, system-ui, sans-serif')
    .style('pointer-events', 'none')
    .attr('opacity', 1);

  // transparent hit-area on top — captures all mouse/click events for the group
  nodeG.append('circle')
    .attr('r', d => r(d) + 8)
    .attr('fill', 'transparent')
    .attr('stroke', 'none');

  // straight path generator
  function arcPath(d) {
    return `M${d.source.x},${d.source.y} L${d.target.x},${d.target.y}`;
  }

  // entrance animation: nodes fade + scale in from 0
  circles.attr('r', 0).attr('opacity', 0)
    .transition().duration(600).delay((d, i) => i * 12)
    .attr('r', r).attr('opacity', 1);
  haloes.attr('r', 0).attr('opacity', 0)
    .transition().duration(700).delay((d, i) => i * 12)
    .attr('r', d => r(d) + 6).attr('opacity', .12);
  labels.attr('opacity', 0)
    .transition().duration(500).delay((d, i) => 300 + i * 10)
    .attr('opacity', 1);
  arcs.attr('stroke-opacity', 0)
    .transition().duration(800).delay(200)
    .attr('stroke-opacity', 0.22);

  sim.on('tick', () => {
    arcs.attr('d', arcPath);
    nodeG.attr('transform', d => `translate(${d.x},${d.y})`);
  });

  svgSel.on('click', clearSel);
  buildLegend(nodes);
  setTimeout(zoomFit, 1500);
}

/* ── Open note ─────────────────────────────────────────────── */
function openNote(id, highlightTerm) {
  selId = id;
  const note = byId[id];
  if (!note) return;

  circles
    .attr('r', d => d.id === id ? r(d) * 1.5 : r(d))
    .attr('filter', d => d.id === id ? 'url(#gs)' : 'url(#gn)');
  labels
    .attr('fill', d => d.id === id ? '#e8e8e8' : '#c8c8c8')
    .attr('font-weight', d => d.id === id ? '700' : '400');
  haloes
    .attr('r', d => d.id === id ? r(d) + 12 : r(d) + 6)
    .attr('opacity', d => d.id === id ? .35 : .12);

  document.getElementById('nh-crumb').textContent =
    ['Vault', note.group].filter(Boolean).join(' › ');
  document.getElementById('nh-title').textContent = note.label;

  const lc = deg[id] || 0;
  document.getElementById('nh-meta').innerHTML =
    `<span class="badge">${lc} link${lc !== 1 ? 's' : ''}</span>` +
    (note.group ? `<span class="badge">${esc(note.group)}</span>` : '');

  const el = document.getElementById('note-content');
  const html = highlightTerm ? applyHighlight(note.html, highlightTerm) : note.html;
  el.innerHTML = `<div class="md anim">${html}</div>`;
  el.querySelectorAll('button.wikilink[data-note-id]').forEach(btn => {
    btn.addEventListener('click', ev => { ev.preventDefault(); openNote(btn.dataset.noteId); });
  });

  if (highlightTerm) {
    // scroll to first highlighted match
    requestAnimationFrame(() => {
      const first = el.querySelector('mark.hl');
      if (first) first.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  } else {
    el.scrollTop = 0;
  }
}

function applyHighlight(html, term) {
  // wrap occurrences of term in <mark class="hl">; skip inside HTML tags
  const re_esc = new RegExp('[.*+?^${}()|[\\]\\\\]', 'g');
  const escaped = term.replace(re_esc, '\\\\$&');
  const re = new RegExp(`(?![^<]*>)(${escaped})`, 'gi');
  let first = true;
  return html.replace(re, (_, m) => {
    const cls = first ? 'hl current' : 'hl';
    first = false;
    return `<mark class="${cls}">${m}</mark>`;
  });
}

function clearSel() {
  if (!selId) return;
  selId = null;
  circles.attr('r', r).attr('filter', 'url(#gn)');
  labels.attr('fill', '#c8c8c8').attr('font-weight', '400');
  haloes.attr('r', d => r(d) + 6).attr('opacity', .12);
}

/* ── Node filter (graph dimming) ───────────────────────────── */
function filterNodes(q) {
  if (!circles) return;
  if (!q) {
    circles.attr('opacity', 1);
    labels .attr('opacity', showLbls ? 1 : 0);
    arcs   .attr('stroke-opacity', 0.22);
    return;
  }
  q = q.toLowerCase();
  const hit = d => d.label.toLowerCase().includes(q) || d.id.toLowerCase().includes(q);
  circles.attr('opacity', d => hit(d) ? 1 : .05);
  labels .attr('opacity', d => hit(d) && showLbls ? 1 : .03);
  arcs   .attr('stroke-opacity', .06);
}

/* ── Floating search ───────────────────────────────────────── */
// build plain-text index at init time for fast searching
let plainText = {};
function buildSearchIndex() {
  const tmp = document.createElement('div');
  G.nodes.forEach(n => {
    tmp.innerHTML = n.html;
    plainText[n.id] = tmp.textContent || '';
  });
}

function toggleSearch() {
  const sp = document.getElementById('sp');
  const fsb = document.getElementById('fsb');
  const isOpen = sp.classList.contains('open');
  if (isOpen) {
    closeSearch();
  } else {
    sp.classList.add('open');
    fsb.classList.add('open');
    document.getElementById('sp-input').focus();
  }
}

function closeSearch() {
  document.getElementById('sp').classList.remove('open');
  document.getElementById('fsb').classList.remove('open');
  document.getElementById('sp-input').value = '';
  document.getElementById('sp-results').innerHTML = '';
}

function liveSearch(q) {
  const el = document.getElementById('sp-results');
  q = q.trim();
  if (!q) { el.innerHTML = ''; return; }

  const ql = q.toLowerCase();
  const results = [];
  G.nodes.forEach(n => {
    const txt = plainText[n.id] || '';
    const count = (txt.toLowerCase().match(new RegExp(ql.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&'), 'g')) || []).length;
    if (count > 0) results.push({ id: n.id, label: n.label, count });
  });
  results.sort((a, b) => b.count - a.count);

  if (!results.length) {
    el.innerHTML = `<div class="sp-empty">No results for "${esc(q)}"</div>`;
    return;
  }

  el.innerHTML = results.map(res =>
    `<div class="sp-item" data-note-id="${esc(res.id)}" data-term="${esc(q)}">
      <span class="sp-item-name">${esc(res.label)}</span>
      <span class="sp-item-count">${res.count}×</span>
    </div>`
  ).join('');
  el.querySelectorAll('.sp-item[data-note-id]').forEach(item => {
    item.addEventListener('click', () => pickResult(item.dataset.noteId, item.dataset.term));
  });
}

function pickResult(id, term) {
  closeSearch();
  openNote(id, term);
  // briefly pulse the node in the graph
  if (circles) {
    circles.filter(d => d.id === id)
      .transition().duration(200).attr('r', d => r(d) * 2)
      .transition().duration(300).attr('r', d => r(d) * 1.5);
  }
}

/* ── Controls ──────────────────────────────────────────────── */
function toggleLabels() {
  showLbls = !showLbls;
  labels.attr('opacity', showLbls ? 1 : 0);
  document.getElementById('lbl-btn').classList.toggle('on', showLbls);
}
function zoomIn()  { svgSel.transition().duration(240).call(zB.scaleBy, 1.45); }
function zoomOut() { svgSel.transition().duration(240).call(zB.scaleBy, 0.69); }
function zoomFit() {
  try {
    const b = root.node().getBBox();
    if (!b.width || !b.height) return;
    const p = document.getElementById('graph-panel');
    const W = p.clientWidth, H = p.clientHeight, pad = 60;
    const sc = Math.min(0.9, (W - pad*2) / b.width, (H - pad*2) / b.height);
    const tx = W/2 - sc*(b.x + b.width/2);
    const ty = H/2 - sc*(b.y + b.height/2);
    svgSel.transition().duration(600)
      .call(zB.transform, d3.zoomIdentity.translate(tx, ty).scale(sc));
  } catch(_) {}
}

/* ── Resizable split ───────────────────────────────────────── */
(function() {
  const rz = document.getElementById('resizer');
  const gp = document.getElementById('graph-panel');
  let sx, sw;
  rz.addEventListener('mousedown', e => {
    sx = e.clientX; sw = gp.offsetWidth;
    rz.classList.add('dragging');
    const mv = e => gp.style.width = Math.max(280, Math.min(window.innerWidth * .8, sw + e.clientX - sx)) + 'px';
    const up = () => { rz.classList.remove('dragging'); document.removeEventListener('mousemove', mv); document.removeEventListener('mouseup', up); };
    document.addEventListener('mousemove', mv);
    document.addEventListener('mouseup', up);
    e.preventDefault();
  });
})();

/* ── Color helpers for gradient fallback ───────────────────── */
function lightenHex(hex, t) {
  const r = parseInt(hex.slice(1,3),16), g = parseInt(hex.slice(3,5),16), b = parseInt(hex.slice(5,7),16);
  const lr = Math.round(r + (255-r)*t), lg = Math.round(g + (255-g)*t), lb = Math.round(b + (255-b)*t);
  return '#' + [lr,lg,lb].map(x=>x.toString(16).padStart(2,'0')).join('');
}
function darkenHex(hex, t) {
  const r = parseInt(hex.slice(1,3),16), g = parseInt(hex.slice(3,5),16), b = parseInt(hex.slice(5,7),16);
  const dr = Math.round(r*(1-t)), dg = Math.round(g*(1-t)), db = Math.round(b*(1-t));
  return '#' + [dr,dg,db].map(x=>x.toString(16).padStart(2,'0')).join('');
}

function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

window.openNote    = openNote;
window.selectNode  = openNote;
window.filterNodes = filterNodes;
window.pickResult  = pickResult;
window.toggleSearch = toggleSearch;
window.closeSearch  = closeSearch;
window.liveSearch   = liveSearch;

window.addEventListener('DOMContentLoaded', () => { init(); buildSearchIndex(); });
window.addEventListener('resize', () => {
  const p = document.getElementById('graph-panel');
  svgSel.attr('viewBox', `0 0 ${p.clientWidth} ${p.clientHeight}`);
  if (sim) sim.force('center', d3.forceCenter(p.clientWidth/2, p.clientHeight/2)).alpha(.06).restart();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { clearSel(); closeSearch(); }
  if ((e.ctrlKey || e.metaKey) && e.key === 'f') { e.preventDefault(); toggleSearch(); }
});
// close search on click outside
document.addEventListener('click', e => {
  const sp = document.getElementById('sp');
  const fsb = document.getElementById('fsb');
  if (sp && sp.classList.contains('open') && !sp.contains(e.target) && !fsb.contains(e.target)) closeSearch();
});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTML generation
# ---------------------------------------------------------------------------

def generate_html(nodes: dict, edges: list, title: str, d3_js: str | None) -> str:
    nodes_list = list(nodes.values())
    graph_json = json.dumps({'nodes': nodes_list, 'edges': edges}, ensure_ascii=False)
    graph_json = graph_json.replace('</', '<\\/')  # prevent </script> injection

    if d3_js:
        d3_script = f'<script>{d3_js}</script>'
    else:
        d3_script = f'<script src="{D3_CDN}"></script>'

    return (HTML_TEMPLATE
            .replace('__TITLE__',       escape(title))
            .replace('__NOTE_COUNT__',  str(len(nodes_list)))
            .replace('__EDGE_COUNT__',  str(len(edges)))
            .replace('__GRAPH_JSON__',  graph_json)
            .replace('__D3_SCRIPT__',   d3_script))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    import argparse, sys
    parser = argparse.ArgumentParser(description='Export Obsidian notes to interactive HTML')
    parser.add_argument('--root',    required=True,              help='Starting .md file or folder')
    parser.add_argument('--vault',   default=None,               help='Vault root for resolving wikilinks')
    parser.add_argument('--depth',   type=int, default=2,        help='Max wikilink traversal depth (0=unlimited)')
    parser.add_argument('--output',  default='obsidian_export.html', help='Output HTML path')
    parser.add_argument('--title',   default=None,               help='Title shown in the HTML')
    parser.add_argument('--exclude', default='',                 help='Comma-separated substrings to ignore (e.g. Indice,Home)')
    parser.add_argument('--isolate', action='store_true',        help='Stop traversing links once a note is outside the root path')
    parser.add_argument('--offline', action='store_true',        help='Embed D3.js (requires internet at build time)')
    args = parser.parse_args()

    root = Path(args.root)
    if not root.exists():
        print(f'Error: path not found: {root}', file=sys.stderr)
        sys.exit(1)

    if args.vault:
        vault = Path(args.vault)
    else:
        vault = root.parent if root.is_file() else root
        print(f'  Note: --vault not specified, defaulting to {vault}. Wikilinks to notes outside this folder will not resolve.', file=sys.stderr)
    title = args.title or root.stem.replace('_', ' ')

    print(f'Root   : {root}')
    print(f'Vault  : {vault}')
    print(f'Depth  : {args.depth} (0=unlimited)')
    if args.exclude:
        print(f'Exclude: {args.exclude}')
    print(f'Isolate: {"Yes" if args.isolate else "No"}')

    excludes = [x for x in args.exclude.split(',') if x.strip()]
    nodes, edges = build_graph(root, vault, args.depth, excludes, args.isolate)
    print(f'Result : {len(nodes)} notes, {len(edges)} connections')

    d3_js = None
    if args.offline:
        d3_js = fetch_d3()

    html = generate_html(nodes, edges, title, d3_js)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding='utf-8')
    print(f'Output : {out} ({out.stat().st_size // 1024} KB)')
    print('Done. Open in any browser.')


if __name__ == '__main__':
    main()

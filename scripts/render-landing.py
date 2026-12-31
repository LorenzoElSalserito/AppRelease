#!/usr/bin/env python3
"""Render the repository landing page (index.html) for GitHub Pages.

Called by build-repo.sh once the APT/DNF trees are in place:

    render-landing.py SITE BASE_URL REPO_NAME SUITE COMPONENT FINGERPRINT \
                      BUILT_AT PKG_BASE_URL [RELEASES_BASE_URL]

Packages are grouped per application, so the page reads as a catalogue
instead of a raw file dump. Static assets (fonts, icon) come from ../site and
are copied next to index.html by build-repo.sh.
"""
import html
import os
import re
import subprocess
import sys
import urllib.parse

site, base, name, suite, component, fpr, built, pkgbase = sys.argv[1:9]
relbase = sys.argv[9] if len(sys.argv) > 9 else ""
esc = html.escape


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------
def human(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def version_key(v):
    # Natural ordering: 1.10 sorts after 1.9.
    return [(0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"(\d+)", v) if p]


def walk(subdir, ext):
    root = os.path.join(site, subdir)
    for dirpath, _dirs, files in os.walk(root):
        for fn in sorted(files):
            if fn.lower().endswith(ext):
                full = os.path.join(dirpath, fn)
                yield os.path.relpath(full, site), fn, os.path.getsize(full)


def query(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True,
                             env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    fields = out.strip().split("\t")
    return fields if len(fields) == 3 and all(fields) else None


# The install command needs the real package name, and release assets are
# often named freely (associago_v0.2.0.deb holds associago-desktop), so read
# the package metadata. The file name is only a fallback.
def parse_deb(fn, path):
    meta = query(["dpkg-deb", "--showformat=${Package}\t${Version}\t${Architecture}", "-W", path])
    if meta:
        return tuple(meta)
    parts = fn[:-4].split("_")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    return fn[:-4], "", ""


def parse_rpm(fn, path):
    meta = query(["rpm", "-qp", "--nosignature", "--qf", "%{NAME}\t%{VERSION}-%{RELEASE}\t%{ARCH}", path])
    if meta:
        return tuple(meta)
    stem = fn[:-4]
    stem, _, arch = stem.rpartition(".")
    bits = stem.rsplit("-", 2)
    if len(bits) == 3:
        return bits[0], f"{bits[1]}-{bits[2]}", arch
    return stem or fn[:-4], "", arch


apps = {}  # normalized name -> app record
aliases = {}  # normalized package or file-name prefix -> key in apps


def app_for(pkg, fn):
    key = norm(pkg)
    # Remember the file's own name prefix too (associago_v0.2.0.deb ->
    # associago), so an AppImage named like the package files still lands on
    # its app even when the package is called something else.
    aliases[key] = key
    aliases.setdefault(norm(re.split(r"[_-]v?\d", fn, maxsplit=1)[0]), key)
    return apps.setdefault(key, {"deb": "", "rpm": "", "versions": {}, "extra": []})


def pairs(fn):
    with open(os.path.join(site, fn), encoding="utf-8") as fh:
        return dict(line.rstrip("\n").split("\t") for line in fh if line.strip())


# The pool is named after the package metadata; build-repo.sh records the name
# each file had in its release, which is what the AppImages next to it share.
# What it made itself, such as the keyring package, has none and is not listed.
origins = pairs(".deb-origins.tsv")
# A package that changed name is one app, under the name it has now.
renamed = pairs(".renamed.tsv")

keyring = f"{name.lower()}-archive-keyring"
for rel, fn, size in walk("deb/pool", ".deb"):
    if rel not in origins:
        continue
    pkg, ver, arch = parse_deb(fn, os.path.join(site, rel))
    pkg = renamed.get(pkg, pkg)
    app = app_for(pkg, origins[rel])
    app["deb"] = app["deb"] or pkg
    app["versions"].setdefault(ver, []).append(
        {"url": f"{pkgbase}/{urllib.parse.quote(rel)}", "fn": fn, "size": size, "label": f".deb · {arch or '?'}"})

for rel, fn, size in walk("rpm", ".rpm"):
    pkg, ver, arch = parse_rpm(fn, os.path.join(site, rel))
    pkg = renamed.get(pkg, pkg)
    app = app_for(pkg, fn)
    app["rpm"] = app["rpm"] or pkg
    # rpm versions carry a release suffix; file them under the bare upstream
    # version when a .deb already uses it, so one row shows both formats.
    upstream = ver.split("-")[0]
    key = upstream if upstream in app["versions"] else ver
    app["versions"].setdefault(key, []).append(
        {"url": f"{pkgbase}/{rel}", "fn": fn, "size": size, "label": f".rpm · {arch or '?'}"})

# Files outside the APT/DNF indexes: AppImages, archives, checksums.
others = []
manifest = os.path.join(site, ".other-assets.tsv")
if relbase and os.path.exists(manifest):
    with open(manifest, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rel, size = line.rstrip("\n").split("\t")
                url = relbase.rstrip("/") + "/" + urllib.parse.quote(rel)
                others.append((url, os.path.basename(rel), int(size)))
else:
    for rel, fn, size in walk("files", ""):
        others.append((f"{pkgbase}/{rel}", fn, size))

# Attach a manual download to the app whose name starts its file name or its
# release tag, and to the version that name mentions; whatever matches nothing
# is listed on its own.
loose = []
for url, fn, size in sorted(others, key=lambda r: r[1].lower()):
    tag = urllib.parse.unquote(url).rsplit("/", 2)[-2] if "/" in url else ""
    target = next((aliases[k] for k in sorted(aliases, key=len, reverse=True)
                   if k and (norm(fn).startswith(k) or norm(tag).startswith(k))), None)
    ext = fn.rsplit(".", 1)[-1] if "." in fn else ""
    label = f".{ext}" if 0 < len(ext) <= 8 else fn
    entry = {"url": url, "fn": fn, "size": size, "label": label}
    if not target:
        entry["label"] = fn
        loose.append(entry)
        continue
    app = apps[target]
    ver = next((v for v in sorted(app["versions"], key=len, reverse=True)
                if v and (v in fn or v in tag)), None)
    if ver:
        app["versions"][ver].append(entry)
    else:
        app["extra"].append(entry)


# ---------------------------------------------------------------------------
# Markup helpers
# ---------------------------------------------------------------------------
ICON_COPY = ('<svg aria-hidden="true" viewBox="0 0 16 16"><rect x="5" y="5" width="9" height="9" rx="2"/>'
             '<path d="M11 5V3.5A1.5 1.5 0 0 0 9.5 2h-6A1.5 1.5 0 0 0 2 3.5v6A1.5 1.5 0 0 0 3.5 11H5"/></svg>')
ICON_DOWN = ('<svg aria-hidden="true" viewBox="0 0 16 16"><path d="M8 2v8.5M4.5 7 8 10.5 11.5 7M3 13.5h10"/></svg>')


def code_block(text, label):
    return (f'<div class="code"><pre><code>{esc(text)}</code></pre>'
            f'<button type="button" class="copy" data-copy aria-label="Copia: {esc(label)}">'
            f'{ICON_COPY}<span>Copia</span></button></div>')


def file_link(f):
    return (f'<li><a class="file" href="{esc(f["url"])}" title="{esc(f["fn"])}">{ICON_DOWN}'
            f'<span class="fmt">{esc(f["label"])}</span>'
            f'<span class="size">{human(f["size"])}</span></a></li>')


def install_cmd(app):
    # The data attributes let the distribution tabs swap the command.
    apt = f"sudo apt install {app['deb']}" if app["deb"] else ""
    dnf = f"sudo dnf install {app['rpm']}" if app["rpm"] else ""
    zyp = f"sudo zypper install {app['rpm']}" if app["rpm"] else ""
    first = apt or dnf
    return (f'<div class="code code-inline" data-apt="{esc(apt)}" data-dnf="{esc(dnf)}" data-zypper="{esc(zyp)}">'
            f'<pre><code>{esc(first)}</code></pre>'
            f'<button type="button" class="copy" data-copy aria-label="Copia il comando di installazione">'
            f'{ICON_COPY}<span>Copia</span></button>'
            f'<p class="na" hidden>Non disponibile per questo gestore di pacchetti.</p></div>')


def app_row(app):
    title = app["deb"] or app["rpm"]
    versions = sorted(app["versions"], key=version_key, reverse=True)
    latest = versions[0] if versions else ""
    files = app["versions"].get(latest, []) + app["extra"]
    formats = " · ".join(x for x in (("APT" if app["deb"] else ""), ("DNF / zypper" if app["rpm"] else "")) if x)
    older = ""
    if len(versions) > 1:
        items = "".join(
            f'<li><span class="ver">{esc(v)}</span><ul class="files">'
            + "".join(file_link(f) for f in app["versions"][v]) + "</ul></li>"
            for v in versions[1:])
        older = (f'<details class="older"><summary>Versioni precedenti ({len(versions) - 1})</summary>'
                 f'<ul class="older-list">{items}</ul></details>')
    return f"""
    <li class="app">
      <div class="app-head">
        <h3>{esc(title)}</h3>
        <span class="ver">{esc(latest)}</span>
        <span class="via">{esc(formats)}</span>
      </div>
      {install_cmd(app)}
      <ul class="files">{''.join(file_link(f) for f in files)}</ul>
      {older}
    </li>"""


fpr_pretty = " ".join(fpr[i:i + 4] for i in range(0, len(fpr), 4)) if fpr != "unknown" else fpr
repo_url = relbase.rsplit("/releases/", 1)[0] if "/releases/" in relbase else ""

# The long address goes on the second line: the copy button sits on the first.
apt_cmd = f"""sudo curl -fsSLo /usr/share/keyrings/{keyring}.pgp \\
  {base}/{keyring}.pgp
sudo curl -fsSLo /etc/apt/sources.list.d/{name}.sources \\
  {base}/apprelease.sources
sudo curl -fsSLo /etc/apt/preferences.d/{name}.pref \\
  {base}/apprelease.pref
sudo apt update
sudo apt install {keyring}"""
apt_legacy = f"""sudo curl -fsSL {base}/apprelease.list \\
  -o /etc/apt/sources.list.d/{name}.list
sudo apt update"""
dnf_cmd = f"""sudo curl -fsSL {base}/apprelease.repo \\
  -o /etc/yum.repos.d/{name}.repo
sudo rpm --import {base}/public-key.asc
sudo dnf makecache"""
zypper_cmd = f"""sudo rpm --import {base}/public-key.asc
sudo zypper addrepo --gpgcheck --refresh \\
  {pkgbase}/rpm {name}
sudo zypper refresh"""

app_list = sorted(apps.values(), key=lambda a: (a["deb"] or a["rpm"]).lower())
if app_list:
    catalogue = f'<ul class="apps">{"".join(app_row(a) for a in app_list)}</ul>'
else:
    catalogue = '<p class="empty">Nessuna applicazione pubblicata per ora.</p>'
loose_html = ""
if loose:
    loose_html = f"""
  <section aria-labelledby="h-loose">
    <h2 id="h-loose">Altri file</h2>
    <p class="lede">Fuori dagli indici APT e DNF: si scaricano a mano e non si aggiornano da soli.</p>
    <ul class="files">{''.join(file_link(f) for f in loose)}</ul>
  </section>"""

font = "fonts/schibsted-grotesk"
mono = "fonts/jetbrains-mono-400"
page = f"""<!doctype html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(name)} · repository APT e DNF</title>
<meta name="description" content="Repository APT e DNF firmato GPG: le applicazioni si aggiornano con il normale aggiornamento di sistema.">
<link rel="icon" type="image/png" href="favicon.png">
<link rel="preload" href="{font}-latin.woff2" as="font" type="font/woff2" crossorigin>
<style>
  @font-face {{ font-family:"Schibsted Grotesk"; font-weight:400 900; font-display:swap;
    src:url("{font}-latin.woff2") format("woff2");
    unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }}
  @font-face {{ font-family:"Schibsted Grotesk"; font-weight:400 900; font-display:swap;
    src:url("{font}-latin-ext.woff2") format("woff2");
    unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C4,U+2113,U+2C60-2C7F,U+A720-A7FF; }}
  @font-face {{ font-family:"JetBrains Mono"; font-weight:400; font-display:swap;
    src:url("{mono}-latin.woff2") format("woff2");
    unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }}
  @font-face {{ font-family:"JetBrains Mono"; font-weight:400; font-display:swap;
    src:url("{mono}-latin-ext.woff2") format("woff2");
    unicode-range:U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C4,U+2113,U+2C60-2C7F,U+A720-A7FF; }}

  :root {{
    color-scheme: light;
    --bg:#f6f5fb; --surface:#ffffff; --sunken:#eeecf6; --ink:#1c1930; --muted:#59546f;
    --line:#e2dfee; --line-strong:#cdc8e0; --accent:#5443d1; --accent-soft:#e7e3fd; --ok:#0d7a3e;
    --radius:10px; --radius-sm:6px;
    --shadow:0 1px 2px rgb(28 25 48 / .05), 0 6px 20px -8px rgb(28 25 48 / .10);
    --sans:"Schibsted Grotesk", system-ui, sans-serif;
    --mono:"JetBrains Mono", ui-monospace, monospace;
    --s1:.25rem; --s2:.5rem; --s3:.75rem; --s4:1rem; --s5:1.5rem; --s6:2rem; --s7:3rem; --s8:4.5rem;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      color-scheme: dark;
      --bg:#13111b; --surface:#1b1926; --sunken:#0e0d15; --ink:#edebf5; --muted:#a8a3bf;
      --line:#2b2839; --line-strong:#3d394f; --accent:#aa9fff; --accent-soft:#2a2550; --ok:#4fd88a;
      --shadow:0 1px 2px rgb(0 0 0 / .3), 0 8px 24px -10px rgb(0 0 0 / .5);
    }}
  }}

  *, *::before, *::after {{ box-sizing:border-box; }}
  html {{ -webkit-text-size-adjust:100%; }}
  body {{ margin:0; background:var(--bg); color:var(--ink); font:400 1rem/1.6 var(--sans);
         font-feature-settings:"ss01"; -webkit-font-smoothing:antialiased; }}
  ::selection {{ background:var(--accent); color:var(--surface); }}
  a {{ color:var(--accent); text-underline-offset:.2em; text-decoration-thickness:1px; }}
  a:hover {{ text-decoration-thickness:2px; }}
  :focus-visible {{ outline:2px solid var(--accent); outline-offset:2px; border-radius:4px; }}
  code, pre {{ font-family:var(--mono); font-size:.84rem; }}
  svg {{ width:1rem; height:1rem; flex:none; fill:none; stroke:currentColor; stroke-width:1.5;
        stroke-linecap:round; stroke-linejoin:round; }}

  .wrap {{ max-width:46rem; margin:0 auto; padding:var(--s7) var(--s4) var(--s8); }}

  header.top {{ display:grid; grid-template-columns:auto 1fr; gap:var(--s4) var(--s5); align-items:center;
               margin-bottom:var(--s8); }}
  header.top img {{ width:72px; height:72px; }}
  h1 {{ font-size:clamp(2rem, 1.4rem + 2.4vw, 2.75rem); font-weight:800; line-height:1.05;
       letter-spacing:-.03em; margin:0; }}
  header.top p {{ grid-column:1 / -1; margin:0; max-width:36rem; font-size:1.125rem; color:var(--muted);
                 text-wrap:pretty; }}
  .signed {{ display:inline-flex; align-items:center; gap:var(--s2); margin-top:var(--s2);
            font-size:.875rem; color:var(--ok); font-weight:600; }}
  .signed svg {{ width:.95rem; height:.95rem; }}

  section {{ margin-top:var(--s8); }}
  h2 {{ font-size:1.5rem; font-weight:700; letter-spacing:-.02em; line-height:1.2; margin:0 0 var(--s2);
       text-wrap:balance; }}
  .lede {{ margin:0 0 var(--s5); color:var(--muted); max-width:38rem; text-wrap:pretty; }}

  /* Distribution tabs */
  .tabs {{ display:flex; gap:var(--s1); padding:var(--s1); background:var(--sunken); border-radius:var(--radius);
          width:max-content; max-width:100%; overflow-x:auto; margin-bottom:var(--s4); }}
  .tabs [role=tab] {{ font:600 .9rem/1 var(--sans); color:var(--muted); background:none; border:0;
                     padding:.6rem .9rem; border-radius:var(--radius-sm); cursor:pointer; white-space:nowrap;
                     transition:color .15s, background-color .15s; }}
  .tabs [role=tab]:hover {{ color:var(--ink); }}
  .tabs [role=tab][aria-selected=true] {{ background:var(--surface); color:var(--ink); box-shadow:var(--shadow); }}
  .tabs [role=tab] small {{ font-weight:400; color:var(--muted); margin-left:.35rem; }}
  .no-js .tabs {{ display:none; }}
  .panel h3 {{ font-size:1rem; margin:var(--s5) 0 var(--s2); }}
  .js .panel h3.tab-title {{ display:none; }}
  .panel p {{ margin:var(--s3) 0 0; color:var(--muted); font-size:.92rem; }}
  .panel + .panel {{ margin-top:var(--s5); }}
  details {{ margin-top:var(--s4); }}
  summary {{ cursor:pointer; color:var(--muted); font-size:.92rem; width:max-content; max-width:100%; }}
  summary:hover {{ color:var(--ink); }}
  details[open] > summary {{ margin-bottom:var(--s3); }}

  /* Code */
  .code {{ position:relative; background:var(--sunken); border:1px solid var(--line); border-radius:var(--radius); }}
  .code pre {{ margin:0; padding:var(--s4) 6.5rem var(--s4) var(--s4); overflow-x:auto; line-height:1.7;
              scrollbar-width:thin; scrollbar-color:var(--line-strong) transparent; }}
  .copy {{ position:absolute; top:var(--s2); right:var(--s2); display:inline-flex; align-items:center; gap:.4rem;
          min-height:2rem; padding:0 .7rem; font:600 .8rem/1 var(--sans); color:var(--ink);
          background:var(--surface); border:1px solid var(--line-strong); border-radius:var(--radius-sm);
          cursor:pointer; transition:border-color .15s, color .15s; }}
  .copy:hover {{ border-color:var(--accent); color:var(--accent); }}
  .copy:active {{ transform:translateY(1px); }}
  .copy.done {{ color:var(--ok); border-color:currentColor; }}
  .no-js .copy {{ display:none; }}
  .no-js .code pre {{ padding-right:var(--s4); }}
  .code-inline pre {{ padding-block:.65rem; }}
  .code-inline .copy {{ top:50%; transform:translateY(-50%); }}
  .code-inline .copy:active {{ transform:translateY(calc(-50% + 1px)); }}
  .code-inline.unavailable pre, .code-inline.unavailable .copy {{ display:none; }}
  .na {{ margin:0; padding:.65rem var(--s4); color:var(--muted); font-size:.88rem; }}

  /* Catalogue */
  .apps {{ list-style:none; margin:0; padding:0; background:var(--surface); border:1px solid var(--line);
          border-radius:var(--radius); box-shadow:var(--shadow); }}
  .app {{ padding:var(--s5); }}
  .app + .app {{ border-top:1px solid var(--line); }}
  .app-head {{ display:flex; flex-wrap:wrap; align-items:baseline; gap:var(--s2) var(--s3); margin-bottom:var(--s3); }}
  .app-head h3 {{ margin:0; font-size:1.2rem; font-weight:700; letter-spacing:-.01em; }}
  .ver {{ font:400 .82rem/1 var(--mono); color:var(--accent); background:var(--accent-soft);
         padding:.3rem .45rem; border-radius:4px; }}
  .via {{ margin-left:auto; font-size:.85rem; color:var(--muted); }}
  .files {{ list-style:none; margin:var(--s3) 0 0; padding:0; display:flex; flex-wrap:wrap; gap:var(--s2); }}
  .file {{ display:inline-flex; align-items:center; gap:.45rem; min-height:2.25rem; padding:0 .75rem;
          border:1px solid var(--line-strong); border-radius:var(--radius-sm); text-decoration:none;
          color:var(--ink); font-size:.88rem; transition:border-color .15s, background-color .15s; }}
  .file:hover {{ border-color:var(--accent); background:var(--accent-soft); }}
  .file svg {{ color:var(--accent); }}
  .fmt {{ font-weight:600; }}
  .size {{ color:var(--muted); font-variant-numeric:tabular-nums; }}
  .older-list {{ list-style:none; margin:0; padding:0; display:grid; gap:var(--s3); }}
  .older-list .files {{ margin-top:var(--s2); }}
  .empty {{ padding:var(--s6) var(--s5); text-align:center; color:var(--muted); background:var(--surface);
           border:1px dashed var(--line-strong); border-radius:var(--radius); margin:0; }}

  /* Key */
  .code pre.fpr {{ font:400 clamp(.9rem, .8rem + .4vw, 1.05rem)/1.6 var(--mono); letter-spacing:.02em;
         word-spacing:.15em; white-space:pre-wrap; }}
  .links {{ display:flex; flex-wrap:wrap; gap:var(--s2) var(--s5); margin:var(--s4) 0 0; padding:0; list-style:none;
           font-size:.92rem; }}

  footer {{ margin-top:var(--s8); padding-top:var(--s5); border-top:1px solid var(--line); color:var(--muted);
           font-size:.85rem; display:flex; flex-wrap:wrap; gap:var(--s2) var(--s5); justify-content:space-between; }}

  @media (max-width: 34rem) {{
    .wrap {{ padding-top:var(--s6); }}
    header.top {{ margin-bottom:var(--s7); }}
    header.top img {{ width:56px; height:56px; }}
    section {{ margin-top:var(--s7); }}
    .app {{ padding:var(--s4); }}
    .via {{ margin-left:0; flex-basis:100%; }}
    .tabs {{ width:auto; }}
    .tabs [role=tab] {{ flex:1; padding-inline:.5rem; white-space:normal; line-height:1.25; }}
    .tabs [role=tab] small {{ display:none; }}
    .code pre {{ padding-right:var(--s4); padding-top:3rem; }}
    .code-inline pre {{ padding-top:.65rem; padding-right:3.25rem; }}
    .copy span {{ position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }}
    .copy {{ min-width:2.25rem; min-height:2.25rem; justify-content:center; padding:0; }}
  }}
  @media (prefers-reduced-motion: reduce) {{
    *, *::before, *::after {{ transition:none !important; }}
  }}
</style>
</head>
<body class="no-js">
<script>document.body.className = "js";</script>
<div class="wrap">
  <header class="top">
    <img src="icon.webp" alt="" width="72" height="72">
    <div>
      <h1>{esc(name)}</h1>
      <span class="signed"><svg aria-hidden="true" viewBox="0 0 16 16"><path d="M8 1.5 2.5 3.5v4c0 3.2 2.3 5.9 5.5 7 3.2-1.1 5.5-3.8 5.5-7v-4Z"/><path d="m5.5 8 1.8 1.8L10.7 6.3"/></svg>Firmato GPG</span>
    </div>
    <p>Aggiungi il repository una volta sola: da lì le applicazioni si installano con <code>apt</code> o <code>dnf</code> e si aggiornano insieme al resto del sistema.</p>
  </header>

  <main>
  <section aria-labelledby="h-setup">
    <h2 id="h-setup">Aggiungi il repository</h2>
    <p class="lede">Scegli la tua distribuzione e incolla i comandi in un terminale. Servono <code>curl</code> e i permessi di amministratore.</p>

    <div class="tabs" role="tablist" aria-label="Distribuzione">
      <button type="button" role="tab" id="t-apt" aria-controls="p-apt" aria-selected="true" data-pm="apt">Debian, Ubuntu, Mint<small>APT</small></button>
      <button type="button" role="tab" id="t-dnf" aria-controls="p-dnf" aria-selected="false" tabindex="-1" data-pm="dnf">Fedora, RHEL<small>DNF</small></button>
      <button type="button" role="tab" id="t-zypper" aria-controls="p-zypper" aria-selected="false" tabindex="-1" data-pm="zypper">openSUSE<small>zypper</small></button>
    </div>

    <div class="panel" role="tabpanel" id="p-apt" aria-labelledby="t-apt">
      <h3 class="tab-title">Debian, Ubuntu, Linux Mint (APT)</h3>
      {code_block(apt_cmd, "comandi APT")}
      <p>Il file <code>.pref</code> impedisce a questo repository di sostituire i pacchetti della tua distribuzione. L'ultimo comando tiene aggiornata la chiave.</p>
      <details>
        <summary>Debian 10 o Ubuntu 20.04 e precedenti</summary>
        {code_block(apt_legacy, "comandi APT per versioni precedenti")}
        <p>Il formato <code>.sources</code> richiede APT 2.4 o successivo. Questo file fa la stessa cosa nel formato classico: usalo al posto di <code>{esc(name)}.sources</code>, gli altri comandi restano uguali.</p>
      </details>
    </div>
    <div class="panel" role="tabpanel" id="p-dnf" aria-labelledby="t-dnf">
      <h3 class="tab-title">Fedora, RHEL, AlmaLinux, Rocky (DNF)</h3>
      {code_block(dnf_cmd, "comandi DNF")}
    </div>
    <div class="panel" role="tabpanel" id="p-zypper" aria-labelledby="t-zypper">
      <h3 class="tab-title">openSUSE (zypper)</h3>
      {code_block(zypper_cmd, "comandi zypper")}
    </div>
  </section>

  <section aria-labelledby="h-apps">
    <h2 id="h-apps">Applicazioni</h2>
    <p class="lede">Con il repository attivo basta il comando di installazione. I file diretti servono solo se preferisci installare a mano.</p>
    {catalogue}
  </section>
  {loose_html}

  <section aria-labelledby="h-key">
    <h2 id="h-key">Verifica la chiave</h2>
    <p class="lede">Prima di fidarti, confronta questa impronta con l'output di <code>gpg --show-keys</code> sulla chiave scaricata.</p>
    {code_block(fpr_pretty, "impronta della chiave").replace('<pre>', '<pre class="fpr">', 1)}
    <ul class="links">
      <li><a href="public-key.asc">public-key.asc</a></li>
      <li><a href="{esc(keyring)}.pgp">{esc(keyring)}.pgp</a></li>
      <li><a href="apprelease.sources">apprelease.sources</a></li>
      <li><a href="apprelease.pref">apprelease.pref</a></li>
      <li><a href="apprelease.list">apprelease.list</a></li>
      <li><a href="apprelease.repo">apprelease.repo</a></li>
    </ul>
  </section>
  </main>

  <footer>
    <span>Indice rigenerato il {esc(built)}</span>
    {f'<a href="{esc(repo_url)}">Sorgente e istruzioni complete</a>' if repo_url else ''}
  </footer>
</div>

<script>
(() => {{
  const tabs = [...document.querySelectorAll('[role=tab]')];
  const panels = tabs.map(t => document.getElementById(t.getAttribute('aria-controls')));

  function select(i, focus) {{
    tabs.forEach((t, j) => {{
      const on = i === j;
      t.setAttribute('aria-selected', on);
      t.tabIndex = on ? 0 : -1;
      panels[j].hidden = !on;
    }});
    if (focus) tabs[i].focus();
    const pm = tabs[i].dataset.pm;
    document.querySelectorAll('.code-inline').forEach(el => {{
      const cmd = el.dataset[pm] || '';
      el.querySelector('code').textContent = cmd;
      el.classList.toggle('unavailable', !cmd);
      el.querySelector('.na').hidden = !!cmd;
    }});
    try {{ localStorage.setItem('pm', pm); }} catch (e) {{}}
  }}

  tabs.forEach((t, i) => {{
    t.addEventListener('click', () => select(i));
    t.addEventListener('keydown', e => {{
      const k = {{ ArrowRight: 1, ArrowLeft: -1, Home: -i, End: tabs.length - 1 - i }}[e.key];
      if (k === undefined) return;
      e.preventDefault();
      select((i + k + tabs.length) % tabs.length, true);
    }});
  }});
  let saved = null;
  try {{ saved = localStorage.getItem('pm'); }} catch (e) {{}}
  select(Math.max(0, tabs.findIndex(t => t.dataset.pm === saved)));

  document.querySelectorAll('[data-copy]').forEach(btn => {{
    const label = btn.querySelector('span');
    btn.addEventListener('click', async () => {{
      const text = btn.parentElement.querySelector('code').textContent;
      try {{
        await navigator.clipboard.writeText(text);
        btn.classList.add('done');
        label.textContent = 'Copiato';
      }} catch (e) {{
        label.textContent = 'Seleziona e copia';
      }}
      setTimeout(() => {{ btn.classList.remove('done'); label.textContent = 'Copia'; }}, 1800);
    }});
  }});
}})();
</script>
</body>
</html>
"""

with open(os.path.join(site, "index.html"), "w", encoding="utf-8") as fh:
    fh.write(page)

#!/usr/bin/env python3
"""
landrop - share files, whole folders and text between your devices over the LAN.

Run it on any machine:   python3 landrop.py
Open the printed URL on your other devices (phone: scan the QR if `qrcode` is installed).

- Zero dependencies (stdlib only). `pip install qrcode` is optional, for the terminal QR.
- Upload whole folders: drag a folder onto the page, or hit "Choose folder".
  Directory structure is preserved, node_modules/.git/__pycache__ can be skipped.
- Download any folder as a .zip (streamed, nothing is built in RAM or on disk).
- Streams uploads straight to disk, so big files don't eat RAM.
- Resumable file downloads (HTTP Range).
- Token auth via cookie, so random people on your wifi can't browse your files.
- Plain HTTP: fine on a trusted home network, don't run it on public wifi.
"""
import argparse
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

COOKIE = "landrop"
CHUNK = 1 << 20  # 1 MiB
CLIP_MAX = 1 << 20
CTRL = re.compile(r"[\x00-\x1f\x7f]")

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>landrop</title>
<style>
  :root { --bg:#fafafa; --fg:#1a1a1a; --card:#fff; --line:#ddd; --acc:#2f6fed; --mute:#777; --ok:#1f9d55; --err:#d33; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#111214; --fg:#e8e8e8; --card:#1b1c1f; --line:#2c2e33; --acc:#6c9bff; --mute:#8b8f98; --ok:#4ade80; --err:#ff6b6b; }
  }
  * { box-sizing: border-box; }
  body { margin:0; font:16px/1.4 system-ui,sans-serif; background:var(--bg); color:var(--fg); }
  main { max-width:760px; margin:0 auto; padding:16px; }
  h1 { font-size:1.2rem; margin:8px 0 16px; }
  h2 { font-size:.85rem; text-transform:uppercase; letter-spacing:.06em; color:var(--mute); margin:24px 0 8px; display:flex; align-items:center; justify-content:space-between; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px; }
  #drop { border:2px dashed var(--line); text-align:center; padding:28px 12px; cursor:pointer; border-radius:12px; color:var(--mute); }
  #drop.over { border-color:var(--acc); color:var(--acc); }
  .tools { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:10px; }
  .tools label { color:var(--mute); font-size:.9rem; display:flex; gap:6px; align-items:center; }
  .hint { color:var(--mute); font-size:.8rem; margin-top:6px; }
  .up { display:flex; gap:10px; align-items:center; margin-top:8px; font-size:.9rem; }
  .up span { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .up progress { width:120px; }
  .up.ok span { color:var(--ok); } .up.err span { color:var(--err); }
  #crumbs { margin-bottom:8px; font-size:.95rem; color:var(--mute); word-break:break-all; }
  #crumbs a { color:var(--acc); text-decoration:none; }
  .file { display:flex; gap:8px; align-items:center; padding:10px 0; border-bottom:1px solid var(--line); }
  .file:last-child { border-bottom:0; }
  .file .info { flex:1; min-width:0; display:flex; flex-direction:column; }
  .file .info a { color:var(--acc); text-decoration:none; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .file small { color:var(--mute); }
  button, a.btn { font:inherit; font-size:.9rem; padding:8px 12px; border-radius:8px; border:1px solid var(--line); background:var(--card); color:var(--fg); cursor:pointer; text-decoration:none; }
  button.pri { background:var(--acc); border-color:var(--acc); color:#fff; }
  textarea { width:100%; min-height:90px; font:inherit; padding:10px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--fg); resize:vertical; }
  .row { display:flex; gap:8px; margin-top:8px; }
</style>
</head>
<body>
<main>
  <h1>landrop</h1>

  <div id="drop" class="card">Drop files or folders here</div>
  <div class="tools">
    <button class="pri" id="bFiles">Choose files</button>
    <button class="pri" id="bDir">Choose folder</button>
    <label><input type="checkbox" id="skip" checked> Skip node_modules, .git, __pycache__</label>
  </div>
  <div class="hint">Folder picking works in desktop browsers. On a phone, select several files, or download folders as .zip.</div>
  <input id="pick" type="file" multiple hidden>
  <input id="pickDir" type="file" webkitdirectory multiple hidden>
  <div id="ups"></div>

  <h2>Shared text</h2>
  <div class="card">
    <textarea id="clip" placeholder="Paste a link, snippet, or note here"></textarea>
    <div class="row">
      <button class="pri" id="send">Send</button>
      <button id="copy">Copy</button>
    </div>
  </div>

  <h2><span>Files</span><a class="btn" id="zipHere" href="/zip/">Download this folder (.zip)</a></h2>
  <div class="card">
    <div id="crumbs"></div>
    <div id="files">Loading...</div>
  </div>
</main>
<script>
const $ = s => document.querySelector(s);
const enc = encodeURIComponent;
const encPath = p => p.split('/').filter(Boolean).map(enc).join('/');
const cwd = () => decodeURIComponent(location.hash.slice(1));
const SKIP = new Set(['node_modules', '.git', '__pycache__']);
const fmt = n => { const u=['B','KB','MB','GB','TB']; let i=0; while (n>=1024 && i<4) { n/=1024; i++; } return (i ? n.toFixed(1) : n) + ' ' + u[i]; };
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

function flash(msg, cls) {
  const row = el('div', 'up ' + cls); row.append(el('span', '', msg)); $('#ups').prepend(row);
  setTimeout(() => row.remove(), 3500);
}

// ---------- uploads ----------
function startUpload(items) {
  const keep = $('#skip').checked ? items.filter(i => !i.path.split('/').some(s => SKIP.has(s))) : items;
  const skipped = items.length - keep.length;
  if (!keep.length) { flash(items.length ? 'Everything was skipped by the filter' : 'Nothing to upload', 'err'); return; }
  uploadBatch(keep, skipped);
}

async function uploadBatch(items, skipped) {
  const dir = cwd();
  const batch = Math.random().toString(36).slice(2) + Date.now().toString(36);
  const tops = new Set(items.map(i => i.path.split('/')[0]));
  const hasDir = items.some(i => i.path.includes('/'));
  const name = tops.size === 1 ? [...tops][0] + (hasDir ? '/' : '') : items.length + ' files';
  const total = items.reduce((n, i) => n + i.file.size, 0) || 1;

  const row = el('div', 'up'), label = el('span');
  const bar = document.createElement('progress'); bar.max = 100; bar.value = 0;
  row.append(label, bar); $('#ups').prepend(row);

  let doneBytes = 0, done = 0, failed = 0, next = 0;
  const live = new Map();
  const paint = () => {
    let cur = doneBytes; for (const v of live.values()) cur += v;
    bar.value = cur / total * 100;
    label.textContent = name + '  ' + done + '/' + items.length
      + (failed ? ' (' + failed + ' failed)' : '') + (skipped ? ' - skipped ' + skipped : '');
  };
  const send = it => new Promise(resolve => {
    const x = new XMLHttpRequest();
    x.open('PUT', '/api/upload?name=' + enc(it.path) + '&dir=' + enc(dir) + '&batch=' + batch);
    x.upload.onprogress = e => { live.set(it, e.loaded); paint(); };
    const finish = ok => { live.delete(it); doneBytes += it.file.size; ok ? done++ : failed++; paint(); resolve(); };
    x.onload = () => finish(x.status === 200);
    x.onerror = () => finish(false);
    x.send(it.file);
  });
  const worker = async () => { while (next < items.length) await send(items[next++]); };

  paint();
  await Promise.all(Array.from({ length: Math.min(4, items.length) }, worker));
  row.classList.add(failed ? 'err' : 'ok');
  if (!failed) setTimeout(() => row.remove(), 3000);
  refresh();
}

const drop = $('#drop'), pick = $('#pick'), pickDir = $('#pickDir');
drop.onclick = () => pick.click();
$('#bFiles').onclick = () => pick.click();
$('#bDir').onclick = () => pickDir.click();
pick.onchange = () => { startUpload([...pick.files].map(f => ({ file: f, path: f.name }))); pick.value = ''; };
pickDir.onchange = () => { startUpload([...pickDir.files].map(f => ({ file: f, path: f.webkitRelativePath || f.name }))); pickDir.value = ''; };

// drag & drop, including whole folders
const readAll = reader => new Promise(async (resolve, reject) => {
  const all = [];
  try {
    for (;;) {  // readEntries hands back ~100 at a time
      const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
      if (!batch.length) break;
      all.push(...batch);
    }
    resolve(all);
  } catch (e) { reject(e); }
});
async function walk(entry, prefix, out) {
  if (entry.isFile) {
    const file = await new Promise((res, rej) => entry.file(res, rej));
    out.push({ file, path: prefix + entry.name });
  } else if (entry.isDirectory) {
    for (const child of await readAll(entry.createReader())) await walk(child, prefix + entry.name + '/', out);
  }
}
['dragenter', 'dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
drop.addEventListener('dragleave', e => { e.preventDefault(); drop.classList.remove('over'); });
drop.addEventListener('drop', async e => {
  e.preventDefault(); drop.classList.remove('over');
  // grab entries synchronously: dataTransfer is wiped after the first await
  const dt = e.dataTransfer;
  const entries = [...dt.items].filter(i => i.kind === 'file').map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
  const plain = [...dt.files];
  const items = [];
  try {
    if (entries.length) for (const en of entries) await walk(en, '', items);
    else plain.forEach(f => items.push({ file: f, path: f.name }));
  } catch (err) { flash('Could not read the dropped folder', 'err'); return; }
  startUpload(items);
});

// ---------- browsing ----------
let last = '';
function crumbs(path) {
  const c = $('#crumbs'); c.replaceChildren();
  const link = (label, target) => { const a = el('a', '', label); a.href = '#' + enc(target); c.append(a); };
  const parts = path ? path.split('/') : [];
  link('Home', '');
  parts.forEach((p, i) => { c.append(' / '); link(p, parts.slice(0, i + 1).join('/')); });
  $('#zipHere').href = '/zip/' + encPath(path);
}

async function refresh() {
  const dir = cwd();
  const r = await fetch('/api/files?path=' + enc(dir));
  if (!r.ok) { if (dir) location.hash = ''; return; }
  const data = await r.json();
  crumbs(data.path);
  const snap = JSON.stringify(data);
  if (snap === last) return;
  last = snap;

  const box = $('#files'); box.replaceChildren();
  if (!data.entries.length) { box.textContent = 'Nothing here yet.'; return; }
  for (const f of data.entries) {
    const full = data.path ? data.path + '/' + f.name : f.name;
    const isDir = f.type === 'dir';
    const row = el('div', 'file'), info = el('div', 'info');
    const a = el('a', '', (isDir ? '\u{1F4C1} ' : '') + f.name);
    a.href = isDir ? '#' + enc(full) : '/files/' + encPath(full);
    const meta = el('small', '', isDir ? f.count + ' items'
      : fmt(f.size) + '  \u00b7  ' + new Date(f.mtime * 1000).toLocaleString());
    info.append(a, meta); row.append(info);
    if (isDir) { const z = el('a', 'btn', 'Zip'); z.href = '/zip/' + encPath(full); row.append(z); }
    const del = el('button', '', 'Delete');
    del.onclick = async () => {
      if (!confirm(isDir ? 'Delete folder ' + f.name + ' and everything in it?' : 'Delete ' + f.name + '?')) return;
      await fetch('/api/files/' + encPath(full), { method: 'DELETE' });
      last = ''; refresh();
    };
    row.append(del); box.append(row);
  }
}
window.addEventListener('hashchange', () => { last = ''; refresh(); });

// ---------- shared text ----------
const clip = $('#clip');
async function pullClip() {
  if (document.activeElement === clip) return;
  const r = await fetch('/api/clip'); if (!r.ok) return;
  clip.value = (await r.json()).text;
}
$('#send').onclick = async () => {
  await fetch('/api/clip', { method: 'PUT', body: clip.value });
  $('#send').textContent = 'Sent'; setTimeout(() => $('#send').textContent = 'Send', 1200);
};
$('#copy').onclick = async () => {
  try { await navigator.clipboard.writeText(clip.value); }
  catch { clip.select(); document.execCommand('copy'); }
  $('#copy').textContent = 'Copied'; setTimeout(() => $('#copy').textContent = 'Copy', 1200);
};

refresh(); pullClip();
setInterval(refresh, 5000); setInterval(pullClip, 5000);
</script>
</body>
</html>
"""


def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def split_rel(rel: str, sanitize: bool = False):
    """Relative path -> list of safe segments, or None if it tries anything funny.

    sanitize=True (uploads): strip control chars/whitespace and truncate.
    sanitize=False (lookups): must match exactly what is on disk.
    """
    out = []
    for seg in rel.replace("\\", "/").split("/"):
        if sanitize:
            seg = CTRL.sub("", seg).strip()[:200]
        if seg == "":
            continue
        if CTRL.search(seg) or set(seg) == {"."}:  # blocks ., .., ...
            return None
        out.append(seg)
    return out


def reserve_path(folder: str, name: str) -> str:
    """Atomically claim a free filename (name, name (1).ext, ...)."""
    stem, ext = os.path.splitext(name)
    n = 0
    while True:
        cand = name if n == 0 else f"{stem} ({n}){ext}"
        path = os.path.join(folder, cand)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return path
        except FileExistsError:
            n += 1


def claim_folder(srv, base: str, batch: str, top: str) -> str:
    """Pick the destination name for an uploaded folder.

    The first file of a folder upload creates the folder; if one with that name
    already exists it becomes 'name (1)' instead of silently merging. Every other
    file in the same batch reuses the choice. Without a batch id we just merge.
    """
    if not batch:
        return top
    key = (base, batch, top)
    with srv.lock:
        if key in srv.batches:
            return srv.batches[key]
        os.makedirs(base, exist_ok=True)
        n = 0
        while True:
            chosen = top if n == 0 else f"{top} ({n})"
            try:
                os.mkdir(os.path.join(base, chosen))
                break
            except FileExistsError:
                n += 1
        if len(srv.batches) > 5000:
            srv.batches.clear()
        srv.batches[key] = chosen
        return chosen


class _Out:
    """Write-only sink so zipfile can stream straight into the socket."""

    def __init__(self, w):
        self.w = w

    def write(self, b):
        self.w.write(b)
        return len(b)

    def flush(self):
        self.w.flush()


class Handler(BaseHTTPRequestHandler):
    server_version = "landrop"

    def log_message(self, fmt, *args):
        sys.stderr.write("  %-15s %s\n" % (self.address_string(), fmt % args))

    # ---------- helpers ----------
    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authed(self) -> bool:
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        m = jar.get(COOKIE)
        return bool(m) and _eq(m.value, self.server.token)

    def _inside(self, path) -> bool:
        """True if path (after resolving symlinks) is still within the shared root."""
        root = self.server.real_root
        try:
            return os.path.commonpath([os.path.realpath(path), root]) == root
        except ValueError:
            return False

    def _resolve(self, rel, kind):
        """Relative URL path -> absolute path of an existing file/dir inside root, else None."""
        segs = split_rel(rel)
        if segs is None:
            return None
        path = os.path.join(self.server.root, *segs)
        ok = os.path.isfile(path) if kind == "file" else os.path.isdir(path)
        return path if ok and self._inside(path) else None

    @staticmethod
    def _disp(name):
        ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
        return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"

    # ---------- GET ----------
    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)

        # Login via ?t=TOKEN -> set cookie, redirect to clean URL
        if "t" in q:
            if _eq(q["t"][0], self.server.token):
                cookie = f"{COOKIE}={self.server.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
                return self._send(303, headers={"Location": "/", "Set-Cookie": cookie})
            return self._send(403, b"bad token\n")

        if not self._authed():
            return self._send(401, b"Unauthorized. Open the full link printed in the terminal.\n")

        p = url.path
        if p == "/":
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        if p == "/api/files":
            listing = self._list(q.get("path", [""])[0])
            return self._json(listing) if listing else self._send(404, b"not found\n")
        if p == "/api/clip":
            return self._json(self.server.clip)
        if p.startswith("/files/"):
            return self._download(unquote(p[len("/files/"):]))
        if p == "/zip" or p.startswith("/zip/"):
            return self._zip(unquote(p[len("/zip/"):]))
        self._send(404, b"not found\n")

    do_HEAD = do_GET

    def _list(self, rel):
        folder = self._resolve(rel, "dir")
        if folder is None:
            return None
        out = []
        with os.scandir(folder) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        out.append({"name": e.name, "type": "dir",
                                    "count": len(os.listdir(e.path)), "mtime": e.stat().st_mtime})
                    elif e.is_file(follow_symlinks=False) and not e.name.endswith(".part"):
                        st = e.stat()
                        out.append({"name": e.name, "type": "file", "size": st.st_size, "mtime": st.st_mtime})
                except OSError:
                    continue
        out.sort(key=lambda f: (f["type"] != "dir", -f["mtime"]))  # folders first, then newest
        return {"path": "/".join(split_rel(rel)), "entries": out}

    def _download(self, rel):
        path = self._resolve(rel, "file")
        if not path:
            return self._send(404, b"not found\n")
        size = os.path.getsize(path)
        name = os.path.basename(path)
        start, end, code = 0, size - 1, 200

        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:  # suffix range: last N bytes
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                return self._send(416, headers={"Content-Range": f"bytes */{size}"})
            code = 206

        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        # always attachment: an uploaded .html must never render on this origin
        self.send_header("Content-Disposition", self._disp(name))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    buf = f.read(min(CHUNK, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _zip(self, rel):
        """Stream a folder as a .zip. No temp file, no Content-Length (connection close ends it)."""
        folder = self._resolve(rel, "dir")
        if folder is None:
            return self._send(404, b"not found\n")
        prefix = os.path.basename(folder) if split_rel(rel) else "landrop"

        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", self._disp(prefix + ".zip"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        self.close_connection = True
        try:
            with zipfile.ZipFile(_Out(self.wfile), "w", zipfile.ZIP_STORED, strict_timestamps=False) as zf:
                for dirpath, dirnames, filenames in os.walk(folder):
                    dirnames.sort()
                    sub = os.path.relpath(dirpath, folder)
                    base = prefix if sub == "." else prefix + "/" + sub.replace(os.sep, "/")
                    if not dirnames and not filenames:
                        zf.writestr(base + "/", b"")  # keep empty folders
                    for fn in sorted(filenames):
                        full = os.path.join(dirpath, fn)
                        if fn.endswith(".part") or os.path.islink(full):
                            continue
                        try:
                            zf.write(full, base + "/" + fn)
                        except OSError:
                            continue  # unreadable file: skip it, keep the zip valid
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------- PUT (upload / clipboard) ----------
    def do_PUT(self):
        if not self._authed():
            return self._send(401, b"unauthorized\n")
        url = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(411, b"length required\n")

        if url.path == "/api/clip":
            if length > CLIP_MAX:
                return self._send(413, b"too big\n")
            text = self.rfile.read(length).decode("utf-8", "replace")
            self.server.clip = {"text": text, "ts": time.time()}
            return self._json({"ok": True})

        if url.path != "/api/upload":
            return self._send(404, b"not found\n")

        limit = self.server.max_bytes
        if limit and length > limit:
            return self._send(413, b"file too large\n")

        q = parse_qs(url.query)
        dir_segs = split_rel(q.get("dir", [""])[0])
        name_segs = split_rel(q.get("name", [""])[0], sanitize=True)
        if dir_segs is None or name_segs is None:
            return self._send(400, b"bad path\n")
        name_segs = name_segs or ["file"]
        if name_segs[-1].endswith(".part"):
            name_segs[-1] += "_"
        batch = q.get("batch", [""])[0][:64]

        # where does it go? (relative folder paths from folder uploads are rebuilt here)
        base = os.path.join(self.server.root, *dir_segs)
        if not self._inside(base):
            return self._send(400, b"bad path\n")
        try:
            if len(name_segs) > 1:
                top = claim_folder(self.server, base, batch, name_segs[0])
                folder = os.path.join(base, top, *name_segs[1:-1])
            else:
                folder = base
            if not self._inside(folder):
                return self._send(400, b"bad path\n")
            os.makedirs(folder, exist_ok=True)
            dest = reserve_path(folder, name_segs[-1])
        except OSError:
            return self._send(409, b"cannot create that path\n")

        tmp = dest + ".part"
        left = length
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    buf = self.rfile.read(min(CHUNK, left))
                    if not buf:
                        break
                    f.write(buf)
                    left -= len(buf)
            if left:
                raise ConnectionError("client disconnected mid-upload")
            os.replace(tmp, dest)
        except Exception:
            for p in (tmp, dest):
                try:
                    os.remove(p)
                except OSError:
                    pass
            return self._send(400, b"upload failed\n")
        self._json({"ok": True, "name": os.path.relpath(dest, self.server.root).replace(os.sep, "/")})

    # ---------- DELETE ----------
    def do_DELETE(self):
        if not self._authed():
            return self._send(401, b"unauthorized\n")
        path = urlparse(self.path).path
        if not path.startswith("/api/files/"):
            return self._send(404, b"not found\n")
        rel = unquote(path[len("/api/files/"):])
        if not split_rel(rel):  # never delete the share root itself
            return self._send(400, b"bad path\n")
        target = self._resolve(rel, "file")
        if target:
            os.remove(target)
            return self._json({"ok": True})
        target = self._resolve(rel, "dir")
        if target and not os.path.islink(target):
            shutil.rmtree(target, ignore_errors=True)
            return self._json({"ok": True})
        self._send(404, b"not found\n")


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is actually sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="Share files and folders between your devices over the LAN.")
    ap.add_argument("-d", "--dir", default="./landrop-files", help="folder to share (default: ./landrop-files)")
    ap.add_argument("-p", "--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0", help="bind address (use 127.0.0.1 to test locally)")
    ap.add_argument("--token", default=None, help="fixed access token (default: random each run)")
    ap.add_argument("--max-mb", type=int, default=0, help="reject any single upload bigger than this (0 = no limit)")
    args = ap.parse_args()

    root = os.path.abspath(args.dir)
    os.makedirs(root, exist_ok=True)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    srv.root = root
    srv.real_root = os.path.realpath(root)
    srv.token = args.token or secrets.token_urlsafe(9)
    srv.max_bytes = args.max_mb * 1024 * 1024
    srv.clip = {"text": "", "ts": 0}
    srv.lock = threading.Lock()
    srv.batches = {}

    ip = lan_ip() if args.host == "0.0.0.0" else args.host
    url = f"http://{ip}:{args.port}/?t={srv.token}"
    print(f"\n  landrop serving {root}\n\n  Open on your other devices:\n  {url}\n")
    try:
        import qrcode  # optional
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.print_ascii(invert=True)
    except ImportError:
        print("  (pip install qrcode  ->  QR code here so you can scan it with your phone)\n")
    print("  Ctrl+C to stop.\n")

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  bye.")


if __name__ == "__main__":
    main()
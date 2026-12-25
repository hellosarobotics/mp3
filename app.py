#!/usr/bin/env python3
"""
Riproduttore MP3 via QR code, con area di gestione.

Pubblico:
  /p/<nome>             pagina player per l'audio <nome>   (è l'URL contenuto nel QR)
  /a/<nome>.<ext>       audio mp3/m4a/wav in streaming (con Range, necessario per iPhone/Safari)
  /health               "ok"

Gestione (protetta da password):
  /gestione                elenco audio, caricamento, ascolto, QR, eliminazione
  /gestione/stampa/<nome>   pagina di stampa del QR
  /gestione/qr/<nome>.svg  QR in SVG
  /gestione/testo/<nome>   testo sincronizzato (formato LRC)

Dipendenze: libreria standard + "qrcode" (pura Python) per generare i QR.

Configurazione (variabili d'ambiente, l'installer le scrive in /etc/mp3player.env):
  MP3_DIR              cartella degli mp3          (default ./audio)
  HOST, PORT           ascolto                     (default 127.0.0.1:8090)
  SITE_NAME            nome mostrato               (default SA Robotics)
  PUBLIC_URL           es. https://mp3.sa-robotics.com (usato nei QR)
  ADMIN_PASSWORD_HASH  generato con:  python3 app.py --hash-password
  SECRET_KEY           chiave casuale per i cookie di sessione
  MAX_UPLOAD_MB        dimensione massima mp3      (default 100)
  SESSION_HOURS        durata login                (default 12)
"""

import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

try:
    import qrcode
    import qrcode.image.svg
except ImportError:  # il player funziona anche senza; mancano solo i QR
    qrcode = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MP3_DIR = os.path.abspath(os.environ.get("MP3_DIR", os.path.join(BASE_DIR, "audio")))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8090"))
SITE_NAME = os.environ.get("SITE_NAME", "SA Robotics")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "100")) * 1024 * 1024
SESSION_SECONDS = int(os.environ.get("SESSION_HOURS", "12")) * 3600

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
CHUNK = 64 * 1024
COOKIE = "mp3s"

# Protezione dai tentativi di login ripetuti: max 5 errori in 15 minuti per IP
LOGIN_FAILS = {}
LOGIN_LOCK = threading.Lock()
MAX_FAILS, FAIL_WINDOW = 5, 15 * 60


# ---------------------------------------------------------------------------
# Utilità
# ---------------------------------------------------------------------------

def render(tpl, **kw):
    for k, v in kw.items():
        tpl = tpl.replace("{{" + k + "}}", str(v))
    return tpl


# Formati accettati: tutti riprodotti nativamente dai browser di iPhone, Android e PC
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}


def audio_file(name):
    """(percorso, estensione) dell'audio <name> se esiste, altrimenti None."""
    if not NAME_RE.match(name) or ".." in name:
        return None
    for ext in AUDIO_TYPES:
        path = os.path.join(MP3_DIR, name + ext)
        if os.path.dirname(os.path.abspath(path)) == MP3_DIR and os.path.isfile(path):
            return path, ext
    return None


def slugify(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"\.[a-z0-9]{2,4}$", "", text.strip().lower())  # toglie l'estensione
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:80]


def pretty_title(name):
    return name.replace("_", " ").replace("-", " ").strip()


# Titoli scritti dall'utente (con maiuscole, spazi, accenti), salvati accanto agli audio
TITLES_FILE = os.path.join(MP3_DIR, "titoli.json")
TITLES_LOCK = threading.Lock()


def load_titles():
    try:
        with open(TITLES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_title(name, title):
    """Imposta (o rimuove, se vuoto) il titolo di un audio."""
    title = re.sub(r"\s+", " ", title or "").strip()[:120]
    with TITLES_LOCK:
        titles = load_titles()
        if title:
            titles[name] = title
        else:
            titles.pop(name, None)
        tmp = TITLES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(titles, f, ensure_ascii=False, indent=1)
        os.replace(tmp, TITLES_FILE)


def get_title(name, titles=None):
    titles = load_titles() if titles is None else titles
    return titles.get(name) or pretty_title(name)


# Testo sincronizzato: <nome>.lrc accanto all'audio, una riga per verso "[mm:ss.cc] testo"
LRC_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
LRC_META = re.compile(r"^\[[a-zA-Z#]+:.*\]$")
SRT_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->")
MAX_LYRICS = 200 * 1024


def lyrics_path(name):
    return os.path.join(MP3_DIR, name + ".lrc")


def load_lyrics(name):
    try:
        with open(lyrics_path(name), encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return ""


def save_lyrics(name, text):
    """Salva il testo (convertendo l'SRT in LRC), o lo rimuove se vuoto. Restituisce il testo salvato."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if SRT_TIME.search(text):
        text = srt_to_lrc(text)
    path = lyrics_path(name)
    if not text:
        if os.path.exists(path):
            os.remove(path)
        return ""
    tmp = "%s.part-%s" % (path, secrets.token_hex(4))
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text + "\n")
    os.replace(tmp, path)
    return text


def srt_to_lrc(text):
    out = []
    for block in re.split(r"\n\s*\n", text):
        rows = block.strip().split("\n")
        for i, row in enumerate(rows):
            m = SRT_TIME.search(row)
            if m:
                h, mi, sec, frac = m.groups()
                words = re.sub(r"<[^>]+>", "", " ".join(rows[i + 1:])).strip()
                out.append("[%02d:%02d.%s] %s" % (int(h) * 60 + int(mi), int(sec), frac[:2].ljust(2, "0"), words))
                break
    return "\n".join(out)


def parse_lyrics(text):
    """[[secondi, riga], ...] in ordine di tempo; secondi è None per le righe senza tempo."""
    rows, last = [], 0.0
    for raw in text.split("\n"):
        raw = raw.strip()
        if not raw or LRC_META.match(raw):
            continue
        times = [int(m) * 60 + int(s) + (float("0." + f) if f else 0) for m, s, f in LRC_TAG.findall(raw)]
        line = LRC_TAG.sub("", raw).strip()
        for t in times:
            rows.append((t, [round(t, 2), line]))
        if times:
            last = times[-1]
        elif line:
            rows.append((last, [None, line]))   # resta dopo la riga che la precede
    rows.sort(key=lambda r: r[0])
    return [r[1] for r in rows]


def list_audio():
    items = []
    for f in os.listdir(MP3_DIR):
        stem, ext = os.path.splitext(f)
        if ext in AUDIO_TYPES and NAME_RE.match(stem):
            st = os.stat(os.path.join(MP3_DIR, f))
            items.append((stem, ext, st.st_size, st.st_mtime))
    return sorted(items, key=lambda x: x[3], reverse=True)


def fmt_size(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.0f KB" % (n / 1024)
    return "%.1f MB" % (n / 1024 / 1024)


SUPPORTED_FORMATS = (
    (lambda h: h[:4] == b"RIFF" and h[8:12] == b"WAVE", ".wav"),
    # M4A/AAC (memo vocali, registrazioni del telefono); esclusi i 3GP che usano codec AMR
    (lambda h: h[4:8] == b"ftyp" and h[8:10] != b"3g", ".m4a"),
)

OTHER_FORMATS = (
    (lambda h: h[4:8] == b"ftyp", "3GP"),
    (lambda h: h[:4] == b"OggS", "OGG"),
    (lambda h: h[:4] == b"fLaC", "FLAC"),
    (lambda h: h[:4] == b"FORM", "AIFF"),
    (lambda h: h[:4] == b"\x30\x26\xb2\x75", "WMA"),
    (lambda h: h[:4] == b"\x1a\x45\xdf\xa3", "WebM/MKV"),
)


def _mpeg_frame(b):
    """True se 4 byte sono un'intestazione valida di frame MPEG audio."""
    return (b[0] == 0xFF and (b[1] & 0xE0) == 0xE0
            and ((b[1] >> 3) & 3) != 1      # versione riservata
            and ((b[1] >> 1) & 3) != 0      # layer riservato
            and (b[2] >> 4) != 15           # bitrate non valido
            and ((b[2] >> 2) & 3) != 3)     # frequenza riservata


def detect_audio(head):
    """(estensione, None) se il formato è accettato, (None, nome formato o None) altrimenti."""
    if head[:3] == b"ID3":
        return ".mp3", None
    for test, ext in SUPPORTED_FORMATS:
        if test(head):
            return ext, None
    for test, fmt in OTHER_FORMATS:
        if test(head):
            return None, fmt
    # frame MPEG, anche dopo eventuali byte spuri iniziali (capita con alcuni programmi)
    i = head.find(b"\xff")
    while 0 <= i <= len(head) - 4:
        if _mpeg_frame(head[i:i + 4]):
            return ".mp3", None
        i = head.find(b"\xff", i + 1)
    return None, None


def hash_password(pw):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()
    return "pbkdf2:%s:%s" % (salt, dk)


def check_password(pw):
    try:
        algo, salt, dk = ADMIN_PASSWORD_HASH.split(":")
        assert algo == "pbkdf2"
    except (ValueError, AssertionError):
        return False
    test = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()
    return hmac.compare_digest(test, dk)


def _sign(value):
    # La chiave include l'hash della password: cambiarla invalida tutte le sessioni
    key = (SECRET_KEY + ADMIN_PASSWORD_HASH).encode()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


def make_session():
    exp = str(int(time.time()) + SESSION_SECONDS)
    return exp + "." + _sign(exp)


def valid_session(token):
    try:
        exp, sig = token.split(".", 1)
        return hmac.compare_digest(sig, _sign(exp)) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


def qr_svg(url):
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage,
                      box_size=10, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    svg = img.to_string()
    svg = svg.decode() if isinstance(svg, bytes) else svg
    # sfondo bianco esplicito (leggibile anche su pagine scure e in stampa)
    return re.sub(r"(<svg[^>]*>)", r'\1<rect width="100%" height="100%" fill="#fff"/>', svg, count=1)


# ---------------------------------------------------------------------------
# Pagine HTML
# ---------------------------------------------------------------------------

BASE_CSS = """
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #0f172a; color: #e2e8f0; }
  a { color: #38bdf8; }
  .btn { display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 8px;
         border: 1px solid #334155; background: #1e293b; color: #e2e8f0; font: inherit; font-size: 14px;
         cursor: pointer; text-decoration: none; }
  .btn:hover { border-color: #38bdf8; }
  .btn.primary { background: #38bdf8; border-color: #38bdf8; color: #0f172a; font-weight: 600; }
  .btn.danger:hover { border-color: #f87171; color: #f87171; }
  .btn:disabled { opacity: .5; cursor: default; }
  input[type=text], input[type=password] { width: 100%; padding: 10px 12px; border-radius: 8px;
         border: 1px solid #334155; background: #0b1222; color: #e2e8f0; font: inherit; }
"""

PLAYER = r"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{title}} · {{site}}</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; min-height: 100dvh; display: flex; align-items: center; justify-content: center;
         font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #0f172a; color: #e2e8f0; padding: 24px; }
  .card { width: 100%; max-width: 420px; text-align: center; }
  .site { font-size: 13px; letter-spacing: .12em; text-transform: uppercase; color: #94a3b8; }
  h1 { font-size: 22px; font-weight: 600; margin: 10px 0 32px; word-break: break-word; }
  .controls { display: flex; flex-direction: column; align-items: center; }
  #btn { width: 120px; height: 120px; border-radius: 50%; border: 0; cursor: pointer;
         background: #38bdf8; color: #0f172a; display: inline-flex; align-items: center; justify-content: center;
         box-shadow: 0 10px 30px rgba(56,189,248,.35); transition: transform .1s; }
  #btn:active { transform: scale(.96); }
  #btn svg { width: 40%; height: 40%; fill: currentColor; }
  /* Area di tocco alta 36px attorno a una barra sottile: si trascina bene col dito */
  .bar { width: 100%; height: 36px; margin-top: 18px; display: flex; align-items: center; cursor: pointer;
         touch-action: none; user-select: none; -webkit-user-select: none; }
  .track { position: relative; width: 100%; height: 6px; border-radius: 3px; background: #1e293b; }
  .fill { height: 100%; width: 0; border-radius: 3px; background: #38bdf8; }
  .knob { position: absolute; top: 50%; left: 0; width: 16px; height: 16px; margin: -8px 0 0 -8px;
          border-radius: 50%; background: #e2e8f0; transition: transform .1s; }
  .bar.drag .knob { transform: scale(1.4); }
  .time { width: 100%; display: flex; justify-content: space-between; font-size: 13px; color: #94a3b8;
          font-variant-numeric: tabular-nums; }

  /* Con il testo: titolo in alto, testo al centro, comandi in basso */
  #lyrics { display: none; }
  .has-lyrics { padding: 20px 20px max(16px, env(safe-area-inset-bottom)); }
  .has-lyrics .card { max-width: 560px; height: calc(100vh - 40px); height: calc(100dvh - 40px);
                      display: flex; flex-direction: column; }
  .has-lyrics h1 { font-size: 18px; margin: 4px 0 8px; }
  .has-lyrics #lyrics { display: block; flex: 1; min-height: 0; overflow-y: auto; position: relative; text-align: left;
         scrollbar-width: none; overscroll-behavior: contain;
         -webkit-mask-image: linear-gradient(transparent, #000 12%, #000 85%, transparent);
         mask-image: linear-gradient(transparent, #000 12%, #000 85%, transparent); }
  #lyrics::-webkit-scrollbar { display: none; }
  #lyrics::before, #lyrics::after { content: ""; display: block; height: 40%; }
  #lyrics p { margin: 0; padding: 9px 4px; font-size: 25px; line-height: 1.25; font-weight: 700; color: #64748b;
              overflow-wrap: anywhere; transition: color .25s; }
  #lyrics p[data-t] { cursor: pointer; }
  #lyrics p.on { color: #fff; }
  #lyrics.plain::before, #lyrics.plain::after { height: 12%; }
  #lyrics.plain p { color: #cbd5e1; font-size: 20px; font-weight: 500; }
  .has-lyrics .bar { order: 1; margin-top: 4px; }
  .has-lyrics .time { order: 2; }
  .has-lyrics #btn { order: 3; width: 68px; height: 68px; margin-top: 2px; }
</style>
</head>
<body>
<main class="card">
  <div class="site">{{site}}</div>
  <h1>{{title}}</h1>
  <div id="lyrics"></div>
  <div class="controls">
    <button id="btn" aria-label="Riproduci">
      <svg id="ico" viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>
    </button>
    <div class="bar" id="bar" role="slider" tabindex="0" aria-label="Posizione" aria-valuemin="0" aria-valuenow="0">
      <div class="track"><div class="fill" id="fill"></div><div class="knob" id="knob"></div></div>
    </div>
    <div class="time"><span id="cur">0:00</span><span id="dur">--:--</span></div>
  </div>
  <audio id="au" src="{{src}}" preload="metadata"></audio>
</main>
<script>
  const LYRICS = {{lyrics}};   // [[secondi o null, "riga"], ...]
  const $ = id => document.getElementById(id);
  const au = $("au"), btn = $("btn"), ico = $("ico"), bar = $("bar"), box = $("lyrics");
  const PLAY = '<path d="M8 5v14l11-7z"/>', PAUSE = '<path d="M6 5h4v14H6zM14 5h4v14h-4z"/>';
  const fmt = s => isFinite(s) ? Math.floor(s / 60) + ":" + String(Math.floor(s % 60)).padStart(2, "0") : "--:--";

  // --- testo sincronizzato ---
  const timed = [];
  for (const [t, text] of LYRICS) {
    const p = document.createElement("p");
    p.textContent = text || "♪";
    if (t !== null) {
      p.dataset.t = t;
      p.onclick = () => { seek(t); freeUntil = 0; follow(true); };
      timed.push({ t, p });
    }
    box.append(p);
  }
  if (LYRICS.length) document.body.classList.add("has-lyrics");
  if (!timed.length) box.classList.add("plain");

  let active = -1, freeUntil = 0;
  const calm = matchMedia("(prefers-reduced-motion: reduce)");
  function follow(force) {
    if (!timed.length) return;
    let i = timed.length - 1;
    while (i >= 0 && timed[i].t > au.currentTime + 0.15) i--;
    const late = freeUntil && Date.now() > freeUntil;   // riprende dopo lo scorrimento a mano
    if (i === active && !force && !late) return;
    if (i !== active) {
      if (active >= 0) timed[active].p.classList.remove("on");
      if (i >= 0) timed[i].p.classList.add("on");
      active = i;
    }
    if (Date.now() < freeUntil) return;
    freeUntil = 0;
    const p = timed[Math.max(i, 0)].p;
    box.scrollTo({ top: p.offsetTop - box.clientHeight * 0.4 + p.offsetHeight / 2,
                   behavior: calm.matches ? "auto" : "smooth" });
  }
  const hold = () => { freeUntil = Date.now() + 4000; };
  box.addEventListener("wheel", hold, { passive: true });
  box.addEventListener("touchmove", hold, { passive: true });
  const loop = () => { follow(); if (!au.paused) requestAnimationFrame(loop); };

  // --- comandi ---
  let dragging = false;
  function show(t) {
    const pct = au.duration ? Math.min(100, t / au.duration * 100) + "%" : "0%";
    $("fill").style.width = $("knob").style.left = pct;
    $("cur").textContent = fmt(t);
    bar.setAttribute("aria-valuenow", Math.floor(t));
    bar.setAttribute("aria-valuetext", fmt(t));
  }
  function seek(t) {
    if (!isFinite(au.duration)) return;
    au.currentTime = Math.max(0, Math.min(t, au.duration));
    show(au.currentTime);
  }
  const at = e => {
    const r = bar.getBoundingClientRect();
    return Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * au.duration;
  };
  bar.onpointerdown = e => {
    if (!isFinite(au.duration) || e.button) return;
    dragging = true; bar.setPointerCapture(e.pointerId); bar.classList.add("drag"); show(at(e));
  };
  bar.onpointermove = e => { if (dragging) show(at(e)); };
  const drop = e => {
    if (!dragging) return;
    dragging = false; bar.classList.remove("drag");
    if (e.type === "pointerup") { freeUntil = 0; seek(at(e)); } else show(au.currentTime);
  };
  bar.onpointerup = bar.onpointercancel = drop;
  bar.onkeydown = e => {
    const d = { ArrowLeft: -5, ArrowDown: -5, ArrowRight: 5, ArrowUp: 5 }[e.key];
    if (d) { e.preventDefault(); seek(au.currentTime + d); }
  };

  const sync = () => {
    ico.innerHTML = au.paused ? PLAY : PAUSE;
    btn.setAttribute("aria-label", au.paused ? "Riproduci" : "Pausa");
    if (!au.paused) requestAnimationFrame(loop);
  };
  btn.onclick = () => au.paused ? au.play() : au.pause();
  au.onplay = au.onpause = au.onended = sync;
  const ready = () => { $("dur").textContent = fmt(au.duration); bar.setAttribute("aria-valuemax", Math.floor(au.duration) || 0); };
  au.onloadedmetadata = au.ondurationchange = ready;
  au.ontimeupdate = () => { if (!dragging) show(au.currentTime); };
  au.onseeked = () => follow(true);

  // Titolo e barra anche nella schermata di blocco del telefono
  if ("mediaSession" in navigator) {
    if (window.MediaMetadata) navigator.mediaSession.metadata =
      new MediaMetadata({ title: document.querySelector("h1").textContent, artist: document.querySelector(".site").textContent });
    try { navigator.mediaSession.setActionHandler("seekto", d => seek(d.seekTime)); } catch (_) {}
  }

  if (au.readyState) ready();
  follow(true);
  // Tenta l'avvio automatico; se il browser lo blocca resta il pulsante Play.
  au.play().catch(() => {});
</script>
</body>
</html>
"""

NOT_FOUND = """<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Non trovato</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:system-ui,sans-serif;background:#0f172a;color:#94a3b8}</style></head>
<body><p>Contenuto non disponibile.</p></body></html>"""

LOGIN = """<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Accesso · {{site}}</title>
<style>""" + BASE_CSS + """
  body { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 24px; }
  form { width: 100%; max-width: 340px; display: grid; gap: 14px; }
  h1 { font-size: 20px; margin: 0 0 6px; }
  .err { color: #f87171; font-size: 14px; min-height: 1em; margin: 0; }
  .btn { justify-content: center; padding: 11px; }
</style>
</head>
<body>
<form method="post" action="/gestione/accesso">
  <h1>{{site}} · Audio QR</h1>
  <input type="password" name="password" placeholder="Password" autofocus required autocomplete="current-password">
  <p class="err">{{error}}</p>
  <button class="btn primary">Accedi</button>
</form>
</body>
</html>
"""

DASHBOARD = """<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Gestione audio · {{site}}</title>
<style>""" + BASE_CSS + """
  .wrap { max-width: 880px; margin: 0 auto; padding: 24px 16px 64px; }
  header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 24px; }
  header h1 { font-size: 20px; margin: 0; }
  header form { margin: 0; }
  .card { background: #111c33; border: 1px solid #1e293b; border-radius: 12px; padding: 18px; }
  .upload h2 { font-size: 16px; margin: 0 0 14px; }
  .drop { display: block; border: 2px dashed #334155; border-radius: 10px; padding: 22px; text-align: center;
          color: #94a3b8; cursor: pointer; margin-bottom: 12px; }
  .drop.over, .drop:hover { border-color: #38bdf8; color: #e2e8f0; }
  .drop input { display: none; }
  .row { display: flex; gap: 10px; align-items: center; }
  .row label { white-space: nowrap; color: #94a3b8; font-size: 14px; min-width: 112px; }
  .hint { font-size: 13px; color: #64748b; margin: 8px 0 0; }
  .prog { height: 6px; background: #1e293b; border-radius: 3px; margin-top: 12px; overflow: hidden; }
  .prog div { height: 100%; width: 0; background: #38bdf8; transition: width .2s; }
  .msg { font-size: 14px; margin: 10px 0 0; min-height: 1em; }
  .msg.err { color: #f87171; }
  h2.list { font-size: 16px; margin: 32px 0 12px; color: #94a3b8; font-weight: 500; }
  ul { list-style: none; padding: 0; margin: 0; display: grid; gap: 12px; }
  .item { display: flex; gap: 18px; align-items: flex-start; }
  .qr { width: 120px; height: 120px; border-radius: 8px; flex: none; background: #fff; }
  .info { flex: 1; min-width: 0; }
  .t { font-weight: 600; font-size: 17px; }
  .url { font-size: 13px; word-break: break-all; }
  .meta { font-size: 13px; color: #64748b; margin: 4px 0 10px; }
  audio { width: 100%; height: 36px; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .empty { color: #64748b; text-align: center; padding: 32px; }
  @media (max-width: 560px) { .item { flex-direction: column; } .qr { width: 140px; height: 140px; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{{site}} · Audio QR</h1>
    <form method="post" action="/gestione/esci"><button class="btn">Esci</button></form>
  </header>

  <section class="card upload">
    <h2>Carica un nuovo audio</h2>
    <form id="up">
      <label class="drop" id="drop">
        <input type="file" id="file" accept=".mp3,.m4a,.wav,audio/mpeg,audio/mp4,audio/x-m4a,audio/wav">
        <span id="dropTxt">Trascina qui un file audio (mp3, m4a, wav) oppure clicca per sceglierlo</span>
      </label>
      <div class="row">
        <label for="title">Titolo</label>
        <input type="text" id="title" placeholder="es. Visita Guidata" autocomplete="off" maxlength="120">
      </div>
      <div class="row" style="margin-top:10px">
        <label for="name">Nome nel link</label>
        <input type="text" id="name" placeholder="es. visita-guidata" autocomplete="off">
        <button class="btn primary" id="go">Carica</button>
      </div>
      <p class="hint">Link risultante: <span id="preview">{{public}}/p/…</span> · max {{max_mb}} MB</p>
      <div class="prog" id="prog" hidden><div id="bar"></div></div>
      <p class="msg" id="msg"></p>
    </form>
  </section>

  <h2 class="list">Audio pubblicati ({{count}})</h2>
  <ul>{{items}}</ul>
</div>
<script>
  const MAX = {{max_bytes}}, PUBLIC = {{public_json}};
  const $ = id => document.getElementById(id);
  const slug = s => s.normalize("NFKD").replace(/[\\u0300-\\u036f]/g, "").toLowerCase().trim()
                     .replace(/\\.[a-z0-9]{2,4}$/, "").replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 80);
  const msg = (t, err) => { $("msg").textContent = t; $("msg").className = "msg" + (err ? " err" : ""); };
  const preview = () => { $("preview").textContent = PUBLIC + "/p/" + (slug($("name").value) || "…"); };

  // Il titolo resta come scritto (maiuscole, spazi, accenti); il nome nel link ne deriva in minuscolo
  function pick(f) {
    if (!f) return;
    $("dropTxt").textContent = f.name + " (" + (f.size / 1048576).toFixed(1) + " MB)";
    if (!$("title").dataset.touched) $("title").value = f.name.replace(/\\.[A-Za-z0-9]{2,4}$/, "");
    if (!$("name").dataset.touched) $("name").value = slug($("title").value);
    preview();
  }
  $("file").onchange = () => pick($("file").files[0]);
  $("title").oninput = () => {
    $("title").dataset.touched = "1";
    if (!$("name").dataset.touched) $("name").value = slug($("title").value);
    preview();
  };
  $("name").oninput = () => { $("name").dataset.touched = "1"; preview(); };
  const drop = $("drop");
  drop.ondragover = e => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = e => {
    e.preventDefault(); drop.classList.remove("over");
    $("file").files = e.dataTransfer.files; pick($("file").files[0]);
  };

  const done = (t, err) => { msg(t, err); $("go").disabled = false; };

  // Dopo un errore di rete verifica se il server risponde, per dare un messaggio utile
  async function networkError() {
    let up = false;
    try { up = (await fetch("/health", { cache: "no-store" })).ok; } catch (_) {}
    done(up ? "Connessione interrotta durante il caricamento. Riprova; se succede ancora controlla il log del server."
            : "Il server non risponde (forse si sta riavviando). Riprova tra qualche secondo.", true);
  }

  $("up").onsubmit = async e => {
    e.preventDefault();
    const f = $("file").files[0];
    if (!f) return msg("Scegli prima un file audio", true);
    const name = slug($("name").value || f.name);
    if (!name) return msg("Inserisci un nome valido (lettere e numeri)", true);
    if (f.size > MAX) return msg("File troppo grande (max {{max_mb}} MB)", true);
    $("go").disabled = true; msg("Controllo…");

    // Controllo preliminare (sessione, nome, dimensione, esistenza) prima di inviare il file:
    // così ogni rifiuto arriva come messaggio leggibile e non come connessione interrotta.
    let chk;
    try {
      const r = await fetch("/gestione/verifica?name=" + encodeURIComponent(name) + "&size=" + f.size,
                            { method: "POST", headers: { "X-Requested-With": "fetch" }, cache: "no-store" });
      chk = await r.json().catch(() => ({ error: "Errore " + r.status }));
      if (!r.ok) return done(chk.error || "Errore " + r.status, true);
    } catch (_) { return networkError(); }

    let ow = 0;
    if (chk.exists) {
      if (!confirm('Esiste già "' + name + '". Vuoi sostituire l\\'audio? Il QR resta lo stesso.')) return done("");
      ow = 1;
    }
    const x = new XMLHttpRequest();
    x.open("PUT", "/gestione/carica?name=" + encodeURIComponent(name) + "&overwrite=" + ow +
                  "&title=" + encodeURIComponent($("title").value.trim()));
    x.setRequestHeader("X-Requested-With", "fetch");
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.upload.onprogress = ev => { if (ev.lengthComputable) $("bar").style.width = (ev.loaded / ev.total * 100) + "%"; };
    x.onload = () => {
      if (x.status === 200) return location.reload();
      let m = "Errore " + x.status;
      try { m = JSON.parse(x.responseText).error || m; } catch (_) {}
      done(m, true);
    };
    x.onerror = networkError;
    $("prog").hidden = false; $("bar").style.width = "0"; msg("Caricamento…");
    x.send(f);
  };

  document.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
    if (!confirm('Eliminare "' + b.dataset.del + '"?\\nI QR già stampati smetteranno di funzionare.')) return;
    const r = await fetch("/gestione/elimina?name=" + encodeURIComponent(b.dataset.del),
                          { method: "POST", headers: { "X-Requested-With": "fetch" } });
    if (r.ok) location.reload(); else alert(r.status === 401 ? "Sessione scaduta: ricarica la pagina" : "Errore " + r.status);
  });

  document.querySelectorAll("[data-ren]").forEach(b => b.onclick = async () => {
    const t = prompt("Titolo mostrato nel player e nella stampa del QR:", b.dataset.title);
    if (t === null) return;
    const r = await fetch("/gestione/titolo?name=" + encodeURIComponent(b.dataset.ren) + "&title=" + encodeURIComponent(t.trim()),
                          { method: "POST", headers: { "X-Requested-With": "fetch" } });
    if (r.ok) location.reload(); else alert(r.status === 401 ? "Sessione scaduta: ricarica la pagina" : "Errore " + r.status);
  });

  document.querySelectorAll("[data-copy]").forEach(b => b.onclick = async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); }
    catch (_) { prompt("Copia il link:", b.dataset.copy); return; }
    const t = b.textContent; b.textContent = "Copiato ✓"; setTimeout(() => b.textContent = t, 1500);
  });
</script>
</body>
</html>
"""

EDITOR = r"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Testo · {{title}}</title>
<style>""" + BASE_CSS + r"""
  .wrap { max-width: 720px; margin: 0 auto; padding: 20px 16px 40px; }
  h1 { font-size: 20px; margin: 14px 0; }
  .top { position: sticky; top: 0; background: #0f172a; padding: 8px 0; }
  audio { width: 100%; height: 40px; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  textarea { width: 100%; height: 60vh; padding: 12px; border-radius: 8px; border: 1px solid #334155; resize: vertical;
             background: #0b1222; color: #e2e8f0; font: 15px/1.6 ui-monospace, Consolas, monospace; }
  .hint { font-size: 13px; color: #94a3b8; line-height: 1.5; }
  .msg { font-size: 14px; min-height: 1.4em; margin: 8px 0; }
  .msg.err { color: #f87171; }
</style>
</head>
<body>
<div class="wrap">
  <a href="/gestione">← Torna agli audio</a>
  <h1>Testo di “{{title}}”</h1>
  <div class="top">
    <audio id="au" controls preload="metadata" src="/a/{{q}}{{ext}}"></audio>
    <div class="actions">
      <button class="btn" id="mark" title="Ctrl+Invio">Segna tempo sulla riga</button>
      <button class="btn" id="listen">Ascolta dalla riga</button>
      <button class="btn" id="load">Carica file…</button>
      <button class="btn primary" id="save">Salva</button>
      <input type="file" id="file" accept=".lrc,.srt,.txt" hidden>
    </div>
    <p class="msg" id="msg"></p>
  </div>
  <textarea id="txt" spellcheck="false" placeholder="[00:12.50] Prima riga&#10;[00:16.20] Seconda riga">
{{text}}</textarea>
  <p class="hint">Una riga per verso; <b>[minuti:secondi]</b> è il momento in cui il verso inizia. Per sincronizzare:
    metti il cursore sulla prima riga, avvia l'audio e premi <b>Segna tempo</b> (o Ctrl+Invio) all'inizio di ogni verso:
    il cursore passa da solo alla riga dopo. Una riga con il solo tempo indica una parte strumentale (♪).
    Si possono caricare file .lrc, .srt o .txt. Testo vuoto = il player torna senza testo.</p>
</div>
<script>
  const $ = id => document.getElementById(id), au = $("au"), txt = $("txt");
  const TAG = /^\s*(?:\[\d+:\d+(?:[.:]\d+)?\]\s*)+/;
  let dirty = false;
  const msg = (t, err) => { $("msg").textContent = t; $("msg").className = "msg" + (err ? " err" : ""); };
  const stamp = s => {
    const c = Math.round(s * 100), p = n => String(n).padStart(2, "0");
    return "[" + p(Math.floor(c / 6000)) + ":" + p(Math.floor(c / 100) % 60) + "." + p(c % 100) + "]";
  };
  const line = () => {
    const a = txt.value.lastIndexOf("\n", txt.selectionStart - 1) + 1;
    const b = txt.value.indexOf("\n", a);
    return [a, b < 0 ? txt.value.length : b];
  };
  function mark() {
    const [a, b] = line();
    const row = stamp(au.currentTime) + " " + txt.value.slice(a, b).replace(TAG, "");
    txt.setRangeText(row, a, b, "end");
    let next = a + row.length;
    while (txt.value[next] === "\n") next++;      // salta le righe vuote
    if (next >= txt.value.length) next = a + row.length;
    txt.setSelectionRange(next, next);
    txt.focus(); dirty = true;
  }
  $("mark").onclick = mark;
  txt.onkeydown = e => { if (e.ctrlKey && e.key === "Enter") { e.preventDefault(); mark(); } };
  txt.oninput = () => { dirty = true; };
  $("listen").onclick = () => {
    const [a, b] = line(), m = /\[(\d+):(\d+(?:\.\d+)?)/.exec(txt.value.slice(a, b));
    if (!m) return msg("Questa riga non ha ancora un tempo", true);
    msg(""); au.currentTime = m[1] * 60 + +m[2]; au.play();
  };
  $("load").onclick = () => $("file").click();
  $("file").onchange = async () => {
    const f = $("file").files[0];
    if (!f) return;
    txt.value = await f.text(); $("file").value = ""; dirty = true;
    msg("File caricato: controlla e premi Salva");
  };
  $("save").onclick = async () => {
    $("save").disabled = true;
    try {
      const r = await fetch("/gestione/testo?name={{q}}", { method: "POST", body: txt.value,
        headers: { "X-Requested-With": "fetch", "Content-Type": "text/plain" } });
      const d = await r.json().catch(() => ({}));
      if (r.ok) { txt.value = d.text; dirty = false; msg("Salvato ✓"); }
      else msg(d.error || "Errore " + r.status, true);
    } catch (_) { msg("Il server non risponde. Riprova: il testo è ancora qui.", true); }
    $("save").disabled = false;
  };
  window.addEventListener("beforeunload", e => { if (dirty) e.preventDefault(); });
</script>
</body>
</html>
"""

ITEM = """
<li class="card item">
  <img class="qr" src="/gestione/qr/{{q}}.svg" alt="QR code di {{title}}">
  <div class="info">
    <div class="t">{{title}}</div>
    <a class="url" href="{{url}}" target="_blank" rel="noopener">{{url}}</a>
    <div class="meta">{{fmt}} · {{size}} · caricato il {{date}}</div>
    <audio controls preload="none" src="/a/{{q}}{{ext}}"></audio>
    <div class="actions">
      <a class="btn" href="/gestione/stampa/{{q}}" target="_blank">Stampa QR</a>
      <a class="btn" href="/gestione/qr/{{q}}.svg" download="qr-{{name}}.svg">Scarica QR</a>
      <button class="btn" data-ren="{{name}}" data-title="{{title}}">Modifica titolo</button>
      <a class="btn" href="/gestione/testo/{{q}}">{{lyr}}</a>
      <button class="btn" data-copy="{{url}}">Copia link</button>
      <button class="btn danger" data-del="{{name}}">Elimina</button>
    </div>
  </div>
</li>"""

EMPTY = '<li class="card empty">Nessun audio caricato. Usa il riquadro qui sopra per aggiungerne uno.</li>'

PRINT = """<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>QR · {{title}}</title>
<style>
  @page { size: A4; margin: 15mm; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
         background: #e2e8f0; color: #0f172a; }
  .bar { display: flex; gap: 12px; align-items: center; justify-content: center; flex-wrap: wrap;
         padding: 14px; background: #0f172a; color: #e2e8f0; font-size: 14px; }
  .bar button, .bar select { font: inherit; padding: 8px 14px; border-radius: 8px; border: 0; cursor: pointer; }
  .bar button { background: #38bdf8; color: #0f172a; font-weight: 600; }
  .sheet { width: 210mm; min-height: 270mm; margin: 20px auto; background: #fff; padding: 20mm;
           display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; }
  .site { font-size: 12pt; letter-spacing: .15em; text-transform: uppercase; color: #475569; }
  h1 { font-size: 26pt; margin: 6mm 0 10mm; outline: none; }
  .qr { width: var(--qr, 100mm); height: var(--qr, 100mm); }
  .cta { font-size: 14pt; margin: 10mm 0 3mm; outline: none; }
  .url { font-size: 10pt; color: #64748b; }
  [contenteditable]:hover { background: #f1f5f9; }
  @media print {
    body { background: #fff; }
    .bar { display: none; }
    .sheet { margin: 0; width: auto; min-height: 0; height: 265mm; padding: 0; }
    [contenteditable]:hover { background: none; }
  }
</style>
</head>
<body>
<div class="bar">
  <span>I testi sono modificabili: clicca per cambiarli.</span>
  <label>Dimensione QR
    <select id="size">
      <option value="60mm">Piccolo (6 cm)</option>
      <option value="100mm" selected>Medio (10 cm)</option>
      <option value="150mm">Grande (15 cm)</option>
    </select>
  </label>
  <button onclick="window.print()">Stampa</button>
</div>
<div class="sheet">
  <div class="site" contenteditable="true">{{site}}</div>
  <h1 contenteditable="true">{{title}}</h1>
  <img class="qr" src="/gestione/qr/{{q}}.svg" alt="QR code">
  <p class="cta" contenteditable="true">Inquadra il QR code</p>
  <div class="url">{{url}}</div>
</div>
<script>
  document.getElementById("size").onchange = e =>
    document.documentElement.style.setProperty("--qr", e.target.value);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "mp3player"
    sys_version = ""

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("HEAD")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def _route(self, method):
        path = unquote(urlsplit(self.path).path)
        head = method == "HEAD"

        if method in ("GET", "HEAD"):
            if path == "/health":
                return self._send(HTTPStatus.OK, "ok", "text/plain", head)
            if path.startswith("/p/"):
                return self._player(path[3:].strip("/"), head)
            if path.startswith("/a/"):
                stem, ext = os.path.splitext(path[3:])
                if ext in AUDIO_TYPES:
                    return self._audio(stem, head)
            if path in ("/gestione", "/gestione/"):
                return self._dashboard(head) if self._authed() else self._redirect("/gestione/accesso")
            if path == "/gestione/accesso":
                if self._authed():
                    return self._redirect("/gestione")
                return self._login_page("", head)
            if path.startswith("/gestione/qr/") and path.endswith(".svg"):
                return self._qr(path[len("/gestione/qr/"):-4], head)
            if path.startswith("/gestione/stampa/"):
                return self._print(path[len("/gestione/stampa/"):].strip("/"), head)
            if path.startswith("/gestione/testo/"):
                return self._lyrics_page(path[len("/gestione/testo/"):].strip("/"), head)
        elif method == "POST":
            if path == "/gestione/accesso":
                return self._login()
            if path == "/gestione/esci":
                return self._logout()
            if path == "/gestione/elimina":
                return self._delete()
            if path == "/gestione/verifica":
                return self._upload_check()
            if path == "/gestione/titolo":
                return self._rename()
            if path == "/gestione/testo":
                return self._lyrics_save()
        elif method == "PUT" and path == "/gestione/carica":
            return self._upload()

        self._send(HTTPStatus.NOT_FOUND, NOT_FOUND, "text/html", head)

    # --- pagine pubbliche -------------------------------------------------
    def _player(self, name, head):
        found = audio_file(name)
        if not found:
            return self._send(HTTPStatus.NOT_FOUND, NOT_FOUND, "text/html", head)
        body = render(PLAYER, title=html.escape(get_title(name)), site=html.escape(SITE_NAME),
                      src="../a/" + quote(name) + found[1],
                      lyrics=json.dumps(parse_lyrics(load_lyrics(name)), ensure_ascii=False).replace("<", "\\u003c"))
        self._send(HTTPStatus.OK, body, "text/html", head, cache="no-cache")

    def _audio(self, name, head):
        found = audio_file(name)
        if not found:
            return self._send(HTTPStatus.NOT_FOUND, "not found", "text/plain", head)
        path, ext = found

        size = os.path.getsize(path)
        start, end = 0, size - 1
        status = HTTPStatus.OK

        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if not m or (m.group(1) == "" and m.group(2) == ""):
                return self._range_not_satisfiable(size)
            if m.group(1) == "":
                start = max(0, size - int(m.group(2)))
            else:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            if start > end or start >= size:
                return self._range_not_satisfiable(size)
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", AUDIO_TYPES[ext])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        # no-cache: se l'audio viene sostituito, il QR riproduce subito la versione nuova
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Last-Modified", self.date_time_string(os.path.getmtime(path)))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    data = f.read(min(CHUNK, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # --- autenticazione ----------------------------------------------------
    def _client_ip(self):
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1"):
            fwd = self.headers.get("X-Real-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[-1]
            ip = fwd.strip() or ip
        return ip

    def _https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _authed(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return COOKIE in c and valid_session(c[COOKIE].value)

    def _guard(self):
        """Per le azioni che modificano: login + header anti-CSRF."""
        if not self._authed():
            self.log_message("richiesta rifiutata %s: sessione non valida", self.path)
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Sessione scaduta: ricarica la pagina e accedi di nuovo"})
            return False
        if self.headers.get("X-Requested-With") != "fetch":
            self._json(HTTPStatus.FORBIDDEN, {"error": "Richiesta non valida"})
            return False
        return True

    def _login_page(self, error, head=False, status=HTTPStatus.OK):
        body = render(LOGIN, site=html.escape(SITE_NAME), error=html.escape(error))
        self._send(status, body, "text/html", head)

    def _login(self):
        body = self._read_body(4096)
        ip = self._client_ip()
        now = time.time()
        with LOGIN_LOCK:
            fails = [t for t in LOGIN_FAILS.get(ip, []) if now - t < FAIL_WINDOW]
            LOGIN_FAILS[ip] = fails
        if len(fails) >= MAX_FAILS:
            return self._login_page("Troppi tentativi. Riprova tra qualche minuto.", status=HTTPStatus.TOO_MANY_REQUESTS)
        if not ADMIN_PASSWORD_HASH:
            return self._login_page("Password non configurata sul server (ADMIN_PASSWORD_HASH).")

        pw = parse_qs((body or b"").decode("utf-8", "replace")).get("password", [""])[0]
        if not check_password(pw):
            with LOGIN_LOCK:
                LOGIN_FAILS.setdefault(ip, []).append(now)
            time.sleep(1)
            return self._login_page("Password errata.", status=HTTPStatus.UNAUTHORIZED)

        with LOGIN_LOCK:
            LOGIN_FAILS.pop(ip, None)
        self._redirect("/gestione", cookie=self._cookie(make_session(), SESSION_SECONDS))

    def _logout(self):
        self._read_body(4096)
        self._redirect("/gestione/accesso", cookie=self._cookie("", 0))

    def _cookie(self, value, max_age):
        c = "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (COOKIE, value, max_age)
        return c + "; Secure" if self._https() else c

    # --- area di gestione --------------------------------------------------
    def _public_base(self):
        if PUBLIC_URL:
            return PUBLIC_URL
        proto = "https" if self._https() else "http"
        return "%s://%s" % (proto, self.headers.get("Host", "%s:%d" % (HOST, PORT)))

    def _dashboard(self, head):
        base = self._public_base()
        files = list_audio()
        titles = load_titles()
        rows = []
        for name, ext, size, mtime in files:
            rows.append(render(
                ITEM, q=quote(name), name=html.escape(name), title=html.escape(get_title(name, titles)),
                url=html.escape(base + "/p/" + quote(name)), size=fmt_size(size), ext=ext,
                fmt=ext[1:].upper(), lyr="Testo ✓" if os.path.isfile(lyrics_path(name)) else "Aggiungi testo",
                date=time.strftime("%d/%m/%Y %H:%M", time.localtime(mtime))))
        body = render(
            DASHBOARD, site=html.escape(SITE_NAME), public=html.escape(base),
            public_json=json.dumps(base).replace("<", "\\u003c"),
            max_mb=MAX_UPLOAD // (1024 * 1024), max_bytes=MAX_UPLOAD,
            count=len(files), items="".join(rows) or EMPTY)
        self._send(HTTPStatus.OK, body, "text/html", head)

    def _qr(self, name, head):
        if not self._authed():
            return self._send(HTTPStatus.UNAUTHORIZED, "login richiesto", "text/plain", head)
        if not audio_file(name):
            return self._send(HTTPStatus.NOT_FOUND, "not found", "text/plain", head)
        if qrcode is None:
            return self._send(HTTPStatus.SERVICE_UNAVAILABLE, "libreria qrcode mancante", "text/plain", head)
        svg = qr_svg(self._public_base() + "/p/" + quote(name))
        self._send(HTTPStatus.OK, svg, "image/svg+xml", head, cache="private, max-age=300")

    def _print(self, name, head):
        if not self._authed():
            return self._redirect("/gestione/accesso")
        if not audio_file(name):
            return self._send(HTTPStatus.NOT_FOUND, NOT_FOUND, "text/html", head)
        body = render(PRINT, q=quote(name), title=html.escape(get_title(name)),
                      site=html.escape(SITE_NAME), url=html.escape(self._public_base() + "/p/" + quote(name)))
        self._send(HTTPStatus.OK, body, "text/html", head)

    def _lyrics_page(self, name, head):
        if not self._authed():
            return self._redirect("/gestione/accesso")
        found = audio_file(name)
        if not found:
            return self._send(HTTPStatus.NOT_FOUND, NOT_FOUND, "text/html", head)
        body = render(EDITOR, q=quote(name), ext=found[1], title=html.escape(get_title(name)),
                      text=html.escape(load_lyrics(name)))
        self._send(HTTPStatus.OK, body, "text/html", head)

    def _lyrics_save(self):
        # Oltre il limite _read_body restituirebbe un corpo vuoto, che qui cancellerebbe il testo
        try:
            too_big = int(self.headers.get("Content-Length", "")) > MAX_LYRICS
        except ValueError:
            too_big = True
        body = self._read_body(MAX_LYRICS)
        if not self._guard():
            return
        if too_big:
            return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Testo troppo lungo"})
        name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
        if not audio_file(name):
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Non trovato"})
        try:
            text = save_lyrics(name, body.decode("utf-8", "replace"))
        except OSError as e:
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Errore di scrittura: %s" % e.strerror})
        self.log_message("testo %s (%d righe)", name, len(parse_lyrics(text)))
        self._json(HTTPStatus.OK, {"ok": True, "text": text})

    def _check_upload(self, raw_name, raw_size):
        """Verifiche comuni a controllo preliminare e caricamento: (nome, errore)."""
        name = slugify(raw_name)
        if not name:
            return None, (HTTPStatus.BAD_REQUEST, "Nome non valido: usa lettere e numeri")
        try:
            size = int(raw_size)
        except (TypeError, ValueError):
            return None, (HTTPStatus.LENGTH_REQUIRED, "Dimensione del file mancante")
        if size <= 0:
            return None, (HTTPStatus.BAD_REQUEST, "Il file è vuoto")
        if size > MAX_UPLOAD:
            return None, (HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                          "File troppo grande (max %d MB)" % (MAX_UPLOAD // 1048576))
        return name, None

    def _upload_check(self):
        self._read_body(4096)
        if not self._guard():
            return
        q = parse_qs(urlsplit(self.path).query)
        name, err = self._check_upload(q.get("name", [""])[0], q.get("size", [""])[0])
        if err:
            return self._json(err[0], {"error": err[1]})
        self._json(HTTPStatus.OK, {"name": name, "exists": audio_file(name) is not None})

    def _upload(self):
        # Un corpo non letto va scartato chiudendo la connessione. Il controllo preliminare
        # (/gestione/verifica) fa sì che qui arrivino solo caricamenti già verificati.
        self.close_connection = True
        if not self._guard():
            return
        q = parse_qs(urlsplit(self.path).query)
        overwrite = q.get("overwrite", ["0"])[0] == "1"
        name, err = self._check_upload(q.get("name", [""])[0], self.headers.get("Content-Length"))
        if err:
            self.log_message("upload rifiutato: %s", err[1])
            return self._json(err[0], {"error": err[1]})
        length = int(self.headers["Content-Length"])
        old = audio_file(name)
        if old and not overwrite:
            self.log_message("upload rifiutato %s: esiste già", name)
            return self._json(HTTPStatus.CONFLICT, {"error": "Esiste già un audio con questo nome"})

        tmp = os.path.join(MP3_DIR, "%s.part-%s" % (name, secrets.token_hex(4)))
        try:
            with open(tmp, "wb") as f:
                remaining, head = length, b""
                while remaining > 0:
                    data = self.rfile.read(min(CHUNK, remaining))
                    if not data:
                        break
                    if len(head) < 65536:
                        head += data[:65536 - len(head)]
                    f.write(data)
                    remaining -= len(data)
            if remaining:
                os.remove(tmp)
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Caricamento interrotto"})
            ext, other = detect_audio(head)
            if not ext:
                os.remove(tmp)
                self.log_message("upload rifiutato %s: formato %s, primi byte %s", name, other, head[:16].hex(" "))
                if other:
                    err = ("Il formato %s non è supportato da tutti i telefoni. "
                           "Convertilo in mp3 (ad esempio con Audacity) e ricaricalo." % other)
                else:
                    err = "Formato audio non riconosciuto. Sono accettati mp3, m4a e wav."
                return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": err})
            os.replace(tmp, os.path.join(MP3_DIR, name + ext))
            # se l'audio sostituito aveva un altro formato, rimuove il vecchio file
            if old and old[1] != ext:
                os.remove(old[0])
        except OSError as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Errore di scrittura: %s" % e.strerror})
        try:
            set_title(name, q.get("title", [""])[0])
        except OSError:
            pass  # il titolo è facoltativo: in mancanza si usa il nome
        self.log_message("upload %s%s (%d byte)", name, ext, length)
        self._json(HTTPStatus.OK, {"name": name, "url": self._public_base() + "/p/" + name})

    def _rename(self):
        self._read_body(4096)
        if not self._guard():
            return
        q = parse_qs(urlsplit(self.path).query)
        name = q.get("name", [""])[0]
        if not audio_file(name):
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Non trovato"})
        set_title(name, q.get("title", [""])[0])
        self.log_message("titolo %s", name)
        self._json(HTTPStatus.OK, {"ok": True, "title": get_title(name)})

    def _delete(self):
        self._read_body(4096)
        if not self._guard():
            return
        name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
        found = audio_file(name)
        if not found:
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Non trovato"})
        os.remove(found[0])
        set_title(name, "")
        save_lyrics(name, "")
        self.log_message("delete %s", name)
        self._json(HTTPStatus.OK, {"ok": True})

    # --- helper ------------------------------------------------------------
    def _read_body(self, limit):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return b""
        if n > limit:
            self.close_connection = True
            return b""
        return self.rfile.read(n) if n > 0 else b""

    def _range_not_satisfiable(self, size):
        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
        self.send_header("Content-Range", "bytes */%d" % size)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _redirect(self, location, cookie=None):
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _json(self, status, obj):
        self._send(status, json.dumps(obj), "application/json", False)

    def _send(self, status, text, ctype, head, cache="no-store"):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if ctype == "text/html":
            self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def log_message(self, fmt, *args):
        print("%s %s" % (self._client_ip(), fmt % args), flush=True)


def main():
    if "--hash-password" in sys.argv:
        if sys.stdin.isatty():
            import getpass
            pw = getpass.getpass("Nuova password: ")
            if pw != getpass.getpass("Ripeti password: "):
                sys.exit("Le password non coincidono")
        else:
            pw = sys.stdin.read().rstrip("\r\n")
        if len(pw) < 8:
            sys.exit("La password deve avere almeno 8 caratteri")
        print(hash_password(pw))
        return

    os.makedirs(MP3_DIR, exist_ok=True)
    if not os.environ.get("SECRET_KEY"):
        print("ATTENZIONE: SECRET_KEY non impostata, le sessioni scadranno a ogni riavvio", flush=True)
    if not ADMIN_PASSWORD_HASH:
        print("ATTENZIONE: ADMIN_PASSWORD_HASH non impostata, l'area di gestione è disattivata", flush=True)
    if qrcode is None:
        print("ATTENZIONE: libreria qrcode non installata, i QR non verranno generati", flush=True)

    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Riproduttore MP3 su http://%s:%d  (cartella: %s)" % (HOST, PORT, MP3_DIR), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

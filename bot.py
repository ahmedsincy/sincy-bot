#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram helper bot: video download + document tools.

Video:   send a link (Instagram Reel / TikTok / YouTube / Facebook / X ...) -> mp4, best quality
         that fits Telegram's bot upload limit. TikTok comes back without the watermark.
Files:   send photos -> one A4 PDF in the order they arrived
         send 2+ PDFs -> merged PDF
         send a PDF   -> split into parts, or rendered to images (zip if more than one)
Only needs: python3 + yt-dlp + ffmpeg + pypdf + pypdfium2 + Pillow.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ALLOWED_USER_IDS", "")) if x.strip().isdigit()}
MAX_MB = float(os.environ.get("MAX_MB", "49"))
LOCK_FIRST = os.environ.get("LOCK_FIRST_USER", "") not in ("", "0", "false")
API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
API = "%s/bot%s" % (API_BASE, TOKEN)
DATA_DIR = os.environ.get("DATA_DIR", "/downloads/tgbot/data")
LOCK_FILE = os.environ.get("LOCK_FILE", os.path.join(DATA_DIR, "owner.txt"))
OFFSET_FILE = os.path.join(DATA_DIR, "offset.txt")
WEBHOOK_PATH = os.environ.get("WEBHOOK_PATH", "").strip().strip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
URL_RE = re.compile(r"https?://[^\s<>\"']+")
# TikTok serves yt-dlp's default user-agent a JS challenge page with no formats
# in it; a desktop browser UA gets the plain page. Its watermarked streams are
# published as "download" / "download_addr" next to the clean ones.
UA = os.environ.get("YTDLP_UA",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
WATERMARKED_IDS = {"download", "download_addr"}
A4 = (1240, 1754)  # exactly A4 at 150 dpi (595.2 x 841.9 pt)
MARGIN = 48  # px at 150 dpi (~8 mm) kept around every image

os.makedirs(DATA_DIR, exist_ok=True)

HELP = (
    "أنا بوت أحمد. ابعتلي:\n"
    "• لينك فيديو (إنستجرام، تيك توك، يوتيوب، فيسبوك، إكس) → أرجّعلك mp4 بأعلى جودة\n"
    "  تيك توك بيرجع من غير العلامة المائية\n"
    "• صور (شيتات/ورق) → أعملك منهم PDF واحد A4 بالترتيب\n"
    "• أكتر من PDF → أدمجهم ملف واحد\n"
    "• PDF واحد → أقسّمه أجزاء، أو أحوّله صور\n"
    "بعد ما تبعت الملفات هتلاقي أزرار تحت: اختار منها."
)
AR_WAIT = "ثانية واحدة، بنزّل..."
AR_ERR = {
    "private": "اللينك ده مش متاح من غير تسجيل دخول (حساب خاص أو البوست اتشال).",
    "blocked": "المنصة رافضة التنزيل من السيرفر ده دلوقتي. جرّب لينك تاني.",
    "unsupported": "اللينك ده مش مدعوم.",
    "toolarge": "الفيديو أكبر من حد تليجرام (٥٠ ميجا) حتى بأقل جودة.",
    "generic": "مش عارف أنزّل اللينك ده. اتأكد إنه لينك فيديو عام وشغال.",
}


class DL(Exception):
    def __init__(self, kind, detail=""):
        self.kind = kind
        self.detail = detail
        super().__init__("%s: %s" % (kind, detail))


# ---------------------------------------------------------------- telegram io
def _http(method, params=None, timeout=60):
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request("%s/%s" % (API, method), data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _http_multipart(method, fields, files, timeout=900):
    boundary = "----tgbot%d" % int(time.time() * 1000)
    body = bytearray()
    for k, v in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    for k, (filename, payload, ctype) in files.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                 % (boundary, k, filename, ctype)).encode()
        body += payload + b"\r\n"
    body += ("--%s--\r\n" % boundary).encode()
    req = urllib.request.Request("%s/%s" % (API, method), data=bytes(body),
                                 headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def say(chat_id, text, markup=None):
    p = {"chat_id": chat_id, "text": text}
    if markup:
        p["reply_markup"] = json.dumps(markup)
    return _http("sendMessage", p)


def send_file(chat_id, path, caption="", field="document"):
    with open(path, "rb") as fh:
        payload = fh.read()
    ctype = "application/pdf" if path.lower().endswith(".pdf") else (
        "application/zip" if path.lower().endswith(".zip") else "image/png")
    method = "sendDocument"
    res = _http_multipart(method, {"chat_id": chat_id, "caption": caption},
                          {field: (os.path.basename(path), payload, ctype)})
    if not res.get("ok"):
        raise RuntimeError("telegram rejected upload: %s" % json.dumps(res)[:200])
    r = (res.get("result") or {})
    doc = r.get("document") or r.get("video") or {}
    print("SENT file: ok=%s name=%s bytes=%s file_id=%s caption=%r"
          % (res.get("ok"), os.path.basename(path), len(payload), doc.get("file_id"), caption), flush=True)
    return res


def tg_download(file_id, dest):
    r = _http("getFile", {"file_id": file_id})
    fp = (r.get("result") or {}).get("file_path")
    if not fp:
        raise RuntimeError("getFile failed: %s" % json.dumps(r)[:200])
    url = "%s/file/bot%s/%s" % (API_BASE, TOKEN, fp)
    with urllib.request.urlopen(url, timeout=120) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)
    return dest


# ------------------------------------------------------------------- video
def classify(stderr):
    s = (stderr or "").lower()
    if "sign in to confirm" in s:
        return "blocked"
    if "empty media response" in s or "login required" in s or "requested content is not available" in s:
        return "private"
    if "unexpected response" in s or "403" in s or "429" in s or "too many requests" in s:
        return "blocked"
    if "unsupported url" in s:
        return "unsupported"
    return "generic"


def is_tiktok(url):
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def ytdlp(url, *args):
    """yt-dlp argv for one URL.

    TikTok answers yt-dlp's default user-agent with a JS challenge page that has
    no formats in it, so it gets a desktop browser UA. Every other site keeps
    the default, which is what already works for Instagram.
    """
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist"]
    if is_tiktok(url):
        cmd += ["--user-agent", UA]
    return cmd + list(args) + [url]


def is_watermarked(f):
    """TikTok publishes the same video twice: a clean stream and a watermarked
    one ('download' / 'download_addr'). Only clean ones may ever be picked."""
    fid = str(f.get("format_id") or "").lower()
    note = str(f.get("format_note") or "").lower()
    return "watermark" in note or fid in WATERMARKED_IDS


def probe(url):
    p = subprocess.run(ytdlp(url, "-J"), capture_output=True, text=True, timeout=180)
    if p.returncode != 0:
        raise DL(classify(p.stderr), p.stderr.strip().splitlines()[-1][:300] if p.stderr.strip() else "")
    return json.loads(p.stdout)


def pick(info, max_bytes):
    duration = float(info.get("duration") or 0)
    formats = [f for f in (info.get("formats") or [])
               if f.get("vcodec") not in (None, "none") and not is_watermarked(f)]

    def est(f):
        size = f.get("filesize") or f.get("filesize_approx")
        if size:
            return float(size)
        if duration and f.get("tbr"):
            return float(f["tbr"]) * 1000 / 8 * duration
        return None

    def codec_rank(f):
        # h264 plays on every client; h265 only where the client supports it.
        return 0 if str(f.get("vcodec") or "").startswith(("avc", "h264")) else 1

    # Prefer a single file that already carries its own audio. TikTok and
    # Instagram publish those, and TikTok also offers a separate music track
    # that must not be merged into the video.
    single = [f for f in formats if f.get("height") and f.get("acodec") not in (None, "none")]
    if single:
        ranked = sorted(single, key=lambda f: (-int(f["height"]), codec_rank(f), -(f.get("tbr") or 0)))
        best = int(ranked[0]["height"])
        for f in ranked:
            size = est(f)
            if size and size > max_bytes:
                continue
            note = ""
            if int(f["height"]) < best:
                note = "أعلى جودة (%dp) أكبر من حد تليجرام، فبعتّلك %dp" % (best, int(f["height"]))
            return (f["format_id"], int(f["height"]), note)
        raise DL("toolarge")

    best_overall = info.get("height") or (max([f.get("height") or 0 for f in formats]) if formats else 0)
    heights = sorted({int(f.get("height")) for f in formats if f.get("height")}, reverse=True)
    for h in heights:
        sizes = [est(f) for f in formats if int(f.get("height") or 0) == h]
        sizes = [s for s in sizes if s]
        if sizes and min(sizes) > max_bytes:
            continue
        note = ""
        if best_overall and h < best_overall:
            note = "أعلى جودة (%dp) أكبر من حد تليجرام، فبعتّلك %dp" % (best_overall, h)
        return ("bv*[height<=%d]+ba/b[height<=%d]/b" % (h, h), h, note)
    raise DL("toolarge")


def probe_media(path):
    """Real width/height/duration of the file we are about to send."""
    try:
        pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=width,height",
                             "-show_entries", "format=duration", "-of", "json", path],
                            capture_output=True, text=True, timeout=60)
        data = json.loads(pr.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        return (st.get("width"), st.get("height"),
                int(float((data.get("format") or {}).get("duration") or 0)))
    except Exception:  # noqa: BLE001
        return (None, None, 0)


def download_video(url, max_bytes, workdir):
    info = probe(url)
    selector, height, note = pick(info, max_bytes)
    out = os.path.join(workdir, "video.%(ext)s")
    p = subprocess.run(ytdlp(url, "-f", selector, "--merge-output-format", "mp4", "-o", out),
                       capture_output=True, text=True, timeout=900)
    if p.returncode != 0 and classify(p.stderr) == "generic":
        # TikTok sometimes advertises a high-bitrate stream that then 404s.
        # Retry once on the best clean stream before giving up.
        p = subprocess.run(ytdlp(url, "-f", "b[format_id!*=download]/b",
                                 "--merge-output-format", "mp4", "-o", out),
                           capture_output=True, text=True, timeout=900)
    if p.returncode != 0:
        raise DL(classify(p.stderr), p.stderr.strip().splitlines()[-1][:300] if p.stderr.strip() else "")
    path = os.path.join(workdir, "video.mp4")
    if not os.path.exists(path):
        found = [f for f in os.listdir(workdir) if f.startswith("video.")]
        if not found:
            raise DL("generic", "no output file")
        path = os.path.join(workdir, found[0])
    size = os.path.getsize(path)
    if size > max_bytes:
        raise DL("toolarge")
    width, px_h, dur = probe_media(path)
    return {"path": path, "size": size, "height": px_h or info.get("height") or height,
            "width": width or info.get("width"), "duration": dur, "note": note}


def handle_video(chat_id, url):
    say(chat_id, AR_WAIT)
    workdir = tempfile.mkdtemp(prefix="tgdl-")
    try:
        meta = download_video(url, int(MAX_MB * 1024 * 1024), workdir)
        caption = "%s · %.1f ميجا" % (("%dp" % meta["height"]) if meta["height"] else "أعلى جودة",
                                      meta["size"] / 1048576.0)
        if meta["note"]:
            caption += "\n" + meta["note"]
        with open(meta["path"], "rb") as fh:
            payload = fh.read()
        fields = {"chat_id": chat_id, "caption": caption, "supports_streaming": "true"}
        if meta["duration"]:
            fields["duration"] = meta["duration"]
        if meta["width"] and meta["height"]:
            fields["width"], fields["height"] = meta["width"], meta["height"]
        res = _http_multipart("sendVideo", fields, {"video": ("video.mp4", payload, "video/mp4")})
        v = (res.get("result") or {}).get("video") or {}
        print("SENT video: ok=%s message_id=%s file_id=%s file_size=%s duration=%s caption=%r"
              % (res.get("ok"), (res.get("result") or {}).get("message_id"), v.get("file_id"),
                 v.get("file_size"), v.get("duration"), caption), flush=True)
    except DL as e:
        print("download error: %s %s" % (e.kind, e.detail), flush=True)
        say(chat_id, AR_ERR.get(e.kind, AR_ERR["generic"]))
    except Exception as e:  # noqa: BLE001
        print("video error: %r" % (e,), flush=True)
        say(chat_id, "حصلت مشكلة في التنزيل، جرّب تاني.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ------------------------------------------------------------------- files
def chat_dir(chat_id):
    d = os.path.join(DATA_DIR, "chat-%s" % chat_id)
    os.makedirs(d, exist_ok=True)
    return d


def buffer_list(chat_id):
    d = chat_dir(chat_id)
    out = []
    for name in sorted(os.listdir(d)):
        if name == "meta.json":
            continue
        out.append({"name": name, "path": os.path.join(d, name)})
    return out


def buffer_add(chat_id, src, name):
    d = chat_dir(chat_id)
    n = len([f for f in os.listdir(d) if f != "meta.json"])
    dst = os.path.join(d, "%03d-%s" % (n + 1, re.sub(r"[^A-Za-z0-9._-]", "_", name)))
    shutil.move(src, dst)
    return dst


def buffer_clear(chat_id):
    d = chat_dir(chat_id)
    for f in os.listdir(d):
        if f != "meta.json":
            try:
                os.remove(os.path.join(d, f))
            except OSError:
                pass


def kind_of(path):
    if path.lower().endswith(".pdf"):
        return "pdf"
    return "img"


def keyboard(chat_id):
    files = buffer_list(chat_id)
    imgs = [f for f in files if kind_of(f["path"]) == "img"]
    pdfs = [f for f in files if kind_of(f["path"]) == "pdf"]
    rows = []
    if imgs:
        rows.append([{"text": "📄 اعمل PDF من الصور (%d)" % len(imgs), "callback_data": "mkpdf"}])
    if len(pdfs) >= 2:
        rows.append([{"text": "📎 ادمج الـ PDF (%d)" % len(pdfs), "callback_data": "merge"}])
    if len(pdfs) == 1:
        rows.append([{"text": "✂️ قسّم الـ PDF", "callback_data": "split"},
                     {"text": "🖼 حوّل الـ PDF صور", "callback_data": "toimg"}])
    if not rows:
        return None
    rows.append([{"text": "🗑 امسح الطابور", "callback_data": "clear"}])
    return {"inline_keyboard": rows}


def status_line(chat_id):
    files = buffer_list(chat_id)
    imgs = sum(1 for f in files if kind_of(f["path"]) == "img")
    pdfs = len(files) - imgs
    parts = []
    if imgs:
        parts.append("%d صور" % imgs)
    if pdfs:
        parts.append("%d PDF" % pdfs)
    return "استلمت: " + " + ".join(parts) if parts else "الطابور فاضي"


def images_to_a4_pdf(paths, out):
    """Each image is scaled (up or down) to fill the A4 page as much as its
    aspect ratio allows, keeping a small uniform margin. No stretching, no cropping."""
    from PIL import Image
    pages = []
    box_w, box_h = A4[0] - 2 * MARGIN, A4[1] - 2 * MARGIN
    for p in paths:
        im = Image.open(p).convert("RGB")
        scale = min(box_w / float(im.width), box_h / float(im.height))
        nw = max(1, int(round(im.width * scale)))
        nh = max(1, int(round(im.height * scale)))
        im = im.resize((nw, nh), Image.LANCZOS)
        page = Image.new("RGB", A4, "white")
        page.paste(im, ((A4[0] - nw) // 2, (A4[1] - nh) // 2))
        pages.append(page)
    pages[0].save(out, "PDF", resolution=150.0, save_all=True, append_images=pages[1:])
    return len(pages)


def merge_pdfs(paths, out):
    from pypdf import PdfWriter
    w = PdfWriter()
    for p in paths:
        w.append(p)
    with open(out, "wb") as fh:
        w.write(fh)
    return len(w.pages)


def split_pdf(path, outdir):
    from pypdf import PdfReader, PdfWriter
    os.makedirs(outdir, exist_ok=True)
    r = PdfReader(path)
    outs = []
    for i, page in enumerate(r.pages):
        w = PdfWriter()
        w.add_page(page)
        o = os.path.join(outdir, "part-%02d.pdf" % (i + 1))
        with open(o, "wb") as fh:
            w.write(fh)
        outs.append(o)
    return outs


def pdf_to_images(path, outdir, dpi=150):
    import pypdfium2 as pdfium
    os.makedirs(outdir, exist_ok=True)
    doc = pdfium.PdfDocument(path)
    outs = []
    for i in range(len(doc)):
        page = doc[i]
        img = page.render(scale=dpi / 72.0).to_pil()
        o = os.path.join(outdir, "page-%03d.png" % (i + 1))
        img.save(o)
        outs.append(o)
    return outs


def zip_files(paths, out):
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in paths:
            z.write(p, os.path.basename(p))
    return out


def do_action(chat_id, action):
    files = buffer_list(chat_id)
    work = tempfile.mkdtemp(prefix="tgdoc-")
    try:
        if action == "clear":
            buffer_clear(chat_id)
            say(chat_id, "مسحت الطابور.")
            return
        if action == "mkpdf":
            imgs = [f["path"] for f in files if kind_of(f["path"]) == "img"]
            if not imgs:
                say(chat_id, "مفيش صور في الطابور.")
                return
            out = os.path.join(work, "scans.pdf")
            n = images_to_a4_pdf(imgs, out)
            send_file(chat_id, out, "PDF · %d صفحة · A4 · %.1f ميجا" % (n, os.path.getsize(out) / 1048576.0))
            buffer_clear(chat_id)
            return
        pdfs = [f["path"] for f in files if kind_of(f["path"]) == "pdf"]
        if action == "merge":
            if len(pdfs) < 2:
                say(chat_id, "محتاج PDFين على الأقل عشان أدمج.")
                return
            out = os.path.join(work, "merged.pdf")
            n = merge_pdfs(pdfs, out)
            send_file(chat_id, out, "PDF مدمج · %d صفحة · %.1f ميجا" % (n, os.path.getsize(out) / 1048576.0))
            buffer_clear(chat_id)
            return
        if not pdfs:
            say(chat_id, "محتاج تبعت PDF الأول.")
            return
        src = pdfs[0]
        if action == "split":
            outs = split_pdf(src, work)
            if len(outs) > 3:
                out = zip_files(outs, os.path.join(work, "parts.zip"))
                send_file(chat_id, out, "PDF مقسّم · %d جزء" % len(outs))
            else:
                for o in outs:
                    send_file(chat_id, o, "جزء %s" % os.path.basename(o))
            say(chat_id, "المصدر لسه في الطابور لو عايز تعمل حاجة تانية بيه.", keyboard(chat_id))
            return
        if action == "toimg":
            outs = pdf_to_images(src, work)
            if len(outs) > 1:
                out = zip_files(outs, os.path.join(work, "pages.zip"))
                send_file(chat_id, out, "صور · %d صفحة" % len(outs))
            else:
                send_file(chat_id, outs[0], "صفحة 1")
            say(chat_id, "المصدر لسه في الطابور لو عايز تعمل حاجة تانية بيه.", keyboard(chat_id))
            return
        say(chat_id, "مش فاهم الطلب.")
    except Exception as e:  # noqa: BLE001
        print("action error %s: %r" % (action, e), flush=True)
        say(chat_id, "حصلت مشكلة في المعالجة: %s" % str(e)[:160])
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------- loop
def load_offset():
    try:
        with open(OFFSET_FILE) as fh:
            return int(fh.read().strip() or 0)
    except Exception:
        return 0


def save_offset(v):
    try:
        with open(OFFSET_FILE, "w") as fh:
            fh.write(str(v))
    except Exception:
        pass


def load_owner():
    try:
        with open(LOCK_FILE) as fh:
            v = fh.read().strip()
            return int(v) if v.isdigit() else None
    except Exception:
        return None


def save_owner(uid):
    try:
        with open(LOCK_FILE, "w") as fh:
            fh.write(str(uid))
    except Exception:
        pass


def handle_message(chat_id, user_id, msg):
    text = msg.get("text") or msg.get("caption") or ""
    print("update: user=%s kind=%s text=%r" % (user_id, "media" if (msg.get("photo") or msg.get("document")) else "text", text[:160]), flush=True)
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
        dest = os.path.join(chat_dir(chat_id), "_incoming.jpg")
        tg_download(file_id, dest)
        buffer_add(chat_id, dest, "img-%d.jpg" % int(time.time()))
        say(chat_id, status_line(chat_id), keyboard(chat_id))
        return
    if msg.get("document"):
        doc = msg["document"]
        name = doc.get("file_name") or "file.bin"
        dest = os.path.join(chat_dir(chat_id), "_incoming_" + re.sub(r"[^A-Za-z0-9._-]", "_", name))
        tg_download(doc["file_id"], dest)
        buffer_add(chat_id, dest, name)
        say(chat_id, status_line(chat_id), keyboard(chat_id))
        return
    urls = URL_RE.findall(text)
    if urls:
        handle_video(chat_id, urls[0].rstrip(").,،"))
        return
    say(chat_id, HELP)


def process_update(upd):
    """Handle one Telegram update (webhook payload)."""
    if "callback_query" in upd:
        cb = upd["callback_query"]
        user_id = (cb.get("from") or {}).get("id")
        chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id")
        allowed = ALLOWED or ({load_owner()} if load_owner() else set())
        if allowed and user_id not in allowed:
            return
        print("callback: user=%s data=%s" % (user_id, cb.get("data")), flush=True)
        try:
            _http("answerCallbackQuery", {"callback_query_id": cb.get("id")})
        except Exception:
            pass
        if chat_id:
            do_action(chat_id, cb.get("data") or "")
        return
    msg = upd.get("message") or upd.get("edited_message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (msg.get("from") or {}).get("id")
    if not chat_id:
        return
    owner = load_owner()
    if LOCK_FIRST and not ALLOWED and owner is None and user_id:
        save_owner(user_id)
        owner = user_id
        print("locked to user %s" % user_id, flush=True)
    allowed = ALLOWED or ({owner} if owner else set())
    if allowed and user_id not in allowed:
        say(chat_id, "البوت ده خاص.")
        return
    if not allowed:
        say(chat_id, "تمام، الـ id بتاعك %s. ضيفه في ALLOWED_USER_IDS عشان تشغّل البوت." % user_id)
        return
    handle_message(chat_id, user_id, msg)


def set_webhook():
    """Point Telegram at this service. Idempotent; safe on every boot."""
    if not TOKEN or not WEBHOOK_PATH or not PUBLIC_URL:
        print("webhook not configured (need TELEGRAM_TOKEN, WEBHOOK_PATH, RENDER_EXTERNAL_URL)", flush=True)
        return
    url = "%s/%s" % (PUBLIC_URL, WEBHOOK_PATH)
    params = {"url": url, "drop_pending_updates": "false",
              "allowed_updates": json.dumps(["message", "edited_message", "callback_query"])}
    if WEBHOOK_SECRET:
        params["secret_token"] = WEBHOOK_SECRET
    try:
        res = _http("setWebhook", params)
        print("setWebhook ->", json.dumps(res.get("description") or res)[:200], flush=True)
    except Exception as e:  # noqa: BLE001
        print("setWebhook failed", repr(e), flush=True)


def serve():
    """Webhook receiver: Telegram POSTs each update; ack fast, work in a thread."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port = int(os.environ.get("PORT", "8080"))

    class H(BaseHTTPRequestHandler):
        def _plain(self, code, body=b"ok"):
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass

        def do_GET(self):
            path = self.path.split("?")[0].strip("/")
            if path == "admin/webhookinfo":
                key = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("key", [""])[0]
                if not WEBHOOK_SECRET or key != WEBHOOK_SECRET:
                    return self._plain(403, b"forbidden")
                try:
                    info = _http("getWebhookInfo")
                except Exception as e:  # noqa: BLE001
                    return self._plain(500, json.dumps({"error": repr(e)}).encode())
                return self._plain(200, json.dumps(info, ensure_ascii=False).encode())
            return self._plain(200, b"ok")

        def do_POST(self):
            path = self.path.split("?")[0].strip("/")
            if not WEBHOOK_PATH or path != WEBHOOK_PATH:
                return self._plain(404, b"not found")
            if WEBHOOK_SECRET:
                if self.headers.get("X-Telegram-Bot-Api-Secret-Token", "") != WEBHOOK_SECRET:
                    return self._plain(403, b"forbidden")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                upd = json.loads(raw.decode("utf-8") or "{}")
            except Exception:  # noqa: BLE001
                return self._plain(400, b"bad request")
            self._plain(200, b"ok")
            threading.Thread(target=_safe_process, args=(upd,), daemon=True).start()

        def log_message(self, *a):
            pass

    def _safe_process(upd):
        try:
            process_update(upd)
        except Exception as e:  # noqa: BLE001
            print("update error", repr(e), flush=True)

    print("webhook server on :%s path=/%s" % (port, WEBHOOK_PATH), flush=True)
    set_webhook()
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


def health_server():
    port = int(os.environ.get("PORT", "0") or 0)
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--selftest":
        workdir = tempfile.mkdtemp(prefix="tgdl-")
        try:
            print(json.dumps(download_video(sys.argv[2], int(MAX_MB * 1024 * 1024), workdir),
                             ensure_ascii=False, indent=2))
        except DL as e:
            print(json.dumps({"error": e.kind, "detail": e.detail}, ensure_ascii=False, indent=2))
            sys.exit(2)
    else:
        if not TOKEN:
            print("TELEGRAM_TOKEN missing", file=sys.stderr)
            sys.exit(1)
        serve()

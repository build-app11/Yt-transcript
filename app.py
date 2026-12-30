"""YT Transcript Bulk (Python).
Jalankan:  pip install -r requirements.txt  &&  python app.py   -> buka http://localhost:5000
"""
import json, os, re, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_file
from yt_dlp import YoutubeDL
from youtube_transcript_api import YouTubeTranscriptApi, TranscriptsDisabled, NoTranscriptFound

app = Flask(__name__)
ytt = YouTubeTranscriptApi()


def fmt_dur(s):
    if not s:
        return ""
    s = int(s)
    h, m, x = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def video_id_from(u):
    u = u.strip()
    if re.fullmatch(r"[\w-]{11}", u):
        return u
    p = urllib.parse.urlparse(u if re.match(r"https?://", u) else "https://" + u)
    q = urllib.parse.parse_qs(p.query)
    if q.get("v"):
        return q["v"][0][:11]
    if "youtu.be" in p.netloc:
        return p.path.strip("/")[:11]
    m = re.match(r"/(shorts|live|embed)/([\w-]{11})", p.path)
    return m.group(2) if m else None


def flatten(entries, out):
    for e in entries or []:
        if not e:
            continue
        if e.get("entries"):
            flatten(e["entries"], out)
        elif e.get("id") and len(e["id"]) == 11:
            sec = int(e["duration"]) if e.get("duration") else None
            out.append({"id": e["id"], "title": e.get("title") or e["id"], "dur": fmt_dur(sec), "dur_s": sec,
                        "short": "/shorts/" in (e.get("url") or ""), "date": ""})


def parse_date(s):
    """'2026-11-16' atau '20261116' -> '20261116' (string, bisa dibandingkan langsung). Kosong jika tidak valid."""
    s = (s or "").strip().replace("-", "")
    return s if re.fullmatch(r"\d{8}", s) else ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def is_short(vid):
    """youtube.com/shorts/ID memberi 200 kalau itu Shorts, dan redirect (303) ke /watch kalau video biasa."""
    try:
        req = urllib.request.Request(f"https://www.youtube.com/shorts/{vid}", method="HEAD",
                                     headers={"User-Agent": "Mozilla/5.0"})
        urllib.request.build_opener(_NoRedirect).open(req, timeout=10).close()
        return True
    except Exception:  # termasuk HTTPError 303 -> bukan Shorts; gagal koneksi dianggap bukan Shorts
        return False


def detail(vid):
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "ignoreerrors": True}) as y:
            return y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False) or {}
    except Exception:
        return {}


# mode Music: cukup judul + durasi, tanpa cek channel atau distributor
MUSIC_MIN, MUSIC_MAX = 120, 300  # detik (2-5 menit)
TITLE_TAGS = [
    ("official music video", r"official\s+music\s+video"),
    ("official lyric video", r"official\s+(lyrics?|lirik)\s+video"),
    ("lyric video", r"\b(lyrics?|lirik)\s+video\b"),
]


def music_tags(title):
    tags = [name for name, rx in TITLE_TAGS if re.search(rx, title or "", re.I)]
    if "official lyric video" in tags:
        tags.remove("lyric video")
    return tags


def music_ok(v):
    v["tags"] = music_tags(v["title"])
    return bool(v["tags"]) and bool(v["dur_s"]) and MUSIC_MIN <= v["dur_s"] <= MUSIC_MAX


def enrich(v, need_date, only_long):
    if need_date:  # tanggal upload hanya ada di data detail per video
        d = detail(v["id"])
        v["failed"] = not d
        v["date"] = d.get("upload_date") or ""
        if d.get("duration"):
            v["dur_s"] = int(d["duration"])
            v["dur"] = fmt_dur(v["dur_s"])
        if d.get("title"):
            v["title"] = d["title"]
        v["upcoming"] = d.get("live_status") == "is_upcoming"
    # Shorts kini bisa sampai 3 menit, jadi durasi pendek dicek langsung ke YouTube
    if only_long and not v["short"] and v["dur_s"] and v["dur_s"] <= 180 and is_short(v["id"]):
        v["short"] = True
    return v


def keep(v, need_date, only_long, since, until, music=False):
    if music and not music_ok(v):
        return False
    if only_long and (v["short"] or (v["dur_s"] and v["dur_s"] <= 60)):
        return False
    if need_date:
        if v.get("upcoming") or not v["date"]:
            return False
        if since and v["date"] < since:
            return False
        if until and v["date"] > until:
            return False
    return True


def resolve(url, mx, only_long=True, since="", until="", music=False):
    vid = video_id_from(url)
    if vid:
        if only_long and re.search(r"/shorts/", url):
            raise ValueError("Link ini adalah YouTube Shorts, dilewati karena hanya video panjang yang diambil.")
        v = {"id": vid, "title": vid, "dur": "", "dur_s": None, "short": False, "date": ""}
        if music:
            enrich(v, True, False)
            if v["failed"]:
                raise ValueError("Detail video gagal diambil, jadi tidak bisa dicek. Coba lagi nanti.")
            if not music_ok(v):
                raise ValueError("Video ini tidak lolos filter Music (cek judul dan durasi 2-5 menit).")
            d = v["date"]
            v["date"] = f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else ""
        return {"type": "video", "title": "", "videos": [v]}
    u = url.strip()
    if not re.match(r"https?://", u):
        u = "https://" + u
    p = urllib.parse.urlparse(u)
    q = urllib.parse.parse_qs(p.query)
    kind = "playlist"
    if not q.get("list"):  # channel: arahkan ke tab Videos (tab ini sudah tanpa Shorts)
        kind = "channel"
        if not re.search(r"/(videos|streams|shorts|playlists)/?$", p.path):
            u = u.rstrip("/") + "/videos"
    opts = {"extract_flat": True, "quiet": True, "skip_download": True, "playlistend": mx, "ignoreerrors": True}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(u, download=False)
    if not info:
        raise ValueError("Link tidak dikenali. Pakai link video, playlist, atau channel.")
    flat = []
    flatten(info.get("entries"), flat)
    flat = flat[:mx]

    need_date = bool(since or until)
    newest_first = kind == "channel"  # urutan tab Videos: terbaru -> terlama, jadi bisa berhenti lebih awal
    vids = []
    failed = rejected = 0
    # buang yang jelas Shorts lebih dulu (tanpa request tambahan)
    todo = [v for v in flat if keep({**v, "date": "x"}, False, only_long, "", "")]
    if music:
        before = len(todo)
        todo = [v for v in todo if music_ok(v)]
        rejected = before - len(todo)
    if need_date or only_long:
        with ThreadPoolExecutor(8) as ex:
            for i in range(0, len(todo), 16):
                batch = list(ex.map(lambda v: enrich(v, need_date, only_long), todo[i:i + 16]))
                vids += [v for v in batch if keep(v, need_date, only_long, since, until, music)]
                failed += sum(1 for v in batch if v.get("failed"))
                dates = [v["date"] for v in batch if v["date"]]
                if need_date and newest_first and since and dates and max(dates) < since:
                    break  # satu batch penuh sudah lebih lama dari tanggal mulai
    else:
        vids = todo
    if need_date:
        vids.sort(key=lambda v: v["date"], reverse=True)
    for v in vids:
        v["date"] = f"{v['date'][:4]}-{v['date'][4:6]}-{v['date'][6:]}" if v["date"] else ""
        for k in ("dur_s", "short", "upcoming", "failed"):
            v.pop(k, None)
    return {"type": kind, "title": info.get("title") or "", "videos": vids,
            "failed": failed, "rejected": rejected}


def oembed(vid):
    try:
        o = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(f"https://www.youtube.com/watch?v={vid}")
        with urllib.request.urlopen(o, timeout=10) as r:
            return json.load(r)
    except Exception:
        return {}


def title_of(vid):
    return oembed(vid).get("title") or vid


LRCLIB = "https://lrclib.net/api/search?"


def clean(s):
    """Buang isi kurung, 'feat ...', dan kata seperti official/lyric video."""
    s = re.sub(r"[(\[【][^)\]】]*[)\]】]", " ", s or "")
    s = re.sub(r"(?i)\b(official|music video|lyrics? video|lirik video|lyrics?|lirik|audio|mv)\b", " ", s)
    s = re.sub(r"(?i)\b(ft|feat)\b\.?.*?(?=\s[-–—|]\s|$)", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -–—|\"“”")


def norm(s):
    return re.sub(r"[\W_]+", "", clean(s).casefold())


def song_pairs(title, channel):
    """Kemungkinan pasangan (judul lagu, penyanyi) dari judul video."""
    parts = [p.strip(" \"“”") for p in re.split(r"\s+[-–—|]\s+", clean(title)) if p.strip()]
    if len(parts) > 1:  # umumnya "Penyanyi - Judul", tapi coba juga kebalikannya
        return [(parts[1], parts[0]), (parts[0], parts[1])]
    artist = re.sub(r"(?i) - topic$|\s*vevo$|\s*\bofficial\b.*$", "", channel or "").strip()
    return [(parts[0], artist)] if parts and artist else []


def parse_lrc(lrc):
    rows = []
    for row in lrc.split("\n"):
        text = re.sub(r"\[[^\]]*\]", "", row).strip()
        text = re.sub(r"(\d):(\d)", "\\1\u2236\\2", text)  # agar tidak terbaca sebagai cap waktu
        for m, s in re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", row):
            rows.append((int(m) * 60 + float(s), text))
    rows.sort()
    ends = [r[0] for r in rows[1:]] + [rows[-1][0] + 4 if rows else 0]
    return [{"start": a, "dur": round(end - a, 2), "text": t} for (a, t), end in zip(rows, ends) if t]


def guess_lang(text):
    for code, rx in (("ja", r"[\u3040-\u30ff]"), ("ko", r"[\uac00-\ud7af]"), ("zh", r"[\u4e00-\u9fff]")):
        if re.search(rx, text):
            return code
    words = re.findall(r"[a-z]+", text.lower())
    indo = sum(w in {"yang", "aku", "kau", "kamu", "tak", "dan", "ku", "cinta", "tidak"} for w in words)
    return "id" if words and indo / len(words) > 0.08 else "en"


def lrclib(title, channel, seconds):
    """Lirik bersinkron dari lrclib.net. None kalau tidak ada yang cocok; error jaringan diteruskan."""
    for track, artist in song_pairs(title, channel):
        url = LRCLIB + urllib.parse.urlencode({"track_name": track, "artist_name": artist})
        req = urllib.request.Request(url, headers={"User-Agent": "YT-Transcript-Bulk/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            found = json.load(r)
        a = norm(artist)
        hits = [x for x in found
                if x.get("syncedLyrics") and norm(x.get("trackName")) == norm(track)
                and a and norm(x.get("artistName")) and (a in norm(x["artistName"]) or norm(x["artistName"]) in a)
                # beda durasi terlalu jauh berarti versi lain, waktunya pasti meleset
                and (not seconds or abs((x.get("duration") or 0) - seconds) <= 10)]
        if hits:
            best = min(hits, key=lambda x: abs((x.get("duration") or 0) - seconds))
            return parse_lrc(best["syncedLyrics"])
    return None


def empty_transcript(vid, seconds=0):
    """Tidak ada transkrip di YouTube: coba lrclib. Kalau tetap tidak ada, hasilnya kosong (ID tetap tersimpan)."""
    o = oembed(vid)
    title = o.get("title") or vid
    if not seconds:
        seconds = detail(vid).get("duration") or 0
    segs = lrclib(title, o.get("author_name"), seconds) if o else None
    return {"id": vid, "title": title, "lang": guess_lang(" ".join(s["text"] for s in segs)) if segs else "",
            "auto": False, "source": "lrclib" if segs else "", "available": [], "segments": segs or []}


def transcript(vid, lang, tl, seconds=0):
    try:  # hanya "memang tidak ada" yang dianggap kosong; blokir IP dll. tetap error supaya bisa diulang
        tracks = list(ytt.list(vid))
    except (TranscriptsDisabled, NoTranscriptFound):
        return empty_transcript(vid, seconds)
    if not tracks:
        return empty_transcript(vid, seconds)
    pick = (next((t for t in tracks if t.language_code == lang and not t.is_generated), None)
            or next((t for t in tracks if t.language_code == lang), None)
            or next((t for t in tracks if not t.is_generated), None)
            or tracks[0])
    t = pick.translate(tl) if tl and pick.is_translatable else pick
    segs = []
    for s in t.fetch():
        text = re.sub(r"\s*(?:>>|&gt;&gt;)+\s*", " ", s.text)  # buang penanda pergantian pembicara
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            segs.append({"start": s.start, "dur": s.duration, "text": text})
    return {"id": vid, "title": title_of(vid), "lang": t.language_code, "auto": bool(t.is_generated),
            "available": [x.language_code for x in tracks], "segments": segs}


BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "hasil")  # hasil unduhan disimpan di sini


def scan_done():
    """Cek isi folder hasil/: {id_video: [ekstensi, ...]} untuk file bernama '... [ID].ext'."""
    found = {}
    if os.path.isdir(OUT):
        for fn in os.listdir(OUT):
            m = re.search(r"\[([\w-]{11})\]\.(\w+)$", fn)
            if m and os.path.getsize(os.path.join(OUT, fn)) > 0:
                found.setdefault(m.group(1), []).append(m.group(2).lower())
    return found


@app.route("/", methods=["GET", "POST"])
def index():
    a = request.args.get("a")
    if not a:
        return send_file(os.path.join(BASE, "index.html"))
    try:
        if a == "save":
            os.makedirs(OUT, exist_ok=True)
            name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "", request.args.get("name", "")).strip()[:150] or "transkrip.txt"
            path = os.path.join(OUT, name)
            with open(path, "wb") as f:
                f.write(request.get_data())
            return jsonify({"path": path})
        if a == "done":
            return jsonify({"files": scan_done()})
        if a == "resolve":
            out = resolve(request.args.get("url", ""), max(1, min(1000, int(request.args.get("max", 50)))),
                          only_long=request.args.get("long", "1") != "0",
                          since=parse_date(request.args.get("since")), until=parse_date(request.args.get("until")),
                          music=request.args.get("kind") == "music")
        elif a == "transcript":
            out = transcript(re.sub(r"[^\w-]", "", request.args.get("id", "")),
                             request.args.get("lang", "en"), request.args.get("tl", ""),
                             int(request.args.get("sec") or 0))
        else:
            raise ValueError("Aksi tidak dikenal")
    except Exception as e:
        out = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
    return jsonify(out)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)

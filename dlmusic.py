#!/usr/bin/env python3
"""Tải nhạc HQ từ nguồn chính thức (kênh nhạc sĩ / hãng đĩa trên YouTube Music).

Free, không API key. Cần: yt-dlp, ffmpeg, python3-mutagen.
- Lọc bỏ bản không chính chủ / phái sinh (topic lạ, instrumental, lyric, remix, slowed, beat...).
- Opus ~165kbps: nguồn >=160k giữ nguyên (không transcode), nguồn thấp/AAC encode 165k => nhỏ, trong suốt.
- Cắt vài giây im lặng thừa ở cuối file (official audio hay kèm), tối đa 2% lệch thời lượng bản gốc.
- Metadata đầy đủ từ iTunes/Deezer: title/artist/album/date/genre + bìa vuông 1:1, lời từ LRCLIB/lyrics.ovh.
- Tên file theo bản chính thức: "<artist> - <title>.opus".

Dùng:
  python3 dlmusic.py                       # đọc tên bài từ file nhạc trong thư mục hiện tại
  python3 dlmusic.py list.txt              # đọc từ txt (mỗi dòng 1 bài)
  python3 dlmusic.py -o hq --dry-run       # chỉ in lựa chọn, không tải
  python3 dlmusic.py --selftest            # tự kiểm tra logic lọc (offline)
"""
import argparse, base64, difflib, json, math, re, shutil, subprocess, sys, tempfile, time, unicodedata, urllib.parse, urllib.request
from pathlib import Path

import mutagen
from mutagen.flac import Picture
from mutagen.oggopus import OggOpus

AUDIO_EXT = {".ogg", ".opus", ".m4a", ".mp3", ".flac", ".wav", ".aac"}
BITRATE = "165k"  # đích ~165kbps; opus nguồn >=160k thì copy nguyên (không transcode)
# shortcut: hãng đĩa chưa tick xanh phải khai báo tay trong LABELS, khai báo thêm khi gặp hãng chính thức khác
LABELS = {"sinderlyn records"}
# bản phái sinh / không chính chủ
JUNK = re.compile(r"(karaoke|instrumental|voiceless|no vocal|lyric|slowed|reverb|sped ?up|nightcore|8d audio|type beat|1 ?hour|\bloop\b|mixtape|compilation|tutorial|reaction|interview|podcast|\bcover\b|\bmelody\b|\bremix\b|\bai\b|\bbeat\b|\bacapella\b|\blive\b|\bsession\b|\bacoustic\b|\bdemo\b|alt version|alternate version|lo.?fi|chill version|piano cover|reupload|fan made|fanmade|extended|가사|해석|歌詞|訳|vietsub|việt sub|lời bài hát|\bgig\b|concert|unplugged|behind the scenes|\bversion\b|\bedition\b)", re.I)
# MV/lyric/performance video: bìa thường 16:9, dễ lấy nhầm bản MV thay vì bản audio gốc
VIDEO = re.compile(r"\b(?:official\s+(?:music\s+)?video|music\s+video|lyric\s+video|performance\s+video|visuali[sz]er|m/v|mv)\b", re.I)


def norm(s):
    s = (s or "").replace("đ", "d").replace("Đ", "D")  # Đ/đ không tách được bằng NFD -> mất chữ, lệch tên Đen/Den
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9 ]+", " ", s.lower()).strip()


def toks(s):
    return {t for t in norm(s).split() if len(t) > 1}


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", **kw)


def ytjson(args):
    p = run(["yt-dlp", "-J", "--no-warnings", *args])
    if p.returncode:
        sys.stderr.write(p.stderr.strip()[:400] + "\n")
        return None
    return json.loads(p.stdout)


def search(query, n=10):
    d = ytjson(["--flat-playlist", f"--playlist-end", str(n), f"ytsearch{n}:{query}"])
    return (d or {}).get("entries") or []


def on_artist_page(uploader, artist):
    """Uploader có phải chính nghệ sĩ? Chấp nhận khớp 1 trong các nghệ sĩ của bài
    ("proderics & melodybloom" khớp profile "proderics")."""
    parts = [p for p in re.split(r"\s*(?:,|&|/| x | ft\.? | feat\.? | and )\s*", artist or "", flags=re.I) if p]
    nu = norm(uploader)
    return bool(nu) and any(norm(p) and norm(p) in nu for p in parts)


def sc_search(query, n=10):
    d = ytjson(["--flat-playlist", f"--playlist-end", str(n), f"scsearch{n}:{query}"])
    return (d or {}).get("entries") or []


BOILER = {"official", "video", "audio", "music", "mv", "hd", "hq", "4k", "visualizer",
          "visualiser", "explicit", "version", "ft", "feat", "prod", "song"}


def fuzzy_cov(qt, et):
    """% token của tên bài khớp (fuzzy, chịu lỗi chính tả) trong tiêu đề kết quả."""
    if not qt:
        return 1.0
    hit = 0
    for w in qt:
        if w in et or any(difflib.SequenceMatcher(None, w, x).ratio() >= 0.85 for x in et):
            hit += 1
    return hit / len(qt)


def score(e, artist, title, target=0):
    """Điểm cho 1 kết quả tìm kiếm; None = loại."""
    ch = e.get("channel") or e.get("uploader") or ""
    ti = e.get("title") or ""
    dur = e.get("duration") or 0
    nch = norm(ch)
    verified = bool(e.get("channel_is_verified"))
    artist_matches = bool(artist) and norm(artist) and (
        norm(artist) in nch or nch in norm(artist))
    if JUNK.search(ch):
        return None
    if re.search(r"-\s*topic$", ch, re.I) and not on_artist_page(re.sub(r"\s*-\s*topic\s*$", "", ch, flags=re.I), artist):
        return None  # "Topic" của người khác = reup, không phải kênh chính thức của bài
    # như spotDL: chỉ loại khi từ khoá phái sinh KHÔNG có trong tên bài được yêu cầu
    if JUNK.search(ti) and not JUNK.search(title):
        # lyric video của CHÍNH nghệ sĩ vẫn là bản thu gốc (vd bôa - Duvet 204s)
        if not (artist_matches and re.search(r"lyric", ti, re.I)):
            return None  # bản phái sinh: instrumental/remix/slowed/live...
    if not 60 <= dur <= 900:
        return None
    qt = toks(title) - BOILER - toks(artist)
    et = toks(ti) - BOILER - toks(artist)
    cov = fuzzy_cov(qt, et)
    if cov < 0.7:
        return None  # sai bài
    s = 0
    s -= min(45, 15 * len(et - qt))  # tiêu đề thừa chữ lạ (gig, Londinium, harmony...) = bản khác
    s += 30 if verified else 0
    s += 60 if artist_matches else 0
    s += 20 if re.search(r"-\s*topic$", ch, re.I) else 0
    s += round(40 * cov)
    s += 20 if norm(ti) == norm(f"{artist} {title}") else 0
    s += 20 if norm(ti) == norm(title) else 0  # art track / official audio: tiêu đề trơn
    if VIDEO.search(ti) and not VIDEO.search(title):
        s -= 45  # MV/lyric video: bìa 16:9, hay lệch bản thu -> chỉ chọn khi không có audio gốc
        if re.search(r"\bperformance\b", ti, re.I):
            s -= 25  # performance video là bản biểu diễn, ưu tiên sau lyric video/audio
    s += 10 if 120 <= dur <= 480 else 0
    if target:  # khớp thời lượng file gốc: bản album thắng bản music video (có intro)
        gap = abs(dur - target) / target
        # bản audio (khớp gần như tuyệt đối) phải thắng MV có intro dù MV nhiều view hơn
        s += 35 if gap <= 0.02 else 25 if gap <= 0.05 else 15 if gap <= 0.15 else -50 if gap > 0.2 else 0
    s += min(10, int(math.log10(max(1, e.get("view_count") or 1)) - 3))
    return s


def new_entries(entries):
    return [e for e in entries if e.get("title")]


def rank(entries, artist, title, log=print, target=0):
    out = []
    for e in new_entries(entries):
        s = score(e, artist, title, target)
        if s is not None:
            out.append((s, e))
        else:
            log(f"    loại: {e.get('channel') or e.get('uploader') or '?'} | {e.get('title')}")
    out.sort(key=lambda x: -x[0])
    return out


def pick(entries, artist, title, log=print, target=0):
    r = rank(entries, artist, title, log, target)
    return r[0] if r else None


def sc_rank(entries, artist, title, target=0, log=print):
    """SoundCloud không có tick xanh: chỉ nhận upload nằm trên kênh trùng tên nghệ sĩ,
    và phải đủ lượt nghe/thích để loạt bản fake hoặc bản nháp bị loại."""
    out = []
    for e in new_entries(entries):
        up = e.get("uploader") or ""
        plays, likes = e.get("view_count") or 0, e.get("like_count") or 0
        s = score(e, artist, title, target)
        if s is None:
            log(f"    loại: {up or '?'} | {e.get('title')}")
            continue
        if not on_artist_page(up, artist):
            log(f"    loại (không phải kênh nghệ sĩ): {up} | {e.get('title')}")
            continue
        if plays < 100 and likes < 10:
            log(f"    loại (quá ít người nghe: {plays} plays): {up} | {e.get('title')}")
            continue
        s += min(20, int(math.log10(plays + 1) * 4)) + min(10, int(math.log10(likes + 1) * 3))
        out.append((s, e))
    out.sort(key=lambda x: -x[0])
    return out


def sc_one(entries, artist, title, target=0, log=print):
    """Chọn 1 bài SoundCloud; xác thực lại bằng full info (kênh + thời lượng)."""
    if not (artist and norm(artist)):
        log("    (bỏ SoundCloud: query không có tên nghệ sĩ để xác thực)")
        return None
    for s, e in sc_rank(entries, artist, title, target, log)[:3]:
        url = e.get("webpage_url") or e.get("url")
        if not url:
            continue
        info = get_info(url)
        if not info:
            continue
        up = info.get("uploader") or info.get("channel") or ""
        if not on_artist_page(up, artist):
            log(f"    bỏ (kênh không phải nghệ sĩ): {up} | {info.get('title')}")
            continue
        gap = abs((info.get("duration") or 0) - target) / target if target else 0
        if gap > 0.15:
            log(f"    bỏ (lệch {gap * 100:.0f}% so với bản gốc): {up} | {info.get('title')}")
            continue
        return s, url, info
    return None


def get_info(url):
    return ytjson(["--no-playlist", url])


def crop_cover(url):
    """Tải bìa và crop vuông 1:1 640x640 → bytes jpg (None nếu lỗi)."""
    with tempfile.TemporaryDirectory() as td:
        raw, out = Path(td) / "in.img", Path(td) / "out.jpg"
        try:
            raw.write_bytes(urllib.request.urlopen(url, timeout=30).read())
            p = run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw),
                     "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=640:640", "-q:v", "2",
                     str(out)])
            if p.returncode or not out.exists():
                raise RuntimeError(p.stderr.strip()[:200])
            return out.read_bytes()
        except Exception as ex:
            print(f"    ! bìa lỗi ({ex})")
            return None


def attach_cover(path, jpg):
    """Nhúng bìa vào opus (METADATA_BLOCK_PICTURE) — chuẩn cho Ogg."""
    f = OggOpus(path)
    pic = Picture()
    pic.type, pic.mime, pic.desc, pic.data = 3, "image/jpeg", "Cover (front)", jpg
    pic.width = pic.height = 640  # luôn scale 640x640 khi crop
    f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
    f.save()


COVER_BAD = re.compile(r"\b(live|remix|sped|slowed|reverb|instrumental|karaoke|cover|acoustic|demo)\b", re.I)
COMPIL = re.compile(r"\b(nova|compilation|hits|best of|greatest|now that|relax(ing)?|chill|playlist|various|mix|soundtrack|music \d{4})\b", re.I)
_META_CACHE = {}


def http_json(url, headers=None, tries=3):
    """GET JSON, thử lại khi iTunes/Deezer tạm chặn (403/429)."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except Exception:
            if i < tries - 1:
                time.sleep(0.8 * (i + 1))
    return None


def meta_ok(c, artist, title, target=0):
    """Ứng viên metadata có đúng bài, không phải bản phái sinh, không lệch thời lượng >15%?"""
    if not c.get("track") or not c.get("dur"):
        return False
    if COVER_BAD.search(c["track"]) and not COVER_BAD.search(title or ""):
        return False
    if COVER_BAD.search(c.get("album") or "") and not COVER_BAD.search(title or ""):
        return False
    if artist and c.get("artist") and fuzzy_cov(toks(artist), toks(c["artist"])) < 0.5:
        return False
    if title and fuzzy_cov(toks(title), toks(c["track"])) < 0.7:
        return False
    if target and abs(c["dur"] - target) / target > 0.15:
        return False
    return True


def catalog_meta(artist, title, target=0):
    """Metadata chính thức (album/ngày/genre/bìa/thời lượng) từ iTunes rồi Deezer."""
    key = (norm(artist), norm(title), int(round(target or 0)))
    if key in _META_CACHE:
        return _META_CACHE[key]
    cands = []
    for cc in ("us", "vn"):
        q = urllib.parse.urlencode({"term": f"{artist} {title}".strip(), "entity": "song", "limit": 12, "country": cc})
        d = http_json("https://itunes.apple.com/search?" + q) or {}
        for x in d.get("results", []):
            cands.append({
                "track": x.get("trackName") or "", "artist": x.get("artistName") or "",
                "album": x.get("collectionName") or "", "date": (x.get("releaseDate") or "")[:10],
                "genre": x.get("primaryGenreName") or "",
                "dur": (x.get("trackTimeMillis") or 0) / 1000,
                "cover": (x.get("artworkUrl100") or "").replace("100x100bb", "640x640bb"),
                "src": "itunes"})
        if any(meta_ok(c, artist, title, target) for c in cands):
            break
    if not any(meta_ok(c, artist, title, target) for c in cands):
        q = urllib.parse.urlencode({"q": f"{artist} {title}".strip(), "limit": 10})
        d = http_json("https://api.deezer.com/search?" + q) or {}
        for x in d.get("data", []):
            al = x.get("album") or {}
            cands.append({
                "track": x.get("title") or "", "artist": (x.get("artist") or {}).get("name") or "",
                "album": al.get("title") or "", "date": "", "genre": "", "dur": x.get("duration") or 0,
                "cover": al.get("cover_xl") or al.get("cover_big") or "",
                "album_id": al.get("id"), "src": "deezer"})
    ok = [c for c in cands if meta_ok(c, artist, title, target)]
    best = None
    for c in ok:
        sc = abs(c["dur"] - target) / target if target else 0
        if COMPIL.search(c.get("album") or ""):
            sc += 0.05  # ưu tiên album gốc hơn đĩa tổng hợp
        if best is None or sc < best[0]:
            best = (sc, c)
    cat = best[1] if best else None
    if cat and cat["src"] == "deezer" and cat.get("album_id") and (not cat.get("date") or not cat.get("genre")):
        al = http_json(f"https://api.deezer.com/album/{cat['album_id']}") or {}
        cat["date"] = al.get("release_date") or cat.get("date") or ""
        gd = (al.get("genres") or {}).get("data") or []
        cat["genre"] = (gd[0].get("name") if gd else "") or al.get("genre") or cat.get("genre") or ""
    _META_CACHE[key] = cat
    return cat


def itunes_cover(artist, title, target=0):
    """Bìa vuông chính chủ 640x640 từ catalog iTunes/Deezer (free, không key)."""
    cat = catalog_meta(artist, title, target)
    if cat and cat.get("cover"):
        return crop_cover(cat["cover"])
    return None


def lyrics_ovh(artist, title):
    """Lời bài hát dự phòng từ lyrics.ovh (free, không key)."""
    if not artist or not title:
        return None
    u = "https://api.lyrics.ovh/v1/" + urllib.parse.quote(artist) + "/" + urllib.parse.quote(title)
    d = http_json(u, tries=2) or {}
    txt = (d.get("lyrics") or "").strip()
    return txt or None


def lrclib(artist, title, target=0):
    """Lời bài hát từ LRCLIB (free, không key); ưu tiên bản khớp thời lượng, tránh live/remix."""
    if not title:
        return None
    q = urllib.parse.urlencode({"track_name": title, "artist_name": artist or ""})
    req = urllib.request.Request(f"https://lrclib.net/api/search?{q}",
                                 headers={"User-Agent": "dlmusic/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.load(r)
    except Exception:
        return None
    best = None
    for x in res:
        if not (x.get("plainLyrics") or x.get("syncedLyrics")):
            continue
        ct, ca = x.get("trackName") or "", x.get("artistName") or ""
        if artist and fuzzy_cov(toks(artist), toks(ca)) < 0.5:
            continue
        if fuzzy_cov(toks(title), toks(ct)) < 0.75:
            continue
        if COVER_BAD.search(ct) and not COVER_BAD.search(title):
            continue
        dur = x.get("duration") or 0
        gap = abs(dur - target) if (target and dur) else 0
        if best is None or gap < best[0]:
            best = (gap, x)
    if not best:
        return None
    x = best[1]
    txt = x.get("plainLyrics") or re.sub(r"^\[.*?\]\s*$", "", x.get("syncedLyrics") or "", flags=re.M)
    return txt.strip() or None


def attach_lyrics(path, text):
    f = mutagen.File(path)
    if not f or not text:
        return False
    if str(path).lower().endswith(".mp3"):
        from mutagen.id3 import USLT
        f.tags.add(USLT(encoding=3, lang="eng", text=text))
    elif str(path).lower().endswith((".m4a", ".mp4", ".aac")):
        f["©lyr"] = [text]
    else:
        f["lyrics"] = [text]
    f.save()
    return True


def tail_silence(log, end):
    """Điểm bắt đầu đoạn lặng kéo dài tới hết file (0 nếu không có)."""
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    if not starts:
        return 0
    stop = ends[-1] if len(ends) == len(starts) else end  # ffmpeg in silence_end ở cuối file
    cut = starts[-1]
    return cut if end - stop <= 1.0 and end - cut >= 1.5 else 0


def trim_point(cut, end, official=0):
    """Điểm cắt thực tế: không bao giờ cắt quá 2% (đã khớp official thì thôi)."""
    if not cut or cut <= 0 or end <= 0:
        return 0
    if official:
        return 0 if end <= official * 1.02 else max(cut, official)
    return cut if cut >= end * 0.98 else 0


def trim_tail(path, official=0):
    """Cắt vài giây im lặng thừa ở cuối (official audio hay kèm) để file khớp bản gốc."""
    end = duration(path)
    p = run(["ffmpeg", "-hide_banner", "-i", str(path),
             "-af", "silencedetect=noise=-50dB:d=1.5", "-f", "null", "-"])
    cut = trim_point(tail_silence(p.stderr, end), end, official)
    if not cut:
        return
    tmp = path.with_name(path.stem + ".cut.opus")
    q = run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(path),
             "-t", str(cut), "-c", "copy", str(tmp)])
    if not q.returncode and tmp.exists():
        tmp.replace(path)


def credits(i):
    """Nghệ sĩ chính thức: metadata artist, thiếu thì lấy tên kênh (bỏ '- Topic' / 'Official')."""
    ch = i.get("channel") or ""
    raw = i.get("artist") or re.sub(r"\s*(?:-\s*topic|official)\s*$", "", ch, flags=re.I)
    seen, artists = set(), []
    for a in str(raw).split(","):
        a = re.sub(r"\s*(?:-\s*topic|official)\s*$", "", a, flags=re.I).strip()
        if a and a.lower() not in seen:
            seen.add(a.lower())
            artists.append(a)
    chan, tit = norm(ch), norm(i.get("track") or i.get("title") or "")
    keep = [a for a in artists if norm(a) and (norm(a) in chan or norm(a) in tit)]
    return ", ".join(keep or artists)


def meta_args(i):
    who = credits(i)
    title = i.get("track") or i.get("title")
    m = [("title", title),
         ("artist", who),
         ("album_artist", who),
         ("album", i.get("album") or title),  # single: lấy tên bài khi nguồn không có album
         ("date", i.get("release_date") or i.get("release_year") or i.get("upload_date")),
         ("genre", i.get("genre") or "Music"),
         ("comment", i.get("webpage_url")),
         ("description", i.get("description")),
         ("encoded_by", "yt-dlp + ffmpeg (dlmusic.py)")]
    out = []
    for k, v in m:
        if v:
            out += ["-metadata", f"{k}={str(v)}"]
    return out


def official_name(i, fallback):
    """Tên y hệt bản chính thức: lấy nguyên văn tiêu đề video (đã có sẵn "Artist - Title"),
    chỉ ghép thêm nghệ sĩ khi tiêu đề không có dấu phân cách."""
    artist = credits(i)
    title = (i.get("track") or i.get("title") or fallback).strip()
    named = " - " in title or (artist and norm(title).startswith(norm(artist)))
    name = title if named else f"{artist} - {title}" if artist else title
    return re.sub(r'[/\\:*?"<>|]+', "_", name).strip()


def is_official(i, artist):
    """Kênh nguồn chính thức: kênh nghệ sĩ (kể cả kênh phụ), kênh '- Topic' trùng tên
    nghệ sĩ, kênh verified/hãng đĩa, hoặc audio auto-generated của nhà phân phối."""
    ch = i.get("channel") or i.get("uploader") or ""
    nch = norm(ch)
    if JUNK.search(ch):
        return False
    if re.search(r"-\s*topic\s*$", ch, re.I) or nch.endswith(" topic"):
        # kênh Topic trùng tên nghệ sĩ = nguồn audio chính thức (kênh phụ)
        return on_artist_page(re.sub(r"\s*-\s*topic\s*$", "", ch, flags=re.I), artist)
    if on_artist_page(ch, artist):
        return True
    if i.get("channel_is_verified") or nch in LABELS:
        return True
    desc = (i.get("description") or "").lower()
    return "provided to youtube by" in desc or "automatically generated by youtube" in desc


def download(url, workdir):
    for attempt in range(4):  # YouTube hay trả 403 tạm thời (m3u8); thử lại là được
        p = run(["yt-dlp", "-f", "ba[acodec=opus]/ba", "--no-playlist", "--no-warnings",
                 "-o", str(workdir / "%(id)s.%(ext)s"), url])
        files = [f for f in workdir.iterdir() if f.is_file()]
        if p.returncode == 0 and files:
            return files[0]
        if attempt < 3:
            time.sleep(2)
    return None


def probe(path):
    p = run(["ffprobe", "-v", "quiet", "-show_streams", "-show_format", "-of", "json", str(path)])
    d = json.loads(p.stdout or "{}")
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), {})
    return a.get("codec_name"), int(float(d.get("format", {}).get("bit_rate") or 0))


def build(src, cover_jpg, i, dest, official=0):
    """Remux sang .opus (copy nếu nguồn đã là opus) + tag đầy đủ + bìa vuông 1:1."""
    codec, rate = probe(src)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn"]
    if codec == "opus" and rate >= 160_000:
        cmd += ["-c:a", "copy"]  # nguồn đã ~165k: giữ nguyên, không mất chất
    else:  # nguồn thấp hơn/AAC: encode opus 165k (định dạng tiết kiệm, trong suốt)
        cmd += ["-c:a", "libopus", "-b:a", BITRATE, "-vbr", "on"]
    cmd += ["-map_metadata", "-1"] + meta_args(i) + ["-f", "ogg", str(dest)]
    p = run(cmd)
    if p.returncode:
        print("    ! ffmpeg: " + p.stderr.strip()[:300])
        return False
    trim_tail(dest, official)
    if cover_jpg:
        attach_cover(dest, cover_jpg)
    return True


def already_done(outdir, artist, title):
    """Đã có file cùng bài trong thư mục đích? (dù tên suffix khác nhau)"""
    want = norm(f"{artist} {title}")
    if not want:
        return False
    d = Path(outdir)
    if not d.exists():
        return False
    for f in d.iterdir():
        if f.suffix.lower() not in (".opus", ".ogg", ".m4a", ".mp3"):
            continue
        st = norm(f.stem)
        aok = norm(artist) and norm(artist) in st
        tok = norm(title) and norm(title) in st
        if aok and tok:
            return True
    return False


def duration(path):
    p = run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)])
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0


def songs_from(path):
    p = Path(path)
    if p.is_file():
        return [(l.strip(), 0, None) for l in p.read_text(encoding="utf-8").splitlines()
                if l.strip() and not l.startswith("#")]
    return [(f.stem, duration(f), f) for f in sorted(p.iterdir()) if f.suffix.lower() in AUDIO_EXT]


def orig_tags(path):
    """Tag của file gốc: album/genre YouTube không trả về cho video thường."""
    try:
        f = mutagen.File(path)
        return {k.lower(): (v[0] if isinstance(v, list) else v) for k, v in (f.tags or {}).items()}
    except Exception:
        return {}


def one(query, outdir, dry=False, log=print, target=0, src=None):
    artist, title = (query.split(" - ", 1) if " - " in query else ("", query))
    artist, title = artist.strip(), title.strip()
    log(f"→ {query}")
    if already_done(outdir, artist, title):
        log(f"  = đã có bản này trong {outdir}")
        return None, None
    cat = catalog_meta(artist, title, target) if artist and title else None
    if not target and cat and cat.get("dur"):
        target = cat["dur"]  # thời lượng chuẩn từ catalog để chấm điểm + cắt đuôi
    entries = search(f"{artist} {title}", 15)
    if artist and title:  # bản audio chuẩn (art track) hay nằm dưới dạng "Artist - Topic Title"
        seen = {e.get("id") for e in entries}
        entries += [e for e in search(f"{artist} - Topic {title}", 10) if e.get("id") not in seen]
    ranked = rank(entries, artist, title, log, target)
    if not ranked:
        log("  ✗ không có kết quả chính thức")
        return None, None
    chosen = fallback = None
    for s, e in ranked[:4]:  # thử tối đa 4 ứng viên: phải là kênh chính thức mới nhận
        url = e.get("url") or (f"https://music.youtube.com/watch?v={e['id']}" if e.get("id") else None)
        if not url:
            continue
        info = get_info(url)
        if not info:
            continue
        if not is_official(info, artist):
            log(f"    bỏ (kênh không chính thức): {info.get('channel')} | {info.get('title')}")
            continue
        gap = abs((info.get("duration") or 0) - target) / target if target else 0
        if on_artist_page(info.get("channel") or info.get("uploader") or "", artist) and gap <= 0.15:
            chosen = (s, url, info)  # kênh của chính nghệ sĩ (đúng thời lượng): thắng kênh tổng hợp
            break
        fallback = fallback or (s, url, info)
    chosen = chosen or fallback
    # SoundCloud: dùng khi YouTube không có bản chính chủ, hoặc bản chọn được là kênh tổng hợp /
    # sai thời lượng (chỉ có music video). Ưu tiên profile của chính nghệ sĩ.
    ych = (chosen[2].get("channel") or chosen[2].get("uploader") or "") if chosen else ""
    need_sc = not chosen or not on_artist_page(ych, artist) or (
        target and abs((chosen[2].get("duration") or 0) - target) / target > 0.15)
    if need_sc:
        log("  ↪ thử SoundCloud")
        chosen = sc_one(sc_search(f"{artist} {title}"), artist, title, target, log) or chosen
    if not chosen:
        log("  ✗ không có kênh chính thức")
        return None, None
    s, url, info = chosen
    if artist and not info.get("artist"):
        info["artist"] = artist  # kênh hãng đĩa: thiếu artist -> lấy từ truy vấn, không lấy tên kênh
    old = orig_tags(src) if src else {}
    for k in ("artist", "album", "genre"):
        if old.get(k):
            info[k] = old[k]  # tag gốc là chuẩn đối chiếu; YouTube thiếu album/genre với video thường
    who, what = artist or credits(info), title or info.get("track") or info.get("title") or ""
    if not cat:
        cat = catalog_meta(who, what, target or info.get("duration") or 0)
    if cat:  # catalog thắng tag YouTube/junk: album gốc, ngày phát hành, genre
        for ck, ik in (("track", "track"), ("album", "album"), ("date", "release_date"), ("genre", "genre")):
            if cat.get(ck):
                info[ik] = cat[ck]
    official = (cat or {}).get("dur") or target or info.get("duration") or 0
    # tên file: đúng "Artist - Title" theo truy vấn (tiêu đề video kiểu "Mac DeMarco // ..." vẫn sạch)
    name = re.sub(r'[/\\:*?"<>|]+', "_", f"{artist} - {title}" if artist and title else official_name(info, query)).strip() + ".opus"
    log(f"  ✓ [{s}] {info.get('channel') or info.get('uploader') or '?'} | {info.get('track') or info.get('title')} | {info.get('duration')}s")
    if dry:
        log(f"  → {name}")
        return None, url
    dest = Path(outdir) / name
    if dest.exists():
        log(f"  = đã có: {dest.name}")
        return dest, url
    with tempfile.TemporaryDirectory() as td:
        src = download(url, Path(td))
        if not src:
            log("  ✗ tải audio thất bại")
            return None, url
        jpg = itunes_cover(who, what, official)
        if not jpg:  # không có bìa vuông chính chủ: cắt vuông từ thumbnail YouTube
            thumbs = sorted((info.get("thumbnails") or []),
                            key=lambda t: (t.get("width") or 0), reverse=True)
            if thumbs:
                jpg = crop_cover(thumbs[0]["url"])
        if not build(src, jpg, info, dest, official):
            return None, url
        lyr = lrclib(who, what, official) or lyrics_ovh(who, what)
        if lyr:
            attach_lyrics(dest, lyr)
        else:
            log("    (không tìm thấy lời)")
    size = dest.stat().st_size / 1e6
    log(f"  ★ {dest.name}  ({size:.1f} MB)")
    return dest, url


def selftest():
    E = lambda **k: {"view_count": 100000, "duration": 200, **k}
    good = E(title="Men I Trust - Show Me How", channel="Men I Trust", channel_is_verified=True)
    topic_ok = E(title="Show Me How", channel="Men I Trust - Topic")
    reup = E(title="Show Me How", channel="Chill Music - Topic")
    ly = E(title="men i trust - show me how (slowed + reverb)", channel="slerb", channel_is_verified=True)
    inst = E(title="Show Me How (Instrumental)", channel="Karaoke Hits")
    wrong = E(title="Some Other Song", channel="Men I Trust", channel_is_verified=True)
    bad_dur = E(title="Show Me How", channel="Men I Trust", duration=7200)
    typo = E(title="Táo - Blue Tequile //Official Audio", channel="Táo", channel_is_verified=True)
    live = E(title="Men I Trust - Show Me How (live at O2)", channel="Men I Trust", channel_is_verified=True)
    logs = []
    assert score(good, "Men I Trust", "Show Me How") > 100, "kênh chính chủ phải điểm cao"
    assert score(topic_ok, "Men I Trust", "Show Me How") is not None, "Topic đúng nghệ sĩ = chính thức"
    assert score(reup, "Men I Trust", "Show Me How") is None, "Topic của người khác phải loại"
    assert score(ly, "Men I Trust", "Show Me How") is None, "slowed/reverb phải loại"
    assert score(inst, "Men I Trust", "Show Me How") is None, "instrumental phải loại"
    assert score(wrong, "Men I Trust", "Show Me How") is None, "sai bài phải loại"
    assert score(bad_dur, "Men I Trust", "Show Me How") is None, "1 tiếng mix phải loại"
    assert score(live, "Men I Trust", "Show Me How") is None, "bản live phải loại"
    assert score(typo, "Táo", "Blue Tequila") is not None, "lỗi chính tả nhẹ (Tequile) vẫn phải khớp"
    assert score(E(title="Đen & friends - Mashup rungoustic", channel="Đen Vâu Official",
                   channel_is_verified=True), "", "rungoustic") is not None, "query 1 từ vẫn tìm được"
    assert score(E(title="proderics - strangers (alt version)", channel="proderics",
                   channel_is_verified=True), "proderics & melodybloom", "strangers") is None, "bản alt version phải loại"
    assert score(E(title="Đen - Mười Năm ft. Ngọc Linh (M/V) (Lộn Xộn 3)", channel="Đen Vâu Official",
                   channel_is_verified=True), "", "Mười Năm (feat. Ngọc Linh)") is not None, "'Lộn Xộn 3' là tên album gốc"
    assert score(E(title="Men I Trust - Show Me How (live at O2)", channel="Men I Trust",
                   channel_is_verified=True), "Men I Trust", "Show Me How (live)") is not None, "từ khoá nằm trong tên bài thì không loại"
    art = E(title="Show Me How", channel="Men I Trust", channel_is_verified=True, duration=222, view_count=5000)
    mv = E(title="Men I Trust - Show Me How (Official Video)", channel="Men I Trust",
           channel_is_verified=True, duration=222, view_count=9_000_000)
    assert pick([mv, art], "Men I Trust", "Show Me How", target=222)[1] is art, \
        "bản audio gốc (tiêu đề trơn) phải thắng MV/lyric video dù ít view hơn"
    assert score(E(title="Cứ Chill Thôi", channel="Chillies", channel_is_verified=True, duration=270),
                 "Chillies", "Cứ Chill Thôi") > score(
        E(title="Cứ Chill Thôi - Chillies (Official Music Video)", channel="Chillies",
          channel_is_verified=True, duration=270, view_count=9_000_000), "Chillies", "Cứ Chill Thôi"), \
        "art track verified thắng MV"
    assert VIDEO.search("Artist - Song (Official Video)") and VIDEO.search("Song (M/V)") and not VIDEO.search("Video Games")
    best = pick([ly, reup, wrong, good], "Men I Trust", "Show Me How", log=logs.append)
    assert best and best[1] is good, "phải chọn đúng bản chính chủ"
    vid = E(title="Men I Trust - Show Me How (Official Video)", channel="Men I Trust",
            channel_is_verified=True, duration=262)
    album = E(title="Men I Trust - Show Me How (Official Audio)", channel="Men I Trust",
              channel_is_verified=True, duration=202)
    assert pick([vid, album], "Men I Trust", "Show Me How", target=200)[1] is album, "ưu tiên bản khớp thời lượng gốc"
    assert pick([E(title="Đen - Mười Năm ft. Ngọc Linh (M/V) (Lộn Xộn 3)", channel="Đen Vâu Official",
                   channel_is_verified=True, duration=247),
                 E(title="Mười Năm (Lộn Xộn 3) (feat. Ngọc Linh)", channel="Đen Vâu Official",
                   channel_is_verified=True, duration=258)],
                "", "Mười Năm (feat. Ngọc Linh)", target=257.6)[1]["duration"] == 258, \
        "cùng kênh chính chủ: bản audio khớp thời lượng thắng MV nhiều view"
    assert is_official({"channel": "Men I Trust", "channel_is_verified": True}, "Men I Trust")
    assert is_official({"channel": "Mitski - Topic", "artist": "Mitski"}, "Mitski"), "Topic đúng nghệ sĩ là kênh phụ chính thức"
    assert is_official({"channel": "Men I Trust - Topic", "artist": "Men I Trust"}, "men i trust"), "Topic đúng nghệ sĩ"
    assert not is_official({"channel": "Mitski - Topic", "artist": "Mitski"}, "Men I Trust"), "Topic người khác phải loại"
    assert is_official({"channel": "Some Label", "channel_is_verified": True}, "Men I Trust"), "kênh hãng verified"
    assert is_official({"channel": "Vevo Channel", "description": "Provided to YouTube by Label\n..."}, "Men I Trust"), "audio phân phối chính thức"
    assert not is_official({"channel": "Some Reuploads", "artist": "Other"}, "Men I Trust")
    assert is_official({"channel": "Chillies - Topic"}, "Chillies, Suni Hạ Linh, Rhymastic"), "Topic khớp 1 trong các nghệ sĩ"
    sc_ok = E(title="Shut up My Moms Calling", uploader="Hotel Ugly", duration=165, view_count=25_000_000)
    sc_fake = E(title="Shut up My Moms Calling", uploader="randomguy", duration=165, view_count=9_999_999)
    sc_dead = E(title="Shut up My Moms Calling", uploader="Hotel Ugly", duration=165, view_count=5, like_count=0)
    sc_slow = E(title="Shut up My Moms Calling (slowed)", uploader="Hotel Ugly", duration=190)
    picked = sc_rank([sc_fake, sc_dead, sc_slow, sc_ok], "Hotel Ugly", "Shut up My Moms Calling", 165, log=logs.append)
    assert picked and picked[0][1] is sc_ok, "SoundCloud: bỏ fake/ít nghe/slowed, chọn kênh nghệ sĩ nổi nhất"
    assert sc_rank([sc_ok], "", "Shut up My Moms Calling", 0, log=logs.append) == [] and sc_one(
        [sc_ok], "", "Shut up My Moms Calling", 0, log=logs.append) is None, "không có tên nghệ sĩ thì không dùng SoundCloud"
    assert on_artist_page("proderics", "proderics & melodybloom"), "khớp 1 trong các nghệ sĩ của bài"
    assert on_artist_page("Hotel Ugly", "Hotel Ugly") and not on_artist_page("randomguy", "Hotel Ugly")
    assert norm("Đen") == "den" and norm("Đưa Em Về Nhà") == "dua em ve nha", "Đ/đ phải về d để khớp lrclib/iTunes"
    assert official_name({"artist": "Men I Trust", "track": "Show Me How"}, "x") == "Men I Trust - Show Me How"
    assert official_name({"title": "Arctic Monkeys - 505", "channel": "Pizza Music"}, "x") == "Arctic Monkeys - 505", "tên lấy nguyên văn, không ghép kênh"
    assert official_name({"title": "Đen - Mười Năm ft. Ngọc Linh (M/V) (Lộn Xộn 3)",
                          "channel": "Đen Vâu Official"}, "x") == "Đen - Mười Năm ft. Ngọc Linh (M_V) (Lộn Xộn 3)"
    assert official_name({"artist": "Đen, Ngọc Linh, Ngọc Linh",
                          "track": "Mười Năm (Lộn Xộn 3) (feat. Ngọc Linh)", "channel": "Đen Vâu Official"},
                         "x") == "Đen, Ngọc Linh - Mười Năm (Lộn Xộn 3) (feat. Ngọc Linh)", "tên phải y hệt bản gốc"
    assert score(E(title="Bôa - Duvet (Official Lyric Video)", channel="Bôa",
                   channel_is_verified=True, duration=204), "bôa", "Duvet", 203.6) is not None, \
        "lyric video của chính nghệ sĩ = bản thu gốc"
    assert score(E(title="Bôa - Duvet (Lyrics)", channel="Taj Tracks", duration=204),
                 "bôa", "Duvet", 203.6) is None, "lyric video kênh khác phải loại"
    ma = meta_args({"title": "X", "artist": "A"})
    assert "album=X" in ma and "genre=Music" in ma, "thiếu album/genre phải có fallback"
    assert tail_silence("silence_start: 198.33\nsilence_end: 202.60", 202.62) == 198.33, "lặng cuối file phải cắt"
    assert tail_silence("silence_start: 40.0\nsilence_end: 43.0", 200) == 0, "lặng giữa bài không cắt"
    assert trim_point(317.5, 317.5, 327) == 0, "đã trong 2% official thì không cắt"
    assert trim_point(240.0, 250.0, 240) == 240.0, "MV dài hơn official: cắt về đúng official"
    assert trim_point(101.0, 105.0, 0) == 0, "không official: không cắt quá 2%"
    assert meta_ok({"track": "Show Me How", "artist": "Men I Trust", "dur": 213}, "Men I Trust", "Show Me How", 213)
    assert not meta_ok({"track": "Show Me How (Live)", "artist": "Men I Trust", "dur": 213}, "Men I Trust", "Show Me How", 213), "loại bản live"
    assert not meta_ok({"track": "Other", "artist": "Men I Trust", "dur": 213}, "Men I Trust", "Show Me How", 213), "loại sai bài"
    print("selftest OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", nargs="?", default=".", help="thư mục nhạc hoặc file txt")
    ap.add_argument("-o", "--out", default="hq", help="thư mục đích (mặc định hq)")
    ap.add_argument("-n", "--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    for exe in ("yt-dlp", "ffmpeg", "ffprobe"):
        if not shutil.which(exe):
            sys.exit(f"thiếu {exe}: sudo apt install ffmpeg && pip install yt-dlp")
    songs = songs_from(a.source)
    if a.limit:
        songs = songs[:a.limit]
    outdir = Path(a.source).parent / a.out if Path(a.source).is_file() else Path(a.source) / a.out
    outdir.mkdir(parents=True, exist_ok=True)
    print(f"{len(songs)} bài → {outdir}")
    failed, log = [], outdir.parent / "dl_log.txt"
    ok = 0
    with open(log, "w", encoding="utf-8") as lg:
        for q, tdur, sfile in songs:
            dest, url = one(q, outdir, a.dry_run, log=lambda m, lg=lg: (print(m), lg.write(m + "\n")), target=tdur, src=sfile)
            if a.dry_run or dest:
                ok += 1
            else:
                failed.append(q)
                lg.write(f"FAILED\t{q}\n")
        if failed:
            Path(outdir.parent / "failed.txt").write_text("\n".join(failed) + "\n", encoding="utf-8")
    print(f"xong: {ok}/{len(songs)}  | log: {log}")
    if failed:
        print("bài fail: " + ", ".join(failed))


if __name__ == "__main__":
    main()

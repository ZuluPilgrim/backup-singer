#!/usr/bin/env python3
"""Backup Singer: a PiKaraoke sidecar with a small web portal.

Worker: watches PiKaraoke's songs folder and adds a "(Guide Vocal)" copy of each
song, with the vocals turned down to sit TARGET_DB under the music. A model
separates the vocal (by default the Mel-Band RoFormer karaoke model, which takes
the LEAD vocal only and leaves backing vocals alone); it is measured and only
turned down as far as needed.

Portal: change the settings live (no restart), see every song's status, reprocess
or remove guide copies, and tell PiKaraoke to rescan its library. Login uses the
same admin password as PiKaraoke.
"""
import collections
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, abort, flash, redirect, render_template, request, send_file, session, url_for
from jinja2 import DictLoader

# ── Fixed configuration (environment) ─────────────────────────────────────────
SONGS = Path(os.environ.get("SONGS_DIR", "/songs"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
WORK = Path(os.environ.get("WORK_DIR", "/work"))
STATE_FILE = STATE_DIR / "state.json"
SETTINGS_FILE = STATE_DIR / "settings.json"
SECRET_FILE = STATE_DIR / "secret.key"
SONG_SETTINGS_FILE = STATE_DIR / "song_settings.json"  # per-song settings saved from the Tune pop-up
ONDEMAND_FILE = STATE_DIR / "ondemand.json"            # on-demand queue (survives restarts)
PREVIEWS_FILE = STATE_DIR / "previews.json"
PREVIEW_DIR = STATE_DIR / "previews"
PREVIEW_SECONDS = int(os.environ.get("PREVIEW_SECONDS", "45"))
STEMS_DIR = Path(os.environ.get("STEMS_DIR", "/cache/stems"))  # stored vocal tracks, so re-tunes only remix
QUICK_RATE = 0.15  # processing seconds per second of song when a stored vocal track is reused (remix only)
TUNE_KEYS = ("target_db", "min_cut_db", "max_cut_db", "model")
SUFFIX = os.environ.get("SUFFIX", " (Guide Vocal)")
MODEL_DIR = Path(os.environ.get("MODEL_DIR", "/cache/models"))
ROFORMER_OVERLAP = int(os.environ.get("ROFORMER_OVERLAP", "2"))  # 2 = fastest; 4 = model default, ~1.7x slower
MODELS = {
    "lead": {"file": "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt", "short": "lead only",
             "label": "Lead vocal only: Mel-Band RoFormer karaoke. Keeps backing vocals. Slower."},
    "all": {"file": "htdemucs.yaml", "short": "all vocals",
            "label": "All vocals: Demucs. Lead and backing turned down together. Faster."},
}
POLL = int(os.environ.get("POLL_SECONDS", "60"))
SETTLE = int(os.environ.get("SETTLE_SECONDS", "120"))  # ignore files changed in the last N s (still downloading)
ADMIN_PW = os.environ.get("ADMIN_PW", "")
PIKARAOKE_URL = os.environ.get("PIKARAOKE_URL", "http://pikaraoke:5555").rstrip("/")
# Where PiKaraoke itself sees the songs folder (its -d path inside its container).
PIKARAOKE_SONGS_PATH = os.environ.get("PIKARAOKE_SONGS_PATH", "/app/pikaraoke-songs").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
EXTS = {".mp4", ".webm", ".mkv"}


def env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def env_bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# Starting values from compose.yaml. Once settings.json exists (after the first
# save in the portal), it wins; "Reset to compose defaults" goes back to these.
DEFAULTS = {
    "target_db": env_float("TARGET_DB", 10),
    "min_cut_db": env_float("MIN_CUT_DB", 2),
    "max_cut_db": env_float("MAX_CUT_DB", 40),
    "skip_tags": os.environ.get("SKIP_TAGS", "Karaoke,Instrumental,(Normal)"),
    "model": os.environ.get("VOCAL_MODEL", "lead") if os.environ.get("VOCAL_MODEL", "lead") in ("lead", "all") else "lead",
    "auto_sync": env_bool("AUTO_SYNC", True),
    "paused": False,
}

# ── Shared state ──────────────────────────────────────────────────────────────
lock = threading.RLock()
wake = threading.Event()
LOG = collections.deque(maxlen=200)
current = {"song": None, "since": None, "proc": None, "kind": None, "length": None, "model": None}


def log(msg):
    line = time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg
    print(line, flush=True)
    LOG.appendleft(line)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except json.JSONDecodeError:
        log(f"WARNING: {path} is unreadable, starting fresh")
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


state = read_json(STATE_FILE, {})
settings = {**DEFAULTS, **read_json(SETTINGS_FILE, {})}


def set_state(key, **entry):
    with lock:
        state[key] = entry
        write_json(STATE_FILE, state)


def drop_state(keys):
    with lock:
        for k in keys:
            state.pop(k, None)
        write_json(STATE_FILE, state)


def get_settings():
    with lock:
        return dict(settings)


song_settings = read_json(SONG_SETTINGS_FILE, {})
ondemand = read_json(ONDEMAND_FILE, [])
previews = read_json(PREVIEWS_FILE, {})


def cfg_for(name, base=None):
    """Global settings with this song's own Tune settings (if any) on top."""
    base = dict(base or get_settings())
    with lock:
        own = dict(song_settings.get(name, {}))
    base.update({k: v for k, v in own.items() if k in TUNE_KEYS})
    return base


def parse_tune(form):
    """Validate target/cut/model fields from a form. Raises ValueError."""
    try:
        out = {
            "target_db": min(max(float(form["target_db"]), 0), 40),
            "min_cut_db": min(max(float(form["min_cut_db"]), 0), 20),
            "max_cut_db": min(max(float(form["max_cut_db"]), 1), 60),
        }
    except (KeyError, ValueError):
        raise ValueError("couldn't read those numbers")
    out["model"] = form.get("model") if form.get("model") in MODELS else "lead"
    return out


def enqueue(name, kind, job_settings=None):
    """Add an on-demand job ("full" or "preview"). Replaces the same request if it's already queued."""
    with lock:
        ondemand[:] = [j for j in ondemand if not (j["name"] == name and j["kind"] == kind)]
        ondemand.append({"id": secrets.token_hex(4), "name": name, "kind": kind, "settings": job_settings,
                         "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        write_json(ONDEMAND_FILE, ondemand)
    wake.set()


def drop_jobs(pred):
    with lock:
        before = len(ondemand)
        ondemand[:] = [j for j in ondemand if not pred(j)]
        write_json(ONDEMAND_FILE, ondemand)
        return before - len(ondemand)


def queued_jobs():
    with lock:
        return [dict(j) for j in ondemand]


def preview_token(name):
    return hashlib.sha256(("preview:" + name).encode()).hexdigest()[:20]


def set_preview(name, **entry):
    with lock:
        previews[name] = entry
        write_json(PREVIEWS_FILE, previews)


def stem_path(src, model):
    """Where the separated vocal track for this song (this exact file) and model is stored."""
    mt = int(src.stat().st_mtime)
    return STEMS_DIR / f"{hashlib.sha256(f'{src.name}|{mt}'.encode()).hexdigest()[:20]}-{model}.flac"


def has_stem(src, model):
    try:
        return stem_path(src, model).is_file()
    except FileNotFoundError:
        return False


def stems_usage():
    files = list(STEMS_DIR.glob("*.flac")) if STEMS_DIR.is_dir() else []
    return len(files), sum(f.stat().st_size for f in files)


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


# ── Song helpers ──────────────────────────────────────────────────────────────
def skip_regex(tags_str):
    tags = [t.strip() for t in tags_str.split(",") if t.strip()]
    if not tags:
        return None
    return re.compile("|".join(rf"(?<!\w){re.escape(t)}(?!\w)" for t in tags), re.IGNORECASE)


def title_of(path):
    # PiKaraoke names downloads "Title---<youtube id>.mp4"
    return path.stem.rsplit("---", 1)[0]


def is_guide(path):
    return SUFFIX in path.stem


def guide_path(src):
    return src.with_name(f"{title_of(src)}{SUFFIX}.mp4")


def media_files():
    if not SONGS.is_dir():
        return []
    return [f for f in SONGS.iterdir()
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in EXTS]


def song_files():
    """Original songs (not guide copies), oldest first."""
    return sorted((f for f in media_files() if not is_guide(f)), key=lambda f: f.stat().st_mtime)


def kept_guides():
    """Guide copies whose original was deliberately deleted in the portal (not orphans), and that still exist."""
    prune_state()
    with lock:
        return {e.get("guide") for e in state.values()
                if e.get("status") == "original_deleted" and e.get("guide")}


def prune_state():
    """Keep "guide only" records honest:
    - forget them if the guide copy has since been deleted (by hand or in PiKaraoke)
    - if the original has been downloaded again, the song is back to normal ("done")."""
    with lock:
        guide_only = {k: dict(e) for k, e in state.items() if e.get("status") == "original_deleted"}
    stale = [k for k, e in guide_only.items() if not (e.get("guide") and (SONGS / e["guide"]).exists())]
    back = [k for k in guide_only if k not in stale and (SONGS / k).is_file()]
    if stale:
        drop_state(stale)
        log(f"Forgot {len(stale)} guide-only record(s) whose guide copy no longer exists")
    for k in back:
        set_state(k, status="done", reason="original downloaded again; guide copy kept (use Tune… to re-tune)",
                  at=time.strftime("%Y-%m-%d %H:%M"))
        log(f"Original is back for {k}: it can be tuned again")


def orphan_guides():
    """Guide copies whose original song is gone (and wasn't deleted on purpose)."""
    titles = {title_of(f) for f in song_files()}
    kept = kept_guides()
    return [g for g in media_files()
            if is_guide(g) and g.name not in kept and g.stem.replace(SUFFIX, "") not in titles]


def deletable_originals():
    """Originals that have a finished guide copy (safe to delete if you only want the guide versions)."""
    with lock:
        st = dict(state)
        busy = current["song"]
    return [f for f in song_files()
            if f.name != busy and st.get(f.name, {}).get("status") == "done" and guide_path(f).exists()]


# ── Time estimates ────────────────────────────────────────────────────────────
DEFAULT_RATE = {"lead": 7.5, "all": 2.0}  # processing seconds per second of song, until we've measured this host
_durations = {}


def duration_of(path):
    """Song length in seconds (cached per file and mtime)."""
    try:
        mt = path.stat().st_mtime
    except FileNotFoundError:
        return 0.0
    hit = _durations.get(path.name)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        d = float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                       "-of", "default=nw=1:nk=1", str(path)]).stdout.strip())
    except Exception:
        d = 0.0
    _durations[path.name] = (mt, d)
    return d


def processing_rate(model):
    """(seconds of processing per second of song, number of songs measured) for this host and model."""
    with lock:
        entries = [e for e in state.values()
                   if e.get("model") == model and e.get("duration") and e.get("seconds")
                   and e.get("status") in ("done", "skipped")
                   and not e.get("quick")
                   and not e.get("reason", "").startswith("stopped in portal")]
    entries = sorted(entries, key=lambda e: e.get("at", ""))[-15:]  # recent songs reflect the current setup best
    secs = sum(e["seconds"] for e in entries)
    dur = sum(e["duration"] for e in entries)
    return (secs / dur, len(entries)) if dur > 0 else (DEFAULT_RATE.get(model, 2.5), 0)


def fmt_span(seconds):
    m = int(round(seconds / 60))
    if m < 1:
        return "under a minute"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def estimate(rows):
    """Time left for the current job, on-demand jobs and pending backlog songs, or None if there's nothing to do."""
    cfg = get_settings()
    rx = skip_regex(cfg["skip_tags"])
    with lock:
        cur = dict(current)
        st = dict(state)
    jobs = queued_jobs()
    rate0, measured = processing_rate(cfg["model"])

    def cost(name, length, model=None):
        model = model or cfg_for(name, cfg)["model"]
        if has_stem(SONGS / name, model):
            return length * QUICK_RATE + 15  # stored vocal track: remix only
        rate, _ = processing_rate(model)
        return length * rate + 20  # + ffmpeg/model overhead per song

    left, count, current_left = 0.0, 0, None
    if cur["song"]:
        elapsed = time.time() - (cur["since"] or time.time())
        current_left = max(cost(cur["song"], cur["length"] or duration_of(SONGS / cur["song"]), cur.get("model")) - elapsed, 15)
        left += current_left
        count += 1
    for j in jobs:
        if j["name"] == cur["song"] and j["kind"] == cur["kind"]:
            continue  # that's the one running now
        left += cost(j["name"], PREVIEW_SECONDS if j["kind"] == "preview" else duration_of(SONGS / j["name"]),
                     (j.get("settings") or {}).get("model"))
        count += 1
    if not cfg["paused"]:
        for r in rows:
            if r["status"] != "pending" or r["name"] == cur["song"]:
                continue
            if rx and rx.search(r["title"]) and not st.get(r["name"], {}).get("force"):
                continue  # will be skipped by tag in a moment
            left += cost(r["name"], duration_of(SONGS / r["name"]))
            count += 1
    if not count:
        return None

    def clock(seconds_from_now):
        t = time.localtime(time.time() + seconds_from_now)
        same_day = time.strftime("%Y%m%d", t) == time.strftime("%Y%m%d")
        return time.strftime("%H:%M", t) if same_day else f"{time.strftime('%a', t)} {t.tm_mday} {time.strftime('%b %H:%M', t)}"

    return {
        "songs": count,
        "left": fmt_span(left),
        "finish": clock(left),
        "current_finish": clock(current_left) if current_left is not None else None,
        "current_left": fmt_span(current_left) if current_left is not None else None,
        "basis": (f"Estimate based on {measured} song{'s' if measured != 1 else ''} processed on this machine"
                  if measured else "Rough estimate: it gets more accurate once the first song finishes on this machine"),
    }


# ── Processing ────────────────────────────────────────────────────────────────
class Cancelled(Exception):
    """The current song was stopped from the portal."""


CANCEL = threading.Event()
REQUEUE = threading.Event()  # set by "Stop all": the stopped song goes back to pending


def run(cmd, track=False):
    """Run a command. With track=True it's the current song's job, so the portal can stop it."""
    if track and CANCEL.is_set():
        raise Cancelled()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if track:
        with lock:
            current["proc"] = proc
    try:
        out, err = proc.communicate()
    finally:
        if track:
            with lock:
                current["proc"] = None
    if track and CANCEL.is_set():
        raise Cancelled()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def loudness(path):
    """Integrated loudness in LUFS, or -inf for silence."""
    err = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
               "-af", "loudnorm=print_format=json", "-f", "null", "-"]).stderr
    return float(json.loads(err[err.rindex("{"): err.rindex("}") + 1])["input_i"])



def stop_current_job():
    """Stop whatever the worker is running for the current song."""
    CANCEL.set()
    with lock:
        proc = current.get("proc")
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def separate_vocals(wav, out_dir, model_key):
    """Write the vocal stem of wav to out_dir/vocal.wav using the chosen model.

    "lead": Mel-Band RoFormer karaoke model, which takes out the LEAD vocal only;
            backing vocals stay with the music.
    "all":  Demucs, which takes out ALL vocals (lead and backing).

    Runs in a child process, so "Stop current song" in the portal can end it at once.
    """
    run([sys.executable, os.path.abspath(__file__), "--separate", str(wav), str(out_dir), MODELS[model_key]["file"]],
        track=True)
    out = Path(out_dir) / "vocal.wav"
    if not out.exists():
        raise RuntimeError(f"separator didn't produce a vocal stem in {out_dir}")
    return out


def separate_child(wav, out_dir, model_file):
    """Entry point of the child process started by separate_vocals()."""
    import logging
    from audio_separator.separator import Separator

    sep = Separator(
        log_level=logging.WARNING,
        model_file_dir=str(MODEL_DIR),
        output_dir=str(out_dir),
        output_single_stem="Vocals",
        normalization_threshold=1.0,  # don't rescale the stem; it's subtracted from the original
        mdxc_params={"segment_size": 256, "override_model_segment_size": False,
                     "batch_size": 1, "overlap": ROFORMER_OVERLAP, "pitch_shift": 0},
    )
    sep.load_model(model_filename=model_file)
    sep.separate(str(wav), custom_output_names={"Vocals": "vocal"})


def process(src, cfg, clip=None, preview_to=None):
    """Make the guide copy of src. With clip=(start, seconds) and preview_to=(orig_path, guide_path),
    make a short audio-only preview instead, and don't touch the song's guide copy.

    The separated vocal track of each full run is stored (FLAC, per song and model). If it's there,
    re-tunes and previews skip the slow separation and only remix. Returns (status, reason, quick)."""
    WORK.mkdir(parents=True, exist_ok=True)
    stored = stem_path(src, cfg["model"])
    quick = stored.is_file()
    with tempfile.TemporaryDirectory(dir=WORK) as tmpdir:
        tmp = Path(tmpdir)
        full = tmp / "full.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100", str(full)], track=True)

        def trim(src_wav, out_wav):  # exact sample positions: both inputs are PCM WAV
            run(["ffmpeg", "-y", "-hide_banner", "-ss", f"{clip[0]:.3f}", "-t", f"{clip[1]:.3f}", "-i", str(src_wav),
                 "-c:a", "pcm_s16le", str(out_wav)], track=True)
            return out_wav

        if quick:
            vocal = tmp / "vocal_full.wav"
            run(["ffmpeg", "-y", "-hide_banner", "-i", str(stored), "-ac", "2", "-ar", "44100", str(vocal)], track=True)
            wav = full
            if clip:
                wav, vocal = trim(full, tmp / "input.wav"), trim(vocal, tmp / "vocal_clip.wav")
        elif clip:
            wav = trim(full, tmp / "input.wav")
            vocal = separate_vocals(wav, tmp, cfg["model"])  # just the clip; not stored
        else:
            wav = full
            sep_dir = tmp / "sep"
            sep_dir.mkdir()
            vocal = separate_vocals(wav, sep_dir, cfg["model"])
            STEMS_DIR.mkdir(parents=True, exist_ok=True)
            part = stored.with_name(stored.name + ".part.flac")
            run(["ffmpeg", "-y", "-hide_banner", "-i", str(vocal), "-c:a", "flac", str(part)], track=True)
            os.replace(part, stored)

        # Music = original minus the vocal stem. Keeps the music bit-identical
        # to the original rather than using the model's re-synthesised version.
        rest = tmp / "rest.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-i", str(wav), "-i", str(vocal), "-filter_complex",
             "[0:a][1:a]amerge=inputs=2,pan=stereo|c0=c0-c2|c1=c1-c3[a]", "-map", "[a]", str(rest)], track=True)

        v, m = loudness(vocal), loudness(rest)
        what = "lead vocal" if cfg["model"] == "lead" else "vocals"
        if v < -60:
            if not preview_to:
                return "skipped", f"no {what} found", quick
            gain = 0.0
        else:
            gain = (m - cfg["target_db"]) - v
        if not preview_to and gain > -cfg["min_cut_db"]:
            return "skipped", f"{what} already {m - v:.1f} dB under the music", quick
        gain = max(min(gain, 0.0), -cfg["max_cut_db"])
        k = 1 - 10 ** (gain / 20)  # fraction of the vocal stem to take away

        def mix(a, b):  # original audio input a, vocal stem input b
            return f"[{a}:a][{b}:a]amerge=inputs=2,pan=stereo|c0=c0-{k:.5f}*c2|c1=c1-{k:.5f}*c3,alimiter=limit=0.95[a]"
        summary = (f"{what} turned down {-gain:.1f} dB (target {cfg['target_db']:g} dB, {MODELS[cfg['model']]['short']})"
                   + (" · stored vocal track" if quick else ""))

        if preview_to:
            orig_out, guide_out = preview_to
            PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            run(["ffmpeg", "-y", "-hide_banner", "-i", str(wav), "-c:a", "aac", "-b:a", "160k", str(orig_out)], track=True)
            run(["ffmpeg", "-y", "-hide_banner", "-i", str(wav), "-i", str(vocal),
                 "-filter_complex", mix(0, 1), "-map", "[a]", "-c:a", "aac", "-b:a", "160k", str(guide_out)], track=True)
            return "done", summary, quick

        mixed = tmp / "out.mp4"
        run([
            "ffmpeg", "-y", "-hide_banner",
            "-i", str(src), "-i", str(wav), "-i", str(vocal),
            "-filter_complex", mix(1, 2),
            "-map", "0:v:0?", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(mixed),
        ], track=True)

        # Swap in the new copy in one step: any existing guide copy stays playable until now.
        dest = guide_path(src)
        part = dest.with_name("." + dest.name + ".part")  # hidden, so PiKaraoke ignores it until done
        shutil.copyfile(mixed, part)
        os.replace(part, dest)
        return "done", summary, quick


def sync_pikaraoke():
    """Log in to PiKaraoke as admin and trigger a library scan. Returns (ok, message)."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        if ADMIN_PW:
            data = urllib.parse.urlencode({"admin_password": ADMIN_PW, "next": "/"}).encode()
            opener.open(PIKARAOKE_URL + "/auth", data, timeout=15).read()
        req = urllib.request.Request(PIKARAOKE_URL + "/sync_library", data=b"", method="POST")
        status = json.loads(opener.open(req, timeout=15).read() or b"{}").get("status", "?")
        return True, f"PiKaraoke library sync: {status.replace('_', ' ')}"
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return False, "PiKaraoke refused the sync: check the admin password (ADMIN_PW)"
        return False, f"PiKaraoke sync failed: HTTP {e.code}"
    except Exception as e:
        return False, f"PiKaraoke sync failed: {e}"


def pikaraoke_opener():
    """An HTTP opener logged in to PiKaraoke as admin."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    if ADMIN_PW:
        data = urllib.parse.urlencode({"admin_password": ADMIN_PW, "next": "/"}).encode()
        opener.open(PIKARAOKE_URL + "/auth", data, timeout=15).read()
    return opener


def delete_songs(files, small_fallback=5):
    """Delete song files THROUGH PiKaraoke's own admin delete, one at a time.

    PiKaraoke then drops each song from its list and database straight away. Deleting
    files behind its back makes its next scan see them all vanish at once, and if that's
    more than half the library its safety check refuses to update anything.

    Returns (deleted, kept, note). `kept` are files PiKaraoke wouldn't delete (queued or
    playing). If PiKaraoke can't be reached, up to `small_fallback` files are deleted
    directly (a rescan copes with that); larger batches are left alone."""
    files = [f for f in files if f.exists()]
    deleted, kept, note = [], [], ""
    if not files:
        return deleted, kept, note
    try:
        opener = pikaraoke_opener()
        for f in files:
            query = urllib.parse.urlencode({"song": f"{PIKARAOKE_SONGS_PATH}/{f.name}", "referrer": "/"})
            req = urllib.request.Request(f"{PIKARAOKE_URL}/files/delete?{query}", data=b"", method="POST")
            opener.open(req, timeout=30).read()
            (kept if f.exists() else deleted).append(f)
        if kept:
            note = f"PiKaraoke kept {len(kept)} file(s) because they're queued or playing."
    except Exception as e:
        rest = [f for f in files if f not in deleted and f not in kept]
        if len(rest) <= small_fallback:
            for f in rest:
                f.unlink(missing_ok=True)
                deleted.append(f)
            note = f"PiKaraoke couldn't be reached ({e}), so {len(rest)} file(s) were deleted directly."
        else:
            kept.extend(rest)
            note = (f"PiKaraoke couldn't be reached ({e}), so {len(rest)} file(s) were NOT deleted. "
                    "Deleting that many behind its back would trip its safety check. Try again when it's running.")
        log(note)
    return deleted, kept, note


def sync_in_background(reason):
    def go():
        ok, msg = sync_pikaraoke()
        log(f"{msg} ({reason})")
    threading.Thread(target=go, daemon=True).start()


def next_backlog_song(cfg):
    """The next backlog song that needs processing (recording skips along the way), or None."""
    prune_state()
    for f in song_files():
        key = f.name
        with lock:
            entry = state.get(key)
        if entry and entry.get("status") != "queued":
            continue
        own = cfg_for(key, cfg)
        if not (entry and entry.get("force")):
            rx = skip_regex(own["skip_tags"])
            tag = rx.search(title_of(f)) if rx else None
            if tag:
                set_state(key, status="skipped", reason=f"skip tag {tag.group(0)!r} in title")
                log(f"SKIP {key}: skip tag {tag.group(0)!r} in title")
                continue
        if guide_path(f).exists():
            set_state(key, status="done", reason="guide vocal copy already exists")
            continue
        try:
            if not entry and time.time() - f.stat().st_mtime < SETTLE:
                continue  # probably still downloading; pick it up next pass
        except FileNotFoundError:
            continue
        return f
    return None


def run_job(f, cfg, kind):
    """Process one song. kind: "backlog", "full" (on demand) or "preview" (on demand, short clip)."""
    key = f.name
    label = {"backlog": "", "full": " (on demand)", "preview": " (preview)"}[kind]
    if kind == "preview":
        dur = duration_of(f)
        length = min(PREVIEW_SECONDS, dur) if dur else PREVIEW_SECONDS
        start = max(0.0, min(dur / 3, dur - length)) if dur else 0.0
        token = preview_token(key)
        files = (PREVIEW_DIR / f"{token}-orig.m4a", PREVIEW_DIR / f"{token}-guide.m4a")
        set_preview(key, status="working", settings={k: cfg[k] for k in TUNE_KEYS}, at=time.strftime("%Y-%m-%d %H:%M"))
    else:
        length = duration_of(f)
    log(f"START {key}{label}" + (f": target {cfg['target_db']:g} dB, {MODELS[cfg['model']]['short']}" if label else ""))
    CANCEL.clear()
    REQUEUE.clear()
    with lock:
        current.update(song=key, since=time.time(), kind=kind, length=length, model=cfg["model"])
    t0 = time.time()
    quick = False
    try:
        if kind == "preview":
            status, reason, quick = process(f, cfg, clip=(start, length), preview_to=files)
        else:
            status, reason, quick = process(f, cfg)
    except Cancelled:
        status, reason = "stopped", "stopped in portal"
    except subprocess.CalledProcessError as e:
        tail = (e.stderr or "").strip().splitlines()[-5:]
        status, reason = "failed", " | ".join(tail) or str(e)
    except Exception as e:  # keep the worker alive whatever happens
        status, reason = "failed", repr(e)
    secs = round(time.time() - t0)
    with lock:
        current.update(song=None, since=None, kind=None, length=None, model=None)

    if kind == "preview":
        set_preview(key, status="ready" if status == "done" else status, reason=reason, token=token,
                    settings={k: cfg[k] for k in TUNE_KEYS}, at=time.strftime("%Y-%m-%d %H:%M"), seconds=secs)
        log(f"PREVIEW {'READY' if status == 'done' else status.upper()} {key}: {reason} ({secs} s)")
        return
    if status == "stopped":
        if kind == "backlog" and REQUEUE.is_set():
            log(f"STOPPED {key}: back to pending (Stop all)")
            return
        if kind == "full":
            log(f"STOPPED {key} (on demand): the existing guide copy, if any, is unchanged")
            return
        status, reason = "skipped", "stopped in portal (use Reprocess to try again)"

    with lock:
        still_wanted = kind == "full" or key not in state or state[key].get("status") == "queued"
    if still_wanted:
        set_state(key, status=status, reason=reason + (" · on demand" if kind == "full" else ""), seconds=secs,
                  at=time.strftime("%Y-%m-%d %H:%M"), duration=round(length, 1), model=cfg["model"], quick=quick)
    log(f"{status.upper()} {key}{label}: {reason} ({secs} s)")
    if status == "done" and get_settings()["auto_sync"]:
        # Rescan straight after each new copy, so it shows up in PiKaraoke straight away.
        ok, msg = sync_pikaraoke()
        log(msg)


def worker():
    log(f"Backup Singer started: songs={SONGS}, settings={get_settings()}")
    while True:
        # 1. On-demand jobs first, in the order they were asked for, even while the backlog is paused.
        jobs = queued_jobs()
        if jobs:
            job = jobs[0]
            f = SONGS / job["name"]
            if f.is_file():
                cfg = cfg_for(job["name"])
                cfg.update(job.get("settings") or {})  # a preview's own settings (not saved to the song)
                run_job(f, cfg, job["kind"])
            else:
                log(f"Skipped on-demand job for {job['name']}: the file is gone")
            drop_jobs(lambda j: j["id"] == job["id"])  # removed only once done, so a restart doesn't lose it
            continue
        # 2. Then the backlog, one song at a time (so new on-demand jobs get in next).
        cfg = get_settings()
        if not cfg["paused"]:
            f = next_backlog_song(cfg)
            if f:
                run_job(f, cfg_for(f.name, cfg), "backlog")
                continue
        wake.wait(POLL)
        wake.clear()


# ── Web portal ────────────────────────────────────────────────────────────────
TEMPLATES = {
    "status.html": """ <h2>Status</h2>
 <p>{% if cur.song %}<span class="st working">Working</span>{% if cur.kind == 'full' %} <span class="badge q">on demand</span>{% elif cur.kind == 'preview' %} <span class="badge q">preview</span>{% endif %} {{ cur.song }} <span class="mute">({{ cur.mins }} min so far)</span>
  {% if s.paused %}<span class="st excluded">Pausing after this song</span>{% endif %}</p>
 <p class="row">
  <form class="inline" method="post" action="{{ url_for('stop_current') }}" onsubmit="return confirm('Stop processing this song now? It will be marked as skipped. Use Reprocess on the Songs page to try it again later.')"><button class="sm bad">Stop current song</button></form>
  {% if s.paused %}<form class="inline" method="post" action="{{ url_for('resume') }}"><button class="sm">Resume</button></form>
  {% else %}<form class="inline" method="post" action="{{ url_for('stop_all') }}" onsubmit="return confirm('Stop this song AND pause all processing? The song goes back to pending and starts again when you press Resume.')"><button class="sm alt">Stop all (pause)</button></form>{% endif %}
 </p>
 {% elif s.paused %}<p><span class="st excluded">Paused</span> Processing is paused.
  <form class="inline" method="post" action="{{ url_for('resume') }}"><button class="sm">Resume</button></form></p>
 {% else %}<p><span class="st done">Idle</span> Waiting for new songs.</p>{% endif %}
 {% if jobs %}<p><b>Next, on demand:</b></p>
 <ol class="mute" style="margin-top:-.4rem">{% for j in jobs %}<li>{{ j.title }} · {{ 'preview' if j.kind == 'preview' else 'full song' }}
  <form class="inline" method="post" action="{{ url_for('queue_remove') }}"><input type="hidden" name="id" value="{{ j.id }}"><button class="sm alt" title="Remove from the queue">×</button></form></li>{% endfor %}</ol>{% endif %}
 {% if eta %}<p><b>{{ eta.songs }} song{{ 's' if eta.songs != 1 }} to go: about {{ eta.left }}</b> ({{ eta.finish }}){% if s.paused and not cur.song %} once resumed{% endif %}
  {% if eta.current_left %}<br>Approximate time to completion for current song: <b>{{ eta.current_left }}</b> ({{ eta.current_finish }}){% endif %}
  <br><small>{{ eta.basis }}. Songs with a skip tag aren't counted.</small></p>{% endif %}
 <div class="stats">
  {% for k in ['done','pending','skipped','failed','excluded'] %}<div><b>{{ counts[k] }}</b><a href="{{ url_for('songs', status=k) }}" style="color:inherit">{{ k }}</a></div>{% endfor %}
  <div><b>{{ orphans }}</b>orphaned copies</div>
  {% if guide_only %}<div><b>{{ guide_only }}</b><a href="{{ url_for('songs', status='guide_only') }}" style="color:inherit">guide only</a></div>{% endif %}
 </div>
""",

    "base.html": """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/svg+xml" href="{{ url_for('static', filename='favicon.svg') }}">
<link rel="icon" type="image/png" sizes="32x32" href="{{ url_for('static', filename='favicon-32.png') }}">
<link rel="apple-touch-icon" href="{{ url_for('static', filename='apple-touch-icon.png') }}">
<meta name="theme-color" content="#335b80">
<title>Backup Singer{% if title %} · {{ title }}{% endif %}</title>
<style>
 :root{--bg:#1f2424;--card:#323b3d;--bar:#335b80;--fg:#eef;--mute:#9aa;--acc:#1abc9c;--warn:#f0a020;--bad:#e05050}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
 nav{background:var(--bar);padding:.7rem 1rem;display:flex;gap:1.2rem;align-items:center;flex-wrap:wrap}
 nav a{color:#fff;text-decoration:none;font-weight:600} nav a.on{color:var(--acc)} nav .sp{flex:1}
 main{max-width:1000px;margin:1rem auto;padding:0 .8rem}
 .card{background:var(--card);border-radius:8px;padding:1rem 1.2rem;margin-bottom:1rem}
 h1{font-size:1.5rem;margin:.2rem 0 1rem} h2{font-size:1.15rem;margin:.2rem 0 .8rem}
 select{max-width:100% !important}
 .badge{font-size:.72rem;font-weight:700;background:var(--bar);padding:.1rem .45rem;border-radius:4px;margin-left:.35rem;white-space:nowrap}
 .badge.q{background:var(--warn);color:#222}
 .pager{display:flex;gap:.6rem;align-items:center;flex-wrap:wrap;margin:.8rem 0 .2rem}
 .pager a,.pager span.cur{color:var(--fg);padding:.2rem .55rem;border-radius:4px;background:#1b2020;text-decoration:none}
 .pager span.cur{background:var(--acc);color:#012;font-weight:700} .pager .gap{color:var(--mute)}
 .pager select,.perpage select{width:auto;padding:.25rem .4rem}
 a.sorth{color:var(--fg);text-decoration:none} a.sorth:hover{text-decoration:underline} a.sorth.on{color:var(--acc)}
 .player{position:fixed;left:0;right:0;bottom:0;z-index:5;display:flex;gap:.8rem;align-items:center;flex-wrap:wrap;
   background:var(--bar);padding:.55rem 1rem;box-shadow:0 -2px 8px rgba(0,0,0,.4)}
 .player[hidden]{display:none} .player audio{height:34px;flex:1;min-width:220px;max-width:520px}
 #player-title{font-weight:700} button:disabled{opacity:.4;cursor:not-allowed}
 body:has(.player:not([hidden])) main{padding-bottom:4.5rem}
 .pv{margin-top:.5rem;padding:.5rem .7rem;background:#1b2020;border-radius:6px}
 .pv .players label{display:inline-flex;align-items:center;gap:.4rem;margin:.3rem 1rem .3rem 0;font-weight:600}
 .pv audio{height:32px;max-width:260px}
 dialog{background:var(--card);color:var(--fg);border:1px solid #556;border-radius:10px;max-width:760px;width:94%;padding:1.2rem 1.4rem}
 dialog::backdrop{background:rgba(0,0,0,.6)}
 label{display:block;margin:.6rem 0 .2rem;font-weight:600} small,.mute{color:var(--mute)}
 select,input[type=number],input[type=text],input[type=password],input[type=search]{background:#1b2020;color:var(--fg);border:1px solid #556;border-radius:5px;padding:.45rem .6rem;width:100%;max-width:420px}
 button,.btn{background:var(--acc);color:#012;border:0;border-radius:5px;padding:.45rem .9rem;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block}
 button.alt{background:#556;color:#fff} button.bad{background:var(--bad);color:#fff} button.sm{padding:.25rem .55rem;font-size:.85rem}
 form.inline{display:inline} .row{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
 .flash{padding:.6rem .9rem;border-radius:6px;margin-bottom:.8rem;background:#24443c} .flash.error{background:#5a2626}
 table{width:100%;border-collapse:collapse} th,td{text-align:left;padding:.45rem .4rem;border-bottom:1px solid #445;vertical-align:top}
 .st{font-weight:700;text-transform:uppercase;font-size:.78rem;padding:.12rem .4rem;border-radius:4px;white-space:nowrap}
 .done{background:#1d5c4c}.skipped{background:#555}.failed{background:var(--bad)}.queued{background:var(--warn);color:#222}.guide_only{background:#2f6f61}.pending{background:#5a6b7a}.processing{background:var(--bar)}.excluded{background:#444;color:#bbb}.working{background:var(--bar)}
 .stats{display:flex;gap:1rem;flex-wrap:wrap} .stats div{background:#1b2020;border-radius:6px;padding:.5rem .8rem;min-width:90px} .stats b{display:block;font-size:1.3rem}
 pre{background:#141818;padding:.7rem;border-radius:6px;overflow:auto;max-height:320px;font-size:.8rem;white-space:pre-wrap}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:.2rem 1.2rem}
 .filters a{color:var(--fg);margin-right:.7rem} .filters a.on{color:var(--acc);font-weight:700}
</style></head><body>
{% if authed %}<nav>
 <a href="{{ url_for('dashboard') }}" class="{{ 'on' if page=='dash' }}">Dashboard</a>
 <a href="{{ url_for('songs') }}" class="{{ 'on' if page=='songs' }}">Songs</a>
 <span class="sp"></span>
 {% if pw_set %}<form class="inline" method="post" action="{{ url_for('logout') }}"><button class="alt sm">Log out</button></form>{% endif %}
</nav>{% endif %}
<main>
{% for cat, msg in get_flashed_messages(with_categories=true) %}<div class="flash {{ cat }}">{{ msg }}</div>{% endfor %}
{% block body %}{% endblock %}
</main></body></html>""",

    "login.html": """{% extends "base.html" %}{% block body %}
<div class="card" style="max-width:420px;margin:3rem auto">
 <h1>Backup Singer</h1>
 <form method="post"><input type="hidden" name="next" value="{{ next }}">
  <label for="pw">PiKaraoke admin password</label>
  <input id="pw" type="password" name="password" autofocus autocomplete="current-password">
  <p><button>Log in</button></p>
 </form>
</div>{% endblock %}""",

    "dashboard.html": """{% extends "base.html" %}{% block body %}
<h1>Backup Singer</h1>
<div class="card" id="status-card">
 {% include "status.html" %}
</div>

<div class="card">
 <h2>Settings</h2>
 <p class="mute">Changes apply from the next song, with no restart. Already-made copies don't change. Use "Reprocess all" for that.</p>
 <form method="post" action="{{ url_for('save_settings') }}">
  <div class="grid">
   <div><label for="t">Target (dB under the music)</label>
    <input id="t" type="number" name="target_db" step="0.5" min="0" max="40" value="{{ s.target_db }}">
    <small>Every 10 dB sounds about half as loud. 6 = strong guide · 10 = balanced · 15 = faint · 20 = barely there.</small></div>
   <div><label for="mn">Minimum cut (dB)</label>
    <input id="mn" type="number" name="min_cut_db" step="0.5" min="0" max="20" value="{{ s.min_cut_db }}">
    <small>If a song needs less cut than this, no copy is made.</small></div>
   <div><label for="mx">Maximum cut (dB)</label>
    <input id="mx" type="number" name="max_cut_db" step="1" min="1" max="60" value="{{ s.max_cut_db }}">
    <small>Vocals are never turned down by more than this.</small></div>
  </div>
  <label for="model">Which vocals to turn down</label>
  <select id="model" name="model">{% for key, m in models.items() %}<option value="{{ key }}" {{ 'selected' if s.model == key }}>{{ m.label }}</option>{% endfor %}</select>
  <small style="display:block">Lead only is slow on CPU: about 7 to 8 times the song's length on a 4-core machine. All vocals is several times faster.</small>
  <label for="tags">Skip tags (comma-separated)</label>
  <input id="tags" type="text" name="skip_tags" value="{{ s.skip_tags }}" style="max-width:100%">
  <small>A title containing any of these (whole word, any case) is left alone. Brackets count, so "(Normal)" won't match "The New Normal".</small>
  <label><input type="checkbox" name="auto_sync" {{ 'checked' if s.auto_sync }}> Tell PiKaraoke to rescan automatically after new copies are made</label>
  <label><input type="checkbox" name="paused" {{ 'checked' if s.paused }}> Pause processing (finishes the current song first)</label>
  <p class="row"><button>Save settings</button></p>
 </form>
 <form method="post" action="{{ url_for('reset_settings') }}" onsubmit="return confirm('Go back to the values in compose.yaml?')">
  <button class="alt sm">Reset to compose defaults</button></form>
</div>

<div class="card">
 <h2>Actions</h2>
 <div class="row">
  <form class="inline" method="post" action="{{ url_for('sync') }}"><button>Rescan PiKaraoke library</button></form>
  <form class="inline" method="post" action="{{ url_for('retry_failed') }}"><button class="alt">Retry failed ({{ counts.failed }})</button></form>
  <form class="inline" method="post" action="{{ url_for('recheck_skipped') }}"><button class="alt">Re-check skipped ({{ counts.skipped }})</button></form>
  <form class="inline" method="post" action="{{ url_for('remove_orphans') }}" onsubmit="return confirm('Delete {{ orphans }} guide copies whose original song is gone?')"><button class="alt">Remove orphaned copies ({{ orphans }})</button></form>
  <form class="inline" method="post" action="{{ url_for('stems_clear') }}" onsubmit="return confirm('Delete all {{ stems_n }} stored vocal tracks ({{ stems_size }})? Guide copies stay as they are; the next re-tune of each song is slow again.')"><button class="alt" {{ 'disabled' if not stems_n }}>Clear stored vocal tracks ({{ stems_n }}, {{ stems_size }})</button></form>
  <form class="inline" method="post" action="{{ url_for('reprocess_all') }}" onsubmit="return confirm('Delete ALL guide copies and redo every song with the current settings? This can take a long time.')"><button class="bad">Reprocess all</button></form>
 </div>
 <p class="mute">"Re-check skipped" is useful after you change the skip tags or the minimum cut.</p>
 <hr style="border:0;border-top:1px solid #445;margin:1rem 0">
 <h2>Keep only the guide versions</h2>
 <p class="mute">Permanently deletes the <b>original</b> of every song that has a finished guide copy, so PiKaraoke only lists the guide versions.
 Songs without a guide copy (karaoke, instrumental, skipped, pending or failed) are never touched.
 You can't reprocess or re-tune those songs afterwards without downloading them again.</p>
 <form method="post" action="{{ url_for('delete_originals') }}"
  onsubmit="const v = prompt('This PERMANENTLY deletes {{ deletable }} original song file(s) and keeps only their guide copies. Type DELETE to confirm.'); if (v !== 'DELETE') return false; this.confirm.value = v; return true;">
  <input type="hidden" name="confirm"><button class="bad" {{ 'disabled' if not deletable }}>Delete originals that have a guide copy ({{ deletable }})</button></form>
</div>

<div class="card"><h2>Recent activity</h2><pre id="log">{{ log or 'Nothing yet.' }}</pre></div>
<script>
// Refresh the status and activity every 15 s, without touching the settings form.
setInterval(async () => {
  if (document.hidden) return;
  try {
    const r = await fetch("{{ url_for('live') }}", {headers: {"Accept": "application/json"}});
    if (!r.ok || !(r.headers.get("content-type") || "").includes("json")) return;
    const d = await r.json();
    document.getElementById("status-card").innerHTML = d.status;
    document.getElementById("log").textContent = d.log || "Nothing yet.";
  } catch (e) {}
}, 15000);
</script>
{% endblock %}""",

    "songs_list.html": """<p class="filters">{% for k in ['all','processing','queued','pending','done','guide_only','skipped','failed','excluded'] %}{% if k == 'all' or counts[k] or status == k %}
  <a href="{{ link(status=k, page=1) }}" class="{{ 'on' if status==k }}">{{ k|replace('_', ' ') }} ({{ counts[k] }})</a>{% endif %}{% endfor %}</p>
 {% macro sorthead(key, label) %}{% set on = sort == key %}<a class="sorth{{ ' on' if on }}" title="Sort by {{ label|lower }}"
  href="{{ link(sort=key, dir=('desc' if on and dir == 'asc' else 'asc'), page=1) }}">{{ label }}{% if on %} {{ '▲' if dir == 'asc' else '▼' }}{% endif %}</a>{% endmacro %}
 <table><thead><tr>
  <th>{{ sorthead('title', 'Song') }}{% if sort != 'added' %} <a class="mute" style="font-weight:400;font-size:.85rem;margin-left:.5rem" href="{{ link(sort='added', dir='desc', page=1) }}">newest first</a>{% endif %}</th>
  <th>{{ sorthead('status', 'Status') }}</th>
  <th style="text-align:right;font-weight:400">{% include "perpage.html" %}</th>
 </tr></thead><tbody>
 {% for r in rows %}{% if r.status == 'guide_only' %}<tr data-name="{{ r.name }}" data-status="guide_only">
  <td>{{ r.title }}<br><small>{{ r.reason }}{% if r.at %} · {{ r.at }}{% endif %}</small></td>
  <td><span class="st guide_only">guide only</span></td>
  <td style="white-space:nowrap">
   <button class="sm alt play" type="button" onclick="playSong(this)" data-name="{{ r.name }}" data-title="{{ r.title }}" data-which="guide" title="Listen to the guide copy">▶ Guide</button>
   <form class="inline" method="post" action="{{ url_for('delete_guide_only') }}" onsubmit="return confirm('Delete this song completely? Its original is already gone, so this removes the last copy from PiKaraoke.')"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm bad" title="Delete the guide copy: the song is gone from PiKaraoke">Delete song</button></form>
  </td></tr>
 {% else %}<tr data-name="{{ r.name }}" data-status="{{ r.status }}">
  <td>{{ r.title }}
   {% if r.custom %}<span class="badge" title="This song has its own settings">custom: {{ '%g' % r.eff.target_db }} dB{% if r.eff.model == 'all' %} · all vocals{% endif %}</span>{% endif %}
   {% if r.eff.model in r.stored %}<span class="badge" style="background:#1d5c4c" title="The separated vocal track is stored, so re-tunes with this model take about a minute">quick re-tune</span>{% endif %}
   {% for q in r.queued %}{% if q == 'full' %}<span class="badge q">on demand: queued</span>{% endif %}{% endfor %}
   {% if r.running == 'full' %}<span class="badge q">on demand: working</span>{% endif %}
   {% if r.queued or r.running %}<form class="inline" method="post" action="{{ url_for('song_cancel') }}" onsubmit="return confirm('Cancel the queued or running tune for this song? Its current guide copy stays as it is.')"><input type="hidden" name="name" value="{{ r.name }}"><button class="sm bad">Cancel tune</button></form>{% endif %}
   <br><small>{{ r.reason }}{% if r.seconds %} · {{ r.seconds }} s{% endif %}{% if r.at %} · {{ r.at }}{% endif %}</small>
   {% set p = r.preview %}{% if p %}<div class="pv">
    <b>Preview</b>
    {% if p.status == 'queued' %}<small>queued…</small>
    {% elif p.status == 'working' %}<small>being made… (about {{ preview_time }})</small>
    {% elif p.status == 'ready' %}<small>{{ p.reason }} · {{ p.at }}</small>
     <div class="row players">
      <label>Original <audio controls preload="none" src="{{ url_for('preview_file', token=p.token, which='orig') }}?v={{ p.at|urlencode }}"></audio></label>
      <label>Guide <audio controls preload="none" src="{{ url_for('preview_file', token=p.token, which='guide') }}?v={{ p.at|urlencode }}"></audio></label>
     </div>
     <div class="row">
     <form class="inline" method="post" action="{{ url_for('song_tune') }}"><input type="hidden" name="name" value="{{ r.name }}">
      {% for k, v in p.settings.items() %}<input type="hidden" name="{{ k }}" value="{{ v }}">{% endfor %}
      <button class="sm" name="action" value="full">Process full song with these settings</button></form>
     <form class="inline" method="post" action="{{ url_for('preview_discard') }}"><input type="hidden" name="name" value="{{ r.name }}">
      <button class="sm alt" title="Throw this preview away. Nothing about the song changes.">Discard preview</button></form>
     </div>
    {% else %}<small>{{ p.status }}: {{ p.reason }}</small>
     <form class="inline" method="post" action="{{ url_for('preview_discard') }}"><input type="hidden" name="name" value="{{ r.name }}"><button class="sm alt">Dismiss</button></form>{% endif %}
   </div>{% endif %}
  </td>
  <td><span class="st {{ r.status }}">{{ r.status }}</span></td>
  <td style="white-space:nowrap">
   {% set busy_row = r.status == 'processing' %}
   <button class="sm alt play" type="button" onclick="playSong(this)" data-name="{{ r.name }}" data-title="{{ r.title }}" data-which="orig"
    {% if busy_row %}disabled title="Being processed"{% else %}title="Listen to the original"{% endif %}>▶ Original</button>
   {% if r.has_guide %}<button class="sm alt play" type="button" onclick="playSong(this)" data-name="{{ r.name }}" data-title="{{ r.title }}" data-which="guide"
    {% if busy_row %}disabled title="Being processed"{% else %}title="Listen to the guide copy"{% endif %}>▶ Guide</button>{% endif %}
   <button class="sm" type="button" onclick="openTune(this)" data-name="{{ r.name }}" data-title="{{ r.title }}"
    data-target="{{ r.eff.target_db }}" data-min="{{ r.eff.min_cut_db }}" data-max="{{ r.eff.max_cut_db }}"
    data-model="{{ r.eff.model }}" data-custom="{{ '1' if r.custom else '' }}" data-stored="{{ r.stored|join(',') }}">Tune…</button>
   {% if r.status not in ('processing', 'queued') %}<form class="inline" method="post" action="{{ url_for('song_reprocess') }}"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm alt" title="Delete any guide copy and process again">Reprocess</button></form>{% endif %}
   {% if r.status == 'skipped' %}<form class="inline" method="post" action="{{ url_for('song_reprocess') }}"><input type="hidden" name="name" value="{{ r.name }}"><input type="hidden" name="force" value="1">
    <button class="sm alt" title="Process even though it has a skip tag">Force</button></form>{% endif %}
   {% if r.has_guide %}<form class="inline" method="post" action="{{ url_for('song_exclude') }}" onsubmit="return confirm('Remove the guide copy and never make one for this song? (Reprocess or Tune brings it back.)')"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm bad" title="Delete the guide copy and don't make it again">Remove copy</button></form>
   {% elif r.status == 'pending' and not r.running %}<form class="inline" method="post" action="{{ url_for('song_exclude') }}" onsubmit="return confirm('Leave this song out of the backlog? No guide copy will be made. (Reprocess or Tune brings it back.)')"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm alt" title="Leave this song out: no guide copy will be made">Don't process</button></form>{% endif %}
  </td></tr>
 {% endif %}{% else %}<tr><td colspan="3" class="mute">No songs here.</td></tr>{% endfor %}
 </tbody></table>
 {% include "pager.html" %}
""",

    "pager.html": """<div class="pager">
 <span class="mute">{{ shown_from }}–{{ shown_to }} of {{ total }}</span>
 {% if pages > 1 %}
  {% if pg > 1 %}<a href="{{ link(page=pg-1) }}">‹ Prev</a>{% endif %}
  {% for n in page_links %}{% if n %}{% if n == pg %}<span class="cur">{{ n }}</span>{% else %}<a href="{{ link(page=n) }}">{{ n }}</a>{% endif %}{% else %}<span class="gap">…</span>{% endif %}{% endfor %}
  {% if pg < pages %}<a href="{{ link(page=pg+1) }}">Next ›</a>{% endif %}
 {% endif %}
</div>
""",

    "perpage.html": """<label class="mute perpage" style="margin:0;font-weight:400;display:inline">Songs per page
  <select onchange="location.href = this.value">
   {% for n in [10, 20, 50, 100, 0] %}<option value="{{ link(per_page=n, page=1) }}" {{ 'selected' if per_page == n }}>{{ n if n else 'All' }}</option>{% endfor %}
  </select></label>""",

    "songs.html": """{% extends "base.html" %}{% block body %}
<h1>Songs</h1>
<div class="card">
 <form method="get" class="row"><input type="hidden" name="status" value="{{ status }}"><input type="hidden" name="per_page" value="{{ per_page }}"><input type="hidden" name="sort" value="{{ sort }}"><input type="hidden" name="dir" value="{{ dir }}">
  <input type="search" name="q" value="{{ q }}" placeholder="Search titles…"><button class="alt">Search</button>
  {% if q %}<a class="btn alt" href="{{ link(q='', page=1) }}" style="background:#556;color:#fff">Clear</a>{% endif %}</form>
 <p id="player-note" class="flash" hidden style="margin-top:.8rem"></p>
 <div id="song-list">{% include "songs_list.html" %}</div>
</div>

<div id="player" class="player" hidden>
 <span id="player-title"></span>
 <audio id="player-audio" controls preload="auto"></audio>
 <button class="sm bad" type="button" onclick="stopSong()">Stop</button>
</div>

<dialog id="tune">
 <form method="post" action="{{ url_for('song_tune') }}">
  <h2 id="tune-title" style="margin-bottom:.2rem"></h2>
  <p class="mute" style="margin-top:0">Skip tags are ignored for songs you tune here. These settings are saved for this song.</p>
  <input type="hidden" name="name" id="tune-name">
  <div class="grid">
   <div><label for="t-target">Target (dB under the music)</label>
    <input id="t-target" type="number" name="target_db" step="0.5" min="0" max="40">
    <small>Every 10 dB sounds about half as loud. 6 = strong guide · 10 = balanced · 15 = faint · 20 = barely there.</small></div>
   <div><label for="t-min">Minimum cut (dB)</label>
    <input id="t-min" type="number" name="min_cut_db" step="0.5" min="0" max="20">
    <small>If the song needs less cut than this, no copy is made. Previews ignore it.</small></div>
   <div><label for="t-max">Maximum cut (dB)</label>
    <input id="t-max" type="number" name="max_cut_db" step="1" min="1" max="60">
    <small>Vocals are never turned down by more than this.</small></div>
  </div>
  <label for="t-model">Which vocals to turn down</label>
  <select id="t-model" name="model">{% for key, m in models.items() %}<option value="{{ key }}">{{ m.label }}</option>{% endfor %}</select>
  <p id="tune-stored" class="mute" style="margin:.8rem 0 0"></p>
  <p class="row" style="margin-top:.6rem">
   <button name="action" value="preview" class="alt" id="tune-preview-btn">Preview {{ preview_seconds }} s</button>
   <button name="action" value="full" id="tune-full-btn">Process full song</button>
   <button type="button" class="alt" onclick="document.getElementById('tune').close()">Cancel</button>
  </p>
  <p class="mute"><small>A preview saves nothing: it's a try-out you can discard. "Process full song" saves these settings for the song.
  On-demand jobs run after the current song, before the backlog, even while the backlog is paused. The existing guide copy stays playable until the new one is ready.</small></p>
 </form>
 <form method="post" action="{{ url_for('song_settings_reset') }}" id="tune-reset" onsubmit="return confirm('Forget this song\'s own settings and use the global ones again?')">
  <input type="hidden" name="name" id="tune-reset-name"><button class="sm alt">Reset this song to the global settings</button></form>
</dialog>
<script>
function openTune(b) {
  const d = b.dataset;
  document.getElementById("tune-title").textContent = d.title;
  document.getElementById("tune-name").value = d.name;
  document.getElementById("tune-reset-name").value = d.name;
  document.getElementById("t-target").value = d.target;
  document.getElementById("t-min").value = d.min;
  document.getElementById("t-max").value = d.max;
  document.getElementById("t-model").value = d.model;
  document.getElementById("tune-reset").style.display = d.custom ? "" : "none";
  tuneStored = (d.stored || "").split(",").filter(Boolean);
  updateTuneTimes();
  document.getElementById("tune").showModal();
}
// ── Listening: one player bar for the whole page ──
let playing = null;
const audioEl = () => document.getElementById("player-audio");
function playSong(b) {
  const d = b.dataset;
  playing = {name: d.name, which: d.which};
  const a = audioEl();
  a.src = "{{ url_for('listen') }}?name=" + encodeURIComponent(d.name) + "&which=" + d.which;
  document.getElementById("player-title").textContent = (d.which === "guide" ? "Guide: " : "Original: ") + d.title;
  document.getElementById("player").hidden = false;
  document.getElementById("player-note").hidden = true;
  a.play().catch(() => {});
}
function stopSong(note) {
  const a = audioEl();
  a.pause(); a.removeAttribute("src"); a.load();
  playing = null;
  document.getElementById("player").hidden = true;
  const n = document.getElementById("player-note");
  if (note) { n.textContent = note; n.hidden = false; } else { n.hidden = true; }
}
function checkPlaying() {  // the song you're listening to started processing: stop it
  if (!playing) return;
  const row = [...document.querySelectorAll("#song-list tr[data-name]")].find(r => r.dataset.name === playing.name);
  if (row && row.dataset.status === "processing") {
    stopSong("Stopped playing \u201c" + document.getElementById("player-title").textContent.replace(/^(Guide|Original): /, "") +
             "\u201d because it has started processing.");
  }
}
// Only one thing plays at a time (the player bar or a preview).
document.addEventListener("play", e => {
  document.querySelectorAll("audio").forEach(a => { if (a !== e.target) a.pause(); });
}, true);

let tuneStored = [];
const TIMES = {{ times|tojson }};
function updateTuneTimes() {
  const model = document.getElementById("t-model").value, quick = tuneStored.includes(model), t = TIMES[model];
  document.getElementById("tune-preview-btn").textContent = "Preview {{ preview_seconds }} s (" + (quick ? "under a minute" : "about " + t.preview) + ")";
  document.getElementById("tune-full-btn").textContent = "Process full song (" + (quick ? "about a minute" : "about " + t.full) + ")";
  document.getElementById("tune-stored").textContent = quick
    ? "This song's vocal track is stored for this choice, so it only needs remixing: quick."
    : "No stored vocal track for this choice yet: the first full run separates it (slow), and after that re-tunes are quick.";
}
document.getElementById("t-model").addEventListener("change", updateTuneTimes);
// Live update of the list every 10 s, without reloading the page. Pauses while the Tune
// pop-up is open, audio is playing, or the tab is hidden, so nothing is interrupted.
setInterval(async () => {
  if (document.hidden || document.getElementById("tune").open) return;
  if ([...document.querySelectorAll("#song-list audio")].some(a => !a.paused)) return;  // a preview is playing
  try {
    const r = await fetch("{{ url_for('songs_live') }}" + location.search, {headers: {"Accept": "application/json"}});
    if (!r.ok || !(r.headers.get("content-type") || "").includes("json")) return;
    const d = await r.json();
    if (d.html !== window.__lastList) { document.getElementById("song-list").innerHTML = d.html; window.__lastList = d.html; }
    checkPlaying();
  } catch (e) {}
}, 10000);
</script>
{% endblock %}""",
}


def load_secret():
    try:
        return SECRET_FILE.read_bytes()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        SECRET_FILE.write_bytes(key)
        return key


app = Flask(__name__)
app.jinja_loader = DictLoader(TEMPLATES)
app.secret_key = load_secret()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=timedelta(days=30))
PW_TAG = hashlib.sha256(("backup-singer:" + ADMIN_PW).encode()).hexdigest()[:24]  # changing the password logs everyone out


def authed():
    return not ADMIN_PW or session.get("auth") == PW_TAG


@app.context_processor
def inject():
    return {"authed": authed(), "pw_set": bool(ADMIN_PW)}


def login_required(fn):
    @wraps(fn)
    def inner(*a, **kw):
        if not authed():
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return inner


def song_arg():
    name = request.form.get("name", "")
    path = SONGS / name
    if not name or Path(name).name != name or not path.is_file() or is_guide(path):
        abort(404)
    return path


def song_rows():
    prune_state()
    with lock:
        st = dict(state)
        busy, kind = current["song"], current["kind"]
        own_all = {k: dict(v) for k, v in song_settings.items()}
        prev_all = {k: dict(v) for k, v in previews.items()}
    jobs = queued_jobs()
    base = get_settings()
    rows = []
    for f in reversed(song_files()):  # newest first
        e = st.get(f.name, {})
        status = e.get("status", "pending")
        if status == "queued":
            status = "pending"
        reason = e.get("reason", "waiting" if status == "pending" else "")
        own = own_all.get(f.name)
        queued_full = any(j["name"] == f.name and j["kind"] == "full" and not (f.name == busy and kind == "full")
                          for j in jobs)
        if f.name == busy and kind in ("backlog", "full"):
            status = "processing"
            reason = "processing now (on demand)…" if kind == "full" else "processing now…"
        elif f.name == busy and kind == "preview":
            reason = "making a preview…"
        elif queued_full:
            status = "queued"
            reason = "waiting in the on-demand queue"
        eff = {k: (own or {}).get(k, base[k]) for k in TUNE_KEYS}
        queued = [j["kind"] for j in jobs if j["name"] == f.name and not (f.name == busy and j["kind"] == kind)]
        prev = prev_all.get(f.name)
        if prev and f.name == busy and kind == "preview":
            prev = {**prev, "status": "working"}
        elif prev and "preview" in queued:
            prev = {**prev, "status": "queued"}
        elif not prev and "preview" in queued:
            prev = {"status": "queued"}
        stored = [m for m in MODELS if has_stem(f, m)]
        running = kind if (f.name == busy and kind in ("full", "preview")) else None
        rows.append({"name": f.name, "title": title_of(f), "status": status, "reason": reason,
                     "seconds": e.get("seconds"), "at": e.get("at"), "has_guide": guide_path(f).exists(),
                     "custom": own, "eff": eff, "queued": queued, "preview": prev,
                     "stored": stored, "running": running, "mtime": f.stat().st_mtime})
    # Songs whose original was deleted on purpose: only the guide copy is left.
    for key, e in st.items():
        if e.get("status") != "original_deleted" or (SONGS / key).is_file():
            continue
        g = SONGS / (e.get("guide") or "")
        if not e.get("guide") or not g.is_file():
            continue
        rows.append({"name": key, "title": title_of(Path(key)), "status": "guide_only",
                     "reason": "original deleted; only the guide copy is kept", "seconds": None, "at": e.get("at"),
                     "has_guide": True, "custom": None, "eff": dict(base), "queued": [], "preview": None,
                     "stored": [], "running": None, "mtime": g.stat().st_mtime})
    rows.sort(key=lambda r: r["mtime"], reverse=True)  # newest first
    return rows


def counts_of(rows):
    c = collections.Counter(r["status"] for r in rows)
    c["all"] = len(rows)
    return c


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = request.values.get("next", "/")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    if request.method == "POST":
        if ADMIN_PW and hmac.compare_digest(request.form.get("password", "").encode(), ADMIN_PW.encode()):
            session.permanent = True
            session["auth"] = PW_TAG
            return redirect(nxt)
        time.sleep(1)
        flash("Wrong password.", "error")
    if authed():
        return redirect(nxt)
    return render_template("login.html", title="Log in", next=nxt)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def status_context():
    rows = song_rows()
    with lock:
        cur = {"song": current["song"], "kind": current["kind"],
               "mins": round((time.time() - current["since"]) / 60, 1) if current["since"] else 0}
    jobs = [{**j, "title": title_of(Path(j["name"]))} for j in queued_jobs()
            if not (j["name"] == cur["song"] and j["kind"] == cur["kind"])]
    return {"s": get_settings(), "cur": cur, "jobs": jobs, "counts": counts_of(rows), "orphans": len(orphan_guides()),
            "guide_only": len(kept_guides() - {None}), "deletable": len(deletable_originals()),
            "eta": estimate(rows)}


def recent_log(n=40):
    return "\n".join(list(LOG)[:n])


@app.get("/")
@login_required
def dashboard():
    stems_n, stems_bytes = stems_usage()
    return render_template("dashboard.html", page="dash", models=MODELS, log=recent_log(),
                           stems_n=stems_n, stems_size=fmt_size(stems_bytes), **status_context())


@app.get("/live")
@login_required
def live():
    return {"status": render_template("status.html", **status_context()), "log": recent_log()}


@app.post("/settings")
@login_required
def save_settings():
    f = request.form
    try:
        new = {
            "target_db": min(max(float(f["target_db"]), 0), 40),
            "min_cut_db": min(max(float(f["min_cut_db"]), 0), 20),
            "max_cut_db": min(max(float(f["max_cut_db"]), 1), 60),
            "skip_tags": ",".join(t.strip() for t in f.get("skip_tags", "").split(",") if t.strip()),
            "model": f.get("model") if f.get("model") in MODELS else "lead",
            "auto_sync": "auto_sync" in f,
            "paused": "paused" in f,
        }
    except (KeyError, ValueError):
        flash("Couldn't read those numbers, nothing saved.", "error")
        return redirect(url_for("dashboard"))
    with lock:
        settings.update(new)
        write_json(SETTINGS_FILE, settings)
    log(f"Settings saved in portal: {new}")
    wake.set()
    flash("Settings saved. They apply from the next song.")
    return redirect(url_for("dashboard"))


@app.post("/settings/reset")
@login_required
def reset_settings():
    with lock:
        settings.clear()
        settings.update(DEFAULTS)
        SETTINGS_FILE.unlink(missing_ok=True)
    log("Settings reset to compose defaults")
    flash("Settings reset to the values in compose.yaml.")
    return redirect(url_for("dashboard"))


@app.post("/sync")
@login_required
def sync():
    ok, msg = sync_pikaraoke()
    log(msg + " (portal)")
    flash(msg, "message" if ok else "error")
    return redirect(request.referrer or url_for("dashboard"))


def drop_where(pred):
    with lock:
        keys = [k for k, e in state.items() if pred(e)]
    drop_state(keys)
    wake.set()
    return len(keys)


@app.post("/stop-current")
@login_required
def stop_current():
    with lock:
        song = current["song"]
    if not song:
        flash("Nothing is being processed right now.")
        return redirect(url_for("dashboard"))
    REQUEUE.clear()
    stop_current_job()
    log(f"Stop requested for {song} (portal)")
    flash(f"Stopped: {song}. It's marked as skipped. Use Reprocess to try it again. "
          "Tick 'Pause processing' as well if you don't want the next song to start.")
    return redirect(url_for("dashboard"))


@app.post("/resume")
@login_required
def resume():
    with lock:
        settings["paused"] = False
        write_json(SETTINGS_FILE, settings)
    wake.set()
    log("Processing resumed (portal)")
    flash("Processing resumed.")
    return redirect(url_for("dashboard"))


@app.post("/stop-all")
@login_required
def stop_all():
    with lock:
        settings["paused"] = True
        write_json(SETTINGS_FILE, settings)
        song = current["song"]
    cleared = drop_jobs(lambda j: True)
    if cleared:
        log(f"Stop all: cleared {cleared} on-demand job(s)")
    if song:
        REQUEUE.set()
        stop_current_job()
    log(f"Stop all: processing paused{', stopped ' + song if song else ''} (portal)")
    flash("Processing paused" + (f" and {song} stopped; it's back to pending" if song else "") +
          ". Untick 'Pause processing' and save to carry on.")
    return redirect(url_for("dashboard"))


@app.post("/delete-originals")
@login_required
def delete_originals():
    if request.form.get("confirm") != "DELETE":
        flash("Not confirmed, nothing deleted.", "error")
        return redirect(url_for("dashboard"))
    candidates = [f for f in deletable_originals() if guide_path(f).exists()]
    stems = {f.name: [stem_path(f, m) for m in MODELS] for f in candidates}  # before the files go (needs mtime)
    deleted, kept, note = delete_songs(candidates)
    gone = []
    for f in deleted:
        for sp in stems.get(f.name, []):
            sp.unlink(missing_ok=True)
        set_state(f.name, status="original_deleted", guide=guide_path(f).name,
                  reason="original deleted in portal, guide copy kept", at=time.strftime("%Y-%m-%d %H:%M"))
        gone.append(f.name)
    log(f"Deleted {len(gone)} originals, kept their guide copies (portal)")
    if gone and get_settings()["auto_sync"]:
        sync_in_background("after deleting originals")
    flash(f"Deleted {len(gone)} original(s). Their guide copies are kept." + (" " + note if note else ""),
          "error" if kept else "message")
    return redirect(url_for("dashboard"))


@app.post("/retry-failed")
@login_required
def retry_failed():
    n = drop_where(lambda e: e.get("status") == "failed")
    flash(f"{n} failed song(s) queued again.")
    return redirect(url_for("dashboard"))


@app.post("/recheck-skipped")
@login_required
def recheck_skipped():
    n = drop_where(lambda e: e.get("status") == "skipped")
    flash(f"{n} skipped song(s) will be checked again with the current settings.")
    return redirect(url_for("dashboard"))


@app.post("/remove-orphans")
@login_required
def remove_orphans():
    gone, kept, note = delete_songs(orphan_guides())
    log(f"Removed {len(gone)} orphaned guide copies (portal)")
    if gone and get_settings()["auto_sync"]:
        sync_in_background("after removing orphans")
    flash(f"Removed {len(gone)} orphaned guide copies." + (" " + note if note else ""), "error" if kept else "message")
    return redirect(url_for("dashboard"))


@app.post("/reprocess-all")
@login_required
def reprocess_all():
    with lock:
        excluded = {k for k, e in state.items() if e.get("status") == "excluded"}
    copies = [guide_path(f) for f in song_files() if f.name not in excluded and guide_path(f).exists()]
    deleted, kept, note = delete_songs(copies)
    removed = len(deleted)
    if kept:
        flash(note + " Nothing was queued; try again.", "error")
        return redirect(url_for("dashboard"))
    n = drop_where(lambda e: e.get("status") not in ("excluded", "original_deleted"))
    log(f"Reprocess all: removed {removed} guide copies, {n} songs queued (portal)")
    if removed and get_settings()["auto_sync"]:
        sync_in_background("after reprocess all")
    flash(f"Removed {removed} guide copies. Every song will be processed again with the current settings.")
    return redirect(url_for("dashboard"))


def songs_context():
    status = request.args.get("status", "all")
    q = request.args.get("q", "").strip()
    try:
        per_page = int(request.args.get("per_page", session.get("per_page", 20)))
    except ValueError:
        per_page = 20
    per_page = per_page if per_page in (0, 10, 20, 50, 100) else 20
    session["per_page"] = per_page  # remembered between visits
    sort = request.args.get("sort", session.get("sort", "added"))
    sort = sort if sort in ("added", "title", "status") else "added"
    direction = request.args.get("dir", session.get("dir", "desc" if sort == "added" else "asc"))
    direction = direction if direction in ("asc", "desc") else "asc"
    session["sort"], session["dir"] = sort, direction  # remembered between visits
    rows = song_rows()  # newest first
    counts = counts_of(rows)
    if status not in ("all", "processing", "queued", "pending", "done", "guide_only", "skipped", "failed", "excluded"):
        status = "all"
    if status != "all":
        rows = [r for r in rows if r["status"] == status]
    order = {"processing": 0, "queued": 1, "pending": 2, "failed": 3, "done": 4, "guide_only": 5, "skipped": 6, "excluded": 7}
    if sort == "title":
        rows.sort(key=lambda r: r["title"].casefold(), reverse=direction == "desc")
    elif sort == "status":
        rows.sort(key=lambda r: r["title"].casefold())
        rows.sort(key=lambda r: order.get(r["status"], 9), reverse=direction == "desc")
    elif direction == "asc":
        rows.reverse()  # oldest first
    if q:
        rows = [r for r in rows if q.lower() in r["title"].lower()]
    total = len(rows)
    pages = max(1, -(-total // per_page)) if per_page else 1
    try:
        pg = min(max(int(request.args.get("page", 1)), 1), pages)
    except ValueError:
        pg = 1
    if per_page:
        rows = rows[(pg - 1) * per_page: pg * per_page]
    shown_from = (pg - 1) * per_page + 1 if (per_page and total) else (1 if total else 0)
    shown_to = shown_from + len(rows) - 1 if total else 0
    # page numbers to show: first, last, and two either side of the current page
    near = {1, pages, *range(pg - 2, pg + 3)}
    page_links, last = [], 0
    for n in sorted(x for x in near if 1 <= x <= pages):
        if n - last > 1:
            page_links.append(None)
        page_links.append(n)
        last = n
    params = {"status": status, "q": q, "per_page": per_page, "sort": sort, "dir": direction, "page": pg}

    def link(**changes):
        merged = {**params, **changes}
        return url_for("songs", **{k: v for k, v in merged.items() if v not in ("", None)})

    return dict(rows=rows, counts=counts, status=status, q=q, per_page=per_page, pg=pg, pages=pages,
                total=total, shown_from=shown_from, shown_to=shown_to, page_links=page_links,
                sort=sort, dir=direction, link=link)


@app.get("/songs")
@login_required
def songs():
    rates = {m: processing_rate(m)[0] for m in MODELS}
    times = {m: {"preview": fmt_span(PREVIEW_SECONDS * r + 50), "full": fmt_span(220 * r + 20) + " for a typical song"}
             for m, r in rates.items()}
    return render_template("songs.html", page="songs", title="Songs", models=MODELS, preview_seconds=PREVIEW_SECONDS,
                           preview_time=times[get_settings()["model"]]["preview"], times=times, **songs_context())


@app.get("/songs/live")
@login_required
def songs_live():
    return {"html": render_template("songs_list.html", **songs_context())}


@app.post("/song/reprocess")
@login_required
def song_reprocess():
    f = song_arg()
    g = guide_path(f)
    had = g.exists()
    if had:
        _, kept, note = delete_songs([g])
        if kept:
            flash(note, "error")
            return redirect(request.referrer or url_for("songs"))
    set_state(f.name, status="queued", force=request.form.get("force") == "1")
    wake.set()
    log(f"Queued {f.name}{' (forced)' if request.form.get('force') == '1' else ''} (portal)")
    if had and get_settings()["auto_sync"]:
        sync_in_background("after removing a guide copy")
    flash(f"Queued: {title_of(f)}")
    return redirect(request.referrer or url_for("songs"))


@app.post("/song/tune")
@login_required
def song_tune():
    f = song_arg()
    try:
        tune = parse_tune(request.form)
    except ValueError as e:
        flash(f"Not queued: {e}.", "error")
        return redirect(request.referrer or url_for("songs"))
    kind = "preview" if request.form.get("action") == "preview" else "full"
    if kind == "full":  # only a full run saves the settings to the song; a preview is just a try-out
        with lock:
            song_settings[f.name] = tune
            write_json(SONG_SETTINGS_FILE, song_settings)
        enqueue(f.name, kind)
    else:
        enqueue(f.name, kind, job_settings=tune)
    with lock:
        busy = current["song"]
    when = "after the current song" if busy else "now"
    log(f"Queued {kind} for {f.name}: target {tune['target_db']:g} dB, {MODELS[tune['model']]['short']} (portal)")
    quick = has_stem(f, tune["model"])
    flash(f"{'Preview' if kind == 'preview' else 'Full song'} queued for {title_of(f)}: starts {when}"
          + (", using the stored vocal track (about a minute)" if quick else "") + ". "
          + ("Its settings are saved for this song." if kind == "full" else
             "Nothing is saved until you process the full song."))
    return redirect(request.referrer or url_for("songs"))


@app.post("/song/cancel")
@login_required
def song_cancel():
    """Cancel this song's on-demand jobs: drop queued ones, stop one that's running."""
    f = song_arg()
    dropped = drop_jobs(lambda j: j["name"] == f.name)
    with lock:
        running = current["song"] == f.name and current["kind"] in ("full", "preview")
    if running:
        stop_current_job()
    log(f"Cancelled on-demand work for {f.name} (portal)")
    flash(f"Cancelled for {title_of(f)}." + (" The existing guide copy is unchanged." if dropped or running else "")
          if dropped or running else f"Nothing was queued for {title_of(f)}.")
    return redirect(request.referrer or url_for("songs"))


@app.post("/preview/discard")
@login_required
def preview_discard():
    f = song_arg()
    with lock:
        p = previews.pop(f.name, None)
        write_json(PREVIEWS_FILE, previews)
    if p and p.get("token"):
        for which in ("orig", "guide"):
            (PREVIEW_DIR / f"{p['token']}-{which}.m4a").unlink(missing_ok=True)
    flash(f"Preview discarded for {title_of(f)}. Nothing about the song changed.")
    return redirect(request.referrer or url_for("songs"))


@app.post("/stems/clear")
@login_required
def stems_clear():
    n, size = stems_usage()
    for f in (STEMS_DIR.glob("*.flac") if STEMS_DIR.is_dir() else []):
        f.unlink(missing_ok=True)
    log(f"Cleared {n} stored vocal track(s), {fmt_size(size)} (portal)")
    flash(f"Cleared {n} stored vocal track(s) ({fmt_size(size)}). The next re-tune of each song does a full run again.")
    return redirect(url_for("dashboard"))


@app.post("/song/settings/reset")
@login_required
def song_settings_reset():
    f = song_arg()
    with lock:
        song_settings.pop(f.name, None)
        write_json(SONG_SETTINGS_FILE, song_settings)
    flash(f"{title_of(f)} now uses the global settings again. Its existing guide copy is unchanged.")
    return redirect(request.referrer or url_for("songs"))


@app.post("/queue/remove")
@login_required
def queue_remove():
    job_id = request.form.get("id", "")
    with lock:
        busy = (current["song"], current["kind"])
    removed = drop_jobs(lambda j: j["id"] == job_id and (j["name"], j["kind"]) != busy)
    flash("Removed from the on-demand queue." if removed else "That job has already started or finished.")
    return redirect(request.referrer or url_for("dashboard"))


@app.get("/listen")
@login_required
def listen():
    """Stream a song (original or guide copy) for the player on the Songs page."""
    name = request.args.get("name", "")
    path = SONGS / name
    if not name or Path(name).name != name or is_guide(path):
        abort(404)
    if not path.is_file():  # guide-only song: its original was deleted, so only the guide copy can play
        with lock:
            e = dict(state.get(name, {}))
        guide = SONGS / (e.get("guide") or "")
        if e.get("status") != "original_deleted" or not e.get("guide") or not guide.is_file() \
                or request.args.get("which") != "guide":
            abort(404)
        mime = {".mp4": "audio/mp4", ".webm": "audio/webm"}.get(guide.suffix.lower(), "application/octet-stream")
        return send_file(guide, mimetype=mime, conditional=True, max_age=0)
    if request.args.get("which") == "guide":
        path = guide_path(path)
        if not path.is_file():
            abort(404)
    mime = {".mp4": "audio/mp4", ".webm": "audio/webm", ".mkv": "video/x-matroska"}.get(path.suffix.lower(), "application/octet-stream")
    return send_file(path, mimetype=mime, conditional=True, max_age=0)


@app.get("/preview/<token>/<which>")
@login_required
def preview_file(token, which):
    if which not in ("orig", "guide") or not re.fullmatch(r"[0-9a-f]{20}", token):
        abort(404)
    path = PREVIEW_DIR / f"{token}-{which}.m4a"
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="audio/mp4", conditional=True, max_age=0)


@app.post("/song/delete-guide-only")
@login_required
def delete_guide_only():
    name = request.form.get("name", "")
    with lock:
        e = dict(state.get(name, {}))
    guide = SONGS / (e.get("guide") or "")
    if not name or Path(name).name != name or e.get("status") != "original_deleted" or not e.get("guide"):
        abort(404)
    _, kept, note = delete_songs([guide])
    if kept:
        flash(note, "error")
        return redirect(request.referrer or url_for("songs"))
    drop_state([name])
    log(f"Deleted guide-only song {name} (portal)")
    flash(f"Deleted {title_of(Path(name))}. It's no longer in PiKaraoke.")
    return redirect(request.referrer or url_for("songs"))


@app.post("/song/exclude")
@login_required
def song_exclude():
    f = song_arg()
    g = guide_path(f)
    had = g.exists()
    if had:
        _, kept, note = delete_songs([g])
        if kept:
            flash(note, "error")
            return redirect(request.referrer or url_for("songs"))
    drop_jobs(lambda j: j["name"] == f.name)
    set_state(f.name, status="excluded", reason="guide copy removed in portal" if had else "left out in portal",
              at=time.strftime("%Y-%m-%d %H:%M"))
    log(f"Excluded {f.name} (portal)")
    if had and get_settings()["auto_sync"]:
        sync_in_background("after removing a guide copy")
    flash((f"Guide copy removed and won't be remade: {title_of(f)}." if had else
           f"Left out of the backlog: {title_of(f)}.") + " Use Reprocess or Tune to undo.")
    return redirect(request.referrer or url_for("songs"))


def main():
    if not ADMIN_PW:
        log("WARNING: ADMIN_PW is empty, so the portal has NO login")
    threading.Thread(target=worker, daemon=True).start()
    from waitress import serve
    log(f"Portal listening on port {PORT}")
    serve(app, host="0.0.0.0", port=PORT, threads=4)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--separate":
        separate_child(*sys.argv[2:5])
    else:
        main()

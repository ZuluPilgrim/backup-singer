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

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from jinja2 import DictLoader

# ── Fixed configuration (environment) ─────────────────────────────────────────
SONGS = Path(os.environ.get("SONGS_DIR", "/songs"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
WORK = Path(os.environ.get("WORK_DIR", "/work"))
STATE_FILE = STATE_DIR / "state.json"
SETTINGS_FILE = STATE_DIR / "settings.json"
SECRET_FILE = STATE_DIR / "secret.key"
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
current = {"song": None, "since": None, "proc": None}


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
    """Forget "guide only" records whose guide copy has since been deleted (by hand or in PiKaraoke)."""
    with lock:
        stale = [k for k, e in state.items()
                 if e.get("status") == "original_deleted"
                 and not (e.get("guide") and (SONGS / e["guide"]).exists())]
    if stale:
        drop_state(stale)
        log(f"Forgot {len(stale)} guide-only record(s) whose guide copy no longer exists")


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
    """Time left for all pending songs, or None if nothing is pending."""
    cfg = get_settings()
    rate, measured = processing_rate(cfg["model"])
    rx = skip_regex(cfg["skip_tags"])
    with lock:
        cur = dict(current)
        st = dict(state)
    left, count, current_left = 0.0, 0, None
    for r in rows:
        if r["status"] != "pending":
            continue
        path = SONGS / r["name"]
        if r["name"] == cur["song"]:
            elapsed = time.time() - (cur["since"] or time.time())
            current_left = max(duration_of(path) * rate + 20 - elapsed, 30)
            left += current_left
            count += 1
            continue
        if rx and rx.search(r["title"]) and not st.get(r["name"], {}).get("force"):
            continue  # will be skipped by tag in a moment
        left += duration_of(path) * rate + 20  # + ffmpeg/model overhead per song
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


def process(src, cfg):
    WORK.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmpdir:
        tmp = Path(tmpdir)
        wav = tmp / "input.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-i", str(src), "-vn", "-ac", "2", "-ar", "44100", str(wav)], track=True)
        vocal = separate_vocals(wav, tmp, cfg["model"])

        # Music = original minus the vocal stem. Keeps the music bit-identical
        # to the original rather than using the model's re-synthesised version.
        rest = tmp / "rest.wav"
        run(["ffmpeg", "-y", "-hide_banner", "-i", str(wav), "-i", str(vocal), "-filter_complex",
             "[0:a][1:a]amerge=inputs=2,pan=stereo|c0=c0-c2|c1=c1-c3[a]", "-map", "[a]", str(rest)], track=True)

        v, m = loudness(vocal), loudness(rest)
        what = "lead vocal" if cfg["model"] == "lead" else "vocals"
        if v < -60:
            return "skipped", f"no {what} found"
        gain = (m - cfg["target_db"]) - v
        if gain > -cfg["min_cut_db"]:
            return "skipped", f"{what} already {m - v:.1f} dB under the music"
        gain = max(gain, -cfg["max_cut_db"])
        k = 1 - 10 ** (gain / 20)  # fraction of the vocal stem to take away

        mixed = tmp / "out.mp4"
        run([
            "ffmpeg", "-y", "-hide_banner",
            "-i", str(src), "-i", str(wav), "-i", str(vocal),
            "-filter_complex",
            f"[1:a][2:a]amerge=inputs=2,pan=stereo|c0=c0-{k:.5f}*c2|c1=c1-{k:.5f}*c3,alimiter=limit=0.95[a]",
            "-map", "0:v:0?", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(mixed),
        ], track=True)

        dest = guide_path(src)
        part = dest.with_name("." + dest.name + ".part")  # hidden, so PiKaraoke ignores it until done
        shutil.copyfile(mixed, part)
        os.replace(part, dest)
        return "done", f"{what} turned down {-gain:.1f} dB (target {cfg['target_db']:g} dB, {MODELS[cfg['model']]['short']})"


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


def sync_in_background(reason):
    def go():
        ok, msg = sync_pikaraoke()
        log(f"{msg} ({reason})")
    threading.Thread(target=go, daemon=True).start()


def worker():
    log(f"Backup Singer started: songs={SONGS}, settings={get_settings()}")
    while True:
        for f in song_files():
            cfg = get_settings()  # re-read before every song, so portal changes apply straight away
            if cfg["paused"]:
                break
            key = f.name
            with lock:
                entry = state.get(key)
            if entry and entry.get("status") != "queued":
                continue
            force = bool(entry and entry.get("force"))
            if not force:
                rx = skip_regex(cfg["skip_tags"])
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

            log(f"START {key}")
            dur = duration_of(f)
            CANCEL.clear()
            REQUEUE.clear()
            with lock:
                current.update(song=key, since=time.time())
            t0 = time.time()
            try:
                status, reason = process(f, cfg)
            except Cancelled:
                if REQUEUE.is_set():
                    status, reason = "requeued", "stopped by Stop all; back to pending"
                else:
                    status, reason = "skipped", "stopped in portal (use Reprocess to try again)"
            except subprocess.CalledProcessError as e:
                tail = (e.stderr or "").strip().splitlines()[-5:]
                status, reason = "failed", " | ".join(tail) or str(e)
            except Exception as e:  # keep the loop alive whatever happens
                status, reason = "failed", repr(e)
            secs = round(time.time() - t0)
            with lock:
                current.update(song=None, since=None)
                still_wanted = key in state and state[key].get("status") == "queued" or key not in state
            if still_wanted and status != "requeued":
                set_state(key, status=status, reason=reason, seconds=secs, at=time.strftime("%Y-%m-%d %H:%M"),
                          duration=round(dur, 1), model=cfg["model"])
            log(f"{status.upper()} {key}: {reason} ({secs} s)")
            if status == "done" and get_settings()["auto_sync"]:
                # Rescan straight after each new copy, so it shows up in PiKaraoke
                # without waiting for the whole backlog to finish.
                ok, msg = sync_pikaraoke()
                log(msg)

        wake.wait(POLL)
        wake.clear()


# ── Web portal ────────────────────────────────────────────────────────────────
TEMPLATES = {
    "status.html": """ <h2>Status</h2>
 <p>{% if cur.song %}<span class="st working">Working</span> {{ cur.song }} <span class="mute">({{ cur.mins }} min so far)</span>
  {% if s.paused %}<span class="st excluded">Pausing after this song</span>{% endif %}</p>
 <p class="row">
  <form class="inline" method="post" action="{{ url_for('stop_current') }}" onsubmit="return confirm('Stop processing this song now? It will be marked as skipped. Use Reprocess on the Songs page to try it again later.')"><button class="sm bad">Stop current song</button></form>
  {% if s.paused %}<form class="inline" method="post" action="{{ url_for('resume') }}"><button class="sm">Resume</button></form>
  {% else %}<form class="inline" method="post" action="{{ url_for('stop_all') }}" onsubmit="return confirm('Stop this song AND pause all processing? The song goes back to pending and starts again when you press Resume.')"><button class="sm alt">Stop all (pause)</button></form>{% endif %}
 </p>
 {% elif s.paused %}<p><span class="st excluded">Paused</span> Processing is paused.
  <form class="inline" method="post" action="{{ url_for('resume') }}"><button class="sm">Resume</button></form></p>
 {% else %}<p><span class="st done">Idle</span> Waiting for new songs.</p>{% endif %}
 {% if eta %}<p><b>{{ eta.songs }} song{{ 's' if eta.songs != 1 }} to go: about {{ eta.left }}</b> ({{ eta.finish }}){% if s.paused and not cur.song %} once resumed{% endif %}
  {% if eta.current_left %}<br>Approximate time to completion for current song: <b>{{ eta.current_left }}</b> ({{ eta.current_finish }}){% endif %}
  <br><small>{{ eta.basis }}. Songs with a skip tag aren't counted.</small></p>{% endif %}
 <div class="stats">
  {% for k in ['done','pending','skipped','failed','excluded'] %}<div><b>{{ counts[k] }}</b><a href="{{ url_for('songs', status=k) }}" style="color:inherit">{{ k }}</a></div>{% endfor %}
  <div><b>{{ orphans }}</b>orphaned copies</div>
  {% if guide_only %}<div><b>{{ guide_only }}</b>guide only</div>{% endif %}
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
 label{display:block;margin:.6rem 0 .2rem;font-weight:600} small,.mute{color:var(--mute)}
 select,input[type=number],input[type=text],input[type=password],input[type=search]{background:#1b2020;color:var(--fg);border:1px solid #556;border-radius:5px;padding:.45rem .6rem;width:100%;max-width:420px}
 button,.btn{background:var(--acc);color:#012;border:0;border-radius:5px;padding:.45rem .9rem;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block}
 button.alt{background:#556;color:#fff} button.bad{background:var(--bad);color:#fff} button.sm{padding:.25rem .55rem;font-size:.85rem}
 form.inline{display:inline} .row{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
 .flash{padding:.6rem .9rem;border-radius:6px;margin-bottom:.8rem;background:#24443c} .flash.error{background:#5a2626}
 table{width:100%;border-collapse:collapse} th,td{text-align:left;padding:.45rem .4rem;border-bottom:1px solid #445;vertical-align:top}
 .st{font-weight:700;text-transform:uppercase;font-size:.78rem;padding:.12rem .4rem;border-radius:4px;white-space:nowrap}
 .done{background:#1d5c4c}.skipped{background:#555}.failed{background:var(--bad)}.queued,.pending{background:var(--warn);color:#222}.excluded{background:#444;color:#bbb}.working{background:var(--bar)}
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

    "songs.html": """{% extends "base.html" %}{% block body %}
<h1>Songs</h1>
<div class="card">
 <form method="get" class="row"><input type="hidden" name="status" value="{{ status }}">
  <input type="search" name="q" value="{{ q }}" placeholder="Search titles…"><button class="alt">Search</button></form>
 <p class="filters">{% for k in ['all','done','pending','skipped','failed','excluded'] %}
  <a href="{{ url_for('songs', status=k, q=q) }}" class="{{ 'on' if status==k }}">{{ k }} ({{ counts[k] }})</a>{% endfor %}</p>
 <table><thead><tr><th>Song</th><th>Status</th><th></th></tr></thead><tbody>
 {% for r in rows %}<tr>
  <td>{{ r.title }}<br><small>{{ r.reason }}{% if r.seconds %} · {{ r.seconds }} s{% endif %}{% if r.at %} · {{ r.at }}{% endif %}</small></td>
  <td><span class="st {{ r.status }}">{{ r.status }}</span></td>
  <td style="white-space:nowrap">
   <form class="inline" method="post" action="{{ url_for('song_reprocess') }}"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm" title="Delete any guide copy and process again">Reprocess</button></form>
   {% if r.status == 'skipped' %}<form class="inline" method="post" action="{{ url_for('song_reprocess') }}"><input type="hidden" name="name" value="{{ r.name }}"><input type="hidden" name="force" value="1">
    <button class="sm alt" title="Process even though it has a skip tag">Force</button></form>{% endif %}
   {% if r.has_guide or r.status != 'excluded' %}<form class="inline" method="post" action="{{ url_for('song_exclude') }}" onsubmit="return confirm('Remove the guide copy and never make one for this song?')"><input type="hidden" name="name" value="{{ r.name }}">
    <button class="sm bad" title="Delete the guide copy and don't make it again">Remove copy</button></form>{% endif %}
  </td></tr>
 {% else %}<tr><td colspan="3" class="mute">No songs here.</td></tr>{% endfor %}
 </tbody></table>
</div>{% endblock %}""",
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
    with lock:
        st = dict(state)
        busy = current["song"]
    rows = []
    for f in reversed(song_files()):  # newest first
        e = st.get(f.name, {})
        status = e.get("status", "pending")
        if status == "queued":
            status = "pending"
        if f.name == busy:
            status, reason = "pending", "processing now…"
        else:
            reason = e.get("reason", "waiting" if status == "pending" else "")
        rows.append({"name": f.name, "title": title_of(f), "status": status, "reason": reason,
                     "seconds": e.get("seconds"), "at": e.get("at"), "has_guide": guide_path(f).exists()})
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
        cur = {"song": current["song"],
               "mins": round((time.time() - current["since"]) / 60, 1) if current["since"] else 0}
    return {"s": get_settings(), "cur": cur, "counts": counts_of(rows), "orphans": len(orphan_guides()),
            "guide_only": len(kept_guides() - {None}), "deletable": len(deletable_originals()),
            "eta": estimate(rows)}


def recent_log(n=40):
    return "\n".join(list(LOG)[:n])


@app.get("/")
@login_required
def dashboard():
    return render_template("dashboard.html", page="dash", models=MODELS, log=recent_log(), **status_context())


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
    gone = []
    for f in deletable_originals():
        g = guide_path(f)
        if not g.exists():
            continue
        f.unlink(missing_ok=True)
        set_state(f.name, status="original_deleted", guide=g.name, reason="original deleted in portal, guide copy kept",
                  at=time.strftime("%Y-%m-%d %H:%M"))
        gone.append(f.name)
    log(f"Deleted {len(gone)} originals, kept their guide copies (portal)")
    if gone and get_settings()["auto_sync"]:
        sync_in_background("after deleting originals")
    flash(f"Deleted {len(gone)} original(s). Their guide copies are kept.")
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
    gone = orphan_guides()
    for g in gone:
        g.unlink(missing_ok=True)
    log(f"Removed {len(gone)} orphaned guide copies (portal)")
    if gone and get_settings()["auto_sync"]:
        sync_in_background("after removing orphans")
    flash(f"Removed {len(gone)} orphaned guide copies.")
    return redirect(url_for("dashboard"))


@app.post("/reprocess-all")
@login_required
def reprocess_all():
    with lock:
        excluded = {k for k, e in state.items() if e.get("status") == "excluded"}
    removed = 0
    for f in song_files():
        if f.name in excluded:
            continue
        g = guide_path(f)
        if g.exists():
            g.unlink()
            removed += 1
    n = drop_where(lambda e: e.get("status") not in ("excluded", "original_deleted"))
    log(f"Reprocess all: removed {removed} guide copies, {n} songs queued (portal)")
    if removed and get_settings()["auto_sync"]:
        sync_in_background("after reprocess all")
    flash(f"Removed {removed} guide copies. Every song will be processed again with the current settings.")
    return redirect(url_for("dashboard"))


@app.get("/songs")
@login_required
def songs():
    status = request.args.get("status", "all")
    q = request.args.get("q", "").strip()
    rows = song_rows()
    counts = counts_of(rows)
    if status != "all":
        rows = [r for r in rows if r["status"] == status]
    if q:
        rows = [r for r in rows if q.lower() in r["title"].lower()]
    return render_template("songs.html", page="songs", title="Songs", rows=rows, counts=counts, status=status, q=q)


@app.post("/song/reprocess")
@login_required
def song_reprocess():
    f = song_arg()
    g = guide_path(f)
    had = g.exists()
    if had:
        g.unlink()
    set_state(f.name, status="queued", force=request.form.get("force") == "1")
    wake.set()
    log(f"Queued {f.name}{' (forced)' if request.form.get('force') == '1' else ''} (portal)")
    if had and get_settings()["auto_sync"]:
        sync_in_background("after removing a guide copy")
    flash(f"Queued: {title_of(f)}")
    return redirect(request.referrer or url_for("songs"))


@app.post("/song/exclude")
@login_required
def song_exclude():
    f = song_arg()
    g = guide_path(f)
    had = g.exists()
    if had:
        g.unlink()
    set_state(f.name, status="excluded", reason="guide copy removed in portal", at=time.strftime("%Y-%m-%d %H:%M"))
    log(f"Excluded {f.name} (portal)")
    if had and get_settings()["auto_sync"]:
        sync_in_background("after removing a guide copy")
    flash(f"Guide copy removed and won't be remade: {title_of(f)}. Use Reprocess to undo.")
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

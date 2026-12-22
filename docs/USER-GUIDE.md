# Backup Singer: user guide

This guide covers everything in the portal and how to get the guide vocal you want. For installation, see [INSTALL.md](INSTALL.md).

- [How it works](#how-it-works)
- [The two vocal models](#the-two-vocal-models)
- [The target level, in plain terms](#the-target-level-in-plain-terms)
- [Dashboard](#dashboard)
- [Songs page](#songs-page)
- [Tuning a single song](#tuning-a-single-song)
- [Quick re-tunes (stored vocal tracks)](#quick-re-tunes-stored-vocal-tracks)
- [Skip tags](#skip-tags)
- [Keeping only the guide versions](#keeping-only-the-guide-versions)
- [Where things are stored](#where-things-are-stored)
- [Troubleshooting](#troubleshooting)

---

## How it works

For every song PiKaraoke downloads, Backup Singer:

1. separates the singing from the music with an AI model ([see below](#the-two-vocal-models))
2. measures how loud the vocal is compared with the music
3. turns the vocal down just enough to sit at your **target** level under the music
4. saves **`Title (Guide Vocal).mp4`** next to the original, with the same video, and asks PiKaraoke to rescan

The original song is never changed. The music in the guide copy is the original music: the vocal is subtracted from the original audio, rather than the music being rebuilt by the model.

Each song only ever has **one** guide copy. Re-tuning replaces it under the same name, so PiKaraoke keeps it as the same song. Any file with `(Guide Vocal)` in its name is never processed again, so don't remove that part if you rename a guide copy.

## The two vocal models

You choose the model in **Settings** as the default for all songs, or per song in **Tune…**.

### Lead vocal only: Mel-Band RoFormer karaoke (default)

- **What it does:** takes out the **lead singer only**. Backing vocals, harmonies and choirs stay at full volume with the band. This is the same idea as the "AI vocal removal" on some karaoke speakers.
- **Why it's the default:** a guide vocal is most useful when the lead is just quiet enough to follow while everything that makes the song feel full stays in place. The harmonies on a chorus are part of the backing track.
- **The model:** a Mel-Band RoFormer trained for karaoke by *aufr33* and *viperx*, run through `python-audio-separator`. The download is about 870 MB, done once.
- **Speed:** **slow on CPU**, about **7 to 8 times the song's length** on a 4-core machine, so 20 to 30 minutes for a typical song. Its peak memory use is about 3 to 4 GB.
- **Where it struggles:** duets (which voice is "lead"?), a lead that's double-tracked or harmonised with itself, and backing vocals mixed as loud and central as the lead. In those cases a bit of lead can stay, or a bit of backing can go.

### All vocals: Demucs

- **What it does:** takes out **every voice**, lead and backing together, and turns them all down as one.
- **The model:** Meta's Hybrid Transformer Demucs (`htdemucs`), a well-known general music separator. The download is about 80 MB.
- **Speed:** **several times faster** than lead only. The portal shows its estimate once it has measured your machine.
- **When to choose it:**
  - songs with **no real backing vocals**, where both models give a similar result, so the faster one wins
  - songs where the backing vocals **would carry the tune** too much, and you want all singing quiet
  - working through a big backlog faster
  - duets, where turning both voices down equally can sound more natural than the lead model's guess

### Switching between them

- Each song's **stored vocal track** is kept per model. Switching a song to the other model needs one full run with that model. After that, re-tunes with either model are quick.
- Changing the global model only affects songs processed afterwards. Use **Reprocess all** to redo the existing copies, or **Tune…** for single songs.

## The target level, in plain terms

**Target** is how far *under the music* the vocal ends up, in decibels (dB). It's a **level to aim for, not a fixed cut**. A song with a loud vocal gets a big cut, and one whose vocal is already quiet gets a small cut or none. So all your guide copies sound about equally "guided".

Every **10 dB sounds about half as loud** to the ear:

| Target | The vocal sounds… | Good for |
|---|---|---|
| 0 | as loud as the music | (the original) |
| 6 | about 2/3 as loud | a strong guide, for songs people half know |
| 10 | about half as loud | **balanced (default)** |
| 15 | about 1/3 as loud | a faint hint |
| 20 | about a quarter as loud | barely there |
| 30+ | almost gone | near-karaoke |

- **Minimum cut:** if a song needs less cut than this to reach the target, no copy is made, because it wouldn't sound any different. Previews ignore it.
- **Maximum cut:** a safety limit. The vocal is never turned down by more than this.

**Tip:** to hear the effect clearly the first time, preview a song at 20 or 30 dB.

## Dashboard

### Status

- **Working / Idle / Paused**: what's happening now. While a song is processing you'll see:
  - **Stop current song**: stops at once. A backlog song is marked *skipped* (Reprocess brings it back). An on-demand song simply stops, and its old guide copy is unchanged.
  - **Stop all (pause)**: stops the current song, clears the on-demand queue and pauses the backlog. The stopped backlog song goes back to *pending*.
  - **Resume**: shown instead of Stop all while paused.
- **Next, on demand**: Tune jobs waiting their turn, with **×** to remove one.
- **Time to go**: *"N songs to go: about X (finish time)"* and the time left for the current song. The estimate learns from songs actually processed on your machine. Quick re-tunes and previews aren't used to work out the speed.
- **Counts**: done, pending, skipped, failed, excluded, orphaned copies and guide only. Click a count to see those songs.
- The card refreshes itself every 15 seconds.

### Settings

These are the global defaults: target, minimum and maximum cut, model, skip tags, auto-rescan, and pause. **Changes apply from the next song, with no restart.** Songs with their own Tune settings keep them. **Reset to compose defaults** goes back to the values in `compose.yaml`.

### Actions

- **Rescan PiKaraoke library**: asks PiKaraoke to pick up new or removed files. This normally happens automatically after each song.
- **Retry failed**: queues failed songs again.
- **Re-check skipped**: useful after changing the skip tags or the minimum cut.
- **Remove orphaned copies**: deletes guide copies whose original has gone, for example after you delete a song in PiKaraoke.
- **Clear stored vocal tracks**: frees the space used for quick re-tunes ([see below](#quick-re-tunes-stored-vocal-tracks)).
- **Reprocess all**: deletes all guide copies and redoes every song with its current settings. Excluded and guide-only songs are left alone.
- **Delete originals that have a guide copy**: see [Keeping only the guide versions](#keeping-only-the-guide-versions).

### Recent activity

The latest log lines: `START`, `DONE`, `SKIP`, `FAILED`, previews and rescans.

## Songs page

Each original song has one row, newest first. Use the search box or the status filters to find songs. Songs whose original was deleted with *Delete originals* are listed as **GUIDE ONLY**, and the **guide only** filter shows just those. See [Keeping only the guide versions](#keeping-only-the-guide-versions).

- **Sorting:** click the **Song** or **Status** column heading to sort by it, and click again to reverse (▲ / ▼). Sorting by status puts PROCESSING first, then QUEUED, PENDING, FAILED, DONE, SKIPPED and EXCLUDED, with songs A–Z within each group. **newest first** next to the Song heading goes back to the default order.
- **Pages:** the list shows **20 songs per page** by default. Choose **Songs per page** (10, 20, 50, 100 or All) on the heading row, and use the page numbers and **Prev / Next** at the bottom.
- Your sort order and page size are remembered, and they're kept when you filter or search.
- **Live updates:** the list updates itself every 10 seconds without reloading the page, so your page and scroll position stay put. It pauses while the Tune pop-up is open or a preview is playing. The player bar keeps playing through updates.

**Status labels:**

| Label | Meaning |
|---|---|
| **PROCESSING** | being worked on right now, either backlog or on demand |
| **QUEUED** | waiting in the on-demand queue (a Tune job), so it runs before the backlog |
| **PENDING** | waiting in the backlog |
| **DONE** | guide copy made. The line underneath says how much the vocal was turned down. |
| **GUIDE ONLY** | the original was deleted with *Delete originals*, so only the guide copy is left. These rows have **▶ Guide** and **Delete song**, which removes the last copy from PiKaraoke. They have no Tune or Reprocess, because they need the original. |
| **SKIPPED** | no copy needed or wanted: a skip tag, the vocal already quiet enough, no vocal found, or stopped with *Stop current song* |
| **FAILED** | something went wrong. The line underneath shows the error. **Retry failed** on the dashboard tries again. |
| **EXCLUDED** | left out with *Remove copy* or *Don't process* |

A **preview** doesn't change the label. It only adds the preview box under the song. The filters only show statuses that currently have songs.

**Listening:** **▶ Original** plays the original song, and **▶ Guide** plays its guide copy (shown when one exists). They play in a player bar at the bottom of the page, with a **Stop** button. Only one thing plays at a time: starting a song or a preview pauses whatever else was playing. Playback is audio only.

- The play buttons are greyed out while a song is **PROCESSING**.
- If the song you're listening to starts processing, playback stops, a note says why, and the buttons grey out. Processing isn't held up.

**Badges:**

- **custom: 20 dB**: this song has its own settings from a full Tune.
- **quick re-tune**: its vocal track is stored for its model, so re-tunes take about a minute.
- **on demand: queued / working**: a Tune job for this song is waiting or running.

**Buttons:**

- **Tune…**: opens the tuning pop-up ([see below](#tuning-a-single-song)).
- **Reprocess**: deletes the guide copy and processes the song again with its current settings, in backlog order.
- **Force**: shown for skipped songs. Processes the song despite a skip tag.
- **Remove copy**: shown when a guide copy exists. Deletes it and doesn't make another (the song becomes *excluded*).
- **Don't process**: shown for pending songs without a copy. Leaves the song out of the backlog.
- **Cancel tune**: shown when a Tune job is queued or running. Cancels it, and the existing guide copy stays as it is.

Reprocess or Tune brings back an excluded song.

## Tuning a single song

Click **Tune…** on a song. The pop-up shows the song's own settings, or the global ones if it has none: **Target**, **Minimum cut**, **Maximum cut** and **Which vocals**. The buttons show how long each option will take for that song.

- **Preview 45 s**: processes a 45-second clip from about a third of the way in, where the vocals usually are. **Original** and **Guide** players then appear under the song, so you can compare the same clip both ways. **A preview saves nothing.** Then:
  - **Process full song with these settings** keeps it, or
  - **Discard preview** throws it away. The song isn't changed.
- **Process full song**: makes the full guide copy with these settings, and **saves them for this song** (the *custom* badge).
- **Reset this song to the global settings** (shown for custom songs): forgets the song's own settings. Its existing guide copy isn't changed until it's processed again.

**How Tune jobs run:**

- **After the current song** finishes, and **before the backlog**, in the order you asked for them.
- **Even while the backlog is paused.** Pause holds the backlog only.
- **Skip tags are ignored.** You can tune a "(Normal)" or "Karaoke" song deliberately.
- **No gap in PiKaraoke:** the old guide copy stays playable until the new one is ready, then it's swapped in one step.
- Each re-tune starts again from the **original** song. Small changes never stack up or lose quality.

Songs whose original was deleted (*guide only*) can't be tuned, because there's nothing left to start from.

## Quick re-tunes (stored vocal tracks)

The slow part of processing is separating the vocal. After a song's first **full** run, Backup Singer stores its separated vocal track (FLAC, about 20 MB per song, per model). From then on:

- **re-tunes and previews with the same model only remix**, which takes about a minute
- Reprocess and Reprocess all are quick too

**Clear stored vocal tracks** on the dashboard frees the space. After that, the next run of each song is slow again. Tracks are also removed when you delete an original. If PiKaraoke re-downloads a song, it's treated as a new file and separated again.

## Skip tags

Songs with a **skip tag** in the title are left alone by the backlog. The default tags are `Karaoke, Instrumental, (Normal)`.

- The match is on whole words, in any case. **Brackets count**, so `(Normal)` matches "Song (Normal)" but not "The New Normal".
- Rename a song in PiKaraoke and add **(Normal)** to keep it untouched. Tag it before it's processed, about 2 minutes after download. Otherwise, delete its copy with **Remove copy**.
- Renaming a song gives it a new file name, so it's processed again unless it has a skip tag.
- **Tune…** and **Force** ignore skip tags on purpose.

## Keeping only the guide versions

**Delete originals that have a guide copy** (dashboard, at the bottom of Actions) permanently deletes the **original** of every song with a finished guide copy, so PiKaraoke only lists the guide versions.

- You have to **type DELETE** to confirm.
- Songs without a guide copy (karaoke, instrumental, skipped, pending or failed songs) and the song being processed are never touched.
- The kept copies show as **guide only** on the dashboard and are never treated as orphans.
- **What you'll see afterwards:** the dashboard counts the deleted songs under **guide only**, and *done* and *pending* drop by the same number. If you delete every original, the dashboard shows **Idle** with all other counts at 0, which is expected. Guide-only songs are listed on the Songs page under the **guide only** filter (also linked from the dashboard count), with **▶ Guide** to play them and **Delete song** to remove them from PiKaraoke completely. They can't be tuned there, because tuning needs the original.
- New songs that PiKaraoke downloads afterwards are processed as usual. Run *Delete originals* again later to remove their originals too.
- After this, those songs **can't be re-tuned** directly, because tuning always starts from the original. So settle on your target first. To re-tune one later:
  1. **Download the same song again** in PiKaraoke (*Add New*, ideally the same YouTube result, so it gets the same name).
  2. It reappears on the **Songs** page as *done* ("original downloaded again"), and **Tune…** works as normal. The first re-tune is a full run, because its stored vocal track was removed with the original.
  3. When you're happy with it, run **Delete originals** again.
- It's permanent. There's no recycle bin.
- Deletions go through PiKaraoke's own admin delete, so its song list updates straight away. A song that's queued or playing in PiKaraoke is kept, and the message tells you.

## Where things are stored

All inside the Backup Singer stack folder:

| Path | What |
|---|---|
| `data/state/state.json` | each song's status and history |
| `data/state/settings.json` | portal settings (these win over `compose.yaml`) |
| `data/state/song_settings.json` | per-song Tune settings |
| `data/state/ondemand.json` | the on-demand queue (survives restarts) |
| `data/state/previews/` | preview clips |
| `data/cache/models/` | downloaded AI models |
| `data/cache/stems/` | stored vocal tracks for quick re-tunes |

Guide copies live in PiKaraoke's songs folder, next to the originals.

## Troubleshooting

- **A guide copy doesn't show in PiKaraoke:** press **Rescan PiKaraoke library**. If the message is red, check that `PIKARAOKE_ADMIN_PW` in `.env` matches PiKaraoke's admin password, and that `PIKARAOKE_URL` is `http://pikaraoke:5555`, its internal address rather than your public URL.
- **The counts look wrong after deleting files by hand:** the portal tidies up records whose files are gone. For a full reset, use **Reprocess all** rather than deleting files.
- **Everything is very slow:** that's normal for *lead only* on CPU. Let a backlog run overnight, use **Tune… → Preview** for quick checks, or choose *all vocals* for speed.
- **Permission errors in the log:** the `data` folders and PiKaraoke's songs folder must be owned by uid 1000. See [INSTALL.md](INSTALL.md), step 3.
- **The portal has no login:** `PIKARAOKE_ADMIN_PW` is empty, and the log warns about this at start-up.
- **Deleted songs still show in PiKaraoke, and its log says "Song scan halted: too many songs missing":** PiKaraoke refuses to drop more than half its library in one scan, in case a drive has failed. Backup Singer avoids this by deleting songs **through PiKaraoke's own admin delete**, one at a time. If files were deleted by hand, or by a version before 2026-12-23, clear the stale entries from PiKaraoke's database. This makes a backup first, then removes only entries whose file is gone:
  ```bash
  sudo docker exec pikaraoke /app/.venv/bin/python -c "
  import os, sqlite3
  db = '/home/pikaraoke/.pikaraoke/pikaraoke.db'
  con = sqlite3.connect(db)
  bak = sqlite3.connect(db + '.bak-before-cleanup'); con.backup(bak); bak.close()
  con.execute('PRAGMA foreign_keys=ON')
  paths = [r[0] for r in con.execute('SELECT file_path FROM songs')]
  gone = [p for p in paths if not os.path.exists(p)]
  con.executemany('DELETE FROM songs WHERE file_path = ?', [(p,) for p in gone]); con.commit()
  print(len(gone), 'missing entries removed')
  "
  sudo docker restart pikaraoke
  ```
  Play history is kept.
- **"PiKaraoke couldn't be reached … NOT deleted":** for bulk deletions, Backup Singer won't delete behind PiKaraoke's back, because that's what trips the check above. Start PiKaraoke and try again. Single songs are deleted directly if PiKaraoke is down.

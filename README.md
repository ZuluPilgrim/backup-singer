<img src="static/favicon.svg" width="72" alt="" align="right">

# Backup Singer

**A guide-vocal sidecar for [PiKaraoke](https://github.com/vicwomg/pikaraoke).**

Most YouTube karaoke tracks either have no vocals or have the full original vocals. Backup Singer sits beside PiKaraoke and makes a **guide-vocal** copy of each song: the lead singer is turned down to a quiet guide you can follow, while the music and, by default, the backing vocals stay as they were.

It runs as its own container and only shares PiKaraoke's songs folder. PiKaraoke itself is never modified.

> Backup Singer is an independent project. It is not affiliated with or endorsed by PiKaraoke or its author.

## How it works

1. PiKaraoke downloads a song into its songs folder as usual.
2. Backup Singer notices the new file and separates out the vocal with an AI source-separation model:
   - **Lead only** (default): a Mel-Band RoFormer *karaoke* model takes out just the lead vocal. Backing vocals and harmonies stay with the music.
   - **All vocals**: Demucs takes out every voice.
3. It measures how loud the vocal is compared with the music, and turns it down only as far as needed to sit at your **target** level. Songs with loud vocals get a big cut, songs with quiet vocals a small one or none, so every guide-vocal song ends up sounding about the same.
4. It saves `Title (Guide Vocal).mp4` next to the original, with the video untouched, and asks PiKaraoke to rescan its library.

Songs whose titles contain a **skip tag** (default `Karaoke`, `Instrumental` and `(Normal)`) are left alone.

## The portal

A small web page, protected by PiKaraoke's admin password, where you can:

- change the target level, cut limits, model and skip tags **live, with no restart**
- pause and resume processing, **stop the current song** straight away, or **Stop all**, which stops the current song and pauses everything. The stopped song returns to pending.
- **keep only the guide versions**: delete the originals of songs that have a finished guide copy, with a typed confirmation. Songs without a guide copy are never touched.
- see an **estimated finish time** for the backlog, learned from your own machine
- see every song's status (done, pending, skipped, failed or excluded) and why
- **Tune a single song on demand.** Its **Tune…** button opens a pop-up with target, cut limits and model. You can then:
  - **Preview** about 45 seconds (from a third of the way in) and compare original and guide in the browser, in a few minutes rather than the 20 to 30 a full song takes
  - **Process the full song**

  On-demand jobs run after the current song, ahead of the backlog, even while the backlog is paused. They ignore skip tags. A **preview saves nothing**: keep it with *Process full song with these settings*, or throw it away with **Discard preview**. A **full** tune saves its settings for that song (shown with a *custom* badge), and Reprocess and Reprocess all use them. **Cancel tune** drops a queued tune or stops a running one. The old guide copy stays playable until the new one is ready.
- **Quick re-tunes.** After a song's first full run, its separated vocal track is stored (FLAC, about 20 MB per song, in `data/cache/stems`). Re-tunes and previews with the same model then only remix, which takes about a minute rather than 20 to 30. **Clear stored vocal tracks** on the dashboard frees the space.
- use the other per-song buttons: **Reprocess**, **Force** (process despite a skip tag) and **Remove copy**
- use the bulk actions: rescan PiKaraoke, retry failed, re-check skipped, remove orphaned copies and reprocess all
- read the recent activity log

## Requirements

- PiKaraoke **1.23 or newer**, running in Docker (the official `vicwomg/pikaraoke` image) with an **admin password** set
- Docker with Compose v2
- CPU only, no GPU needed. It's **slow**: measured on a 4-core VM with 3 cores given to Backup Singer, *lead only* takes about **7 to 8 times the song's length**, so 20 to 30 minutes for a 3 to 4 minute song. *All vocals* (Demucs) is several times faster. Each song is only processed once, so let a backlog run overnight. The portal shows an estimated finish time, learned from your own machine.
- **6 GB of RAM** available to the container (the lead model peaks at around 3 to 4 GB)
- About 4 GB of disk for the image, plus the model download (about 870 MB for lead only, about 80 MB for Demucs), plus about 20 MB per song for stored vocal tracks

## Quick start

Backup Singer runs as its **own Compose stack**, next to PiKaraoke's. PiKaraoke's compose file doesn't change.

```bash
cd ~/docker/stacks                     # wherever you keep your stacks
git clone https://github.com/ZuluPilgrim/backup-singer.git
cd backup-singer
mkdir -p data/state data/cache         # create these yourself so they're not owned by root
cp compose.example.yaml compose.yaml   # yours to edit; git-ignored
cp .env.example .env                   # fill in; git-ignored
```

1. In `.env`, set:
   - `PIKARAOKE_ADMIN_PW`: the same password as PiKaraoke's `--admin-password`
   - `PIKARAOKE_SONGS`: the **absolute** path to PiKaraoke's songs folder
   - `PIKARAOKE_NETWORK`: PiKaraoke's Docker network (find it with `docker network ls`, usually `<pikaraoke folder>_default`)
2. Build and start it:
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```
3. Open `http://<host>:5556` and log in with the PiKaraoke admin password. Press **Rescan PiKaraoke library**. It should report *sync started*.

Both containers run as **uid 1000**, the same as the PiKaraoke image, so they can both write to the songs folder. For the full walkthrough, including private-repo deploy keys and a reverse proxy, see [docs/INSTALL.md](docs/INSTALL.md).

## Settings

The environment values in compose are the **defaults**. Once you save settings in the portal, they're stored in `data/state/settings.json` and take priority. **Reset to compose defaults** goes back to the compose values.

| Setting | Default | What it does |
|---|---|---|
| `VOCAL_MODEL` | `lead` | `lead` = lead vocal only (Mel-Band RoFormer karaoke). `all` = every voice (Demucs). |
| `TARGET_DB` | `10` | How far under the music the vocal sits. Every 10 dB sounds about half as loud. 6 = strong guide · 10 = balanced · 15 = faint · 20 = barely there. |
| `MIN_CUT_DB` | `2` | If a song needs less cut than this, no copy is made. |
| `MAX_CUT_DB` | `40` | The vocal is never turned down by more than this. |
| `SKIP_TAGS` | `Karaoke,Instrumental,(Normal)` | Titles containing any of these, as a whole word in any case, are left alone. Brackets count. |
| `AUTO_SYNC` | `true` | Asks PiKaraoke to rescan after new copies are made. |
| `ROFORMER_OVERLAP` | `2` | 2 is the fastest. 4 is the model's own setting: slightly cleaner, about 1.7 times slower. |
| `PREVIEW_SECONDS` | `45` | Length of a Tune preview. |
| `STEMS_DIR` | `/cache/stems` | Where stored vocal tracks are kept (inside the `data/cache` mount). |
| `ADMIN_PW` | from `.env` | Portal login, also used to trigger PiKaraoke's library sync. |
| `PIKARAOKE_URL` | `http://pikaraoke:5555` | How Backup Singer reaches PiKaraoke on the compose network. |

## Serving the portal over HTTPS

Backup Singer is meant for use **inside your home network**. The portal itself speaks plain HTTP on port 5556, which is fine on a trusted LAN. If you'd like a proper hostname and HTTPS, even on the LAN, put it behind a reverse proxy such as [Nginx Proxy Manager](https://nginxproxymanager.com/) (NPM), Caddy or Traefik:

- **NPM example:** add a proxy host such as `backup-singer.example.com`, with scheme `http`, forward host `<docker host IP>`, port `5556`. Choose your SSL certificate and turn on **Force SSL**. Give the hostname a local DNS record that points to the proxy.
- No WebSocket support is needed. The portal is plain HTTP forms.
- Do the same for PiKaraoke itself. PiKaraoke **does** need WebSocket support turned on in the proxy.
- If the proxy is also reachable from outside, restrict the portal host to your LAN, for example with an NPM access list. It's an admin tool, not something for guests.

## Security notes

- The portal has a login, but it's meant for your **LAN or a reverse proxy**. Don't expose port 5556 directly to the internet.
- If `ADMIN_PW` is empty, the portal runs with **no login**, and the log warns you about it.
- The portal can only delete `(Guide Vocal)` copies. It never deletes or changes your original songs.
- No Docker socket is mounted. Library rescans go through PiKaraoke's own admin endpoint.
- Session cookies are signed with a random key stored in `data/state/secret.key`. Changing the admin password logs everyone out.

## Limitations

- Separation isn't perfect. Duets, a doubled lead, or backing vocals mixed loud and centre can leave some lead behind or take some backing with it.
- It's slow on CPU, so prepare songs ahead of a party rather than on the night.
- Changing the global target or model only affects songs processed afterwards. Use **Reprocess all** to redo the existing copies, or **Tune…** for one song. Songs with their own settings keep them.
- Renaming a song in PiKaraoke gives it a new filename, so it gets processed again unless it has a skip tag.
- After **Delete originals**, those songs can't be reprocessed or re-tuned without downloading them again. Don't remove "(Guide Vocal)" from a kept copy's name either, or it will be treated as an original and turned down a second time.

## Credits and licences

Backup Singer is released under the [MIT licence](LICENSE). It doesn't include or modify code from the projects below. It uses them as separate programs or libraries, or talks to them over HTTP.

| Project | Used for | Licence |
|---|---|---|
| [PiKaraoke](https://github.com/vicwomg/pikaraoke) by vicwomg | The karaoke server this works alongside (via its admin HTTP endpoints) | See the PiKaraoke repository |
| [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) by Nomad Karaoke | Runs the separation models | MIT |
| [Ultimate Vocal Remover](https://github.com/Anjok07/ultimatevocalremovergui) (Anjok07 and aufr33) | Model architectures and the community model collection that audio-separator builds on | MIT |
| Mel-Band RoFormer karaoke model by **aufr33** and **viperx** | Lead-vocal separation (`mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt`) | Model weights belong to their authors. They're downloaded at runtime and **not redistributed** by this project. |
| [Demucs](https://github.com/facebookresearch/demucs) by Meta AI Research | All-vocal separation (`htdemucs`) | MIT |
| [Mel-Band RoFormer](https://arxiv.org/abs/2310.01809) by Ju-Chiang Wang, Wei-Tsung Lu and Minz Won | The model architecture | Research paper |
| [FFmpeg](https://ffmpeg.org/) | Audio extraction, loudness measurement and mixing | LGPL/GPL |
| [PyTorch](https://pytorch.org/), [Flask](https://flask.palletsprojects.com/), [Waitress](https://github.com/Pylons/waitress) | Runtime, web portal | BSD-style |

Thanks to the PiKaraoke community for the long-running discussions about vocal removal that inspired this.

## How this was made

Backup Singer was designed by ZuluPilgrim and written with the help of an AI assistant (Anthropic's Claude). It was reviewed and tested by a human on real hardware before release. Please report any problems as issues.

## A note on content

Backup Singer processes songs that you've already downloaded with PiKaraoke, for private use. You're responsible for making sure your use of any music complies with the relevant terms and copyright law where you live.

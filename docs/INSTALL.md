# Installing Backup Singer (detailed guide)

> Written while doing a real install on a Proxmox VM (Ubuntu, Docker, 4 cores, 11 GB RAM) that already ran PiKaraoke in Docker. The notes under each step are what came up on that install.

## Step 1: Check the prerequisites

On the Docker host that runs PiKaraoke:

```bash
docker compose version && nproc && free -h && df -h ~ && sudo docker inspect pikaraoke --format '{{.Config.Image}} {{.State.Status}}'
```

You need:

- Docker Compose **v2**
- **4 or more** CPU cores is recommended
- **6 GB or more** of free RAM
- **10 GB or more** of free disk (the image is about 4 GB, plus models and guide copies)
- PiKaraoke running from `vicwomg/pikaraoke`, version **1.23 or newer**

**Notes from the test install:**

- If your user isn't in the `docker` group, `docker inspect` needs `sudo` and asks for your password. Nothing shows while you type it.
- The test host had 4 cores and 11 GB of RAM, with 5.5 GB available. That's enough for the lead model, which peaks at about 3 to 4 GB, but avoid running other heavy jobs while a backlog is processing.
- `latest` is fine for the image tag. Check the version in the PiKaraoke logs (`PiKaraoke version: 1.23.0`).

## Step 2: Get the code

Backup Singer is its **own stack**. Clone it next to your PiKaraoke stack, not inside it. These examples use `~/docker/stacks`, so use whichever folder you keep your stacks in.

**Public repo:**

```bash
cd ~/docker/stacks && git clone https://github.com/ZuluPilgrim/backup-singer.git
```

**Private repo or fork:** use a read-only **deploy key**, so the server can read only this one repo.

1. Create a key on the Docker host:
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/backup-singer_deploy -N "" -C "backup-singer read-only"
   cat ~/.ssh/backup-singer_deploy.pub
   ```
2. On GitHub, go to **repo → Settings → Deploy keys → Add deploy key** and paste the key. **Leave "Allow write access" unticked.**
3. Point SSH at the key:
   ```bash
   cat >> ~/.ssh/config <<'CFG'

   Host github-backup-singer
       HostName github.com
       User git
       IdentityFile ~/.ssh/backup-singer_deploy
       IdentitiesOnly yes
   CFG
   chmod 600 ~/.ssh/config
   ssh -T git@github-backup-singer    # expect: "Hi <owner>/backup-singer! You've successfully authenticated"
   ```
4. Clone it:
   ```bash
   cd ~/docker/stacks && git clone git@github-backup-singer:<owner>/backup-singer.git
   ```

**Notes from the test install:**

- `ssh-keygen` prints a fingerprint and a randomart picture. That's safe to share. The private key stays in `~/.ssh/backup-singer_deploy`.
- Paste the **entire** line from the `.pub` file into GitHub, from `ssh-ed25519` to the end. Title: the server's name, such as `my-docker-host`.
- Watch for the path and command running together, as in `~/docker/stacks/backup-singercat …`. Run each command on its own line.
- The success message from `ssh -T` reads like an error ("does not provide shell access"), but it means the key works. If GitHub's host key is already in `known_hosts`, there's no `yes` prompt.

## Step 3: Create your local config and data folders

```bash
cd ~/docker/stacks/backup-singer
mkdir -p data/state data/cache        # create these yourself, so Docker doesn't make them as root
cp compose.example.yaml compose.yaml  # git-ignored, yours to edit
cp .env.example .env                  # git-ignored, holds the password
chmod 600 .env
ls -ln                                # everything should be owned by uid 1000
```

`.env` doesn't show in a plain `ls` because it's a dot-file. Use `ls -la` to see it.

> **Why uid 1000?** The PiKaraoke image and Backup Singer both run as uid 1000. If Docker creates a bind-mounted folder itself, it's owned by root, and the container fails with permission errors (PiKaraoke reports `sqlite3.OperationalError: unable to open database file`). On most single-user Linux installs, your own user is uid 1000. Check with `id -u`.

## Step 4: Fill in `.env`

Read the two values straight from the running PiKaraoke container.

**Network name:**

```bash
sudo docker inspect pikaraoke --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}'
```

**Songs folder on the host:**

```bash
sudo docker inspect pikaraoke --format '{{range .Mounts}}{{if eq .Destination "/app/pikaraoke-songs"}}{{.Source}}{{end}}{{end}}'
```

Put them in `.env` as `PIKARAOKE_NETWORK` and `PIKARAOKE_SONGS`, set `TZ`, and set `PIKARAOKE_ADMIN_PW` to PiKaraoke's admin password.

If PiKaraoke's password is in its own stack's `.env`, you can copy it across without it ever showing on screen:

```bash
sed -i "s#^PIKARAOKE_ADMIN_PW=.*#$(grep '^PIKARAOKE_ADMIN_PW=' ../pikaraoke/.env | sed 's/[#&\\]/\\&/g')#" .env
grep -v '^#' .env | grep . | sed 's/\(PW=\).*/\1***/'      # check, with the password masked
```

**Notes from the test install:** the network was `pikaraoke_default`, which is the default, and the songs folder was `/home/<user>/docker/stacks/pikaraoke/songs`.

### Check before building

```bash
# Password matches PiKaraoke's (prints no secrets), and the compose file is valid
[ "$(grep '^PIKARAOKE_ADMIN_PW=' .env)" = "$(grep '^PIKARAOKE_ADMIN_PW=' ../pikaraoke/.env)" ] && echo "password: matches PiKaraoke"
sudo docker compose config --quiet && echo "compose: OK"
```

> **`PIKARAOKE_URL` is not PiKaraoke's public URL.** Leave it as `http://pikaraoke:5555`. That's the container-to-container address on the shared Docker network (service name and internal port). Your public `https://pikaraoke.example.com`, set with PiKaraoke's `-u`, is for browsers and the QR code. The internal address doesn't depend on your reverse proxy, DNS or certificates, and keeps the admin password off the proxy.

## Step 5: Build the image

```bash
sudo docker compose build
```

This takes 5 to 15 minutes the first time, and about 13 minutes on the test host. It downloads PyTorch (the CPU build) and the audio libraries, and compiles one small package (`diffq`). The finished image is a few GB.

## Step 6: Start it

```bash
sudo docker compose up -d && sleep 10 && sudo docker compose logs --tail 20
```

Expect `Backup Singer started: …`, `Portal listening on port 8080`, and then `START <song>` if there's already a backlog. The first song downloads the model, about 870 MB for *lead only*, so the first progress line you'll see is a download counter.

## Step 7: Log in to the portal

Open `http://<docker host IP>:5556` and log in with the PiKaraoke admin password.

- **Status** shows what's being processed, the counts and an **estimated finish time**. The estimate starts as a rough guess and then learns from the songs actually processed on your machine. The card refreshes itself every 15 seconds.
- Press **Rescan PiKaraoke library**. A green bar saying *PiKaraoke library sync: started* confirms that Backup Singer can reach PiKaraoke and that the password is right.

**Notes from the test install:** the existing library had 37 songs. *Lead only* took 1345 to 1820 seconds per song (22 to 30 minutes, about 7 to 8 times the song's length) on a 4-core VM with `cpus: 3`, so a backlog of that size takes the best part of a day. To choose which songs go first, use **Tune… → Process full song** on the Songs page. On-demand songs run ahead of the backlog.

## Step 8 (optional): Put the portal behind a reverse proxy

Backup Singer is meant for your home network. Plain HTTP on port 5556 is fine on a trusted LAN. For a proper hostname and HTTPS, for example with **Nginx Proxy Manager**:

1. Add a proxy host such as `backup-singer.example.com`, with scheme `http`, forward host `<docker host IP>`, port `5556`.
2. Choose your SSL certificate and turn on **Force SSL**. HSTS isn't needed on a LAN-only host.
3. Give the hostname a local DNS record that points to the proxy.
4. If the proxy can be reached from outside, or by guests (for example through a travel router), restrict this host with an **access list**. It's an admin tool.

The portal doesn't need WebSocket support. PiKaraoke itself **does**.

## Step 9: First real test

1. In PiKaraoke, download a normal song with full vocals. A "(Lyrics)" video is ideal.
2. Watch the portal, or `sudo docker compose logs -f`. Expect `START`, then about 20 to 30 minutes later `DONE … lead vocal turned down X dB`, followed by `PiKaraoke library sync: started`.
3. In PiKaraoke's **Songs**, search for `Guide Vocal` and play the copy. Compare it with the original.
4. **Tip:** to hear the effect clearly the first time, open **Tune…** on a song and **Preview** it at 20 or 30 dB. You get the original and guide clips side by side in a few minutes, and nothing is saved unless you process the full song.

**Notes from the test install:** the speed was 1345 to 1820 seconds per song for *lead only*. The cuts needed to reach a 10 dB target varied from 2.7 dB to 9.2 dB depending on how loud the original lead was. That's the point of a target rather than a fixed cut. An earlier version only told PiKaraoke to rescan once the *whole* backlog had finished. It now rescans after every song.

## Updating

From the Backup Singer folder:

```bash
git pull && sudo docker compose up -d --build
```

Only the app layer rebuilds, so this is quick. Restarting stops the song in progress, which then starts again from scratch, so it's best done just after a `DONE`. Your settings, song states and model downloads are in `./data/`, so they survive updates.

## Switching from a private repo (deploy key) to the public repo

If you installed from a private copy with a deploy key, and the repo is now public:

```bash
cd ~/docker/stacks/backup-singer
git remote set-url origin https://github.com/ZuluPilgrim/backup-singer.git
git pull                                   # must work before you remove the key
```

Then remove the key:

1. On GitHub: **repo → Settings → Deploy keys → delete** the server's key.
2. On the server:
   ```bash
   rm ~/.ssh/backup-singer_deploy ~/.ssh/backup-singer_deploy.pub
   nano ~/.ssh/config        # delete the "Host github-backup-singer" block
   ```

## Uninstalling

```bash
cd ~/docker/stacks/backup-singer && sudo docker compose down --rmi local
```

Guide copies stay in PiKaraoke's songs folder until you delete them, either with *Reprocess all* before uninstalling, or by hand: `rm "<songs folder>/"*"(Guide Vocal).mp4"`. Then delete the `backup-singer` folder.

## Next

See the **[user guide](USER-GUIDE.md)** for everything in the portal: the two vocal models, the target level, tuning single songs, quick re-tunes, skip tags and troubleshooting.

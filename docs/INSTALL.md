# Installing Backup Singer (detailed guide)

> Draft: written while doing a real install on a Proxmox VM (Ubuntu/Debian, Docker) that already runs PiKaraoke in Docker.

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

<!-- notes from the real install go below each step -->

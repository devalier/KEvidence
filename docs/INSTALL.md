# Installing and updating KEvidence on a server

One script installs, updates and rolls back KEvidence. Run the same command for all three. It stops with a message before it touches the running service if anything is wrong. After a restart it confirms over HTTP that the new version answers.

| What | Where |
|---|---|
| Code, `data/`, `static/` (one git checkout, read-only for the service) | `/opt/kevidence` |
| Python packages (hash-pinned) | `/opt/kevidence/.venv` |
| Configuration (secrets; root:kevidence 640) | `/etc/kevidence/kevidence.env` |
| Accounts, sessions, dossiers, encrypted AI keys: **back this up** | `/var/lib/kevidence` |
| Service | `kevidence.service` (systemd), user `kevidence`, listens on `127.0.0.1:3457` |
| Logs | `journalctl -u kevidence` |

`data/` and `static/` are part of the code: they are read from the checkout itself. **Do not set `KEVIDENCE_HOME`** and do not copy files into the checkout by hand. If code and data come from different places, new modules break (for example "Could not load the guidance release"). The script refuses to run if `KEVIDENCE_HOME` is set or tracked files were edited.

## Requirements

- Linux with systemd, root access (`sudo`)
- `git`, Python **3.12 or newer** with `venv` (Debian/Ubuntu: `apt install git python3 python3-venv`)
- Outbound HTTPS to `github.com` and `pypi.org` during install and update
- A reverse proxy with TLS (nginx or Apache) and a DNS name, e.g. `kevidence.example.org`
- A mail relay (SMTP) or a Resend API key, for the sign-in links
- About 2 GB of disk and memory; large dossiers need more (the unit caps memory at 4 GB)

## First install

1. Get the code:

   ```bash
   sudo git clone https://github.com/devalier/KEvidence.git /opt/kevidence
   ```

2. Run the installer once. It creates the `kevidence` user, `/var/lib/kevidence` and `/etc/kevidence/kevidence.env` with a generated `KEVIDENCE_SECRET_KEY`, then stops so you can fill in the configuration:

   ```bash
   sudo /opt/kevidence/deploy/install.sh
   ```

3. Edit `/etc/kevidence/kevidence.env`. At least set:
   - `APP_URL`: exactly the address users type, `https://…`, including any path prefix
   - the mail settings: `SMTP_HOST`, `SMTP_PORT`, `SMTP_TLS`, `MAIL_FROM`, plus `SMTP_USER` and `SMTP_PASSWORD` if the relay needs them; or `RESEND_API_KEY`
   - optionally `KEVIDENCE_ADMIN_EMAILS`

   Keep `KEVIDENCE_SECRET_KEY` as generated, and store a copy in your password vault. If you lose or change it, every user has to enter their AI keys again. Every variable is described in the README, under *Accounts and AI configuration* and *Deployment security*.

4. Run the installer again. This time it installs the dependencies, checks the configuration, starts the service and confirms it answers:

   ```bash
   sudo /opt/kevidence/deploy/install.sh
   ```

   It ends with `KEvidence is running: version …, … AOPs, 1 guidance release(s)`.

5. Configure the reverse proxy. Send **every** path to KEvidence, including the page, `/auth/`, `/api/` and the static files. Never let nginx serve `/opt/kevidence/static` directly, because that bypasses sign-in.

   ```nginx
   server {
       listen 443 ssl;
       server_name kevidence.example.org;
       # ssl_certificate …; ssl_certificate_key …;

       location / {
           proxy_pass http://127.0.0.1:3457;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
           proxy_read_timeout 600s;      # characterisation of large dossiers takes minutes
           client_max_body_size 400m;    # whole dossiers for intake; lower it to allow less
       }
   }
   ```

   For a path prefix (`APP_URL=https://example.org/kevidence`) use `location /kevidence/ { proxy_pass http://127.0.0.1:3457/; … }`.

6. Open `APP_URL`, sign in with your email, and check that every module loads: *Dossiers*, *Assess*, *Guidance*.

## Update

```bash
sudo /opt/kevidence/deploy/install.sh
```

This fetches `main`, installs the pinned dependencies, runs the pre-flight check, restarts and verifies. To install a specific release, branch or commit, name it:

```bash
sudo /opt/kevidence/deploy/install.sh v1.2.0
```

Nothing else is needed. Do not run `git pull` or copy files yourself, and do not restart without the script. The script is what keeps the code, `data/`, `static/` and the dependencies at one version.

## Roll back

Every run prints the previous version (`abc123… -> def456…`) and the command that brings it back:

```bash
sudo /opt/kevidence/deploy/install.sh abc123def456
```

## Check what is running

```bash
curl -s http://127.0.0.1:3457/api/health
```

The answer `{"status":"ok","version":"def456…","aops":…,"guidance_releases":1}` comes from the running process, not from the files on disk. If `version` is not the commit you installed, the service was not restarted.

To check the configuration and bundled data without starting anything:

```bash
sudo -u kevidence bash -c 'set -a; . /etc/kevidence/kevidence.env; cd /opt/kevidence && KEVIDENCE_STATE_DIR=/var/lib/kevidence .venv/bin/python server.py --check'
```

## Backup

Back up `/var/lib/kevidence`, which holds the accounts, sessions, dossiers and activity log, together with `/etc/kevidence/kevidence.env`. Stop the service or use `sqlite3 … ".backup …"` for a consistent copy of the `*.db` files. Everything in `/opt/kevidence` can be recreated with the installer.

## Migrating an existing installation

Use this if KEvidence already runs from another directory, set up by hand with `KEVIDENCE_HOME`.

1. Find the current paths:

   ```bash
   systemctl cat <service>
   ```

   Look for `KEVIDENCE_HOME`, `KEVIDENCE_STATE_DIR` and `WorkingDirectory`. The state directory is `$KEVIDENCE_STATE_DIR`, or `$KEVIDENCE_HOME/data/state` if that variable is not set. It contains `accounts.db` and `dossiers.db`.

2. Stop and disable the old service, then copy the state:

   ```bash
   sudo systemctl disable --now <service>
   ```

   ```bash
   sudo install -d -m 700 /var/lib/kevidence && sudo cp -a <old state dir>/. /var/lib/kevidence/
   ```

3. Create `/etc/kevidence/kevidence.env` from `deploy/kevidence.env.example`. Copy over the old values: `APP_URL`, mail settings, admins, and above all the **same `KEVIDENCE_SECRET_KEY`**. Leave out `KEVIDENCE_HOME` and `KEVIDENCE_STATE_DIR`.

   If the old setup ran without `KEVIDENCE_SECRET_KEY`, its key is in the file `.secret_key` in the old state directory. Set `KEVIDENCE_SECRET_KEY` to that file's contents. The stored AI keys then keep working.

4. Follow *First install* from step 1. The installer sets the owner of `/var/lib/kevidence` to `kevidence`.

5. Once the new service works, remove the old code directory.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Installer: `KEvidence cannot start: KEVIDENCE_HOME (…) lacks …` | The code and its data are out of step. Unset `KEVIDENCE_HOME` and re-run the installer. |
| Installer: `KEvidence cannot start: APP_URL must be …` or a similar message | Fix the named setting in `/etc/kevidence/kevidence.env`, then re-run. The old version keeps running in the meantime. |
| Installer: `tracked files … were changed by hand` | Someone edited files in `/opt/kevidence`. Check them with `git -C /opt/kevidence status`, keep anything you need elsewhere, then run `git -C /opt/kevidence checkout -- .` and re-run. Institution-specific templates belong in `data/guidance/*/local/`, which git ignores. |
| Browser: "Could not load the guidance release: the server does not know this module yet" | An old process is still running. Run the installer, or `systemctl restart kevidence`. |
| Sign-in link never arrives | Check the mail settings, then run `journalctl -u kevidence` for SMTP errors. |
| Sign-in loops back to the sign-in page | `APP_URL` does not match the address in the browser (host, `https` or path prefix), or the proxy serves `static/` itself. |
| 413 on upload | Raise `client_max_body_size` in the proxy. |
| 502/504 on long analyses | Raise `proxy_read_timeout`. |
| Service killed on large dossiers | Raise the memory cap: `sudo systemctl edit kevidence`, add `[Service]` and `MemoryMax=8G`, then restart. |

Local changes to the unit go in `sudo systemctl edit kevidence`. The installer rewrites `/etc/systemd/system/kevidence.service` on every run, so edits made there are lost.

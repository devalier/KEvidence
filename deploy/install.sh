#!/usr/bin/env bash
# Install or update KEvidence on a Linux server with systemd. The same command does both and is safe to re-run.
#
#   sudo ./install.sh              # latest main
#   sudo ./install.sh v1.2.0       # a tag, branch or commit
#
# It checks out the code in APP_DIR, installs the pinned dependencies in APP_DIR/.venv, installs the systemd unit,
# checks the configuration and bundled data, restarts the service and confirms over HTTP that the new version runs.
# Anything wrong stops it with a message before the running service is touched. See docs/INSTALL.md.
set -euo pipefail

# Run from a copy: the checkout below replaces this very file, and bash reads scripts while running them.
if [ -z "${KEVIDENCE_INSTALL_SRC:-}" ]; then
  copy="$(mktemp)"; cp "$0" "$copy"
  KEVIDENCE_INSTALL_SRC="$(cd "$(dirname "$0")" && pwd)" exec bash "$copy" "$@"
fi
trap 'rm -f "$0"' EXIT

REF="${1:-main}"
APP_DIR="${APP_DIR:-/opt/kevidence}"
STATE_DIR="${STATE_DIR:-/var/lib/kevidence}"
REPO_URL="${REPO_URL:-https://github.com/devalier/KEvidence.git}"
PYTHON="${PYTHON:-python3}"
SERVICE=kevidence
SVC_USER=kevidence
ENV_FILE=/etc/kevidence/kevidence.env
UNIT_FILE=/etc/systemd/system/$SERVICE.service

SELF="$APP_DIR/deploy/install.sh"
g() { git -c safe.directory="$APP_DIR" -C "$APP_DIR" "$@"; }
say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# --- Prerequisites ---------------------------------------------------------
[ "$(id -u)" -eq 0 ] || die "run as root: sudo $KEVIDENCE_INSTALL_SRC/install.sh $*"
for cmd in git systemctl runuser install "$PYTHON"; do
  command -v "$cmd" >/dev/null || die "'$cmd' is not installed"
done
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' \
  || die "$PYTHON is $("$PYTHON" -V 2>&1); KEvidence needs Python 3.12 or newer (set PYTHON=/usr/bin/python3.12)"
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null \
  || die "$PYTHON cannot create virtual environments (Debian/Ubuntu: apt install python3-venv)"

# --- Service user and state directory --------------------------------------
say "Service user '$SVC_USER', state in $STATE_DIR"
id -u "$SVC_USER" >/dev/null 2>&1 \
  || useradd --system --user-group --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin "$SVC_USER"
install -d -o "$SVC_USER" -g "$SVC_USER" -m 700 "$STATE_DIR"

# --- Configuration ---------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  say "First install: writing $ENV_FILE"
  install -d -m 750 -g "$SVC_USER" "$(dirname "$ENV_FILE")"
  secret="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(48))')"
  tmp="$(mktemp)"
  if [ -f "$APP_DIR/deploy/kevidence.env.example" ]; then src="$APP_DIR/deploy/kevidence.env.example"
  else src="$KEVIDENCE_INSTALL_SRC/kevidence.env.example"; fi
  sed "s|^KEVIDENCE_SECRET_KEY=.*|KEVIDENCE_SECRET_KEY=$secret|" "$src" > "$tmp"
  install -m 640 -o root -g "$SVC_USER" "$tmp" "$ENV_FILE"
  rm -f "$tmp"
  die "edit $ENV_FILE (APP_URL and the mail settings at least), then run this script again"
fi
grep -q '^KEVIDENCE_SECRET_KEY=__GENERATED__' "$ENV_FILE" && die "KEVIDENCE_SECRET_KEY in $ENV_FILE is still the placeholder"
grep -q '^APP_URL=https://kevidence.example.org' "$ENV_FILE" && die "APP_URL in $ENV_FILE is still the example; set the real address"
grep -q '^[[:space:]]*KEVIDENCE_HOME=' "$ENV_FILE" \
  && die "remove KEVIDENCE_HOME from $ENV_FILE: data/ and static/ must come from $APP_DIR, with the code"

# --- Code ------------------------------------------------------------------
say "Code: $REF into $APP_DIR"
if [ ! -d "$APP_DIR/.git" ]; then
  if [ -e "$APP_DIR" ] && [ -n "$(ls -A "$APP_DIR")" ]; then
    die "$APP_DIR exists, is not empty and is not a git checkout; move it away or set APP_DIR"
  fi
  git clone --quiet "$REPO_URL" "$APP_DIR"
fi
[ ! -e "$APP_DIR/data/state" ] || die "$APP_DIR/data/state holds accounts and dossiers from an older set-up; move it to $STATE_DIR first (docs/INSTALL.md, Migrating)"
g diff --quiet HEAD -- \
  || die "tracked files in $APP_DIR were changed by hand ('git -C $APP_DIR status'); the server must run the repository's files. Undo them ('git -C $APP_DIR checkout -- .') and re-run"
g fetch --quiet --tags --force origin
if g rev-parse --verify --quiet "origin/$REF^{commit}" >/dev/null; then target="origin/$REF"
elif g rev-parse --verify --quiet "$REF^{commit}" >/dev/null; then target="$REF"
else die "no branch, tag or commit named '$REF'"; fi
previous="$(g rev-parse --short=12 HEAD)"
g checkout --quiet --detach "$target"
version="$(g rev-parse --short=12 HEAD)"
rm -f "$APP_DIR/VERSION"   # a stale VERSION file would hide the checked-out commit
echo "    $previous -> $version"
# The code stays root-owned and read-only for the service; it only writes its AOP index (data/kevidence.db).
chown -R root:root "$APP_DIR"
chmod -R u=rwX,go=rX "$APP_DIR"
chown "$SVC_USER:$SVC_USER" "$APP_DIR/data"
find "$APP_DIR/data" -maxdepth 1 -name 'kevidence.db*' -exec chown "$SVC_USER:$SVC_USER" {} +

# --- Dependencies (hash-pinned) --------------------------------------------
say "Python dependencies"
[ -x "$APP_DIR/.venv/bin/python" ] || "$PYTHON" -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --quiet --disable-pip-version-check --require-hashes -r "$APP_DIR/requirements.txt"

# --- Pre-flight: the new code with the real configuration, before the running service is touched ----
say "Checking configuration and bundled data"
# shellcheck disable=SC2016  # expanded by the inner bash, on purpose
runuser -u "$SVC_USER" -- env -i PATH=/usr/bin:/bin HOME="$STATE_DIR" KEVIDENCE_STATE_DIR="$STATE_DIR" \
  bash -c 'set -a; . "$1"; set +a; unset KEVIDENCE_HOME; cd "$2" && exec .venv/bin/python server.py --check' \
  _ "$ENV_FILE" "$APP_DIR" \
  || {
    if [ "$previous" != "$version" ]; then
      echo "    restoring $previous on disk so a restart or reboot runs the version that is serving now" >&2
      g checkout --quiet --detach "$previous"
      "$APP_DIR/.venv/bin/python" -m pip install --quiet --disable-pip-version-check --require-hashes -r "$APP_DIR/requirements.txt"
    fi
    die "the check failed (message above); the running service was not changed. Fix it and run this script again"
  }

# --- systemd ---------------------------------------------------------------
say "systemd unit"
sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@STATE_DIR@|$STATE_DIR|g" "$APP_DIR/deploy/kevidence.service" > "$UNIT_FILE"
systemctl daemon-reload
systemctl enable --quiet "$SERVICE"
systemctl restart "$SERVICE"

# --- Confirm the new version answers ---------------------------------------
say "Waiting for the service"
port="$(sed -n "s/^PORT=[\"']\{0,1\}\([0-9]*\).*/\1/p" "$ENV_FILE" | tail -1)"
health="http://127.0.0.1:${port:-3457}/api/health"
for _ in $(seq 1 60); do
  if out="$("$APP_DIR/.venv/bin/python" - "$health" "$version" 2>/dev/null <<'PY'
import json, sys, urllib.request
h = json.load(urllib.request.urlopen(sys.argv[1], timeout=3))
assert h.get("version") == sys.argv[2], f"running {h.get('version')}, expected {sys.argv[2]}"
assert h.get("guidance_releases", 0) > 0, "no guidance release loaded"
print(f"version {h['version']}, {h['aops']} AOPs, {h['guidance_releases']} guidance release(s)")
PY
  )"; then
    say "KEvidence is running: $out"
    echo "    Logs: journalctl -u $SERVICE -f    Roll back: sudo $SELF $previous"
    exit 0
  fi
  sleep 2
done
journalctl -u "$SERVICE" -n 40 --no-pager >&2 || true
die "the service did not answer correctly on $health within 2 minutes (log above). Roll back with: sudo $SELF $previous"

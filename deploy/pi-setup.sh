#!/usr/bin/env bash
# Run the daily tender fetch (GeM, CPPP, GePNIC, then enrich + dedup) on a
# Raspberry Pi 4 at home. GeM answers home connections, so this replaces the
# fetching laptop. Same container as deploy/oracle-setup.sh.
#
# Needs: Pi 4 with 4 GB+ RAM, 64-bit Raspberry Pi OS (Bookworm) or Ubuntu
# 24.04 arm64. A USB SSD beats an SD card; Ethernet beats Wi-Fi.
#
# Run once on the Pi, as your normal user (not root):
#   git clone https://github.com/kansalakshat/Tender-os.git ~/tender
#   bash ~/tender/deploy/pi-setup.sh
#
# Safe to run again: updates the checkout, rebuilds, keeps secrets and timer.
# Turn off the laptop's daily fetch once this works, or both runs spend the
# Neon free plan's transfer on the same tenders.
set -euo pipefail

REPO=https://github.com/kansalakshat/Tender-os.git
DIR="$HOME/tender"
ENV_FILE=/etc/tender-ingest.env
# Dedup's cache lives here between runs. Inside the --rm container it would be
# lost every day, and each run would re-download the whole comparison set
# from Neon -- egress the free plan cannot spare.
CACHE_DIR=/var/lib/tender-ingest
IMAGE=tender-ingest

say() { printf '\n== %s\n' "$*"; }

say "Checks"
[ "$(id -u)" -ne 0 ] || { echo "Run as your normal user, not root."; exit 1; }
arch=$(uname -m)
[ "$arch" = aarch64 ] || { echo "Need a 64-bit OS (aarch64); this is $arch. Reinstall with 64-bit Raspberry Pi OS."; exit 1; }
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
# GeM runs three browsers at once (SLICES in run_prod_worker.py). 2 GB gets
# the run killed for lack of memory partway through.
[ "$mem_mb" -ge 3500 ] || { echo "Need 4 GB RAM or more; this Pi has ${mem_mb} MB."; exit 1; }
echo "ok: $arch, ${mem_mb} MB RAM"
# One request to see GeM answers this connection. If it does not, this host
# cannot fetch GeM -- don't work around it.
if code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 https://bidplus.gem.gov.in/all-bids) && [ "$code" -lt 500 ] && [ "$code" != 000 ]; then
  echo "ok: GeM answered (HTTP $code)"
else
  echo "WARNING: GeM did not answer from this connection. CPPP will still run; GeM will fail."
fi

say "Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
fi

say "Source"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi

say "Secrets"
# Kept out of the image and the repo; readable by root only.
if [ ! -f "$ENV_FILE" ]; then
  read -rp "DATABASE_URL (from .env.production): " DB </dev/tty
  read -rp "CONTACT_EMAIL: " EMAIL </dev/tty
  printf 'DATABASE_URL=%s\nCONTACT_EMAIL=%s\nRETENTION_DAYS=0\n' "$DB" "$EMAIL" | sudo tee "$ENV_FILE" >/dev/null
  sudo chmod 600 "$ENV_FILE"
  echo "wrote $ENV_FILE"
else
  echo "$ENV_FILE exists, leaving it alone"
fi
sudo mkdir -p "$CACHE_DIR"

say "Build (first time on a Pi: 10-20 minutes)"
sudo docker build -t "$IMAGE" "$DIR"

say "Schedule"
# Nobody logs into this Pi, so each run pulls the latest code and rebuilds
# first; a connector fix pushed to GitHub reaches it the next morning. Both
# steps are allowed to fail ("-"): offline, it runs yesterday's image.
sudo tee /etc/systemd/system/tender-ingest.service >/dev/null <<UNIT
[Unit]
Description=Tender ingest (one cycle)
After=network-online.target docker.service time-sync.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStartPre=-/usr/sbin/runuser -u ${USER} -- /usr/bin/git -C ${DIR} pull --ff-only
ExecStartPre=-/usr/bin/docker build -q -t ${IMAGE} ${DIR}
# --rm so a daily run does not leave a year of dead containers behind.
ExecStart=/usr/bin/docker run --rm --env-file ${ENV_FILE} -v ${CACHE_DIR}:/app/.cache ${IMAGE}
# A Pi is slower than the PC; GeM alone took ~37 min there in one browser.
TimeoutStartSec=6h
UNIT

sudo tee /etc/systemd/system/tender-ingest.timer >/dev/null <<'UNIT'
[Unit]
Description=Run the tender ingest daily

[Timer]
# 07:00 IST.
OnCalendar=*-*-* 01:30:00 UTC
# After a power cut, run on the next boot instead of skipping the day.
Persistent=true
RandomizedDelaySec=10m

[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now tender-ingest.timer

say "Done"
systemctl list-timers tender-ingest.timer --no-pager || true
cat <<'NOTE'

Run it now (does not wait for the timer):
    sudo systemctl start --no-block tender-ingest.service

Watch it:
    journalctl -u tender-ingest.service -f

Last run's outcome:
    systemctl status tender-ingest.service
NOTE

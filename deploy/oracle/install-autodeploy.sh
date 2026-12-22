#!/usr/bin/env bash
# One-time setup on the Oracle server: MedFlix-style auto-deploy for xSaveAsBot, plus phone helpers.
#
#   cd ~/xSaveAsBot && git fetch -q origin autodeploy && \
#     git show origin/autodeploy:deploy/oracle/install-autodeploy.sh | sudo bash
#
# Optional env (put before `sudo bash`, e.g. `| sudo PHONE_KEY="ssh-ed25519 AAAA... phone" bash`):
#   APP_DIR    xSaveAsBot clone (default /home/ubuntu/xSaveAsBot)
#   REF        git ref the scripts are taken from (default origin/autodeploy, later origin/main)
#   PHONE_KEY  a phone SSH app's PUBLIC key, added to the app user's authorized_keys
#
# What it does:
#   1. /usr/local/bin/xsave-update + xsave-update.timer (every 2 min, like bot-update@NAME.timer)
#   2. /usr/local/bin/bots-status: one screen with every bot, timer and container (phone friendly)
#   3. /etc/claude-ops/deploy.d/xsaveasbot when claude-ops exists, so the server Claude session
#      can deploy with `sudo claude-ops deploy xsaveasbot` without full sudo
#   4. first deploy right away (current main), with a Telegram message from the bot
# Safe to run again.
set -euo pipefail
[[ $EUID -eq 0 ]] || {
    echo "sudo bilan ishga tushiring" >&2
    exit 1
}

APP_DIR="${APP_DIR:-/home/ubuntu/xSaveAsBot}"
REF="${REF:-origin/autodeploy}"
[[ -d "$APP_DIR/.git" ]] || {
    echo "xSaveAsBot topilmadi: $APP_DIR (APP_DIR=... bilan ko'rsating)" >&2
    exit 1
}
APP_USER=$(stat -c %U "$APP_DIR")
as_app() { runuser -u "$APP_USER" -- "$@"; }

echo "== 1. xsave-update ($APP_DIR, foydalanuvchi $APP_USER)"
as_app git -C "$APP_DIR" fetch -q origin
printf 'APP_DIR=%q\nAPP_USER=%q\n' "$APP_DIR" "$APP_USER" >/etc/default/xsave-update
as_app git -C "$APP_DIR" show "$REF:deploy/oracle/xsave-update.sh" >/usr/local/bin/xsave-update.new
install -m 755 /usr/local/bin/xsave-update.new /usr/local/bin/xsave-update
rm -f /usr/local/bin/xsave-update.new

cat >/etc/systemd/system/xsave-update.service <<'EOF'
[Unit]
Description=Auto-deploy: xSaveAsBot main
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/xsave-update
TimeoutStartSec=45min
EOF

cat >/etc/systemd/system/xsave-update.timer <<'EOF'
[Unit]
Description=Check xSaveAsBot main every 2 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload

echo "== 2. bots-status"
cat >/usr/local/bin/bots-status <<'EOF'
#!/usr/bin/env bash
# Everything that runs on this server, on one screen.
echo "== Bot xizmatlari"
systemctl list-units --type=service --all --no-legend --plain 'bot-*' 'elibrary-*' 2>/dev/null |
    awk '{printf "%-36s %s\n", $1, $4}'
echo
echo "== Avto-deploy"
systemctl list-timers --all --no-legend 'bot-update@*' 'xsave-update.timer' 2>/dev/null |
    awk '{for (i = 1; i <= NF; i++) if ($i ~ /\.timer$/) print "  " $i}'
systemctl list-units --type=service --no-legend --plain 'actions.runner.*' 2>/dev/null |
    awk '{print "  " $1 " (GitHub Actions) " $4}'
echo
echo "== Docker"
docker ps --format '  {{.Names}}  {{.Status}}' 2>/dev/null
echo
for f in /var/lib/bots/*/.deployed-commit /var/lib/xsave-update/deployed-commit; do
    [[ -f "$f" ]] && echo "oxirgi deploy: $(dirname "$f" | xargs basename) $(cut -c1-7 "$f")"
done
EOF
chmod 755 /usr/local/bin/bots-status

if [[ -d /etc/claude-ops/deploy.d ]]; then
    echo "== 3. claude-ops deploy xsaveasbot"
    printf '#!/usr/bin/env bash\nexec /usr/local/bin/xsave-update --force\n' >/etc/claude-ops/deploy.d/xsaveasbot
    chown root:root /etc/claude-ops/deploy.d/xsaveasbot
    chmod 755 /etc/claude-ops/deploy.d/xsaveasbot
else
    echo "== 3. claude-ops yo'q, o'tkazib yuborildi"
fi

if [[ -n "${PHONE_KEY:-}" ]]; then
    echo "== Telefon SSH kaliti"
    if [[ ! "$PHONE_KEY" =~ ^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa)\ [A-Za-z0-9+/=]+(\ .*)?$ ]]; then
        echo "PHONE_KEY ochiq kalitga o'xshamaydi, qo'shilmadi" >&2
    else
        home=$(getent passwd "$APP_USER" | cut -d: -f6)
        install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$home/.ssh"
        keys="$home/.ssh/authorized_keys"
        touch "$keys" && chown "$APP_USER:$APP_USER" "$keys" && chmod 600 "$keys"
        grep -qxF "$PHONE_KEY" "$keys" || echo "$PHONE_KEY" >>"$keys"
        echo "qo'shildi: $(echo "$PHONE_KEY" | cut -c1-40)..."
    fi
fi

echo "== 4. Birinchi deploy (bir necha daqiqa)"
/usr/local/bin/xsave-update --force
systemctl enable --now xsave-update.timer >/dev/null

echo
echo "Tayyor. main'ga push -> 2 daqiqada serverda, Telegram'ga xabar keladi."
echo "Holat: bots-status | Loglar: journalctl -u xsave-update -n 50 | Hozir: sudo xsave-update --force"

#!/usr/bin/env bash
# Auto-deploy for xSaveAsBot, the same idea as MedFlix's `bot-update`: the systemd timer
# `xsave-update.timer` runs this every 2 minutes. When GitHub `main` has a new commit, the code is
# fast-forwarded, `docker compose up -d --build` rebuilds the services, and the owner gets a Telegram
# message (from the bot itself: BOT_TOKEN and the first ADMIN_IDS entry of .env).
# By hand: sudo xsave-update [--force]
# A failed build is not retried for the same commit until --force or a newer commit.
set -euo pipefail

# shellcheck source=/dev/null
source /etc/default/xsave-update # APP_DIR, APP_USER
FORCE="${1:-}"
STATE=/var/lib/xsave-update
STAMP=$STATE/deployed-commit
mkdir -p "$STATE"

exec 9>"$STATE/lock"
flock -n 9 || exit 0 # a deploy is already running

as_app() { runuser -u "$APP_USER" -- "$@"; }

env_value() { # first value of KEY in .env, without quotes / CR
    grep -m1 "^$1=" "$APP_DIR/.env" 2>/dev/null | cut -d= -f2- | tr -d "\"' \r" || true
}

notify() { # Telegram message to the owner; never fails the deploy
    local token chat
    token=$(env_value BOT_TOKEN)
    chat=$(env_value ADMIN_IDS | cut -d, -f1)
    [[ -n "$token" && -n "$chat" ]] || return 0
    # token goes through stdin (curl -K), not the command line, so `ps` never shows it
    printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" |
        curl -s -m 15 -o /dev/null -K - \
            --data-urlencode "chat_id=$chat" --data-urlencode "text=$1" || true
}

notify_once() { # same problem for the same commit: one message, not one every 2 minutes
    local tag="$1" text="$2"
    if [[ "$FORCE" == "--force" || "$(cat "$STATE/notified-$tag" 2>/dev/null)" != "$TARGET" ]]; then
        notify "$text"
        echo "$TARGET" >"$STATE/notified-$tag"
    fi
}

cd "$APP_DIR"
as_app git fetch -q origin main
TARGET=$(as_app git rev-parse origin/main)
SHORT=${TARGET:0:7}
if [[ "$FORCE" != "--force" && "$(cat "$STAMP" 2>/dev/null)" == "$TARGET" ]]; then
    exit 0
fi
if [[ "$FORCE" != "--force" && "$(cat "$STATE/failed" 2>/dev/null)" == "$TARGET" ]]; then
    exit 0
fi

BRANCH=$(as_app git rev-parse --abbrev-ref HEAD)
if [[ "$BRANCH" != "main" ]]; then
    echo "xsave-update: server is on branch $BRANCH, not main; skipped"
    notify_once branch "⚠️ xSaveAsBot yangilanmadi: serverdagi kod '$BRANCH' branchida, main emas."
    exit 0
fi
if [[ -n "$(as_app git status --porcelain --untracked-files=no)" ]]; then
    echo "xsave-update: uncommitted changes on the server; skipped"
    notify_once dirty "⚠️ xSaveAsBot yangilanmadi: serverda saqlanmagan kod o'zgarishi bor (git status)."
    exit 0
fi

OLD=$(as_app git rev-parse HEAD)
echo "xsave-update: $OLD -> $TARGET"
if ! as_app git merge -q --ff-only "$TARGET"; then
    notify_once merge "⚠️ xSaveAsBot yangilanmadi: serverdagi kod main bilan ajralib ketgan (fast-forward bo'lmadi)."
    exit 1
fi

if ! as_app docker compose up -d --build; then
    echo "$TARGET" >"$STATE/failed"
    notify "❌ xSaveAsBot $SHORT build bo'lmadi, eski versiya ishlab turibdi. Log: journalctl -u xsave-update -n 80"
    exit 1
fi
as_app docker image prune -f >/dev/null || true
echo "$TARGET" >"$STAMP"
rm -f "$STATE/failed"
as_app docker compose ps

SUBJECT=$(as_app git log -1 --format=%s "$TARGET")
notify "✅ xSaveAsBot yangilandi: $SHORT
$SUBJECT"

# The script updates itself from the repo once it is on main (mv keeps the running copy intact).
NEW_SELF="$APP_DIR/deploy/oracle/xsave-update.sh"
if [[ -f "$NEW_SELF" ]] && ! cmp -s "$NEW_SELF" /usr/local/bin/xsave-update; then
    install -m 755 "$NEW_SELF" /usr/local/bin/xsave-update.new
    mv -f /usr/local/bin/xsave-update.new /usr/local/bin/xsave-update
    echo "xsave-update: script updated from the repo"
fi

#!/bin/bash
set -euo pipefail

if [ "${1:-}" = "--supervise" ]; then
    cd /var/www/FreshRSS

    TARGET_BASE_URL="${BASE_URL:-${RENDER_EXTERNAL_URL:-}}"
    if [ ! -f /var/www/FreshRSS/data/config.php ] && [ -n "${FRESHRSS_ADMIN_USER:-}" ] && [ -n "${FRESHRSS_ADMIN_PASSWORD:-}" ]; then
        echo "⚙️ Auto-installing FreshRSS for user '${FRESHRSS_ADMIN_USER}'..."
        INSTALL_ARGS=(
            --default-user "$FRESHRSS_ADMIN_USER"
            --auth-type form
            --environment production
            --api-enabled
            --language "${FRESHRSS_LANGUAGE:-ar}"
        )
        if [ -n "$TARGET_BASE_URL" ]; then
            INSTALL_ARGS+=(--base-url "$TARGET_BASE_URL")
        fi
        php -f ./cli/do-install.php -- "${INSTALL_ARGS[@]}"
        php -f ./cli/create-user.php -- \
            --user "$FRESHRSS_ADMIN_USER" \
            --password "$FRESHRSS_ADMIN_PASSWORD" \
            --api-password "$FRESHRSS_ADMIN_PASSWORD" \
            --language "${FRESHRSS_LANGUAGE:-ar}" \
            --no-default-feeds
        ./cli/access-permissions.sh --only-userdirs
        /usr/local/bin/hf_sync.py backup --force || true
    elif [ -f /var/www/FreshRSS/data/config.php ] && [ -n "$TARGET_BASE_URL" ]; then
        php -f ./cli/reconfigure.php -- --base-url "$TARGET_BASE_URL" || echo "⚠️ Warning: could not update base_url"
        ./cli/access-permissions.sh --only-userdirs
    fi

    if [ -n "${CRON_MIN:-}" ]; then
        cron
    fi

    /usr/local/bin/hf_sync.py daemon &
    SYNC_PID=$!

    set +u
    . /etc/apache2/envvars
    set -u
    OIDC_ARG=""
    if [ -n "${OIDC_ENABLED:-}" ] && [ "$OIDC_ENABLED" != "0" ]; then
        OIDC_ARG="-D OIDC_ENABLED"
    fi

    apache2 -D FOREGROUND $OIDC_ARG &
    APACHE_PID=$!

    cleanup() {
        echo "🛑 Shutdown signal received; stopping services and syncing to Hugging Face..."
        kill -TERM "$SYNC_PID" 2>/dev/null || true
        wait "$SYNC_PID" 2>/dev/null || true
        kill -WINCH "$APACHE_PID" 2>/dev/null || kill -TERM "$APACHE_PID" 2>/dev/null || true
        wait "$APACHE_PID" 2>/dev/null || true
        /usr/local/bin/hf_sync.py backup --force || true
        exit 0
    }
    trap cleanup SIGTERM SIGINT

    wait "$APACHE_PID"
    EXIT_CODE=$?
    kill -TERM "$SYNC_PID" 2>/dev/null || true
    wait "$SYNC_PID" 2>/dev/null || true
    exit "$EXIT_CODE"
fi

export LISTEN="${LISTEN:-${PORT:-80}}"
export CRON_MIN="${CRON_MIN:-*/15}"

/usr/local/bin/hf_sync.py restore || echo "⚠️ Warning: HF restore failed, continuing startup"

cd /var/www/FreshRSS
exec /var/www/FreshRSS/Docker/entrypoint.sh /usr/local/bin/entrypoint-hf.sh --supervise

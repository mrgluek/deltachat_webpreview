#!/bin/sh
# Start as root only to hand the mounted directories to the unprivileged `app` user (files
# written by releases before 2.33 belong to root), then drop every privilege and run the bot.
set -e
APP_UID=10001
APP_GID=10001

if [ "$(id -u)" = "0" ]; then
    for d in /app/data /home/app/.config/webpreview; do
        # Only walk the tree when the top directory is not already ours (first start after the upgrade)
        if [ "$(stat -c %u "$d")" != "$APP_UID" ]; then
            chown -R "$APP_UID:$APP_GID" "$d"
        fi
    done
    # Switching to a non-root uid drops every capability; --no-new-privs stops regaining any
    exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups --no-new-privs "$@"
fi
exec "$@"

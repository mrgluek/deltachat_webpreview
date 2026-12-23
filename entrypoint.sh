#!/bin/sh
# Start as root only to hand the mounted directories to the unprivileged `app` user (files
# written by releases before 2.33 belong to root), then drop every privilege and run the bot.
# The mounted directories are kept for that user only.
set -e
umask 077
APP_UID=10001
APP_GID=10001

if [ "$(id -u)" = "0" ]; then
    for d in /app/data /home/app/.config/webpreview; do
        # Only walk the tree when the top directory is not already ours (first start after the upgrade)
        if [ "$(stat -c %u "$d")" != "$APP_UID" ]; then
            chown -R "$APP_UID:$APP_GID" "$d" || echo "entrypoint: could not change the owner of everything in $d" >&2
        fi
    done
    # As `app`: root has no CAP_FOWNER here, only an owner can change a mode
    setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups --no-new-privs \
        chmod -R go-rwx /app/data /home/app/.config/webpreview || echo "entrypoint: some file modes were left as they are" >&2
    # Switching to a non-root uid drops every capability; --no-new-privs stops regaining any
    exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups --no-new-privs "$@"
fi
chmod -R go-rwx /app/data /home/app/.config/webpreview || echo "entrypoint: some file modes were left as they are" >&2
exec "$@"

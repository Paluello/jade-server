#!/bin/sh
# Started as root (install/docker-compose.yml): becomes the owner of the music folder, so new albums belong
# to the same person as the others and nobody has to look up PUID and PGID. Setting them still works.
# Started as somebody else (`user:` in docker-compose.yml): nothing to do.
set -e
if [ "$(id -u)" = 0 ]; then
    uid="${PUID:-$(stat -c %u /music 2>/dev/null || echo 0)}"
    gid="${PGID:-$(stat -c %g /music 2>/dev/null || echo 0)}"
    if [ "$uid" != 0 ]; then
        mkdir -p /data
        if [ "$(stat -c %u /data)" != "$uid" ]; then chown -R "$uid:$gid" /data; fi
        for folder in /downloads /slskd; do
            if [ -d "$folder" ]; then chown "$uid:$gid" "$folder"; fi
        done
        exec setpriv --reuid "$uid" --regid "$gid" --clear-groups "$@"
    fi
fi
exec "$@"

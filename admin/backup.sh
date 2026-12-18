#!/bin/bash
set -euo pipefail

SRC=/home/user/server/my_server_identity
DEST=/home/user/server_data_backups

mkdir -p "$DEST"
exec 9<"$DEST"
flock -x 9

NEW="$DEST/$(date +'%Y-%m-%d_%H-%M-%S')"
LAST="$DEST/latest"

mkdir -p "$NEW"

if [ -e "$LAST" ]; then
  LINK_DEST="--link-dest=$(readlink -f "$LAST")"
else
  LINK_DEST=""
fi

rsync -a \
  ${LINK_DEST:+$LINK_DEST} \
  --include="proceduralmap.*" \
  --include="relationship.*" \
  --include="sv.files.*" \
  --include="player.*" \
  --exclude="*" \
  "$SRC/" "$NEW/"

ln -sfn "$NEW" "$LAST"

# rsync preserves directory modification times, so use the snapshot names.
CUTOFF=$(date -d '96 hours ago' +'%Y-%m-%d_%H-%M-%S')
for backup in "$DEST"/*; do
  name=${backup##*/}
  if [[ -d "$backup" && ! -L "$backup" && "$backup" != "$NEW" &&
        "$name" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}$ &&
        "$name" < "$CUTOFF" ]]; then
    rm -rf -- "$backup"
  fi
done

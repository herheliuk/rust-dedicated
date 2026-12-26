#!/usr/bin/env bash
set -e

SERVER_SEED_FILE=/home/steam/rustserver/server/server.seed

SERVER_LOGS_FOLDER=/home/steam/rustserver/server/logs
SERVER_LOGS_FILE="$SERVER_LOGS_FOLDER/$(date +'%Y-%m-%d_%H-%M-%S').log"

SERVER_SAVE_FILES_FOLDER=/home/steam/rustserver/server/my_server_identity

mkdir -p "$SERVER_LOGS_FOLDER"

# Delete log files older than two calendar months.
read -r current_month current_day current_time <<< "$(date -u '+%Y-%m %d %T')"
last_day_of_cutoff_month=$(date -u -d "$current_month-01 1 month ago 1 day ago" +%F)
log_cutoff_day=${last_day_of_cutoff_month##*-}
if (( 10#$current_day < 10#$log_cutoff_day )); then
  log_cutoff_day=$current_day
fi
find "$SERVER_LOGS_FOLDER" \
  -type f \
  -name "*.log" \
  ! -newermt "${last_day_of_cutoff_month%-*}-$log_cutoff_day $current_time UTC" \
  -delete

ln -sf "$SERVER_LOGS_FILE" "$SERVER_LOGS_FOLDER/last.log"
ln -sf "$SERVER_LOGS_FILE" ./last.log

# Wipe Cleanup

if [ -f "$SERVER_SEED_FILE" ]; then
  SERVER_SEED=$(cat "$SERVER_SEED_FILE")
else
  rand=$(od -An -N4 -tu4 /dev/urandom)
  SERVER_SEED=$(( rand & 0x7fffffff ))
  echo $SERVER_SEED > "$SERVER_SEED_FILE"

  if [ "${WIPE_SERVER_SAVE_FILES:-0}" -eq 1 ]; then
    rm -f "$SERVER_SAVE_FILES_FOLDER"/proceduralmap.* \
          "$SERVER_SAVE_FILES_FOLDER"/relationship.* \
          "$SERVER_SAVE_FILES_FOLDER"/sv.files.* \
          "$SERVER_SAVE_FILES_FOLDER"/player.*
  fi
fi

ORIGINAL_DIR="$(pwd)"

STEAM_APP_ID=258550
STEAM_BETA_BRANCH="${STEAM_BETA_BRANCH:-public}"
DOWNLOAD_THE_UPDATE="${DOWNLOAD_THE_UPDATE:-1}"

UPDATE_DIR="../new_version/$STEAM_APP_ID/$STEAM_BETA_BRANCH"

mkdir -p "$UPDATE_DIR"
cd "$UPDATE_DIR"

LOCKDIR="updating.lock"

trap 'exit 130' INT
trap 'exit 143' TERM

if [ "$DOWNLOAD_THE_UPDATE" = 1 ]; then
  echo "Checking for updates to Rust Dedicated Server..."
elif [ "$DOWNLOAD_THE_UPDATE" = 0 ]; then
  echo "Waiting 20 seconds for another container to claim the Steam update..."
  sleep 20
fi

if [ "$DOWNLOAD_THE_UPDATE" = 1 ] && mkdir "$LOCKDIR" 2>/dev/null; then
  echo "Downloading updates to Rust Dedicated Server..."

  trap 'rm -rf "$LOCKDIR"' EXIT

  # [Fix] Error! App '258550' state is 0x6 after update job.
  rm -rf steamapps/*

  steamcmd_output="$LOCKDIR/steamcmd.out"
  mkfifo "$steamcmd_output"

  # Give SteamCMD and its launcher a process group we can stop together.
  set -m
  bash /home/steam/steamcmd/steamcmd.sh \
    +force_install_dir "$(pwd)" \
    +login anonymous \
    +app_update "$STEAM_APP_ID" -beta "$STEAM_BETA_BRANCH" validate \
    +quit </dev/null >"$steamcmd_output" 2>&1 &
  steamcmd_pid=$!
  trap 'kill -KILL -- "-$steamcmd_pid" 2>/dev/null || :; rm -rf "$LOCKDIR"' EXIT

  while IFS= read -r line || [ -n "$line" ]; do
    printf '%s\n' "$line"
    case "$line" in
      *Success!*)
        echo "ENTRYPINT HANDOFF: Steam update completed successfully; starting the server."
        kill -KILL -- "-$steamcmd_pid" 2>/dev/null || :
        break
        ;;
    esac
  done < "$steamcmd_output"
  wait "$steamcmd_pid" 2>/dev/null || :
  set +m
  rm -f "$steamcmd_output"
  rmdir "$LOCKDIR" 2>/dev/null || :
  trap - EXIT
elif [ -d "$LOCKDIR" ]; then
  echo "Waiting up to 20 minutes for the other container to download the update..."
  WAIT_START=$SECONDS
  UPDATE_TIMED_OUT=0

  while [ -d "$LOCKDIR" ]; do
    if (( SECONDS - WAIT_START >= 1200 )); then
      UPDATE_TIMED_OUT=1
      echo "Timed out waiting for the update; starting with the existing server files."
      rm -rf "$LOCKDIR"
      break
    fi
    sleep 5
  done
fi

echo "Copying updated files to server directory..."

cp -r . "$ORIGINAL_DIR"

cd "$ORIGINAL_DIR"

# Run

echo "Setting up trap to restart the server on exit..."

trap 'curl -fsS -X POST "http://${ADMIN_CONTAINER_NAME}:8000/docker/restart" || :' EXIT

echo "Downloading Carbon..."

curl -vfL -- "${CARBON_URL:-https://github.com/CarbonCommunity/Carbon/releases/download/production_build/Carbon.Linux.Release.tar.gz}" \
  | tar -xz

if [ -n "${CARBON_RSM_URL:-}" ]; then
  echo "Downloading Carbon Ferrite RSM..."
  mkdir -p ./HarmonyMods

  rsm_path=./HarmonyMods/Carbon.Linux.Ferrite.RSM.dll
  if ! curl -vfL -o "$rsm_path" -- "$CARBON_RSM_URL"; then
    rm -f "$rsm_path"
    exit 1
  fi
fi

echo "Starting the server..."

if [ -f ./carbon.sh ]; then
  launcher=./carbon.sh
else
  launcher=./RustDedicated
fi

chmod +x "$launcher"

"$launcher" -batchmode \
  +server.seed $SERVER_SEED \
\
  +server.port $SERVER_PORT \
  +server.queryport $QUERY_PORT \
  +app.port $APP_PORT \
\
  +rcon.password ZxAKvf4zh7U3P1Pxxv70qjsRhHA3TK \
  +rcon.port 28016 \
\
  -logfile "$SERVER_LOGS_FILE" 2>&1 \
\
  &

wait $!

#!/bin/bash
# Installs or updates subsync, the subtitle sync checker and its status page. See README.md.
# Everything is inside main, so a half-finished download runs nothing.

main() {
  set -euo pipefail
  local image="${SUBSYNC_IMAGE:-ghcr.io/c0d4041292/video-and-subtitle-sync-unraid:latest}" name=subsync
  local data=/mnt/user/appdata/subsync port=8585 workers=1 threshold=0.6 hours=24 skip="" bazarr="" asked=""
  local movies="" tv=() trial="" all="" also=() size=() saved arg

  # --data must be known first, because the settings of the last install are kept there.
  local prev=""
  for arg in "$@"; do
    [ "$prev" = --data ] && data="$arg"
    [ "$arg" = --bazarr ] && asked=1
    prev="$arg"
  done
  saved="$data/install-settings"

  # With no folders given, reuse the last install's settings and let any new options win.
  case " $* " in
    *" --movies "*|*" --tv "*) ;;
    *) if [ -f "$saved" ]; then
         local old=(); mapfile -t old < "$saved"
         set -- "${old[@]}" "$@"
       fi ;;
  esac

  while [ $# -gt 0 ]; do
    case "$1" in
      --all) all=1; shift; continue ;;
      --trial) trial=1; shift; continue ;;
      --movies|--tv|--data|--port|--workers|--threshold|--hours|--also|--skip|--trial-size|--bazarr)
        [ $# -ge 2 ] || die "$1 needs a value." ;;
      *) die "Unknown option: $1" ;;
    esac
    case "$1" in
      --movies) movies="${2%/}" ;;
      --tv) tv+=("${2%/}") ;;
      --data) data="${2%/}" ;;
      --port) port="$2" ;;
      --workers) workers="$2" ;;
      --threshold) threshold="$2" ;;
      --hours) hours="$2" ;;
      --skip) skip="$2" ;;
      --bazarr) bazarr="$2" ;;
      --trial-size) [[ "$2" =~ ^[1-9][0-9]*$ ]] || die "--trial-size needs a whole number."
        trial=1; size=(--size "$2") ;;
      --also) trial=1; also+=("$2") ;;
    esac
    shift 2
  done

  [ -n "$movies" ] || [ ${#tv[@]} -gt 0 ] || die "Say where your media is, with --movies FOLDER and/or --tv FOLDER."
  [ -z "$trial" ] || [ -z "$all" ] || die "Use either --trial or --all, not both."
  [[ "$data" = /* ]] || die "--data must be a full path."
  case "$bazarr" in
    "") ;;
    *[!0-9]*) [[ "$bazarr" =~ ^https?://[^[:space:]/]+ ]] || die "--bazarr needs a port, such as 6767, or an address starting with http://." ;;
  esac
  command -v docker >/dev/null || die "Docker was not found. Run this in the Unraid terminal with Docker turned on."

  local mounts=() paths=() folders=() keep=(--data "$data" --port "$port" --workers "$workers" --threshold "$threshold" --hours "$hours" --skip "$skip")
  if [ -n "$movies" ]; then
    check_folder "$movies"
    mounts+=(-v "$movies:/movies:ro"); paths+=(/movies); folders+=("$movies"); keep+=(--movies "$movies")
  fi
  local t base
  for t in "${tv[@]}"; do
    check_folder "$t"
    base="$(basename "$t")"
    case ":$(IFS=:; echo "${paths[*]}"):" in *":/tv/$base:"*) die "Two TV folders are both named $base." ;; esac
    mounts+=(-v "$t:/tv/$base:ro"); paths+=("/tv/$base"); folders+=("$t"); keep+=(--tv "$t")
  done

  # The container cannot use "localhost" for this server, so a bare port goes through Docker's own name for it.
  local extra=() address="$bazarr"
  if [ -n "$bazarr" ]; then
    keep+=(--bazarr "$bazarr")
    [[ "$bazarr" = http* ]] || address="http://host.docker.internal:$bazarr"
    extra=(--add-host host.docker.internal:host-gateway -e BAZARR_URL="$address")
  fi

  echo "Downloading $image"
  docker pull "$image" || die "The download failed. Nothing was changed."

  if [ ! -d "$data" ]; then mkdir -p "$data"; fi
  chown 99:100 "$data"                          # Unraid's usual owner, which the container runs as
  if [ -n "$asked" ] && [ -n "$bazarr" ]; then setup_bazarr; fi
  if [ -n "$all" ]; then rm -f "$data/only.txt"; fi
  if [ -n "$trial" ]; then
    # Done before the start, so that a full scan does not begin first.
    docker run --rm --user 99:100 --network none -e SKIP_LIBRARIES="$skip" -e MEDIA_PATHS="$(IFS=:; echo "${paths[*]}")" \
      "${mounts[@]}" -v "$data:/config" "$image" python -m subsync trial "${size[@]}" -- "${also[@]}" >/dev/null \
      || die "The trial list could not be made. Nothing was started."
  fi

  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" --restart unless-stopped \
    --user 99:100 --cap-drop ALL --security-opt no-new-privileges \
    --memory 4g --cpu-shares 128 \
    -e MEDIA_PATHS="$(IFS=:; echo "${paths[*]}")" -e WORKERS="$workers" \
    -e THRESHOLD_SECONDS="$threshold" -e SCAN_INTERVAL_HOURS="$hours" \
    -e SKIP_LIBRARIES="$skip" "${extra[@]}" \
    -p "$port:8585" "${mounts[@]}" -v "$data:/config" \
    --label net.unraid.docker.webui="http://[IP]:[PORT:8585]" \
    "$image" >/dev/null || die "The container could not start. See the message above."
  printf '%s\n' "${keep[@]}" > "$saved"

  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 2
    if docker exec "$name" python -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8585/healthz")' 2>/dev/null; then
      if [ -f "$data/only.txt" ]; then
        echo "Checking only what is listed in $data/only.txt. Use --all to check everything."
      fi
      echo "Running. Open http://$(hostname -I 2>/dev/null | awk '{print $1}'):$port"
      return 0
    fi
  done
  docker logs --tail 30 "$name"
  die "It did not start properly. The log is above."
}

# Uses the variables of main. The key goes from the keyboard to a file that only the container can read.
setup_bazarr() {
  local file="$data/bazarr-key" key code try
  for try in 1 2 3 4; do
    if [ -s "$file" ]; then
      code=0
      docker run --rm --user 99:100 --cap-drop ALL "${extra[@]}" -v "$data:/config:ro" "$image" python -m subsync bazarr-check || code=$?
      [ "$code" != 0 ] || return 0
      [ "$code" = 3 ] || die "Bazarr did not answer at $address. Check the port or address after --bazarr. The running checker was not changed."
      rm -f "$file"
    fi
    [ "$try" != 4 ] || break
    { : < /dev/tty; } 2>/dev/null || die "Run this in a terminal, so that it can ask for the Bazarr API key."
    echo "Paste the API key from Bazarr (Settings > General > Security) and press Enter. It is not shown while you paste." > /dev/tty
    IFS= read -rs key < /dev/tty || die "No key was given. The running checker was not changed."
    key="${key//[^[:alnum:]_-]/}"
    [ -n "$key" ] || continue
    ( umask 077; printf '%s\n' "$key" > "$file" )
    chown 99:100 "$file"
  done
  die "Bazarr did not accept the key. The running checker was not changed."
}

die() { echo "$*" >&2; exit 1; }

check_folder() {
  [[ "$1" = /* ]] || die "Use the full path of the folder: $1"
  [[ "$1" != *:* ]] || die "Folder names with a colon do not work: $1"
  [ -d "$1" ] || die "This folder was not found: $1"
}

main "$@"

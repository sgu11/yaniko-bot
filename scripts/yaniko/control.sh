#!/usr/bin/env bash
set -euo pipefail
umask 077

die() { printf 'yaniko-bot: %s\n' "$*" >&2; exit 1; }
[[ $(id -u) == 0 ]] || die 'run as root on the deployment host'
[[ $(id -u yaniko-bot) == 1003 && $(id -G yaniko-bot) == 1003 ]] \
  || die 'dedicated account identity or group membership changed'

runtime=/run/user/1003
backing=/var/lib/yaniko-bot/runtime.ext4
data=/srv/yaniko-bot/data
compose=/srv/yaniko-bot/artifacts/compose.yaml
profile_pending=/root/.yaniko-bot-profile-switch-pending

as_lab() {
  sudo -u yaniko-bot env -i HOME=/home/yaniko-bot \
    PATH=/usr/local/bin:/usr/bin:/bin \
    XDG_RUNTIME_DIR="$runtime" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" \
    DOCKER_HOST="unix://$runtime/docker.sock" "$@"
}

root_controlled() {
  [[ -e $1 && ! -L $1 && $(stat -c %u "$1") == 0 ]] \
    || die "missing or non-root-owned control path: $1"
  local mode
  mode=$(stat -c %a "$1")
  (( (8#$mode & 8#022) == 0 )) || die "writable control path: $1"
}

check_artifacts() {
  for path in /srv/yaniko-bot /srv/yaniko-bot/artifacts "$compose" \
      /etc/yaniko-bot /etc/yaniko-bot/config.yaml /etc/yaniko-bot/empty.env \
      /etc/yaniko-bot/SOUL.md /etc/yaniko-bot/empty-dir \
      /srv/yaniko-bot/artifacts/socket-bridge.py \
      /srv/yaniko-bot/artifacts/discord-turn.py \
      /srv/yaniko-bot/artifacts/model_profiles.py \
      /srv/yaniko-bot/artifacts/image_profiles.py \
      /srv/yaniko-bot/artifacts/whalechan \
      /srv/yaniko-bot/artifacts/whalechan/SOURCE.md \
      /srv/yaniko-bot/artifacts/whalechan/character-spec.md \
      /srv/yaniko-bot/artifacts/whalechan/form-profiles.md \
      /srv/yaniko-bot/artifacts/whalechan/reference-index.md \
      /srv/yaniko-bot/artifacts/whalechan/reference-catalog.json \
      /srv/yaniko-bot/artifacts/whalechan/assets/standard/01_gentle_wave.jpg \
      /srv/yaniko-bot/artifacts/whalechan/assets/compact/0102_intimate_relationship_question_rendered_isolated.jpg \
      /srv/yaniko-bot/artifacts/whalechan/assets/semi-chibi/neutral_standing_front_isolated.jpg \
      /srv/yaniko-bot/artifacts/whalechan/assets/chibi/0067_angry_you_are_silly_reply_rendered_isolated.jpg \
      /srv/yaniko-bot/artifacts/whalechan/assets/super-deformed/0019_literal_love_reply_rendered_isolated.jpg \
      /srv/yaniko-bot/artifacts/x_post.py \
      /usr/local/libexec/yaniko-bot-discord/x_post.py \
      /etc/yaniko-bot/skills /etc/yaniko-bot/skills/x-post \
      /etc/yaniko-bot/skills/prompt_modules.py \
      /etc/yaniko-bot/skills/x-post/SKILL.md \
      /etc/yaniko-bot/skills/pele-visualization \
      /etc/yaniko-bot/skills/pele-visualization/SKILL.md \
      /etc/yaniko-bot/model-profile.json \
      /etc/yaniko-bot/image-profile.json \
      /srv/yaniko-bot/artifacts/prompt_modules.py \
      /srv/yaniko-bot/artifacts/capabilities.py \
      /srv/yaniko-bot/artifacts/generated_image.py \
      /srv/yaniko-bot/artifacts/chart_tools.py \
      /srv/yaniko-bot/artifacts/statistical_sources.py \
      /usr/local/libexec/yaniko-bot-discord/chart_tools.py \
      /usr/local/libexec/yaniko-bot-discord/statistical_sources.py \
      /usr/local/libexec/yaniko-bot-discord/data_chart.py \
      /usr/local/libexec/yaniko-bot-discord/visualization.py \
      /opt/yaniko-bot-pele /opt/yaniko-bot-pele/render.mjs \
      /opt/yaniko-bot-pele/package.json /opt/yaniko-bot-pele/package-lock.json \
      /opt/yaniko-bot-pele/node_modules /opt/yaniko-bot-pele/node_modules/pele/dist/pele.js \
      /opt/yaniko-bot-pele/node_modules/@resvg/resvg-js/index.js \
      /opt/yaniko-bot-pele/node_modules/@resvg/resvg-js-linux-arm64-gnu/resvgjs.linux-arm64-gnu.node \
      /srv/yaniko-bot/artifacts/yaniko_runtime \
      /srv/yaniko-bot/artifacts/yaniko_runtime/__init__.py \
      /srv/yaniko-bot/artifacts/yaniko_runtime/agent.py \
      /srv/yaniko-bot/artifacts/yaniko_runtime/keyless_exa.py \
      /srv/yaniko-bot/artifacts/yaniko_runtime/memory.py \
      /srv/yaniko-bot/artifacts/yaniko_runtime/tools.py \
      /srv/yaniko-bot/artifacts/yaniko_runtime/wire.py \
      /etc/yaniko-bot/bundled-plugins; do
    root_controlled "$path"
  done
  if [[ -e /etc/yaniko-bot/yaniko-endpoints.env || -L /etc/yaniko-bot/yaniko-endpoints.env ]]; then
    root_controlled /etc/yaniko-bot/yaniko-endpoints.env
    [[ -f /etc/yaniko-bot/yaniko-endpoints.env ]] || die 'endpoint configuration must be a file'
  fi
  root_controlled /usr/local/libexec/yaniko-bot-discord/cpa_x_search.py
  root_controlled /etc/yaniko-bot/bundled-plugins/cpa-x-search
  root_controlled /etc/yaniko-bot/bundled-plugins/cpa-x-search/plugin.yaml
  root_controlled /etc/yaniko-bot/bundled-plugins/cpa-x-search/__init__.py
  root_controlled /etc/yaniko-bot/bundled-plugins/x-cookie-search
  for path in /etc/yaniko-bot/bundled-plugins/x-cookie-search/plugin.yaml \
      /etc/yaniko-bot/bundled-plugins/x-cookie-search/__init__.py \
      /etc/yaniko-bot/bundled-plugins/convert-time \
      /etc/yaniko-bot/bundled-plugins/convert-time/plugin.yaml \
      /etc/yaniko-bot/bundled-plugins/convert-time/__init__.py \
      /etc/yaniko-bot/bundled-plugins/cpa-image \
      /etc/yaniko-bot/bundled-plugins/cpa-image/plugin.yaml \
      /etc/yaniko-bot/bundled-plugins/cpa-image/__init__.py \
      /etc/yaniko-bot/bundled-plugins/data-chart \
      /etc/yaniko-bot/bundled-plugins/data-chart/plugin.yaml \
      /etc/yaniko-bot/bundled-plugins/data-chart/__init__.py \
      /etc/yaniko-bot/bundled-plugins/web-broker \
      /etc/yaniko-bot/bundled-plugins/web-broker/plugin.yaml \
      /etc/yaniko-bot/bundled-plugins/web-broker/__init__.py \
      /usr/local/libexec/yaniko-bot-discord/web_broker.py; do
    root_controlled "$path"
  done
  [[ $(find /etc/yaniko-bot/bundled-plugins -mindepth 1 -maxdepth 1 | wc -l) == 6 ]] \
    || die 'unexpected bundled web plugin view'
}

check_mount() {
  local source options
  mountpoint -q "$data" || die 'bounded runtime filesystem is not mounted'
  [[ $(findmnt -n -o FSTYPE --target "$data") == ext4 ]] || die 'unexpected runtime filesystem'
  source=$(findmnt -n -o SOURCE --target "$data")
  [[ $(losetup -n -O BACK-FILE "$source") == "$backing" ]] \
    || die 'runtime mount is not backed by the dedicated image'
  options=,$(findmnt -n -o OPTIONS --target "$data"),
  [[ $options == *,nodev,* && $options == *,nosuid,* ]] || die 'runtime mount protection missing'
}

compose_cmd() { as_lab docker compose -f "$compose" "$@"; }

check_discord_artifacts() {
  local item
  for item in /usr/local/libexec/yaniko-bot-discord-relay \
      /usr/local/libexec/yaniko-bot-discord-gateway \
      /usr/local/libexec/yaniko-bot-notify-ingress \
      /usr/local/libexec/yaniko-bot-discord/notify_protocol.py \
      /usr/local/libexec/yaniko-bot-discord/discord_notify.py \
      /etc/systemd/system/yaniko-bot-notify.service \
      /usr/local/libexec/yaniko-bot-discord-worker /opt/yaniko-bot-discord \
      /usr/local/libexec/yaniko-bot-discord-admin \
      /usr/local/libexec/yaniko-bot-discord \
      /usr/local/libexec/yaniko-bot-discord/naver_stock.py \
      /usr/local/libexec/yaniko-bot-discord/news_search.py \
      /usr/local/libexec/yaniko-bot-discord/stock_chart.py \
      /usr/local/libexec/yaniko-bot-discord/upbit_crypto.py \
      /usr/local/libexec/yaniko-bot-discord/attach_image.py \
      /usr/local/libexec/yaniko-bot-discord/research_photos.py \
      /usr/local/libexec/yaniko-bot-discord/prompt_modules.py \
      /usr/local/libexec/yaniko-bot-discord/turn_router.py \
      /usr/local/libexec/yaniko-bot-discord/capabilities.py \
      /usr/local/libexec/yaniko-bot-discord/generated_image.py \
      /usr/local/libexec/yaniko-bot-discord/generated_video.py \
      /usr/local/libexec/yaniko-bot-discord/usage_fx.py \
      /usr/local/libexec/yaniko-bot-discord/knoc_oil.py \
      /opt/yaniko-bot-discord-fonts \
      /opt/yaniko-bot-discord-fonts/NanumGothic-Regular.ttf \
      /opt/yaniko-bot-discord-fonts/NanumGothic-Bold.ttf \
      /opt/yaniko-bot-discord-fonts/OFL.txt \
      /etc/systemd/system/yaniko-bot-discord.service \
      /etc/systemd/system/yaniko-bot-discord-worker.service \
      /etc/systemd/system/yaniko-bot-discord-worker.socket \
      /etc/systemd/system/yaniko-bot-discord2.service \
      /etc/systemd/system/yaniko-bot-discord-worker2.service \
      /etc/systemd/system/yaniko-bot-discord-worker2.socket \
      /etc/systemd/system/yaniko-bot-discord-worker@.service \
      /etc/systemd/system/yaniko-bot-discord-worker@.socket \
      /etc/yaniko-bot/discord-routes.json \
      /etc/yaniko-bot/discord.key; do
    root_controlled "$item"
  done
  [[ -f /etc/yaniko-bot/discord.key &&
      $(stat -c '%u:%g:%a' /etc/yaniko-bot/discord.key) == 0:0:600 ]] \
    || die 'Discord credential source must be a root:root 0600 regular file'
  [[ ! -L /etc/yaniko-bot/discord2.key && -f /etc/yaniko-bot/discord2.key &&
      $(stat -c '%u:%g:%a' /etc/yaniko-bot/discord2.key) == 0:0:600 ]] \
    || die 'Second Discord credential source must be a root:root 0600 regular file'
  [[ ! -L /etc/yaniko-bot/discord-routes.json && -f /etc/yaniko-bot/discord-routes.json &&
      $(stat -c '%u:%g:%a' /etc/yaniko-bot/discord-routes.json) == 0:0:600 ]] \
    || die 'Discord routes must be a root:root 0600 regular file'
  [[ ! -L /etc/yaniko-bot/soniox.key && -f /etc/yaniko-bot/soniox.key &&
      $(stat -c '%u:%g:%a' /etc/yaniko-bot/soniox.key) == 0:0:600 ]] \
    || die 'Soniox credential source must be a root:root 0600 regular file'
  getent group yaniko-bot-discord-socket >/dev/null \
    || die 'dedicated Discord worker socket group is missing'
  getent group yaniko-bot-notify-socket >/dev/null \
    || die 'dedicated notify socket group is missing'
  [[ ! -L /etc/yaniko-bot/notify-targets.json && -f /etc/yaniko-bot/notify-targets.json &&
      $(stat -c '%u:%g:%a' /etc/yaniko-bot/notify-targets.json) == 0:0:600 ]] \
    || die 'Notify targets must be a root:root 0600 regular file'
  if [[ -e /etc/yaniko-bot/notify.token || -L /etc/yaniko-bot/notify.token ]]; then
    [[ ! -L /etc/yaniko-bot/notify.token && -f /etc/yaniko-bot/notify.token &&
        $(stat -c '%u:%g:%a' /etc/yaniko-bot/notify.token) == 0:0:600 ]] \
      || die 'Notify token must be a root:root 0600 regular file'
  fi
}

extra_stacks() {
  root_controlled /etc/yaniko-bot/discord-routes.json
  python3 - <<'PY'
import json
from pathlib import Path
value = json.loads(Path('/etc/yaniko-bot/discord-routes.json').read_text())
if not isinstance(value, dict) or set(value) - {'routes', 'dm_routes'} or not isinstance(value.get('routes'), list) or len(value['routes']) > 128:
    raise SystemExit('invalid Discord routes')
stacks = set()
for entry in value['routes']:
    if not isinstance(entry, dict) or set(entry) != {'guild_id', 'channel_id', 'stack'}:
        raise SystemExit('invalid Discord route')
    stack = entry['stack']
    if type(stack) is not int or not 1 <= stack <= 64:
        raise SystemExit('invalid Discord stack')
    if stack >= 3:
        stacks.add(stack)
dm_routes = value.get('dm_routes', [])
if not isinstance(dm_routes, list) or len(dm_routes) > 62:
    raise SystemExit('invalid DM routes')
for entry in dm_routes:
    if not isinstance(entry, dict) or set(entry) != {'user_id', 'stack'}:
        raise SystemExit('invalid DM route')
    stack = entry['stack']
    if type(stack) is not int or not 3 <= stack <= 64 or stack in stacks:
        raise SystemExit('invalid DM stack')
    stacks.add(stack)
for stack in sorted(stacks):
    print(stack)
PY
}

active_extra_stacks() {
  local stack
  for ((stack=3; stack<=64; stack++)); do
    if systemctl is-active --quiet "yaniko-bot-discord-worker@${stack}.socket" || \
       systemctl is-active --quiet "yaniko-bot-discord-worker@${stack}.service"; then
      printf '%s\n' "$stack"
    fi
  done
}

worker_stacks() {
  local configured active
  configured=$(extra_stacks) || return 1
  active=$(active_extra_stacks) || return 1
  printf '%s\n' 1 2 $configured $active | sort -nu
}

worker_idle() {
  WORKER_SOCK=$1 python3 - <<'PY'
import json, os, socket
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(5)
    client.connect(os.environ["WORKER_SOCK"])
    client.sendall(b'GET /v1/status HTTP/1.0\r\n\r\n')
    with client.makefile('rb') as stream:
        response = stream.read(4097)
value = json.loads(response.split(b'\r\n\r\n', 1)[1])
if value.get('inflight') is not False or value.get('stopping') is not False:
    raise SystemExit('worker is not idle; do not interrupt')
PY
}

stop_discord() {
  local stack stacks
  stacks=$(active_extra_stacks) || die 'Discord worker state unavailable'
  if systemctl is-active --quiet yaniko-bot-discord2.service; then
    die 'legacy second relay is active; inspect before stopping'
  fi
  if [[ -f /etc/systemd/system/yaniko-bot-notify.service ]]; then
    systemctl stop yaniko-bot-notify.service
  fi
  if [[ -f /etc/systemd/system/yaniko-bot-discord.service ]]; then
    if systemctl is-active --quiet yaniko-bot-discord.service; then
      python3 /usr/local/libexec/yaniko-bot-discord-admin drain || die 'relay did not drain; do not interrupt'
    fi
    if systemctl is-active --quiet yaniko-bot-discord-worker.socket || systemctl is-active --quiet yaniko-bot-discord-worker.service; then
      worker_idle /run/yaniko-bot-discord-worker/worker.sock
    fi
    if systemctl is-active --quiet yaniko-bot-discord-worker2.socket || systemctl is-active --quiet yaniko-bot-discord-worker2.service; then
      worker_idle /run/yaniko-bot-discord-worker2/worker.sock
    fi
    for stack in $stacks; do
      if systemctl is-active --quiet "yaniko-bot-discord-worker@${stack}.socket" || systemctl is-active --quiet "yaniko-bot-discord-worker@${stack}.service"; then
        worker_idle "/run/yaniko-bot-discord-worker-${stack}/worker.sock"
      fi
    done
    systemctl stop yaniko-bot-discord.service
    systemctl stop yaniko-bot-discord-worker.service yaniko-bot-discord-worker.socket
    systemctl stop yaniko-bot-discord-worker2.service yaniko-bot-discord-worker2.socket
    for stack in $stacks; do
      systemctl stop "yaniko-bot-discord-worker@${stack}.service" "yaniko-bot-discord-worker@${stack}.socket"
    done
  fi
}

prepare() {
    if [[ -e $profile_pending || -L $profile_pending ]]; then
      root_controlled "$profile_pending"
      local profile_receipt
      profile_receipt=$(cat -- "$profile_pending")
      [[ $profile_receipt =~ ^yaniko-bot-profile-switch-[a-z0-9_]+$ &&
         ${HERMES_PROFILE_SWITCH_RECEIPT:-} == "$profile_receipt" ]] ||
        die 'profile switch pending; recover it before starting Hermes'
    fi
    check_artifacts
    root_controlled /var/lib/yaniko-bot
    root_controlled "$backing"
    root_controlled "$data"
    [[ -f $backing && $(stat -c %s "$backing") == 5368709120 ]] \
      || die 'runtime image must be the existing 5 GiB regular file'
    if ! mountpoint -q "$data"; then
      mount -o loop,nodev,nosuid "$backing" "$data"
    fi
    check_mount
    root_controlled /usr/local/libexec/yaniko-bot-model-proxy
    root_controlled /etc/systemd/system/yaniko-bot-model-proxy.socket
    root_controlled /etc/systemd/system/yaniko-bot-model-proxy.service
    root_controlled /usr/local/libexec/yaniko-bot-x-search
    root_controlled /usr/local/libexec/yaniko-bot-x-search-server
    root_controlled /opt/yaniko-bot-x
    root_controlled /etc/systemd/system/yaniko-bot-x-search.socket
    root_controlled /etc/systemd/system/yaniko-bot-x-search.service
    systemctl start yaniko-bot-x-search.socket
    systemctl start yaniko-bot-model-proxy.socket
    systemctl start user@1003.service
    local docker_boot_state
    docker_boot_state=$(as_lab systemctl --user is-enabled docker.service 2>/dev/null) || :
    [[ $docker_boot_state == disabled ]] \
      || die 'rootless Docker must remain disabled at boot'
    loginctl enable-linger yaniko-bot
    [[ $(loginctl show-user yaniko-bot -p Linger --value) == yes ]] \
      || die 'dedicated runtime user must linger across session cleanup'
    as_lab systemctl --user start docker.service
}

case ${1:-status} in
  prepare)
    [[ $# == 1 ]] || die 'usage: control.sh prepare'
    prepare
    ;;
  stop)
    [[ $# == 1 ]] || die 'usage: control.sh stop'
    check_artifacts
    stop_discord
    as_lab docker info >/dev/null 2>&1 || die 'rootless Docker is unavailable'
    if as_lab docker inspect yaniko-bot >/dev/null 2>&1; then
      [[ $(as_lab docker inspect yaniko-bot --format '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "com.docker.compose.service"}}') == yaniko-bot/hermes ]] \
        || die 'container name belongs to an unknown deployment'
      as_lab docker stop yaniko-bot
    else
      printf 'yaniko-bot=not_running\n'
    fi
    systemctl stop yaniko-bot-model-proxy.service yaniko-bot-model-proxy.socket
    systemctl stop yaniko-bot-x-search.service yaniko-bot-x-search.socket
    ;;
  worker-stacks)
    [[ $# == 1 ]] || die 'usage: control.sh worker-stacks'
    worker_stacks
    ;;
  status)
    check_artifacts
    if mountpoint -q "$data"; then check_mount; printf 'runtime_mount=verified\n';
    else printf 'runtime_mount=unmounted\n'; fi
    if [[ -S $runtime/docker.sock ]]; then compose_cmd ps -a;
    else printf 'rootless_docker=not_running\n'; fi
    systemctl show yaniko-bot-model-proxy.socket yaniko-bot-model-proxy.service \
      -p Id -p ActiveState -p SubState
    systemctl show yaniko-bot-x-search.socket yaniko-bot-x-search.service \
      -p Id -p ActiveState -p SubState
    if [[ -f /etc/systemd/system/yaniko-bot-notify.service ]]; then
      systemctl show yaniko-bot-notify.service -p Id -p ActiveState -p SubState
    fi
    if [[ -f /etc/systemd/system/yaniko-bot-discord.service ]]; then
      systemctl show yaniko-bot-discord.service yaniko-bot-discord-worker.socket \
        yaniko-bot-discord-worker.service -p Id -p ActiveState -p SubState
    fi
    if [[ -f /etc/systemd/system/yaniko-bot-discord2.service ]]; then
      systemctl show yaniko-bot-discord2.service yaniko-bot-discord-worker2.socket \
        yaniko-bot-discord-worker2.service -p Id -p ActiveState -p SubState
    fi
    if [[ -f /etc/yaniko-bot/discord-routes.json ]]; then
      stacks=$(worker_stacks) || die 'Discord worker state unavailable'
      for stack in $stacks; do
        if (( stack >= 3 )); then
          systemctl show "yaniko-bot-discord-worker@${stack}.socket" "yaniko-bot-discord-worker@${stack}.service" \
            -p Id -p ActiveState -p SubState
        fi
      done
    fi
    if [[ ! -S $runtime/docker.sock ]] &&
        { systemctl is-active --quiet yaniko-bot-discord.service || systemctl is-active --quiet yaniko-bot-discord2.service; }; then
      die 'Discord is active without rootless Docker; run yaniko-bot prepare'
    fi
    ;;
  discord-start)
    [[ $# == 1 ]] || die 'usage: control.sh discord-start'
    check_discord_artifacts
    notify_state=$(python3 /usr/local/libexec/yaniko-bot-notify-ingress --check-targets) \
      || die 'notify credential validation failed'
    /opt/yaniko-bot-discord/bin/python /usr/local/libexec/yaniko-bot-discord-gateway --validate-routes \
      || die 'Discord route validation failed'
    prepare
    [[ -z $(as_lab docker ps -aq) ]] \
      || die 'lab containers exist; finish the active lab work before starting Discord'
    systemctl is-active --quiet yaniko-bot-discord2.service && die 'legacy second relay must be stopped'
    stacks=$(extra_stacks) || die 'Discord route configuration invalid'
    systemctl start yaniko-bot-discord-worker.socket
    systemctl start yaniko-bot-discord-worker2.socket
    for stack in $stacks; do
      systemctl start "yaniko-bot-discord-worker@${stack}.socket"
    done
    systemctl start yaniko-bot-discord.service
    if [[ $notify_state == enabled ]]; then
      notify_socket=/run/yaniko-bot-discord-notify/notify.sock
      for (( attempt=0; attempt<60; attempt++ )); do
        if [[ -S $notify_socket && $(stat -c %a "${notify_socket%/*}") == 750 ]] &&
            python3 /usr/local/libexec/yaniko-bot-discord-admin status |
              python3 -c 'import json, sys; sys.exit(json.load(sys.stdin).get("ready") is not True)' 2>/dev/null; then
          break
        fi
        systemctl is-active --quiet yaniko-bot-discord.service || die 'Discord gateway exited before notify startup'
        sleep 1
      done
      (( attempt < 60 )) || die 'Discord gateway or notify socket did not become ready'
      systemctl start yaniko-bot-notify.service
    fi
    ;;
  discord-stop)
    [[ $# == 1 ]] || die 'usage: control.sh discord-stop'
    stop_discord
    ;;
  cli)
    shift
    stacks=$(worker_stacks) || die 'Discord worker state unavailable'
    [[ $stacks == $'1\n2' ]] || die 'CLI is unavailable while additional Discord stacks are configured or active'
    prepare
    if as_lab docker inspect yaniko-bot >/dev/null 2>&1; then
      die 'yaniko-bot container already exists; inspect or stop it before another run'
    fi
    tty_args=(-T)
    if [[ -t 0 && -t 1 ]]; then tty_args=(); fi
    if [[ $# == 0 ]]; then set -- --help; fi
    as_lab flock -n "$runtime/yaniko-bot-turn.lock" bash -c '
      set -eu
      if [[ -e "$1" || -L "$1" || -e "$2" || -L "$2" ]]; then
        echo "yaniko-bot: stop Discord and verify resident cleanup before CLI use" >&2
        exit 1
      fi
      shift 2
      for resident in yaniko-bot-discord-turn yaniko-bot-discord-turn-2; do
        found=$(docker ps -aq --filter "name=^/${resident}$")
        if [[ -n "$found" ]]; then
          echo "yaniko-bot: resident container still exists; inspect its ownership" >&2
          exit 1
        fi
      done
      exec "$@"
    ' yaniko-bot-cli "$runtime/yaniko-bot-discord-resident.owner" "$runtime/yaniko-bot-discord-resident-2.owner" \
      docker compose -f "$compose" run --rm --no-deps --pull never \
      "${tty_args[@]}" --name yaniko-bot hermes "$@"
    ;;
  *) die 'usage: control.sh {prepare|stop|status|worker-stacks|discord-start|discord-stop|cli [Hermes arguments]}' ;;
esac

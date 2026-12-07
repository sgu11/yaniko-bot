#!/bin/sh
set -eu
umask 077

target=/opt/yaniko-bot-x
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
runtime_lock=$root/config/yaniko/x-search-requirements.txt
build_lock=$root/config/yaniko/x-search-build-requirements.txt

[ "$(id -u)" = 0 ] || { echo 'Run as root on the deployment host.' >&2; exit 1; }
[ -n "${YANIKO_DEPLOY_HOST:-}" ] && [ "$(hostname -s)" = "$YANIKO_DEPLOY_HOST" ] && [ "$(uname -m)" = aarch64 ] || {
    echo 'This lock requires the configured aarch64 deployment host.' >&2; exit 1;
}
python3 -c 'import sys; assert sys.version_info[:3] == (3,14,4)' || {
    echo 'CPython 3.14.4 with venv/ensurepip is required; do not change system Python.' >&2; exit 1;
}

if [ "${1-}" = --verify-existing ]; then
    [ "$#" = 1 ] && [ -x "$target/bin/python" ] || exit 1
    "$target/bin/python" - "$runtime_lock" <<'PY'
import importlib.metadata, pathlib, sys
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if not line or line.startswith('#'):
        continue
    name, version = line.split()[0].split('==')
    assert importlib.metadata.version(name) == version, name
import twikit, x_client_transaction
print('Locked versions and imports match; artifact identity requires the installation receipt.')
PY
    "$target/bin/python" -m pip check
    exit 0
fi
[ "$#" = 0 ] || { echo 'Usage: install-x-runtime.sh [--verify-existing]' >&2; exit 1; }
[ ! -e "$target" ] && [ ! -L "$target" ] || {
    echo 'Existing target: preserve it. Use --verify-existing; rebuild/rollback needs owner review.' >&2; exit 1;
}

receipt=$(mktemp -d /root/yaniko-bot-x-install-XXXXXXXX)
mkdir "$receipt/inputs"
cp "$runtime_lock" "$receipt/runtime.lock"
cp "$build_lock" "$receipt/build.lock"
python3 -m venv "$target"
chmod 0755 "$target"

"$target/bin/python" -m pip download --require-hashes --only-binary=:all: \
    --dest "$receipt/inputs" -r "$build_lock"
"$target/bin/python" -m pip install --no-index --find-links "$receipt/inputs" \
    --require-hashes -r "$build_lock"
"$target/bin/python" -m pip download --require-hashes --no-deps \
    --only-binary=:all: --no-binary=pyjsparser --no-build-isolation \
    --dest "$receipt/inputs" -r "$runtime_lock"

"$target/bin/python" -m pip install --no-index --find-links "$receipt/inputs" \
    --require-hashes --no-build-isolation -r "$runtime_lock"
"$target/bin/python" -m pip check
"$target/bin/python" -c 'import twikit, x_client_transaction'
sha256sum "$receipt"/*.lock > "$receipt/lock-sha256.txt"
find "$receipt/inputs" -type f -exec sha256sum '{}' \; > "$receipt/input-sha256.txt"
chmod -R a+rX "$target"
echo "Runtime installed; value-free receipt: $receipt"
echo 'Deploy adapter/service separately. No authenticated X request was made.'

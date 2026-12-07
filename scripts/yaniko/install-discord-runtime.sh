#!/bin/sh
set -eu
umask 077
target=/opt/yaniko-bot-discord
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
lock=$root/config/yaniko/discord-requirements.txt
fonts=$root/config/yaniko/discord-fonts.tsv
[ "$(id -u)" = 0 ] || { echo 'Run as root on the deployment host.' >&2; exit 1; }
[ -n "${YANIKO_DEPLOY_HOST:-}" ] && [ "$(hostname -s)" = "$YANIKO_DEPLOY_HOST" ] && [ "$(uname -m)" = aarch64 ] || {
    echo 'This lock requires the configured aarch64 deployment host.' >&2; exit 1;
}
python3 -c 'import sys; assert sys.version_info[:3] == (3,14,4)' || {
    echo 'CPython 3.14.4 with venv/ensurepip is required; do not replace system Python.' >&2; exit 1;
}
pip_safe() {
    env -i PATH=/usr/bin:/bin PIP_CONFIG_FILE=/dev/null "$target/bin/python" \
        -m pip --disable-pip-version-check --no-cache-dir "$@"
}
font_assets() {
    env -i PATH=/usr/bin:/bin /usr/bin/python3 - "$fonts" "$1" <<'PY'
import hashlib, os, pathlib, re, stat, sys, tempfile, urllib.request
root = pathlib.Path('/opt/yaniko-bot-discord-fonts')
verify_only = sys.argv[2] == 'verify'
nanum = r'google/fonts/[0-9a-f]{40}/ofl/nanumgothic/'
noto = r'notofonts/noto-cjk/[0-9a-f]{40}/'
sources = {
    **{name: nanum + re.escape(name)
       for name in ('NanumGothic-Regular.ttf', 'NanumGothic-Bold.ttf', 'OFL.txt')},
    **{name: noto + 'Sans/OTF/Japanese/' + re.escape(name)
       for name in ('NotoSansCJKjp-Regular.otf', 'NotoSansCJKjp-Bold.otf')},
    'NotoSansCJKjp-OFL.txt': noto + 'LICENSE',
}
try:
    records = [line.split('\t') for line in pathlib.Path(sys.argv[1]).read_text().splitlines()
               if line and not line.startswith('#')]
    assert len(records) == len(sources) and {row[0] for row in records} == sources.keys()
    if not root.exists():
        assert not verify_only
        root.mkdir(mode=0o755)
        root.chmod(0o755)
    info = root.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
    for name, expected, url in records:
        assert re.fullmatch('[0-9a-f]{64}', expected)
        assert re.fullmatch(r'https://raw\.githubusercontent\.com/' + sources[name], url)
        path = root / name
        if not path.exists():
            assert not verify_only
            limit = (20 if name.endswith('.otf') else 8) * 1024 * 1024
            with urllib.request.urlopen(url, timeout=20) as response:
                assert response.geturl() == url
                data = response.read(limit + 1)
            assert len(data) <= limit and hashlib.sha256(data).hexdigest() == expected
            with tempfile.NamedTemporaryFile(dir=root) as stream:
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
                try:
                    os.link(stream.name, path)
                except FileExistsError:
                    pass
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o644
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    print('Nanum Gothic, Noto Sans CJK JP, and OFL license hashes verified.')
except Exception:
    raise SystemExit('Font verification or installation failed; preserve existing assets for review.') from None
PY
}
mode=${1-install}
if [ "$mode" = --verify-existing ]; then
    [ "$#" = 1 ] && [ -x "$target/bin/python" ] || exit 1
    "$target/bin/python" - "$lock" <<'PY'
import importlib.metadata, pathlib, sys
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if not line or line.startswith('#'):
        continue
    name, version = line.split()[0].split('==')
    assert importlib.metadata.version(name) == version, name
import discord
import PIL
print('Locked versions and import match; artifact identity requires the installation receipt.')
PY
    pip_safe check
    font_assets verify
    exit 0
fi
if [ "$mode" = --add-fonts ]; then
    [ "$#" = 1 ] && [ -d "$target" ] && [ ! -L "$target" ] && [ -x "$target/bin/python" ] || exit 1
    [ "$(stat -c %u "$target")" = 0 ] || exit 1
    receipt=$(mktemp -d /root/yaniko-bot-discord-fonts-XXXXXXXX)
    cp "$fonts" "$receipt/fonts.tsv"
    font_assets install
    echo "Fonts verified/added; value-free receipt: $receipt"
    exit 0
fi
if [ "$mode" = --add-chart-support ]; then
    [ "$#" = 1 ] && [ -d "$target" ] && [ ! -L "$target" ] || exit 1
    [ "$(stat -c %u "$target")" = 0 ] || exit 1
    "$target/bin/python" - "$lock" <<'PY'
import importlib.metadata, pathlib, sys
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if not line or line.startswith('#'):
        continue
    name, version = line.split()[0].split('==')
    try:
        installed = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        assert name == 'pillow', 'Existing base runtime is incomplete'
        continue
    assert installed == version, 'Existing package differs from reviewed lock'
print('Existing packages match; only absent Pillow may be added.')
PY
else
    [ "$#" = 0 ] || { echo 'Usage: install-discord-runtime.sh [--verify-existing|--add-chart-support|--add-fonts]' >&2; exit 1; }
    [ ! -e "$target" ] && [ ! -L "$target" ] || {
        echo 'Existing target: preserve it. Use --verify-existing or the bounded --add-chart-support path.' >&2; exit 1;
    }
fi
receipt=$(mktemp -d /root/yaniko-bot-discord-install-XXXXXXXX)
mkdir "$receipt/wheels"
cp "$lock" "$receipt/requirements.txt"
cp "$fonts" "$receipt/fonts.tsv"
if [ "$mode" = install ]; then python3 -m venv "$target"; fi
pip_safe download --index-url https://pypi.org/simple --require-hashes --only-binary=:all: \
    --dest "$receipt/wheels" -r "$receipt/requirements.txt"
pip_safe install --no-index --find-links "$receipt/wheels" --require-hashes --only-binary=:all: \
    -r "$receipt/requirements.txt"
pip_safe check
"$target/bin/python" -c 'import discord, PIL; assert discord.__version__ == "2.7.1"; assert PIL.__version__ == "12.3.0"'
font_assets install
sha256sum "$receipt/requirements.txt" > "$receipt/lock-sha256.txt"
find "$receipt/wheels" -type f -exec sha256sum '{}' \; > "$receipt/wheel-sha256.txt"
chmod -R a+rX "$target"
echo "Runtime installed; value-free receipt: $receipt"
echo 'Install the reviewed relay/unit separately. No Discord connection or message was made.'

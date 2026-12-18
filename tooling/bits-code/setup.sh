#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$script_dir/../.."

source "$script_dir/toolkit.sh"

storage_root=/workspace/repos/.podman
config=/etc/containers/storage.conf

install -d -m 0755 "$storage_root/storage" "$storage_root/run"

tmp=$(mktemp)
cat >"$tmp" <<EOF
[storage]
driver = "overlay"
graphRoot = "$storage_root/storage"
runRoot = "$storage_root/run"
EOF
install -m 0644 "$tmp" "$config"
rm -f "$tmp"

driver=$(podman info --format '{{.Store.GraphDriverName}}')
graph_root=$(podman info --format '{{.Store.GraphRoot}}')

test "$driver" = overlay
test "$graph_root" = "$storage_root/storage"

echo "Podman configured: driver=$driver graphRoot=$graph_root"

# Install libddwaf
REPO_DIR="$repo_root"
CACHE_DIR="$REPO_DIR/.download_cache"
LIBDDWAF_VERSION=$(python3 -c 'import ast; from pathlib import Path; module = ast.parse(Path("setup.py").read_text()); print(next(ast.literal_eval(node.value) for node in module.body if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "LIBDDWAF_VERSION" for target in node.targets)))')
ARCHIVE="libddwaf-${LIBDDWAF_VERSION}-x86_64-linux-musl.tar.gz"
URL="https://github.com/DataDog/libddwaf/releases/download/${LIBDDWAF_VERSION}/${ARCHIVE}"

mkdir -p "$CACHE_DIR"

if [ ! -s "$CACHE_DIR/$ARCHIVE" ]; then
  curl --fail --location --retry 3 --retry-all-errors \
    --output "$CACHE_DIR/$ARCHIVE" \
    "$URL"
fi

tar -tzf "$CACHE_DIR/$ARCHIVE" >/dev/null

# Install missing plugins for podman
sudo apt-get update && sudo apt-get install -y containernetworking-plugins

# Install missing python versions
pyenv install -s 3.9.25
pyenv install -s 3.14.0

python_series=(3.9 3.10 3.11 3.12 3.13 3.14)
python_versions=()
for series in "${python_series[@]}"; do
  version="$(pyenv latest --known "$series")"
  pyenv install -s "$version"
  python_versions+=("$version")
done
unset PYENV_VERSION
pyenv global "${python_versions[@]}"
pyenv rehash

python -m pip install -U pytest mock pytest-mock pytest-cov opentracing hypothesis pytest-asyncio Werkzeug cmake cython setuptools_rust requests pycryptodome gunicorn flask fastapi gevent riot envier hatch wrapt bytecode patchelf

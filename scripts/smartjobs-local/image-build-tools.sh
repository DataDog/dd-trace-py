# The tools an editable install of dd-trace-py builds its extensions with, on top of image-base.sh and
# image-python.sh: a C and C++ compiler and Rust (setup.py's RUST_MINIMUM_VERSION is 1.91.1), installed
# with rustup into /opt and linked into /usr/local/bin, where every user's PATH finds them. CMake,
# Cython, setuptools-rust and patchelf come from PyPI into the venv, as the job's requirements.
set -e
[ "$(id -u)" = 0 ] || { echo "image-build-tools.sh installs packages, so it must run as root" >&2; exit 1; }
RUST_VERSION=1.92.0
export DEBIAN_FRONTEND=noninteractive
apt-get update -q > /dev/null
apt-get install -y -q --no-install-recommends build-essential pkg-config libssl-dev > /tmp/apt.log 2>&1 \
  || { tail -20 /tmp/apt.log; exit 1; }
apt-get clean && rm -rf /var/lib/apt/lists/* /tmp/apt.log
curl -fsSL https://sh.rustup.rs -o /tmp/rustup.sh
RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo sh /tmp/rustup.sh -y -q --no-modify-path --profile minimal --default-toolchain "$RUST_VERSION"
rm -f /tmp/rustup.sh
chmod -R a+rX /opt/rustup /opt/cargo
for tool in cargo rustc; do
  printf '#!/bin/sh\nRUSTUP_HOME=/opt/rustup exec /opt/cargo/bin/%s "$@"\n' "$tool" > /usr/local/bin/$tool
  chmod 0755 /usr/local/bin/$tool
done
echo "$(gcc --version | head -1), $(rustc --version), $(cargo --version)"

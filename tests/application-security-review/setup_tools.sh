#!/usr/bin/env bash
# Installs the optional scanners that check_commands.py exercises into a private,
# user-owned prefix (nothing system-wide).
#   Usage: setup_tools.sh                          -> ${XDG_CACHE_HOME:-$HOME/.cache}/appsec-tools
#          APPSEC_TOOLS=/some/dir setup_tools.sh   -> /some/dir
#   pip-audit    -> Python venv            (needs python3, contacts pypi.org)
#   cargo-audit  -> cargo install --root   (needs cargo, contacts crates.io; compiles for several minutes)
#   govulncheck  -> go install             (only if `go` is already on PATH; otherwise its checks stay SKIPPED)
# A tool that cannot be installed is reported as skipped; the PATH line is printed regardless.
set -euo pipefail

T="${APPSEC_TOOLS:-${XDG_CACHE_HOME:-$HOME/.cache}/appsec-tools}"

# Binaries found here are run and trusted as "already installed", so the directory
# must be ours alone: someone else could have created it first (think /tmp).
for d in "$T" "$T/bin"; do
  [ -e "$d" ] || [ -L "$d" ] || continue
  if [ ! -d "$d" ] || [ ! -O "$d" ]; then
    echo "refusing to use $d: it exists and is not a directory owned by $(id -un)" >&2
    exit 1
  fi
  r="$(cd "$d" && pwd -P)"   # `ls -ld` on a symlink shows the link's own mode: test what it points at
  case "$(ls -ld "$r" | cut -c1-10)" in
    ?????w????|????????w?) echo "refusing to use $d: it is writable by other users" >&2; exit 1 ;;
  esac
done
(umask 077 && mkdir -p "$T/bin")   # private from the start, so a later run accepts it
T="$(cd "$T" && pwd -P)"

PY="${PYTHON:-python3}"
if [ -x "$T/bin/pip-audit" ]; then
  echo "pip-audit: already installed" >&2
elif ! command -v "$PY" >/dev/null 2>&1; then
  echo "pip-audit: skipped ($PY not on PATH)" >&2
elif "$PY" -m venv "$T/venv" \
  && "$T/venv/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip \
  && "$T/venv/bin/python" -m pip install --quiet --disable-pip-version-check pip-audit; then
  ln -sf "$T/venv/bin/pip-audit" "$T/bin/pip-audit"
else
  echo "pip-audit: skipped (install failed)" >&2
fi

if [ -x "$T/bin/cargo-audit" ]; then
  echo "cargo-audit: already installed" >&2
elif ! command -v cargo >/dev/null 2>&1; then
  echo "cargo-audit: skipped (cargo not on PATH)" >&2
elif ! cargo install --locked --root "$T" cargo-audit; then
  echo "cargo-audit: skipped (install failed)" >&2
fi

if [ -x "$T/bin/govulncheck" ]; then
  echo "govulncheck: already installed" >&2
elif ! command -v go >/dev/null 2>&1; then
  echo "govulncheck: skipped (go not on PATH)" >&2
elif ! GOBIN="$T/bin" GOPATH="$T/gopath" GOFLAGS=-modcacherw go install golang.org/x/vuln/cmd/govulncheck@latest; then
  echo "govulncheck: skipped (install failed)" >&2
fi

echo >&2
for t in pip-audit cargo-audit govulncheck; do
  if [ -x "$T/bin/$t" ]; then echo "installed: $T/bin/$t" >&2; else echo "missing:   $t" >&2; fi
done
echo "export PATH=\"$T/bin:\$PATH\""

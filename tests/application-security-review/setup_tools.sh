#!/usr/bin/env bash
# Installs the optional scanners that check_commands.py exercises into a private
# prefix (nothing system-wide). Usage: setup_tools.sh   [APPSEC_TOOLS=/some/dir]
#   pip-audit    -> Python venv            (needs python3, contacts pypi.org)
#   cargo-audit  -> cargo install --root   (needs cargo, contacts crates.io; compiles for several minutes)
#   govulncheck  -> go install             (only if `go` is already on PATH; otherwise its checks stay SKIPPED)
set -euo pipefail

T="${APPSEC_TOOLS:-/tmp/appsec-tools}"
mkdir -p "$T/bin"
T="$(cd "$T" && pwd -P)"

if [ -x "$T/bin/pip-audit" ]; then
  echo "pip-audit: already installed" >&2
else
  "${PYTHON:-python3}" -m venv "$T/venv"
  "$T/venv/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$T/venv/bin/python" -m pip install --quiet --disable-pip-version-check pip-audit
  ln -sf "$T/venv/bin/pip-audit" "$T/bin/pip-audit"
fi

if [ -x "$T/bin/cargo-audit" ]; then
  echo "cargo-audit: already installed" >&2
elif command -v cargo >/dev/null 2>&1; then
  cargo install --locked --root "$T" cargo-audit
else
  echo "cargo-audit: skipped (cargo not on PATH)" >&2
fi

if [ -x "$T/bin/govulncheck" ]; then
  echo "govulncheck: already installed" >&2
elif command -v go >/dev/null 2>&1; then
  GOBIN="$T/bin" GOPATH="$T/gopath" GOFLAGS=-modcacherw go install golang.org/x/vuln/cmd/govulncheck@latest
else
  echo "govulncheck: skipped (go not on PATH)" >&2
fi

echo >&2
for t in pip-audit cargo-audit govulncheck; do
  if [ -x "$T/bin/$t" ]; then echo "installed: $T/bin/$t" >&2; else echo "missing:   $t" >&2; fi
done
echo "export PATH=\"$T/bin:\$PATH\""

# Command checks for application-security-review

`check_commands.py` runs every shell command documented in the skill's
known-vulnerability reference files, as written, against fixtures it builds
itself. It asserts exit codes and output shape, and that hostile project files
(`.npmrc`, `osv-scanner.toml`, `.cargo/audit.toml`, `go.work`, a `pom.xml`
repository, paths containing `$(...)` or a newline, a lockfile `version`
containing one) cannot redirect, silence or hijack a scan. Commands are located by their text in the reference, so document and test
cannot drift. Each attack check has a `control:` showing the attack works.

```bash
tests/application-security-review/setup_tools.sh   # once: pip-audit, cargo-audit into ~/.cache/appsec-tools
export PATH="${XDG_CACHE_HOME:-$HOME/.cache}/appsec-tools/bin:$PATH"   # setup_tools.sh prints this line
python3 tests/application-security-review/check_commands.py \
  skills/application-security-review/references/known-vulnerabilities*.md
```

Checks print `PASS`, `FAIL` or `SKIPPED`; exit status is non-zero on any `FAIL`.
Required on PATH: `osv-scanner`, `npm`, `jq`, `curl`, Python 3.9+. Optional:
`pip-audit`, `cargo-audit`, `govulncheck` + `go` (missing: checks `SKIPPED`).
Fixtures go in a temp directory, removed afterwards (`--keep` keeps it).

**Needs network:** `api.osv.dev`, `storage.googleapis.com`, `registry.npmjs.org`, `pypi.org`,
`github.com`, `index.crates.io`, `repo.maven.apache.org`, `www.cisa.gov`, `api.first.org`; with Go
installed also `proxy.golang.org`, `sum.golang.org`, `vuln.go.dev`. Public package names only.

# Known vulnerabilities: fallback commands

For when `osv-scanner` is not installed: use the ecosystem's own tool, exactly
as written. The three rules, the value patterns and the private-package rule in
`known-vulnerabilities.md` apply here; a row's "Contacts / sends" is what to
state for that tool. `<project>` is the directory holding the manifest and
lockfile; `<dir>` is a new directory from `mktemp -d` (`rm -rf` it when the
review ends). Exit 1 means "findings" *or* "error" — read the output.

| Ecosystem | Command | Contacts / sends | Notes |
|---|---|---|---|
| npm | `cp '<project>/package.json' '<project>/package-lock.json' '<dir>/' && cd '<dir>' && npm audit --json --registry=https://registry.npmjs.org/` | `registry.npmjs.org` — package names and versions | Run on the copy, never in the project: a project `.npmrc` can forge a clean result, leak environment variables, or proxy the query. Needs `package-lock.json`: a failed `cp` or `ENOLOCK` means not run — do not follow its suggestion to create one. Gives GHSA URLs, CVSS scores, `isDirect`, and `fixAvailable` |
| Rust | `cd '<dir>' && cargo-audit audit --json --no-yanked --file '<absolute path>/Cargo.lock'` | `github.com` — nothing project-specific (database download) | Run outside the project: a project `.cargo/audit.toml` can ignore advisories or redirect the database. Call the `cargo-audit` binary: `cargo audit` can be redirected by an `[alias]` in a project `.cargo/config.toml` to build and run the project. Without `--no-yanked`, crate names go to `index.crates.io`. Gives RUSTSEC IDs, aliases, patched versions, and a CVSS vector (no score) |
| Python | `pip-audit -r '<file>' --no-deps --disable-pip -f json` | `pypi.org` — package names and versions | Exact pins only. `-r`/`-c` lines and `;` environment markers are dropped silently, and URL requirements are listed with a `skip_reason`: audit each included file itself, and treat fewer `dependencies` with a `version` than pinned lines in the file, or any `skip_reason`, as not checked. Never run plain `pip-audit`: it resolves dependencies and can execute `setup.py` |
| Go | `GOTOOLCHAIN=local GOFLAGS=-mod=readonly GOPROXY=https://proxy.golang.org GOVCS='*:off' GOWORK=off govulncheck -json ./...` | `vuln.go.dev`, `proxy.golang.org` — module paths | **Ask first:** it runs the Go toolchain on the project and downloads modules. First `grep` `go.mod` for `replace` lines, and list every replaced module as not checked. Run it in the module directory — in a `go.work` workspace, in each module directory. A non-zero exit, or an error with no `finding` objects, means not run (a missing `go.sum` entry or no `go.mod` does this). Otherwise it exits 0 even with findings — read the JSON. Judge per advisory ID: if any of its findings has a function in its trace, the project calls it — quote the trace; otherwise write `no first-party call found — searched govulncheck call graph` |

`pip-audit` and `cargo-audit` print no score and no severity label. Before rating
an advisory, look up its **GHSA alias** with the per-ID OSV command below — that
record carries the `label`. No GHSA alias: `unrated`.

**If no tool is installed,** query the OSV API for the dependencies **declared in
the manifest**, at the versions the lockfile resolves them to:

```bash
jq -n --arg n '<name>' --arg v '<version>' --arg e '<ecosystem>' \
  '{queries: [{package: {name: $n, ecosystem: $e}, version: $v}]}' \
  | curl -sS --fail -m 30 -X POST https://api.osv.dev/v1/querybatch -H 'Content-Type: application/json' -d @- \
  | jq -c '[.results[].vulns[]?.id]'
curl -sS --fail -m 30 'https://api.osv.dev/v1/vulns/<ID>' \
  | jq -r --arg n '<name>' '($n | ascii_downcase | gsub("[-_.]+"; "-")) as $q | "\(.id)  \((.aliases // []) | join(","))  label=\(.database_specific.severity // "none")  fixed=\([.affected[]? | select(((.package.name // "") | ascii_downcase | gsub("[-_.]+"; "-")) | . == $q or (startswith($q + "/") and (ltrimstr($q + "/") | test("^v[0-9]+(/|$)") | not))) | .ranges[]? | select(.type != "GIT") | .events[]?.fixed // empty] | unique | join(" / ") | if . == "" then "none" else . end)  \(.summary // "")" | gsub("[[:cntrl:]\u2028\u2029]"; " ")'
```

Ecosystem and package names are exact (`npm`, `PyPI`, `Go`, `crates.io`,
`Maven` as `group:artifact`, `RubyGems`, `NuGet`, `Packagist`); a misspelt name
returns nothing, the same as clean. The API gives a CVSS vector, not a score —
use the `label`. Record `direct dependencies only`.

`npm audit` gives GHSA IDs only: before checking exploitation, get each CVE
alias with the per-ID command above.

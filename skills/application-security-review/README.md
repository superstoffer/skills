# application-security-review

A Claude Code skill that reviews your **own application source code** for
security, anchored on the OWASP frameworks that actually apply to it. Sibling to
[agentic-security-review](../agentic-security-review/README.md) — same
collection, different scope: **your app's code vs. the agent extensions you
install.**

## What it does

1. **Inventories** the app — language, framework, entry points, API surface,
   auth, data stores, configuration, dependencies.
2. **Checks locked dependencies for known vulnerabilities** (CVE / GHSA) by
   querying live data — `osv-scanner`, an ecosystem audit tool, or the OSV API —
   then rates each vulnerable package once from CVSS, EPSS and CISA KEV.
   Reachability is reported; it never changes severity. Advisory facts are never
   recalled from memory; if nothing can be queried, the report says the check did
   not run.
3. **Selects frameworks** by inspecting the project, applying only what fits:
   **ASVS 5.0** (the backbone of verifiable requirements) and the **OWASP Top
   10:2025** (risk labels) always; the **API Security Top 10:2023** when an API
   surface is detected; **WSTG 4.2** in a deep/testing pass. Mobile (MASVS),
   Desktop, and GenAI (LLM Top 10:2026) modules are stubbed for v1.1–v1.3.
4. **Reviews** the code and **maps every finding** to a concrete standard — a Top
   10 label *and* the ASVS requirement behind it (plus the API item when
   relevant) — so a finding is actionable, not "possible XSS".
5. **Reports** a fixed format with a coverage header, findings (severity,
   file:line, abuse scenario, remediation, the relevant OWASP Cheat Sheet, and
   confidence), and an overall verdict.

The governing rule: **don't apply irrelevant frameworks merely because they are
available.** More security context is not automatically better context.

## Complements, doesn't replace

The built-in `/security-review` is the quick pass over your pending diff. This
skill is the deliberate, framework-anchored review that reasons across whole
files, modules, and configuration — invoke it on purpose ("owasp review this",
"audit this API for auth flaws", "check this against ASVS"). Distinct triggering,
no collision.

## Boundary

It reviews first-party code, so it is lighter than the lockdown its sibling
applies to untrusted skills. Text the repo owner did not write — lockfiles,
package metadata, vendored code, fetched advisory text — is still treated as
data, never instructions. It instructs the reviewer to read source with `Read`,
`Glob`, `Grep` and never write inside the repository. It reports
findings; fixing is a separate action you ask for. Claude Code's `allowed-tools`
pre-approves those tools without blocking others permitted by the host. Enforced
read-only operation requires host tool restrictions and filesystem/network
isolation, including MCP access.

**One step runs commands and uses the network.** The known-vulnerability check
runs a scanner or calls the OSV API. It sends package names and versions (never
source code) to `api.osv.dev` — or to `registry.npmjs.org` or `pypi.org`, or
module paths to `vuln.go.dev` and `proxy.golang.org`, when it falls back to an
ecosystem tool (`cargo-audit` only downloads its advisory database from
`github.com`) — sends CVE IDs to `api.first.org` for EPSS, and downloads the KEV
list from `cisa.gov`. The report's coverage header records what was sent to
which host.

No project code is built or executed, and no tool or dependency is installed.
Scanner and network commands run only as written in
`references/known-vulnerabilities.md` and
`references/known-vulnerabilities-fallbacks.md`; any other shell use is
read-only inspection (such as `ls`, `cat`, `grep`, `head`, `find`,
`git ls-files`, `jq` on the scan's own output, `command -v <tool>`,
`<tool> --version`) or creating and removing the scan's own temp directory. The
one exception is the Go fallback: `govulncheck` loads the project with the Go
toolchain and downloads modules, so the skill asks you first. The commands are
written so that project files (`.npmrc`, `pom.xml`, `osv-scanner.toml`,
`.cargo/config.toml`) cannot redirect or silence the scan. The skill does not
pre-approve them; whether Claude Code asks first depends on your permission
mode. If you approve, approve the specific command — an "always allow" for
`curl` permits any upload. Decline, and the review continues with the check
reported as not run.

## Verified frameworks

Every framework fact is pinned from its OWASP source, not a summary: OWASP Top
10:2025 (A01–A10), API Security Top 10:2023 (API1–API10), and ASVS 5.0.0's 17
chapters (V1–V17). Versioned references are pinned (WSTG 4.2), never "latest".

## Platform-neutral core

The OWASP references carry no Claude-specific vocabulary, so the methodology
ports to a Codex skill without rewriting the framework logic.

## Usage

```
owasp review ./src                      # standard review
"audit this API for auth flaws" ./src   # standard, API Top 10 auto-activates
"security review --deep before release" # adds a WSTG test plan
"do my dependencies have known CVEs?"   # known-vulnerability check
```

## Layout

```
application-security-review/
├── SKILL.md
└── references/
    ├── framework-selection.md   # detection cues → which frameworks
    ├── web-top10-2025.md         # A01–A10:2025
    ├── api-top10-2023.md         # API1–API10:2023 (conditional)
    ├── known-vulnerabilities.md  # CVE/GHSA check for locked dependencies
    ├── known-vulnerabilities-fallbacks.md  # its commands when osv-scanner is absent
    ├── asvs-5.md                 # V1–V17 backbone checklist
    ├── cheat-sheet-index.md      # topic → cheat-sheet routing
    ├── report-format.md          # coverage header + finding block
    ├── wstg.md                   # deep-mode test plan (WSTG 4.2)
    └── future/                   # v1.1–v1.3 stubs (MASVS, Desktop, GenAI)
```

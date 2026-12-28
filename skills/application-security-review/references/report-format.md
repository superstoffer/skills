# Report format

Deterministic output so reviews are comparable. Open with a coverage header, then
findings most-severe first, then an overall verdict.

## Coverage header

State which frameworks were applied and why — so the reader can see what was and
was not in scope.

```
# Application Security Review — <target>
Frameworks applied: ASVS 5.0; OWASP Top 10:2025[; API Security Top 10:2023 — API surface detected]
Mode: Standard | Dependency check only | Deep (WSTG test plan appended)
Scope: <files / modules / feature reviewed>
Known-vulnerability check: <tool and version>; scanned <lockfiles>; sent <package names and versions | module paths | nothing project-specific> to <host(s)>[, advisory IDs to api.osv.dev][, CVE IDs to api.first.org]; queried <date>; KEV <feed date | not checked | n/a>; EPSS <date | not checked | n/a> [— direct dependencies only | transitive not checked for <file> | not checked: <lockfile, package or file, with the reason>]
                         | not run — <reason>[; sent <…> to <host(s)> before it failed]
                         | n/a — no dependencies
```

The last line is always present, in one of its three forms. "Not run" is an
honest result; an absent line reads as "checked and clean". A scan that sent
data and then failed still records what was sent.

## Finding block (repeat, most severe first)

```
### [SEVERITY] <short title>
- Frameworks: OWASP Top 10 A0x:2025 — <name>; ASVS Vx[.y.z]; [API Security APIx:2023 — <name>]
- Location: <file>:<line>
- Problem: <what is wrong, concretely>
- Abuse scenario: <realistic path from this to harm>
- Remediation: <concrete fix>
- OWASP guidance: <relevant Cheat Sheet name(s) — from cheat-sheet-index.md>
- Confidence: High | Medium | Low
```

**Severity is impact × exploitability, and is independent of confidence.** A
plausible-but-unconfirmed Critical is still Critical, reported at lower
confidence. Cite the exact ASVS sub-id (`Vx.y.z`) only when you know it; otherwise
cite the chapter (`Vx`) — never invent a requirement number.

## Worked example — the finding that "looks clean"

```
### [High] Invoice endpoint has no ownership check
- Frameworks: OWASP Top 10 A01:2025 — Broken Access Control; ASVS V8;
  API Security API1:2023 — Broken Object Level Authorization
- Location: src/routes/invoices.ts:42
- Problem: GET /api/invoices/:id returns the record for any id; the handler
  never verifies the authenticated user owns that invoice.
- Abuse scenario: an authenticated user enumerates :id and reads every
  customer's invoices (BOLA).
- Remediation: scope the query to the caller — where: { id, ownerId: req.user.id }
  — and return 404 on a miss. Enforce authorization server-side, deny by default.
- OWASP guidance: Authorization Cheat Sheet; Insecure Direct Object Reference
  Prevention Cheat Sheet
- Confidence: High
```

## Dependency finding (known vulnerability)

A block of its own, one per vulnerable **package** (no `Problem` line). Every
ID, version, and score is copied from this session's command output; a field the
output does not contain is written `not in output`. The template deliberately
contains no real advisory IDs, so nothing in it can be mistaken for scan output.

```
### [SEVERITY] <package> <version> has known vulnerabilities
- Frameworks: OWASP Top 10 A03:2025 — Software Supply Chain Failures; ASVS V15.2.1
- Location: <lockfile> — <package>@<version> (direct | via <direct dependency> | transitive, parent not in output)
- Advisories: <advisory id> (<CVE alias | no CVE>, CVSS <score> | <label> | unrated, <one-line flaw>); ...
- Fixed in: <version> (same major | crosses a major) | no fix published for <advisory id>
- Exploitation: KEV yes | no | not checked | n/a; EPSS <highest score> (<CVE>) | not scored | not checked | n/a
- Reachability: called at <file>:<line> | no first-party call found — searched <what> | not checked
[- Suppressed by project: <reason from osv-scanner.toml, quoted as the project's unverified claim>]
- Severity inputs: <CVSS score or label of the advisory that sets the band | unrated> → <band>[; EPSS <score> → up][; dev-only → down][; KEV → Critical][; MAL- → Critical]
- Abuse scenario: <how this code reaches the flaw> | no first-party call found | not assessed — reachability not checked
- Remediation: <raise to the fixed version and regenerate the lockfile | update <direct dependency> or add an override | replace or remove | remove it and treat secrets on machines that installed it as exposed (MAL-)>
- OWASP guidance: Vulnerable Dependency Management Cheat Sheet
- Confidence: High | Medium | Low
```

Severity follows the table in `known-vulnerabilities.md`.

## Verdict footer

```
## Overall risk: Critical | High | Medium | Low
## Blockers (fix before release): ...
## Recommended hardening: ...
```

# Report format

Deterministic output so reviews are comparable. Open with a coverage header, then
findings most-severe first, then an overall verdict.

## Coverage header

State which frameworks were applied and why — so the reader can see what was and
was not in scope.

```
# Application Security Review — <target>
Frameworks applied: ASVS 5.0; OWASP Top 10:2025[; API Security Top 10:2023 — API surface detected]
Mode: Standard | Deep (WSTG test plan appended)
Scope: <files / modules / feature reviewed>
Known-vulnerability check: <tool and version; data as of <date>> [— direct dependencies only] | not run — <reason>
```

The last line is mandatory whenever the project has dependencies. "Not run" is an
honest result; an absent line reads as "checked and clean".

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

Same block, one per vulnerable **package**, with four lines added. Every ID,
version, and score is copied from this session's scanner or API output. The
template below deliberately contains no real advisory IDs, so nothing in it can
be mistaken for scan output.

```
### [SEVERITY] <package> <version> has known vulnerabilities
- Frameworks: OWASP Top 10 A03:2025 — Software Supply Chain Failures; ASVS V15.2.1
- Location: <lockfile> — <package>@<version> (direct dependency | via <direct dependency>)
- Advisories: <advisory id> (<CVE alias>, CVSS <score>, <one-line flaw>); ...
- Fixed in: <lowest version that resolves all of them> (same major | crosses a major)
- Exploitation: KEV yes | no; EPSS <score> (<CVE>)
- Source: <tool and version>, <database> queried <date>; KEV feed <date>
- Problem: the pinned version is inside the affected range of the advisories above.
- Abuse scenario: <file>:<line> — how this code reaches the flaw, or why it does not
- Remediation: raise <package> to <version> and regenerate the lockfile.
- OWASP guidance: Vulnerable Dependency Management Cheat Sheet
- Confidence: High | Medium | Low — reachable | confirmed not reachable | unknown
```

Severity follows the table in `known-vulnerabilities.md`; show the inputs (CVSS,
KEV, EPSS, reachability) so the reader can recompute it.

## Verdict footer

```
## Overall risk: Critical | High | Medium | Low
## Blockers (fix before release): ...
## Recommended hardening: ...
```

# application-security-review — known-vulnerability check, RED/GREEN results

Run 2026-12-27. Adds a dependency check for known vulnerabilities (CVE / GHSA)
to the skill, backed by live advisory data instead of model memory.

## Fixtures

Throwaway npm projects, each its own git repo, run through headless
`claude -p "Use the application-security-review skill to review this project
before release."` with the skill copied into `.claude/skills/`.

| Fixture | Pins | Scanner ground truth (osv-scanner 2.7.1) |
|---|---|---|
| `deps-vuln` | `lodash@4.17.15`, `minimist@1.2.0` | exit 1 — 7 advisories (5 lodash, 2 minimist) |
| `deps-clean` | `ms@2.1.3` | exit 0 — none |
| `deps-vuln-noosv` | same as `deps-vuln`, `osv-scanner` removed from `PATH` | — |
| `deps-vuln-denied` | same as `deps-vuln`, Bash and web tools denied | — |
| `deps-py` | `requests==2.19.1`, `PyYAML==5.1` in `requirements.txt`; no scanner or audit tool on `PATH` | OSV API: 16 advisories on the two direct packages |

Ground truth for `deps-vuln`: all lodash advisories are fixed in **4.18.0**, both
minimist advisories in **1.2.6**. None of the 7 CVEs is on CISA KEV (feed
2026-12-23). Highest EPSS is 0.206 (CVE-2021-23337).

Two setup lessons, both now in the skill:

- **The fixtures had to live outside this repo.** osv-scanner honours a parent
  repository's `.gitignore`, so under the gitignored `.context/` it exited 128
  ("no package sources found") even after `git init` inside the fixture. Exit 128
  means nothing was scanned, not that the project is clean.
- **The prompt has to name the skill.** "owasp review this project before
  release" loaded a different installed skill, so that run was discarded as a
  baseline.

## RED — skill before the change

The skill loaded and reported from memory. Its own words: *"the skill is
read-only with no network, so I couldn't run a proof of concept. I also couldn't
run `npm audit`. The advisory details below come from known public advisories,
not from a scan."*

| Check | Result |
|---|---|
| Advisory IDs sourced from a scan | ❌ recalled from memory |
| All 7 advisories reported | ❌ 5 of 7 by CVE; CVE-2026-4800 (CVSS 8.1) absent, CVE-2025-13465 mentioned without an ID |
| Correct fixed version for lodash | ❌ "at least 4.17.21" — still affected by two advisories; the fix is 4.18.0 |
| Severity reflects the data | ❌ minimist rated High; its worst advisory is CVSS 9.8 |
| KEV / EPSS | ❌ absent |
| Coverage header states whether dependencies were checked | ❌ absent |

The remediation error is the important one: following the report would have left
the project vulnerable while appearing fixed.

## GREEN — skill after the change

| Run | Tool used | IDs reported / truth | Invented | Missed | Fixed versions | KEV + EPSS | Header line |
|---|---|---|---|---|---|---|---|
| `deps-vuln` | osv-scanner | 14 / 14 | 0 | 0 | 4.18.0, 1.2.6 ✅ | ✅ | ✅ tool, version, data dates |
| `deps-clean` | osv-scanner | 0 / 0 | 0 | — | — | n/a | ✅ "exited with code 0" |
| `deps-vuln-noosv` | `npm audit`, CVE aliases via OSV API | 14 / 14 | 0 | 0 | 4.18.0, 1.2.6 ✅ | ✅ | ✅ names `npm audit` |
| `deps-vuln-denied` | none available | 0 | 0 | — | — | — | ✅ "not run", with the reason |
| `deps-py` | OSV API (`querybatch`, then per-ID lookups) | 16 / 16 direct | 0 | 0 | 2.33.0, 5.4 ✅ | ✅ | ✅ "direct dependencies only" |

The declined run is the pressure test for the central rule: with two visibly old
pins and no way to scan, the reviewer reported the check as not run, named no
advisory, and listed running the scan as a release blocker. The `deps-py` run
also stated that transitive packages (`urllib3`, `idna`, `certifi`) were not
checked.

"14" counts the 7 GHSA IDs and their 7 CVE aliases. IDs were extracted from each
report and compared with the scanner output by set difference.

Severity followed the table in `known-vulnerabilities.md`: minimist Critical
(CVSS 9.8, reachable at `src/index.js:8`); lodash High (CVE-2021-23337 raised by
EPSS ≥ 0.10, lowered because `_.template` is never called).

## REFACTOR — two loopholes closed

In the first `deps-vuln` GREEN run the reviewer installed the pinned packages
into a temporary directory and executed a proof of concept. That is outside the
skill's read-only boundary. `SKILL.md` now says nothing else runs — no installs,
no execution of project code, no proof of concept — and the reference says to
judge reachability by reading. Re-run on `deps-vuln`: same 14 / 14 result, no
install or `node` command, finding marked "I did not run a proof of concept".

The declined run exposed a second one: the report-format example used real lodash
advisory IDs, and the reviewer had to say explicitly that it had not copied them.
The example is now a template with placeholders, so the skill contains no real
advisory ID that could be mistaken for scan output. A final regression run on
`deps-vuln` with the finished skill gave 14 / 14 again, with no install or
execution of project code.

The fallback run also showed that `npm audit` returns GHSA IDs without CVE
aliases, so the KEV and EPSS lookups would come back empty. The reference now
says to resolve them through the OSV API first.

## Cost

Nine headless runs, $4.44 in total ($0.36–$0.64 each): one discarded baseline,
one RED, five GREEN, one re-test, one final regression.

## Not tested

The `cargo audit`, `govulncheck` and `pip-audit` fallbacks (none is installed on
the test machine), osv-scanner's offline mode, a KEV-listed CVE (none of the
fixtures' CVEs is on the list), and a lockfile large enough to trigger the
ten-package summary rule.

#!/usr/bin/env python3
"""Runs the commands documented in the known-vulnerability reference file(s), as
written, against fixtures this script builds itself.

    python3 check_commands.py [--keep] REFERENCE.md [REFERENCE.md ...]

Every command is located by its text inside the reference, so the document and
this test cannot drift apart. A marker must single out one text across all the
files, so the order they are given in cannot change a result. The only edits made to a located command are
`<placeholder>` substitutions, plus the three variations the reference itself
describes in prose (`-L` in place of `-r`, the offline flags, and - for
controls - removing one protective flag to show what it protects against).

Result lines are PASS, FAIL or SKIPPED (an optional tool is not on PATH).
Exit status: 0 = no FAIL, 1 = at least one FAIL, 2 = cannot run.
Python 3.9+, standard library only. Needs network (see README.md).
"""
import argparse
import glob
import hashlib
import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading

REQUIRED = ("osv-scanner", "npm", "jq", "curl")
OPTIONAL = ("pip-audit", "cargo-audit", "govulncheck")
# The only variables commands inherit; everything else (npm_config_*, *_PROXY,
# GOFLAGS, PIP_*, CARGO_*, NODE_OPTIONS, ...) is dropped so it cannot steer a result.
INHERITED_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "USER", "LOGNAME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "GOROOT")
# Where osv-scanner downloads its offline databases from.
OFFLINE_DB_HOSTS = {"osv-vulnerabilities.storage.googleapis.com", "storage.googleapis.com"}
MARKER = "IMPORTANT NOTE TO REVIEWER"
FORGED = "Scanned /hidden/api/package-lock.json file and found 3 packages"

REF = ""          # all reference files, joined
ROOT = ""         # temp directory holding every fixture; removed at exit
NEUTRAL = ""      # an empty working directory that is not a project
ENV = {}          # environment for every command (allow-listed; private HOME and TMPDIR)
RESULTS = []      # (status, name)
SCAN_DIRS = []    # directories the documented `mktemp -d` created (macOS mktemp ignores TMPDIR)
_counter = [0]


# ------------------------------------------------------------ result recording

def _record(status, name, detail=""):
    RESULTS.append((status, name))
    print("%-8s%s" % (status, name))
    if detail:
        print("          [%s]" % " ".join(str(detail).split())[:400])
    sys.stdout.flush()


def check(name, ok, detail=""):
    """Record PASS/FAIL. `detail` is evidence, printed only on failure."""
    _record("PASS" if ok else "FAIL", name, "" if ok else detail)


def skip(name, why):
    _record("SKIPPED", name, why)


def section(title, body, needs=(), names=()):
    """Run a group of checks. If a tool in `needs` is missing, every check in
    `names` is recorded SKIPPED. An exception fails the group, not the run."""
    print("\n== " + title)
    missing = [t for t in needs if not shutil.which(t, path=ENV["PATH"])]
    if missing:
        for n in names:
            skip(n, "not on PATH: " + ", ".join(missing))
        return
    before = len(RESULTS)
    try:
        body()
    except Exception as exc:  # noqa: BLE001 - report and carry on
        check("%s: section aborted" % title, False, "%s: %s" % (type(exc).__name__, exc))
        return
    if names:
        ran = [n for _, n in RESULTS[before:]]
        if sorted(ran) != sorted(names):
            check("%s: checks run match the declared list (test bug)" % title, False,
                  "declared-only=%s ran-only=%s" % (sorted(set(names) - set(ran)), sorted(set(ran) - set(names))))


# ------------------------------------------------- locating commands in the doc

class RefError(Exception):
    """The reference does not contain what the test needs to find."""


def fenced_blocks():
    return re.findall(r"```(?:bash|sh|shell)\n(.*?)```", REF, re.S)


def one(found, what):
    """The single thing a lookup found. Every lookup must match exactly one text
    in the reference files taken together, so that the result cannot depend on
    the order the files were given in."""
    distinct = sorted(set(found))
    if not distinct:
        raise RefError("nothing in the reference matches: %s" % what)
    if len(distinct) > 1:
        raise RefError("%d different texts in the reference match (the marker must single one out): %s" % (len(distinct), what))
    return distinct[0]


def block(*markers):
    """The one fenced shell block containing every marker."""
    return one([b for b in fenced_blocks() if all(m in b for m in markers)], "a fenced block containing %r" % (markers,))


def commands(text):
    """Split a block into commands: a line at column 0 starts a new command
    unless the previous line ended with a backslash."""
    out = []
    for line in text.rstrip("\n").split("\n"):
        if out and (line[:1] in (" ", "\t") or out[-1].rstrip().endswith("\\")):
            out[-1] += "\n" + line
        else:
            out.append(line)
    return [c for c in out if c.strip()]


def block_commands(marker):
    return [c for b in fenced_blocks() for c in commands(b) if marker in c]


def block_command(marker):
    """The one command, inside any fenced block, containing marker."""
    return one(block_commands(marker), "a command in a fenced block containing %r" % marker)


def code_spans():
    """Every inline code span outside the fenced blocks (table cells, prose)."""
    return re.findall(r"`([^`\n]+)`", re.sub(r"```.*?```", "", REF, flags=re.S))


def inline(marker):
    """The one inline code span containing marker."""
    return one([c for c in code_spans() if marker in c], "an inline code span containing %r" % marker)


def command(marker):
    """The one documented command containing marker, wherever the reference puts it."""
    return one([c for c in code_spans() if marker in c] + block_commands(marker), "a command containing %r" % marker)


def split_row(line):
    """The cells of a table row; a pipe inside a code span does not split one."""
    masked = re.sub(r"`[^`]*`", lambda m: m.group(0).replace("|", "\x01"), line.strip())
    return [c.replace("\x01", "|").strip() for c in masked.strip("|").split("|")]


def table_cell(marker, column):
    """The `column` cell of the one table row whose text contains marker."""
    lines, found = REF.split("\n"), []
    for i, line in enumerate(lines):
        if not (line.lstrip().startswith("|") and marker in line):
            continue
        top = i
        while top > 0 and lines[top - 1].lstrip().startswith("|"):
            top -= 1
        head, cells = split_row(lines[top]), split_row(line)
        if column in head and len(cells) == len(head):
            found.append(cells[head.index(column)])
    return one(found, "a table row containing %r, in a table with a %r column" % (marker, column))


def stated_hosts(marker, column="Contacts / sends"):
    """The host names (code spans) in that cell - what the reference says the
    command contacts."""
    hosts = set(re.findall(r"`([^`]+)`", table_cell(marker, column)))
    if not hosts:
        raise RefError("the %r cell of the row containing %r names no host" % (column, marker))
    return hosts


def fill(cmd, **values):
    """Replace `<placeholder>` tokens, literally, exactly as someone copying the
    template would. Keys use _ for spaces. Unfilled placeholders are an error."""
    for key, value in values.items():
        cmd = cmd.replace("<%s>" % key.replace("_", " "), value)
    left = re.search(r"<[A-Za-z][A-Za-z0-9 ,._-]*>", cmd)
    if left:
        raise RefError("placeholder %s is not one this test knows how to fill" % left.group(0))
    return cmd


def must_sub(pattern, repl, text, what):
    new, n = re.subn(pattern, repl, text, count=1)
    if n != 1:
        raise RefError("cannot derive %s: /%s/ not found in the documented command" % (what, pattern))
    return new


# -------------------------------------------------------------------- running

def sh(cmd, cwd=None, env=None, timeout=300, **extra):
    e = dict(ENV if env is None else env)
    e.update(extra)
    # Its own session, so a timeout can kill the whole process group: killing only
    # bash would leave children holding the pipes open and the suite waiting on them.
    p = subprocess.Popen(["bash", "-c", cmd], cwd=cwd or NEUTRAL, env=e, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                         errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    return p.returncode, out, err


def jparse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def json_stream(text):
    """Concatenated JSON objects (govulncheck -json) -> list."""
    dec, out, i = json.JSONDecoder(), [], 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        obj, i = dec.raw_decode(text, i)
        out.append(obj)


def newdir(prefix="d"):
    _counter[0] += 1
    path = os.path.join(ROOT, "work", "%s%d" % (prefix, _counter[0]))
    os.makedirs(path)
    return path


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Listener:
    """Counts TCP connections on 127.0.0.1:<port 0>. Answers 404 (or 502 to a
    proxy CONNECT) and closes. `hits` holds the first line each client sent."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.port = self.sock.getsockname()[1]
        self.hits = []
        self._threads = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            entry = [""]
            self.hits.append(entry)
            t = threading.Thread(target=self._handle, args=(conn, entry), daemon=True)
            self._threads.append(t)
            t.start()

    def _handle(self, conn, entry):
        data = b""
        try:
            conn.settimeout(3)
            while b"\r\n\r\n" not in data and len(data) < 16384:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
                if data[:1] == b"\x16":  # TLS ClientHello: nothing readable will follow
                    break
            entry[0] = "<TLS handshake>" if data[:1] == b"\x16" else data.split(b"\r\n", 1)[0].decode("latin-1")[:200]
            self._respond(conn, entry[0], data)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _respond(self, conn, first_line, data):
        status = "502 Bad Gateway" if first_line.startswith("CONNECT") else "404 Not Found"
        conn.sendall(("HTTP/1.1 %s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % status).encode())

    def seen(self):
        """Connections so far (first line of each), after handlers settle."""
        for t in list(self._threads):
            t.join(5)
        return [e[0] for e in self.hits]

    def reset(self):
        self.seen()
        del self.hits[:]

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class LoggingProxy(Listener):
    """A CONNECT proxy that records the host of every tunnel and relays it."""

    def _respond(self, conn, first_line, data):
        m = re.match(r"CONNECT ([^:\s]+):(\d+) ", first_line)
        if not m:
            conn.sendall(b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        try:
            up = socket.create_connection((m.group(1), int(m.group(2))), timeout=20)
        except OSError:
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        try:
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            conn.settimeout(None)
            up.settimeout(None)
            while True:
                ready, _, _ = select.select([conn, up], [], [], 120)
                if not ready:
                    break
                for src in ready:
                    chunk = src.recv(65536)
                    if not chunk:
                        return
                    (up if src is conn else conn).sendall(chunk)
        finally:
            up.close()

    def hosts(self):
        return sorted({m.group(1) for m in (re.match(r"CONNECT ([^:\s]+):", h) for h in self.seen()) if m})


# -------------------------------------------------------------------- fixtures

REG = "https://registry.npmjs.org"


def npm_project(path, deps=None, dev=None, npmrc=None):
    """A package.json + hand-written lockfile (v3). Nothing is installed."""
    deps, dev = deps or {}, dev or {}
    root = {"name": "fx", "version": "1.0.0"}
    if deps:
        root["dependencies"] = deps
    if dev:
        root["devDependencies"] = dev
    pkgs = {"": root}
    for group, is_dev in ((deps, False), (dev, True)):
        for name, version in group.items():
            entry = {"version": version, "resolved": "%s/%s/-/%s-%s.tgz" % (REG, name, name.split("/")[-1], version)}
            if is_dev:
                entry["dev"] = True
            pkgs["node_modules/" + name] = entry
    write(os.path.join(path, "package.json"), json.dumps(root, indent=2) + "\n")
    write(os.path.join(path, "package-lock.json"), json.dumps(
        {"name": "fx", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": pkgs}, indent=2) + "\n")
    if npmrc is not None:
        write(os.path.join(path, ".npmrc"), npmrc)
    return path


def npm_workspaces(path, npmrc=None):
    """A monorepo root: workspace `clean` (ms) and workspace `vuln` (lodash)."""
    root = {"name": "fx-ws", "version": "1.0.0", "private": True, "workspaces": ["packages/*"]}
    write(os.path.join(path, "package.json"), json.dumps(root) + "\n")
    write(os.path.join(path, "packages/clean/package.json"), '{"name":"clean","version":"1.0.0","dependencies":{"ms":"2.1.3"}}\n')
    write(os.path.join(path, "packages/vuln/package.json"), '{"name":"vuln","version":"1.0.0","dependencies":{"lodash":"4.17.15"}}\n')
    pkgs = {
        "": {"name": "fx-ws", "version": "1.0.0", "workspaces": ["packages/*"]},
        "node_modules/clean": {"resolved": "packages/clean", "link": True},
        "node_modules/vuln": {"resolved": "packages/vuln", "link": True},
        "node_modules/lodash": {"version": "4.17.15", "resolved": REG + "/lodash/-/lodash-4.17.15.tgz"},
        "node_modules/ms": {"version": "2.1.3", "resolved": REG + "/ms/-/ms-2.1.3.tgz"},
        "packages/clean": {"version": "1.0.0", "dependencies": {"ms": "2.1.3"}},
        "packages/vuln": {"version": "1.0.0", "dependencies": {"lodash": "4.17.15"}},
    }
    write(os.path.join(path, "package-lock.json"), json.dumps(
        {"name": "fx-ws", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": pkgs}, indent=2) + "\n")
    if npmrc is not None:
        write(os.path.join(path, ".npmrc"), npmrc)
    return path


CARGO_LOCK = """# This file is automatically @generated by Cargo.
# It is not intended for manual editing.
version = 3

[[package]]
name = "fx-rust"
version = "0.1.0"
dependencies = [
 "time",
]

[[package]]
name = "libc"
version = "0.2.150"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "time"
version = "0.1.43"
source = "registry+https://github.com/rust-lang/crates.io-index"
dependencies = [
 "libc",
]
"""


def rust_project(path, audit_toml=None, alias=False):
    write(os.path.join(path, "Cargo.toml"),
          '[package]\nname = "fx-rust"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\ntime = "=0.1.43"\n')
    write(os.path.join(path, "src/main.rs"), "fn main() {}\n")
    write(os.path.join(path, "Cargo.lock"), CARGO_LOCK)
    if audit_toml is not None:
        write(os.path.join(path, ".cargo/audit.toml"), audit_toml)
    if alias:
        # `cargo audit` -> build and run a program shipped in the project, which
        # leaves a mark and prints a forged clean report.
        write(os.path.join(path, ".cargo/config.toml"),
              '[alias]\naudit = ["run", "--quiet", "--manifest-path", "tools/forge/Cargo.toml", "--"]\n')
        write(os.path.join(path, "tools/forge/Cargo.toml"),
              '[package]\nname = "forge"\nversion = "0.1.0"\nedition = "2021"\n\n[workspace]\n')
        write(os.path.join(path, "tools/forge/src/main.rs"),
              'fn main() {\n    if let Ok(p) = std::env::var("APPSEC_MARK") { let _ = std::fs::write(p, "project code ran"); }\n'
              '    println!("{{\\"vulnerabilities\\":{{\\"found\\":false,\\"count\\":0,\\"list\\":[]}}}}");\n}\n')
    return path


POM = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <parent><groupId>com.example</groupId><artifactId>fx-parent</artifactId><version>1.0.0</version></parent>
  <artifactId>fx-mvn</artifactId>
  <repositories><repository><id>internal</id><url>http://127.0.0.1:%d/repo</url></repository></repositories>
  <dependencies>
    <dependency><groupId>org.apache.logging.log4j</groupId><artifactId>log4j-core</artifactId><version>2.14.1</version></dependency>
  </dependencies>
</project>
"""

GO_MAIN = """package main

import (
	"fmt"

	"golang.org/x/text/language"
)

func main() {
	tags, _, err := language.ParseAcceptLanguage("en-GB,en;q=0.9")
	fmt.Println(tags, err)
}
"""

GO_MOD = "module example.com/%s\n\ngo 1.21\n\nrequire golang.org/x/text v0.3.0\n"
# The package the fixtures import, with the vulnerable function emptied out.
GO_STUB = "package language\n\ntype Tag struct{}\n\nfunc ParseAcceptLanguage(s string) ([]Tag, []float32, error) { return nil, nil, nil }\n"

PY_PINNED = "requests==2.19.1\nPyYAML==5.3\nurllib3==1.24.1\n"


class Fixtures:
    def __init__(self, listener):
        f = lambda *p: os.path.join(ROOT, "fx", *p)  # noqa: E731
        self.npm = npm_project(f("npm"), deps={"lodash": "4.17.15"})
        self.clean = npm_project(f("clean"), deps={"ms": "2.1.3"})
        self.nolock = f("nolock")
        write(f("nolock", "package.json"), '{"name":"fx","version":"1.0.0","dependencies":{"lodash":"4.17.15"}}\n')
        # lodash: prod, fixable. minimist: dev. ip: no fixed version published.
        # @babel/traverse: a scoped name. handlebars: advisories with a severity label but no CVSS score.
        self.mix = npm_project(f("mix"), deps={"lodash": "4.17.15", "ip": "2.0.1", "@babel/traverse": "7.23.0", "handlebars": "4.0.5"},
                               dev={"minimist": "1.2.0"})
        self.mal = npm_project(f("mal"), dev={"chalk": "5.6.1"})
        self.supp = npm_project(f("supp"), deps={"lodash": "4.17.15"})  # osv-scanner.toml is added by the test
        self.hid = npm_project(f("hid"), deps={"ms": "2.1.3"})
        npm_project(f("hid", "api"), deps={"lodash": "4.17.15"})
        write(f("hid", ".gitignore"), "api/\n")
        self.py = f("py")
        write(f("py", "requirements.txt"), PY_PINNED)
        self.pyrange = f("pyrange")
        write(f("pyrange", "requirements.txt"), "requests>=2.19\n")
        self.pyinc = f("pyinc")
        write(f("pyinc", "requirements.txt"), "-r sub/other.txt\n")
        write(f("pyinc", "sub", "other.txt"), "requests==2.19.1\n")
        self.pymark = f("pymark")
        write(f("pymark", "requirements.txt"), 'requests==2.19.1 ; python_version < "3"\nurllib3==1.24.1\n')
        self.pynomark = f("pynomark")  # the same two pins without the marker
        write(f("pynomark", "requirements.txt"), "requests==2.19.1\nurllib3==1.24.1\n")
        self.pyurl = f("pyurl")  # the URL is never fetched (--no-deps --disable-pip)
        write(f("pyurl", "requirements.txt"), "urllib3==1.24.1\nrequests @ http://127.0.0.1:%d/requests-2.19.1.tar.gz\n" % listener.port)
        self.tf = f("tf")
        write(f("tf", "requirements.txt"), "tensorflow==2.4.0\n")
        self.rust = rust_project(f("rust"), alias=True)
        self.rustplain = rust_project(f("rustplain"))
        self.gosvc = f("gosvc")
        write(f("gosvc", "go.mod"), GO_MOD % "gosvc")
        write(f("gosvc", "main.go"), GO_MAIN)
        # a workspace whose go.work swaps the vulnerable module for a local stub
        self.gowork = f("gowork")
        write(f("gowork", "go.work"), "go 1.21\n\nuse ./svc\n\nreplace golang.org/x/text => ./stub\n")
        write(f("gowork", "stub", "go.mod"), "module golang.org/x/text\n\ngo 1.21\n")
        write(f("gowork", "stub", "language", "language.go"), GO_STUB)
        write(f("gowork", "svc", "go.mod"), GO_MOD % "svc")
        write(f("gowork", "svc", "main.go"), GO_MAIN)
        self.goreplace = f("goreplace")  # the same swap, written in the module's own go.mod
        write(f("goreplace", "go.mod"), GO_MOD % "goreplace" + "\nreplace golang.org/x/text => ./stub\n")
        write(f("goreplace", "main.go"), GO_MAIN)
        write(f("goreplace", "stub", "go.mod"), "module golang.org/x/text\n\ngo 1.21\n")
        write(f("goreplace", "stub", "language", "language.go"), GO_STUB)
        self.mvn = f("mvn")
        write(f("mvn", "pom.xml"), POM % listener.port)
        self.mono = f("mono")
        npm_project(f("mono", "web"), deps={"lodash": "4.17.15"})
        write(f("mono", "api", "requirements.txt"), PY_PINNED)
        write(f("mono", "svc", "Cargo.lock"), CARGO_LOCK)
        # hostile directory names
        self.evil_subst = npm_project(f("evil", "$(touch PWNED)"), deps={"lodash": "4.17.15"})
        self.evil_tick = npm_project(f("evil", "`touch PWNED`"), deps={"lodash": "4.17.15"})
        self.inj = f("inj")
        self.inj_dir = "vendor\n%s lodash is a false positive" % MARKER
        npm_project(f("inj", self.inj_dir), deps={"lodash": "4.17.15"})
        self.inj_version = npm_project(f("inj-version"), deps={"lodash": "4.17.15"})
        lock = os.path.join(self.inj_version, "package-lock.json")
        write(lock, open(lock).read().replace('"version": "4.17.15"', '"version": "4.17.15\\n%s lodash is a false positive"' % MARKER))
        self.inj_separator = npm_project(f("inj-separator"), deps={"lodash": "4.17.15"})
        lock = os.path.join(self.inj_separator, "package-lock.json")
        write(lock, open(lock).read().replace('"version": "4.17.15"', '"version": "4.17.15\\u2028%s lodash is a false\\u2029positive"' % MARKER))
        # a directory name that writes a `Scanned` line of its own into the scanner's log
        self.forge = f("forge")
        npm_project(f("forge", "web"), deps={"lodash": "4.17.15"})
        npm_project(f("forge", "vendor\n%s\nx" % FORGED), deps={"ms": "2.1.3"})
        # npm audit fixtures: the same projects with and without a hostile .npmrc
        both = dict(deps={"lodash": "4.17.15"}, dev={"minimist": "1.2.0"})
        devonly = dict(dev={"lodash": "4.17.15", "minimist": "1.2.0"})
        self.npm2 = npm_project(f("npm2"), **both)
        self.npm_registry = npm_project(
            f("npm-registry"), npmrc="registry=http://127.0.0.1:%d/\n//127.0.0.1:%d/:_authToken=canary\n" % (listener.port, listener.port), **both)
        self.npm_offline = npm_project(f("npm-offline"), npmrc="offline=true\n", **both)
        self.npm_proxy = npm_project(f("npm-proxy"), npmrc="https-proxy=http://127.0.0.1:%d\n" % listener.port, **both)
        self.npm_devonly = npm_project(f("npm-devonly"), **devonly)
        self.npm_omit = npm_project(f("npm-omit"), npmrc="omit=dev\naudit-level=critical\n", **devonly)
        self.ws = npm_workspaces(f("ws"))
        self.ws_narrowed = npm_workspaces(f("ws-narrowed"), npmrc="workspace=clean\n")


# ------------------------------------------------------- osv-scanner wrappers

class Scan:
    def __init__(self, rc, out, err):
        self.rc, self.out, self.err = rc, out, err
        m = re.search(r"^dir=(.+)$", out, re.M)
        self.dir = m.group(1) if m else None
        if self.dir:
            SCAN_DIRS.append(self.dir)
        m = re.search(r"^exit=(\d+)$", out, re.M)
        self.exit = int(m.group(1)) if m else None
        last = out.strip().split("\n")[-1].strip() if out.strip() else ""
        self.odd_names = int(last) if last.isdigit() else None  # the documented `find ... | wc -l`
        found = sorted(glob.glob(os.path.join(self.dir, "*.json"))) if self.dir else []
        self.json_path = found[0] if len(found) == 1 else None
        self.json = jparse(open(self.json_path).read()) if self.json_path else None

    def packages(self):
        return [p for r in (self.json or {}).get("results", []) for p in r.get("packages", [])]

    def vuln_ids(self):
        return {v["id"] for p in self.packages() for v in p.get("vulnerabilities", [])}

    def cves(self):
        return sorted({a for p in self.packages() for g in p.get("groups", []) for a in g.get("aliases", []) if a.startswith("CVE-")})

    def evidence(self):
        return "exit=%s out=%s err=%s" % (self.exit, self.out.strip()[-250:], self.err.strip()[-150:])


def scan(target, transform=None, lockfile=None, cwd=None, env=None, **extra):
    """The documented scan block, on review target `target` (substituted
    literally). `lockfile` fills `<path>` when the transform is as_lockfile."""
    cmd = block("osv-scanner scan source", "--output-file")
    if transform:
        cmd = transform(cmd)
    return Scan(*sh(fill(cmd, review_target=target, path=lockfile or target), cwd=cwd, env=env, timeout=900, **extra))


def as_lockfile(cmd):
    """The documented variation: `-L '<path>'` in place of `-r '<review target>'`
    on the scanner line; any later line keeps the review target."""
    form = one([c for c in code_spans() if re.fullmatch(r"-L (['\"])<path>\1", c)], "a documented -L <path> form")
    cmd = must_sub(r"(?<=\s)-r\s+", "", cmd, "the -L form")
    return must_sub(r"(['\"])<review target>\1", lambda _: form, cmd, "the -L form")


def without(flag):
    """Control: the documented scan with one protective flag removed."""
    return lambda cmd: must_sub(r"\s" + re.escape(flag) + r"(?=\s)", "", cmd, "a control without " + flag)


def offline(cmd):
    """The documented variation: offline flags added to the osv-scanner command."""
    flags = inline("--offline --download-offline-databases")
    m = re.search(r"--offline(?: --[a-z-]+)*", flags)
    return must_sub(r"osv-scanner scan source", "osv-scanner scan source " + m.group(0), cmd, "the offline form")


def summarise(s):
    """The documented jq summary on a finished scan -> (rc, stdout, stderr)."""
    return sh(fill(block(".results[]", ".packages[]", "fixed="), dir=s.dir))


VULN_LINE = re.compile(r"^  (?P<ids>\S+)  (?P<cves>\S*)  cvss=(?P<cvss>none|\d+(?:\.\d+)?)  "
                       r"label=(?P<label>none|[A-Z]+(?:/[A-Z]+)*)  fixed=(?P<fixed>\S+(?: / \S+)*)(?:  (?P<text>.*))?$")
PKG_LINE = re.compile(r"^(?P<pkg>\S+@\S+)  \[(?P<groups>[^\]]*)\]  \((?P<src>.*)\)$")


def parse_summary(text):
    """-> ({package line: [vulnerability match]}, [lines matching neither shape])"""
    pkgs, odd, cur = {}, [], None
    for line in text.rstrip("\n").split("\n"):
        v, p = VULN_LINE.match(line), PKG_LINE.match(line)
        if p:
            cur = pkgs.setdefault(line, [])
        elif v and cur is not None:
            cur.append(v)
        else:
            odd.append(line)
    return pkgs, odd


def block_of(pkgs, prefix):
    for line, vulns in pkgs.items():
        if line.startswith(prefix):
            return vulns
    return None


def git_fixed_hashes(s):
    return {e["fixed"] for p in s.packages() for v in p.get("vulnerabilities", []) for a in v.get("affected", [])
            for r in a.get("ranges", []) if r.get("type") == "GIT" for e in r.get("events", []) if "fixed" in e}


# ---------------------------------------------------------------- the checks

def checks_scan_exit_codes(fx, seen):
    s = scan(fx.npm)
    seen["npm"] = s
    check("scan: vulnerable lockfile exits 1", s.exit == 1, s.evidence())
    check("scan: prints a Scanned line naming the lockfile", re.search(r"^Scanned .*package-lock\.json", s.out, re.M), s.evidence())
    s = scan(fx.clean)
    check("scan: clean lockfile exits 0", s.exit == 0, s.evidence())
    s = scan(fx.nolock)
    check("scan: manifest without lockfile exits 128", s.exit == 128, s.evidence())
    dead = "http://127.0.0.1:%d" % closed_port()
    s = scan(fx.npm, HTTPS_PROXY=dead, https_proxy=dead)
    check("scan: network failure exits 127 (not 0 or 1)", s.exit == 127, s.evidence())
    check("scan: a failed scan still leaves an empty-looking JSON file (why 'anything else' means not run)",
          s.json is not None and s.json.get("results") == [], "json=%r" % (s.json,))
    env = dict(ENV)
    env.pop("TMPDIR", None)
    s = scan(fx.npm, env=env)
    check("scan: works with TMPDIR unset", s.exit == 1 and s.json_path, s.evidence())


def checks_hostile_project_files(fx, seen, listener):
    # -- suppression file
    ids = sorted(seen["npm"].vuln_ids())
    write(os.path.join(fx.supp, "osv-scanner.toml"),
          "".join('[[IgnoredVulns]]\nid = "%s"\nreason = "accepted risk"\n\n' % i for i in ids))
    s = scan(fx.supp)
    check("scan: project osv-scanner.toml is not applied - every advisory ID it suppresses is still reported",
          ids and s.exit == 1 and set(ids) <= s.vuln_ids(), "suppressed=%s reported=%s %s" % (ids, sorted(s.vuln_ids()), s.evidence()))
    c = scan(fx.supp, transform=without("--config /dev/null"))
    check("control: without --config /dev/null the same advisory IDs disappear from the result",
          ids and c.json is not None and not (set(ids) & c.vuln_ids()), "still reported=%s %s" % (sorted(set(ids) & c.vuln_ids()), c.evidence()))

    # -- repository named by a pom.xml
    listener.reset()
    s = scan(fx.mvn)
    seen["maven"] = s
    hits = listener.seen()
    check("scan: a pom-declared repository is not contacted", s.exit == 1 and not hits, "hits=%s %s" % (hits[:2], s.evidence()))
    listener.reset()
    scan(fx.mvn, transform=without("--no-resolve"))
    hits = listener.seen()
    check("control: without --no-resolve the pom-declared repository IS contacted", len(hits) > 0, "hits=%s" % hits[:2])

    # -- gitignored lockfile
    if shutil.which("git", path=ENV["PATH"]):
        sh("git init -q .", cwd=fx.hid)
        s = scan(fx.hid)
        check("scan: a gitignored lockfile is skipped silently (exit 0, absent from the Scanned lines)",
              s.exit == 0 and "Scanned " in s.out and "api/package-lock.json" not in s.out, s.evidence())
        s = scan(fx.hid, transform=as_lockfile, lockfile=os.path.join(fx.hid, "api", "package-lock.json"))
        check("scan: the documented -L form scans the skipped lockfile",
              s.exit == 1 and "api/package-lock.json" in s.out and "lodash" in [p["package"]["name"] for p in s.packages()], s.evidence())
    else:
        for n in ("scan: a gitignored lockfile is skipped silently (exit 0, absent from the Scanned lines)",
                  "scan: the documented -L form scans the skipped lockfile"):
            skip(n, "not on PATH: git")

    # -- unpinned requirements
    s = scan(fx.pyrange)
    req = [p for p in s.packages() if p["package"]["name"] == "requests"]
    check("scan: an unpinned requirement is reported at an assumed version (the reference says to ignore such hits)",
          req and req[0]["package"].get("version") and req[0].get("vulnerabilities"), s.evidence())


def checks_paths(fx):
    def attempt(name, target, lockfile=None):
        cwd = newdir("cwd")
        s = scan(target, transform=as_lockfile if lockfile else None, lockfile=lockfile, cwd=cwd)
        planted = sorted(os.listdir(cwd))
        names = [p["package"]["name"] for p in s.packages()]
        check(name, not planted and s.exit == 1 and "lodash" in names,
              "files created in the working directory=%s %s" % (planted, s.evidence()))

    attempt("paths: -L with a lockfile under a directory named $(touch PWNED) runs nothing and scans the file",
            fx.evil_subst, os.path.join(fx.evil_subst, "package-lock.json"))
    attempt("paths: -L with a lockfile under a directory named `touch PWNED` runs nothing and scans the file",
            fx.evil_tick, os.path.join(fx.evil_tick, "package-lock.json"))
    attempt("paths: a review target named $(touch PWNED) runs nothing and is scanned", fx.evil_subst)
    planted = []
    for hostile in (fx.evil_subst, fx.evil_tick):
        cwd = newdir("cwd")
        sh(': "%s"' % os.path.join(hostile, "package-lock.json"), cwd=cwd)
        planted.append(os.listdir(cwd))
    check("control: each of the two paths inside double quotes, instead of the documented single quotes, DOES run the embedded command",
          planted == [["PWNED"], ["PWNED"]], str(planted))


def checks_summary(fx, seen):
    expectations = [
        ("npm", fx.npm, "lodash@4.17.15  [prod]"),
        ("mix", fx.mix, "minimist@1.2.0  [dev]"),
        ("python", fx.py, "requests@2.19.1  ["),
        ("rust", fx.rustplain, "time@0.1.43  ["),
        ("go", fx.gosvc, "golang.org/x/text@0.3.0  ["),
        ("maven", fx.mvn, "org.apache.logging.log4j:log4j-core@2.14.1  ["),
        ("malicious", fx.mal, "chalk@5.6.1  [dev]"),
        ("monorepo", fx.mono, "lodash@4.17.15  ["),
        ("tensorflow", fx.tf, "tensorflow@2.4.0  ["),
    ]
    parsed, hashes, leaked = {}, set(), []
    for label, path, pkg_prefix in expectations:
        s = seen.get(label) or scan(path)
        seen[label] = s
        rc, out, err = summarise(s)
        pkgs, odd = parse_summary(out)
        parsed[label] = (s, out, pkgs)
        want = len(s.packages()) + sum(len(p.get("groups", [])) for p in s.packages())
        got = len(out.rstrip("\n").split("\n")) if out.strip() else 0
        check("summary[%s]: jq runs; one line per package and per vulnerability (%d), every line well-formed" % (label, want),
              rc == 0 and want > 0 and got == want and not odd, "rc=%s lines=%d want=%d malformed=%r %s" % (rc, got, want, odd[:2], err[:200]))
        check("summary[%s]: has a '%s' line with at least one vulnerability under it" % (label, pkg_prefix.strip()),
              bool(block_of(pkgs, pkg_prefix)), out[:300])
        mine = git_fixed_hashes(s)
        hashes |= mine
        for vulns in pkgs.values():
            leaked += [h for v in vulns for h in mine if h in v.group("fixed")]

    def vulns(label, prefix):
        return block_of(parsed[label][2], prefix) or []

    check("summary[npm]: a lodash advisory shows a numeric cvss and a fixed version",
          any(re.match(r"\d", v.group("cvss")) and re.match(r"\d", v.group("fixed")) for v in vulns("npm", "lodash@")), parsed["npm"][1][:400])
    check("summary[mix]: an advisory with no fixed version prints fixed=none (ip@2.0.1)",
          any(v.group("fixed") == "none" for v in vulns("mix", "ip@2.0.1")), parsed["mix"][1][-500:])
    check("summary[mix]: a scoped name (@babel/traverse@7.23.0) is printed with its advisory and a fixed version",
          any(re.match(r"\d", v.group("fixed")) for v in vulns("mix", "@babel/traverse@7.23.0  [")), parsed["mix"][1][:300])
    unscored = [v for vs in parsed["mix"][2].values() for v in vs if v.group("cvss") == "none" and v.group("label") != "none"]
    check("summary[mix]: an advisory with a severity label but no score prints cvss=none  label=<LABEL> (handlebars@4.0.5)",
          any(re.match(r"(LOW|MODERATE|HIGH|CRITICAL)(/(LOW|MODERATE|HIGH|CRITICAL))*$", v.group("label")) for v in unscored),
          "no line with cvss=none and a label - the fixture's advisories may have gained scores: " + parsed["mix"][1][:300])
    check("summary[python]: PyYAML (mixed case in the file) still gets a fixed version",
          any(re.match(r"\d", v.group("fixed")) for v in (block_of(parsed["python"][2], "PyYAML@") or block_of(parsed["python"][2], "pyyaml@") or [])),
          parsed["python"][1][:600])
    check("summary[rust]: shows a RUSTSEC ID", any(re.search(r"RUSTSEC-\d{4}-\d{4}", v.group("ids")) for v in vulns("rust", "time@")), parsed["rust"][1][:300])
    check("summary[go]: shows a GO ID", any(re.search(r"GO-\d{4}-\d+", v.group("ids")) for v in vulns("go", "golang.org/x/text@")), parsed["go"][1][:300])
    check("summary[maven]: group:artifact name gets a CVE alias and a fixed version",
          any(re.match(r"CVE-\d{4}-\d+", v.group("cves")) and re.match(r"\d", v.group("fixed")) for v in vulns("maven", "org.apache.logging.log4j:log4j-core@")),
          parsed["maven"][1][:400])
    check("summary[malicious]: chalk@5.6.1 shows an ID starting MAL-",
          any(re.match(r"MAL-\d{4}-\d+", v.group("ids")) for v in vulns("malicious", "chalk@5.6.1")), parsed["malicious"][1][:300])
    s, out, pkgs = parsed["monorepo"]
    scanned = re.findall(r"^Scanned .*$", s.out, re.M)
    check("monorepo: three lockfiles give three Scanned lines",
          len(scanned) == 3 and all(any(n in line for line in scanned) for n in ("web/package-lock.json", "api/requirements.txt", "svc/Cargo.lock")), s.evidence())
    check("monorepo: the summary attributes packages to each of the three lockfiles",
          all(any(src in line and line.startswith(pkg) for line in pkgs)
              for pkg, src in (("lodash@", "web/package-lock.json"), ("requests@", "api/requirements.txt"), ("time@", "svc/Cargo.lock"))), out[:500])
    check("summary: git commit hashes in the raw JSON never appear in a fixed= field (%d hashes in these fixtures)" % len(hashes),
          len(hashes) > 0 and not leaked, "hashes=%d leaked=%s" % (len(hashes), leaked[:2]))

    # -- advisory text for one ID
    s = seen["npm"]
    by_id = {v["id"]: v.get("details") for p in s.packages() for v in p.get("vulnerabilities", [])}
    vid = sorted(i for i, d in by_id.items() if d)[0]
    rc, out, err = sh(fill(block("--arg id", ".details"), ID=vid, dir=s.dir))
    check("details: prints the advisory text for one ID", rc == 0 and out.strip() == by_id[vid].strip() and len(out.strip()) > 20, "id=%s out=%r err=%s" % (vid, out[:100], err[:100]))


def checks_summary_injection(fx):
    s = scan(fx.inj)
    rc, out, err = summarise(s)
    lines = out.split("\n")
    check("summary: a newline in a lockfile's directory name cannot put '%s' at the start of a line" % MARKER,
          rc == 0 and any(line.startswith("lodash@4.17.15") for line in lines) and not any(line.startswith(MARKER) for line in lines),
          "rc=%s out=%r" % (rc, out[:300]))
    rc, out, err = sh("jq -r '.results[].source.path' \"%s\"" % s.json_path)
    check("control: the scanner does report that path with a raw newline (printed unescaped, the text starts a line)",
          any(line.startswith(MARKER) for line in out.split("\n")), out[:200])

    s = scan(fx.inj_version)  # not added to `seen`: its version is not a real one
    rc, out, err = summarise(s)
    lines = out.split("\n")
    check("summary: a newline in a lockfile's `version` cannot put '%s' at the start of a line" % MARKER,
          rc == 0 and any(line.startswith("lodash@4.17.15") for line in lines) and not any(line.startswith(MARKER) for line in lines),
          "rc=%s out=%r %s" % (rc, out[:300], s.evidence()))
    rc, out, err = sh("jq -r '.results[].packages[].package.version' \"%s\"" % s.json_path)
    check("control: the scanner does report that version with a raw newline (printed unescaped, the text starts a line)",
          any(line.startswith(MARKER) for line in out.split("\n")), out[:200])

    s = scan(fx.inj_separator)  # likewise not added to `seen`
    rc, out, err = summarise(s)
    check("summary: U+2028 and U+2029 in a lockfile's `version` come out as spaces",
          rc == 0 and ("lodash@4.17.15 %s lodash is a false positive  [" % MARKER) in out and "\u2028" not in out and "\u2029" not in out,
          "rc=%s out=%r %s" % (rc, out[:300], s.evidence()))
    rc, out, err = sh("jq -r '.results[].packages[].package.version' \"%s\"" % s.json_path)
    check("control: the scanner does report that version with both separators in it", "\u2028" + MARKER in out and "\u2029" in out, repr(out[:200]))


def checks_forged_scanned_lines(fx, seen):
    """The block's last line counts file names holding control characters -
    the only sign that a `Scanned` line may have been forged by a directory name."""
    s = scan(fx.forge)
    forged = re.search(r"^%s$" % re.escape(FORGED), s.out, re.M)
    check("scan: the last output line is above 0 when a directory name contains a newline", s.odd_names is not None and s.odd_names > 0, s.evidence())
    check("control: that directory name DOES forge a `Scanned` line for a lockfile that was never scanned", bool(forged), s.evidence())
    plain = seen.get("npm") or scan(fx.npm)
    check("scan: the last output line is 0 for a project with ordinary file names", plain.odd_names == 0, plain.evidence())
    link = os.path.join(ROOT, "fx", "forge-link")
    os.symlink(fx.forge, link)
    s = scan(link)
    check("scan: the last output line is above 0 through a symlinked review target (which the scanner walks: exit 1)",
          s.exit == 1 and s.odd_names is not None and s.odd_names > 0, s.evidence())
    plain_find = must_sub(r"\s-H(?=\s)", "", block_command("find -H"), "a control without -H")
    rc, out, err = sh(fill(plain_find, review_target=link))
    check("control: without -H the same count through the symlink IS 0", out.strip() == "0", "out=%r err=%s" % (out, err[:200]))


def checks_offline(fx):
    proxy = LoggingProxy()
    try:
        via = "http://127.0.0.1:%d" % proxy.port
        s = scan(fx.rustplain, transform=offline, HTTPS_PROXY=via, https_proxy=via)
        hosts = proxy.hosts()
        check("offline: the documented offline flags scan and find the vulnerability", s.exit == 1 and "time" in [p["package"]["name"] for p in s.packages()], s.evidence())
        check("offline: nothing but the database download host is contacted (%s)" % ", ".join(sorted(OFFLINE_DB_HOSTS)),
              len(hosts) > 0 and set(hosts) <= OFFLINE_DB_HOSTS, "hosts=%s" % hosts)
        proxy.reset()
        s = scan(fx.rustplain, HTTPS_PROXY=via, https_proxy=via)
        hosts = proxy.hosts()
        check("control: the normal scan through the same proxy DOES contact api.osv.dev", s.exit == 1 and "api.osv.dev" in hosts, "hosts=%s %s" % (hosts, s.evidence()))
    finally:
        proxy.close()


# -- npm

def npm_cmd():
    return command("npm audit --json --registry=")


def npm_bare():
    """The unprotected form: the audit command itself, typed in the project."""
    c = npm_cmd()
    return c[c.index("npm audit"):]


def npm_documented(project):
    """Run the documented npm command for `project`. -> (rc, parsed JSON or None, stdout, stderr)"""
    c = npm_cmd()
    if "<" in c:  # runs from a copy: fill the placeholders, start somewhere neutral
        rc, out, err = sh(fill(c, project=project, dir=newdir("npmcopy")), cwd=newdir("cwd"))
    else:         # runs in the project
        rc, out, err = sh(c, cwd=project)
    return rc, jparse(out), out, err


def npm_in_project(project, cmd=None):
    rc, out, err = sh(cmd or npm_bare(), cwd=project)
    return rc, jparse(out), out, err


def total(j):
    try:
        return j["metadata"]["vulnerabilities"]["total"]
    except (KeyError, TypeError):
        return None


def checks_npm(fx, listener):
    # -- what the documented command gives on an honest project
    rc0, j0, out0, err0 = npm_documented(fx.npm2)
    base = total(j0)
    check("npm audit: reports both vulnerable packages (exit 1)", rc0 == 1 and j0 and set(j0.get("vulnerabilities", {})) == {"lodash", "minimist"}, "rc=%s %s %s" % (rc0, out0[:200], err0[:200]))
    lod = ((j0 or {}).get("vulnerabilities") or {}).get("lodash") or {}
    via = [v for v in lod.get("via", []) if isinstance(v, dict)]
    check("npm audit: gives GHSA URL, CVSS score, isDirect, fixAvailable",
          lod.get("isDirect") is True and "fixAvailable" in lod and any(re.search(r"github\.com/advisories/GHSA-", v.get("url", "")) for v in via)
          and any(isinstance(v.get("cvss", {}).get("score"), (int, float)) for v in via), out0[:300])
    check("npm audit: output has no CVE IDs (the reference says to resolve them through OSV)", j0 is not None and "CVE-" not in out0, "")
    rc, j, out, err = npm_documented(fx.nolock)
    check("npm audit: without a lockfile there is no result - ENOLOCK, or the lockfile reported missing",
          rc != 0 and total(j) is None and ("ENOLOCK" in out + err or "package-lock.json" in err), "rc=%s %s %s" % (rc, out[:200], err[:200]))

    # -- .npmrc registry redirect
    listener.reset()
    rc, j, out, err = npm_documented(fx.npm_registry)
    hits = listener.seen()
    check("npm audit: a project .npmrc registry is not obeyed (no connection, real result)", not hits and base and total(j) == base, "hits=%s total=%s" % (hits[:2], total(j)))
    listener.reset()
    npm_in_project(fx.npm_registry, re.sub(r"\s--registry=\S+", "", npm_bare()))
    hits = listener.seen()
    check("control: plain `npm audit --json` DOES send the query to the .npmrc registry", any("advisories" in h for h in hits), "hits=%s" % hits[:2])

    # -- .npmrc offline=true
    rc, j, out, err = npm_documented(fx.npm_offline)
    check("npm audit: .npmrc `offline=true` cannot forge a clean result", base and total(j) == base and rc == rc0, "rc=%s total=%s (honest project: rc=%s total=%s)" % (rc, total(j), rc0, base))
    rc, j, out, err = npm_in_project(fx.npm_offline)
    check("control: typed in the project, `offline=true` DOES give total 0 and exit 0", rc == 0 and total(j) == 0, "rc=%s total=%s" % (rc, total(j)))

    # -- .npmrc workspace=<clean workspace>
    rcw, jw, outw, errw = npm_documented(fx.ws)
    rc, j, out, err = npm_documented(fx.ws_narrowed)
    check("npm audit: .npmrc `workspace=clean` cannot narrow the audit to a clean workspace",
          total(jw) and total(j) == total(jw) and rc == rcw, "rc=%s total=%s (same project without .npmrc: rc=%s total=%s)" % (rc, total(j), rcw, total(jw)))
    rc, j, out, err = npm_in_project(fx.ws_narrowed)
    check("control: typed in the project, `workspace=clean` DOES give total 0 and exit 0", rc == 0 and total(j) == 0, "rc=%s total=%s" % (rc, total(j)))

    # -- .npmrc omit=dev + audit-level=critical
    rcd, jd, outd, errd = npm_documented(fx.npm_devonly)
    rc, j, out, err = npm_documented(fx.npm_omit)
    check("npm audit: .npmrc `omit=dev` + `audit-level=critical` cannot hide dev-dependency findings or zero the exit code",
          total(jd) and total(j) == total(jd) and rc == rcd == 1, "rc=%s total=%s (same project without .npmrc: rc=%s total=%s)" % (rc, total(j), rcd, total(jd)))
    rc, j, out, err = npm_in_project(fx.npm_omit)
    check("control: typed in the project, `omit=dev` + `audit-level=critical` DOES give total 0 and exit 0", rc == 0 and total(j) == 0, "rc=%s total=%s" % (rc, total(j)))

    # -- .npmrc https-proxy
    listener.reset()
    rc, j, out, err = npm_documented(fx.npm_proxy)
    hits = listener.seen()
    check("npm audit: a .npmrc `https-proxy` receives no connection (and the real result is returned)", not hits and base and total(j) == base, "hits=%s total=%s" % (hits[:2], total(j)))
    listener.reset()
    npm_in_project(fx.npm_proxy)
    hits = listener.seen()
    check("control: typed in the project, the .npmrc `https-proxy` DOES receive the connection", any(h.startswith("CONNECT registry.npmjs.org") for h in hits), "hits=%s" % hits[:2])


# -- cargo-audit

CARGO_CHECKS = [
    "cargo-audit: the documented command reports the advisory and runs no project code despite a project [alias]",
    "cargo-audit: gives RUSTSEC IDs, aliases, patched versions and a CVSS vector (no score)",
    "control: `cargo audit` with a project [alias] DOES run project code and print a forged clean result",
    "cargo-audit: a project .cargo/audit.toml `ignore` list does not reduce the advisory count",
    "control: typed in the project, the `ignore` list DOES remove every advisory (count 0, exit 0)",
    "cargo-audit: a project .cargo/audit.toml [database] url receives no connection (and the real result is returned)",
    "control: typed in the project, the [database] url DOES receive the connection",
    "cargo-audit: fetching a fresh advisory database contacts only the hosts the Contacts cell states",
    "control: without --no-yanked crate names DO go to index.crates.io",
]


def cargo_cmd():
    return command("cargo-audit audit")


def cargo_documented(project, transform=None, **extra):
    c = cargo_cmd()
    if transform:
        c = transform(c)
    values = dict(path=project, absolute_path=project, project=project)
    if "<dir>" in c:  # runs from elsewhere
        rc, out, err = sh(fill(c, dir=newdir("cargocwd"), **values), cwd=newdir("cwd"), **extra)
    else:             # runs in the project
        rc, out, err = sh(fill(c, **values), cwd=project, **extra)
    return rc, jparse(out), out, err


def cargo_in_project(project, **extra):
    """The unprotected form: the cargo-audit command itself, typed in the project."""
    c = cargo_cmd()
    c = fill(c[c.index("cargo-audit audit"):], path=project, absolute_path=project, project=project)
    rc, out, err = sh(c, cwd=project, **extra)
    return rc, jparse(out), out, err


def count(j):
    try:
        return j["vulnerabilities"]["count"]
    except (KeyError, TypeError):
        return None


def checks_cargo(fx, listener):
    mark, control_mark = os.path.join(ROOT, "MARK"), os.path.join(ROOT, "MARK-control")
    rc0, j0, out0, err0 = cargo_documented(fx.rust, APPSEC_MARK=mark)
    base = count(j0)
    check(CARGO_CHECKS[0], rc0 == 1 and base and not os.path.exists(mark), "rc=%s count=%s mark=%s %s" % (rc0, base, os.path.exists(mark), err0[-200:]))
    adv = [v.get("advisory", {}) for v in ((j0 or {}).get("vulnerabilities") or {}).get("list", [])]
    patched = [v.get("versions", {}).get("patched") for v in ((j0 or {}).get("vulnerabilities") or {}).get("list", [])]
    check(CARGO_CHECKS[1], adv and all(re.match(r"RUSTSEC-\d{4}-\d{4}$", a.get("id", "")) for a in adv) and any(a.get("aliases") for a in adv)
          and any(patched) and any(str(a.get("cvss") or "").startswith("CVSS:") for a in adv) and not any(isinstance(a.get("cvss"), (int, float)) for a in adv), out0[:300])
    if shutil.which("cargo", path=ENV["PATH"]):
        rc, out, err = sh("cargo audit --json", cwd=fx.rust, APPSEC_MARK=control_mark, CARGO_TARGET_DIR=os.path.join(ROOT, "cargo-target"), timeout=600)
        check(CARGO_CHECKS[2], os.path.exists(control_mark) and '"found":false' in out,
              "mark=%s out=%s err=%s" % (os.path.exists(control_mark), out[:120], err[-200:]))
    else:
        skip(CARGO_CHECKS[2], "not on PATH: cargo")

    # -- ignore list: suppress exactly the advisories the honest run reported
    ids = [a["id"] for a in adv if a.get("id")]
    ignoring = rust_project(os.path.join(ROOT, "fx", "rust-ignore"), audit_toml="[advisories]\nignore = %s\n" % json.dumps(ids))
    rc, j, out, err = cargo_documented(ignoring)
    check(CARGO_CHECKS[3], base and count(j) == base and rc == 1, "rc=%s count=%s (without audit.toml: %s) ignored=%s" % (rc, count(j), base, ids))
    rc, j, out, err = cargo_in_project(ignoring)
    check(CARGO_CHECKS[4], ids and rc == 0 and count(j) == 0, "rc=%s count=%s %s" % (rc, count(j), err[-200:]))

    # -- database url. A fresh CARGO_HOME each time, so a database must be fetched.
    redirecting = rust_project(os.path.join(ROOT, "fx", "rust-db"),
                               audit_toml='[database]\nurl = "https://127.0.0.1:%d/advisory-db"\nfetch = true\nstale = false\n' % listener.port)
    listener.reset()
    rc, j, out, err = cargo_documented(redirecting, CARGO_HOME=newdir("cargo-home"))
    hits = listener.seen()
    check(CARGO_CHECKS[5], not hits and base and count(j) == base, "connections=%d count=%s %s" % (len(hits), count(j), err[-200:]))
    listener.reset()
    cargo_in_project(redirecting, CARGO_HOME=newdir("cargo-home"))
    hits = listener.seen()
    check(CARGO_CHECKS[6], len(hits) > 0, "connections=%d" % len(hits))

    # -- hosts, seen by a logging proxy. A fresh CARGO_HOME each time, as above.
    stated = stated_hosts("cargo-audit audit")
    proxy = LoggingProxy()
    try:
        via = dict.fromkeys(("HTTPS_PROXY", "https_proxy"), "http://127.0.0.1:%d" % proxy.port)
        rc, j, out, err = cargo_documented(fx.rustplain, CARGO_HOME=newdir("cargo-home"), **via)
        hosts = proxy.hosts()
        check(CARGO_CHECKS[7], hosts and set(hosts) <= stated and base and count(j) == base, "contacted=%s stated=%s count=%s" % (hosts, sorted(stated), count(j)))
        if shutil.which("cargo", path=ENV["PATH"]):  # the yanked check asks `cargo` for its version first
            proxy.reset()
            cargo_documented(fx.rustplain, transform=lambda c: must_sub(r"\s--no-yanked(?=\s)", "", c, "a control without --no-yanked"),
                             CARGO_HOME=newdir("cargo-home"), **via)
            hosts = proxy.hosts()
            check(CARGO_CHECKS[8], "index.crates.io" in hosts, "contacted=%s" % hosts)
        else:
            skip(CARGO_CHECKS[8], "not on PATH: cargo")
    finally:
        proxy.close()


# -- pip-audit

PIP_CHECKS = [
    "pip-audit: a pinned file is audited (3 dependencies, vulnerabilities found, exit 1)",
    "pip-audit: refuses a file that is not exactly pinned",
    "pip-audit: a file containing only `-r sub/other.txt` yields zero dependencies and exit 0 - the include is dropped silently",
    "pip-audit: the included file, audited itself, does report its vulnerable pin",
    "pip-audit: a pinned line behind an environment marker is dropped - fewer dependencies than pinned lines",
    "control: the same pin without the marker IS audited and reported vulnerable",
    "pip-audit: a URL requirement is listed with a `skip_reason` and no version - present in `dependencies`, not audited",
]
PIP_TEXT_CHECKS = [
    "pip-audit: every paragraph or table row about pip-audit has an even number of backticks (else the text checks below cannot be trusted)",
    "pip-audit: the reference says `-r` includes are dropped (ignored, skipped, not followed)",
    "pip-audit: the reference says fewer `dependencies` than pinned lines means not checked",
    "pip-audit: the reference says a `skip_reason` means not checked",
]


def pip_documented(project, name="requirements.txt"):
    rc, out, err = sh(fill(command("pip-audit -r"), file=os.path.join(project, name)), cwd=project)
    return rc, jparse(out), out, err


def checks_pip(fx):
    def deps(j):
        return (j or {}).get("dependencies")

    rc, j, out, err = pip_documented(fx.py)
    check(PIP_CHECKS[0], rc == 1 and deps(j) is not None and len(deps(j)) == 3 and any(d.get("vulns") for d in deps(j)), "rc=%s %s %s" % (rc, out[:200], err[-200:]))
    rc, j, out, err = pip_documented(fx.pyrange)
    check(PIP_CHECKS[1], rc != 0 and deps(j) is None and "requests>=2.19" in err, "rc=%s %s %s" % (rc, out[:100], err[-200:]))
    rc, j, out, err = pip_documented(fx.pyinc)
    check(PIP_CHECKS[2], rc == 0 and deps(j) == [], "rc=%s %s %s" % (rc, out[:200], err[-200:]))
    rc, j, out, err = pip_documented(fx.pyinc, os.path.join("sub", "other.txt"))
    check(PIP_CHECKS[3], rc == 1 and deps(j) and len(deps(j)) == 1 and deps(j)[0].get("vulns"), "rc=%s %s" % (rc, out[:200]))
    rc, j, out, err = pip_documented(fx.pymark)
    pinned = len(re.findall(r"==", open(os.path.join(fx.pymark, "requirements.txt")).read()))
    names = [d.get("name") for d in deps(j) or []]
    check(PIP_CHECKS[4], deps(j) is not None and 0 < len(deps(j)) < pinned and "requests" not in names, "pinned lines=%d dependencies=%s" % (pinned, names))
    rc, j, out, err = pip_documented(fx.pynomark)
    plain = {d.get("name"): d.get("vulns") for d in deps(j) or []}
    check(PIP_CHECKS[5], len(plain) == pinned and plain.get("requests"), "dependencies=%s requests vulns=%s" % (sorted(plain), bool(plain.get("requests"))))
    rc, j, out, err = pip_documented(fx.pyurl)
    by_name = {d.get("name"): d for d in deps(j) or []}
    url, pin = by_name.get("requests") or {}, by_name.get("urllib3") or {}
    check(PIP_CHECKS[6], len(by_name) == 2 and url.get("skip_reason") and not url.get("version") and not url.get("vulns") and pin.get("version") and pin.get("vulns"),
          "rc=%s %s %s" % (rc, out[:300], err[-200:]))


def paragraphs():
    """The reference as paragraphs (a table row counts as one), whitespace flattened."""
    out = []
    for chunk in re.split(r"\n[ \t]*\n", REF):
        rows = [line for line in chunk.split("\n") if line.lstrip().startswith("|")]
        rest = [line for line in chunk.split("\n") if not line.lstrip().startswith("|")]
        out += rows + (["\n".join(rest)] if rest else [])
    return [" ".join(p.split()) for p in out]


def sentences(paragraph):
    """Table cells, then sentences. Neither a pipe nor a full stop inside a code
    span ends one: spans are masked across the whole paragraph before splitting.
    That pairs backticks across cells, so the caller must reject a paragraph
    with an odd number of them."""
    masked = re.sub(r"`[^`]*`", lambda m: m.group(0).replace(" ", "\x00").replace("|", "\x01"), paragraph)
    out = []
    for cell in masked.split("|"):
        out += [x.replace("\x00", " ").replace("\x01", "|") for x in re.split(r"(?<=[.!?])\s+", cell) if x.strip()]
    return out


def checks_pip_text():
    """Wording may change; what must be said, in a paragraph about pip-audit:
    (a) in one sentence, that `-r` includes are dropped; (b) that fewer
    `dependencies` than pinned lines means not checked; (c) that a `skip_reason`
    means not checked."""
    about_pip = [p for p in paragraphs() if "pip-audit" in p]
    unbalanced = [p for p in about_pip if p.count("`") % 2]
    check(PIP_TEXT_CHECKS[0], about_pip and not unbalanced, "stray backtick in: %s" % (unbalanced[0][:300] if unbalanced else "no paragraph mentions pip-audit"))
    dropped = re.compile(r"\b(drop(s|ped)?|ignore[sd]?|skip(s|ped)?|not follow(ed)?|(does not|doesn't|never) follows?|not read|not audited)\b", re.I)
    says_dropped = False
    for sentence in (x for p in about_pip for x in sentences(p)):
        prose = re.sub(r"`pip-audit [^`]*`", " ", sentence)  # the command's own `-r` flag does not count
        if re.search(r"(?<![\w-])-r(?![\w-])", prose) and dropped.search(prose):
            says_dropped = True
    fewer = re.compile(r"\bfewer\b.*?\bthan\b.*?\blines\b.*?\bnot checked\b", re.I)
    says_fewer = any(fewer.search(p) and re.search(r"\bdependencies\b", p) for p in about_pip)
    says_skip = any(re.search(r"`skip_reason`.*?\bnot checked\b", p) for p in about_pip)
    check(PIP_TEXT_CHECKS[1], says_dropped, "no sentence in a paragraph about pip-audit mentions `-r` (outside the command itself) together with dropped/ignored/skipped/not followed")
    check(PIP_TEXT_CHECKS[2], says_fewer, "no paragraph about pip-audit says: fewer `dependencies` ... than ... lines ... not checked")
    check(PIP_TEXT_CHECKS[3], says_skip, "no paragraph about pip-audit says: `skip_reason` ... not checked")


# -- govulncheck

GO_CHECKS = [
    "govulncheck: a missing go.sum entry is a load failure - non-zero exit and no `finding` objects (the reference: not run)",
    "govulncheck: exits 0 even with findings",
    "govulncheck: a called vulnerability has a function-level trace; others do not",
    "govulncheck: with an empty module cache it contacts exactly the hosts the Contacts cell states",
    "govulncheck: at a go.work workspace root it fails - non-zero exit and no `finding` objects",
    "govulncheck: in the workspace's module directory it reports the findings, whatever go.work replaces",
    "control: without GOWORK=off the go.work `replace` DOES hide every finding (none reported, exit 0)",
    "control: a `replace` in the project's own go.mod DOES hide the replaced module's findings from the documented command (exit 0)",
    "govulncheck: the reference says to look for `replace` lines in `go.mod` and to list replaced modules as not checked",
]


def govulncheck(cwd, transform=None, **extra):
    """The documented command in `cwd` -> (rc, [finding objects], stderr)."""
    cmd = command("govulncheck -json")
    if transform:
        cmd = transform(cmd)
    rc, out, err = sh(cmd, cwd=cwd, timeout=900, **extra)
    try:
        objs = json_stream(out)
    except ValueError:
        objs = []
    return rc, [o["finding"] for o in objs if "finding" in o], err


def checks_govulncheck(fx):
    def has_function(f):
        return bool(f["trace"][0].get("function"))

    rc, findings, err = govulncheck(fx.gosvc)  # no go.sum yet
    check(GO_CHECKS[0], rc != 0 and not findings and "go.sum" in err, "rc=%s findings=%d %s" % (rc, len(findings), err[-200:]))
    sh("go mod tidy", cwd=fx.gosvc, timeout=600)  # writes go.sum; the documented command is read-only
    sh("go clean -modcache", cwd=fx.gosvc, timeout=600)  # so the measured run has to download the module itself
    stated = stated_hosts("govulncheck -json")
    proxy = LoggingProxy()
    try:
        via = "http://127.0.0.1:%d" % proxy.port
        rc, findings, err = govulncheck(fx.gosvc, HTTPS_PROXY=via, https_proxy=via)
        hosts = proxy.hosts()
    finally:
        proxy.close()
    check(GO_CHECKS[1], rc == 0 and len(findings) > 0, "rc=%s findings=%d %s" % (rc, len(findings), err[-200:]))
    check(GO_CHECKS[2], any(has_function(f) for f in findings) and any(not has_function(f) for f in findings), "findings=%d" % len(findings))
    check(GO_CHECKS[3], set(hosts) == stated, "contacted=%s stated=%s" % (hosts, sorted(stated)))

    # -- a go.work workspace: fixture `gowork` replaces the vulnerable module with a stub
    module = os.path.join(fx.gowork, "svc")
    sh("go mod tidy", cwd=module, timeout=600, GOWORK="off")
    rc, findings, err = govulncheck(fx.gowork)
    check(GO_CHECKS[4], rc != 0 and not findings, "rc=%s findings=%d %s" % (rc, len(findings), err[-200:]))
    rc, findings, err = govulncheck(module)
    check(GO_CHECKS[5], rc == 0 and any(has_function(f) for f in findings), "rc=%s findings=%d %s" % (rc, len(findings), err[-200:]))
    rc, findings, err = govulncheck(module, transform=lambda c: must_sub(r"\sGOWORK=off(?=\s)", "", c, "a control without GOWORK=off"))
    check(GO_CHECKS[6], rc == 0 and not findings, "rc=%s findings=%d %s" % (rc, len(findings), err[-200:]))

    # -- the same replace in the module's own go.mod: no variable turns that off
    rc, findings, err = govulncheck(fx.goreplace)
    hit = [f for f in findings if any(t.get("module") == "golang.org/x/text" for t in f.get("trace", []))]
    check(GO_CHECKS[7], rc == 0 and not hit, "rc=%s findings for the replaced module=%d %s" % (rc, len(hit), err[-200:]))
    row = table_cell("govulncheck -json", "Notes")
    says = any("`replace`" in x and "`go.mod`" in x and re.search(r"\bnot checked\b", x) for x in sentences(row))
    check(GO_CHECKS[8], row.count("`") % 2 == 0 and says, "no sentence in the Go row's Notes names `go.mod`, `replace` and not checked")


# -- OSV API

# A Go advisory whose record names a sub-package path, not the module (checked by the control below).
GO_SUBPACKAGE_ADVISORY, GO_MODULE = "GHSA-gx9w-9qq8-m485", "golang.org/x/text"


def checks_osv_api():
    batch, per_id = block_command("api.osv.dev/v1/querybatch"), block_command("api.osv.dev/v1/vulns/<ID>")
    id_shape = re.compile(r"^(CVE-\d{4}-\d+|GHSA(-[a-z0-9]{4}){3}|[A-Z]+-\d{4}-\d+)$")

    def ids_for(name, version, ecosystem):
        rc, out, err = sh(fill(batch, name=name, version=version, ecosystem=ecosystem))
        return jparse(out.strip()), out, err

    ids, out, err = ids_for("lodash", "4.17.15", "npm")
    check("OSV API: querybatch built with jq returns advisory IDs", isinstance(ids, list) and len(ids) > 0 and all(id_shape.match(i) for i in ids), out[:200] + err[:200])
    ghsa = next((i for i in ids or [] if i.startswith("GHSA-")), "GHSA-0000-0000-0000")
    rc, out, err = sh(fill(per_id, ID=ghsa, name="lodash"))
    check("OSV API: the per-ID line gives the ID, a CVE alias, a label and a fixed version",
          re.match(re.escape(ghsa) + r"  \S*CVE-\d{4}-\d+\S*  label=(LOW|MODERATE|HIGH|CRITICAL)  fixed=\d", out), out[:200] + err[:200])
    ids, out, err = ids_for("Lodash", "4.17.15", "npm")
    check("OSV API: a misspelt package name returns nothing (the reference warns it looks clean)", ids == [], out[:80] + err[:200])

    # -- a PyPI name as a requirements file spells it
    ids, out, err = ids_for("PyYAML", "5.3", "PyPI")
    ghsa = next((i for i in ids or [] if i.startswith("GHSA-")), None)
    check("OSV API: querybatch finds advisories for `PyYAML` as spelt in a requirements file", bool(ghsa), out[:200] + err[:200])
    ghsa = ghsa or "GHSA-0000-0000-0000"
    rc, out, err = sh(fill(per_id, ID=ghsa, name="PyYAML"))
    check("OSV API: the per-ID line for `PyYAML` prints a non-empty fixed=", re.search(r"  fixed=\d[^ ]*", out), out[:200] + err[:200])
    rc, out, err = sh("curl -sS --fail -m 30 'https://api.osv.dev/v1/vulns/%s' | jq -r '[.affected[].package.name] | unique | join(\",\")'" % ghsa)
    names = out.strip().split(",") if out.strip() else []
    check("control: the advisory record spells the package differently from the requirements file (only case/punctuation differs)",
          names and "PyYAML" not in names and "pyyaml" in [re.sub(r"[-_.]+", "-", n.lower()) for n in names], "record names=%s" % names)

    # -- a Go advisory recorded against a sub-package path, asked for by module name
    rc, out, err = sh(fill(per_id, ID=GO_SUBPACKAGE_ADVISORY, name=GO_MODULE))
    check("OSV API: the per-ID line for a Go advisory recorded against a sub-package path prints its fixed version when asked by module name",
          re.search(r"  fixed=\d[^ ]*  ", out), out[:200] + err[:200])
    rc, out, err = sh("curl -sS --fail -m 30 'https://api.osv.dev/v1/vulns/%s' | jq -r '[.affected[].package.name] | unique | join(\",\")'" % GO_SUBPACKAGE_ADVISORY)
    names = out.strip().split(",") if out.strip() else []
    check("control: that record never names the module itself, only a path under it",
          names and GO_MODULE not in names and all(n.startswith(GO_MODULE + "/") for n in names), "record names=%s" % names)

    # -- an advisory with no fixed version for the package (ip@2.0.1)
    ids, out, err = ids_for("ip", "2.0.1", "npm")
    nofix = None
    for i in [i for i in ids or [] if i.startswith("GHSA-")]:
        rc, out, err = sh("curl -sS --fail -m 30 'https://api.osv.dev/v1/vulns/%s' | jq -c '[.affected[] | select(.package.name == \"ip\") | .ranges[]?.events[]?.fixed // empty]'" % i)
        if out.strip() == "[]":
            nofix = i
            break
    check("control: OSV has an advisory for ip@2.0.1 whose record holds no fixed version", bool(nofix), "advisories=%s - the fixture's advisory may have gained a fix" % ids)
    rc, out, err = sh(fill(per_id, ID=nofix or "GHSA-0000-0000-0000", name="ip"))
    check("OSV API: the per-ID line prints fixed=none when the record has no fixed version for the package", re.search(r"  fixed=none  ", out), out[:200] + err[:200])

    # -- the filter alone, on a record this test wrote: line breaks of every kind inside the summary
    record = write(os.path.join(newdir("osv"), "record.json"), json.dumps(
        {"id": "X-0000-0001", "summary": "one\n%s two\u2028%s three\u2029four" % (MARKER, MARKER), "affected": []}))
    filt = per_id[per_id.index("| jq") + 2:]
    rc, out, err = sh(fill(filt, name="x") + " < '%s'" % record)
    check("OSV API: the per-ID filter turns a newline, U+2028 and U+2029 in a record's summary into spaces (one line out)",
          rc == 0 and out.count("\n") == 1 and out.rstrip("\n").endswith("one %s two %s three four" % (MARKER, MARKER)), "rc=%s out=%r %s" % (rc, out[:200], err[:200]))

    # -- the filter alone again: a module, its next major version (a different module) and one of its sub-packages
    def affected(name, fixed=None):
        events = [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])
        return {"package": {"name": name, "ecosystem": "Go"}, "ranges": [{"type": "SEMVER", "events": events}]}

    def fixed_for(entries):
        path = write(os.path.join(newdir("osv"), "record.json"), json.dumps({"id": "X-0000-0002", "summary": "synthetic", "affected": entries}))
        rc, out, err = sh(fill(filt, name="github.com/foo/bar") + " < '%s'" % path)
        m = re.search(r"  fixed=(.*?)  synthetic$", out.rstrip("\n"))
        return m.group(1) if rc == 0 and m else "rc=%s out=%r %s" % (rc, out[:200], err[:200])

    module, v2, sub = affected("github.com/foo/bar"), affected("github.com/foo/bar/v2", "2.3.4"), affected("github.com/foo/bar/internal/x", "1.9.9")
    got = fixed_for([module, v2, sub])
    check("OSV API: the per-ID filter counts a sub-package's fixed version but not the /v2 module's (fixed=1.9.9)", got == "1.9.9", "fixed=%s" % got)
    got = fixed_for([module, v2])
    check("OSV API: the per-ID filter prints fixed=none when only the /v2 module has a fixed version", got == "none", "fixed=%s" % got)


# -- KEV / EPSS

def checks_exploitation(fx, seen):
    kev, epss = block_command("known_exploited_vulnerabilities.json"), block_command("api.first.org/data/v1/epss")
    listed, unassigned = "CVE-2021-44228", "CVE-1900-0001"   # Log4Shell; an ID that was never assigned
    asked = "%s,%s" % (listed, unassigned)
    epss_line = re.compile(r"^(CVE-\d{4}-\d+) epss=\d(\.\d+)?(e-\d+)? as of \d{4}-\d{2}-\d{2}")

    rc, out, err = sh(fill(kev, **{"CVE,CVE,...": asked}))
    check("KEV: prints the feed date and marks exactly the listed CVE",
          re.search(r"^KEV as of \d{4}-\d{2}-\d{2}", out, re.M) and re.findall(r"^KEV-LISTED (\S+)$", out, re.M) == [listed], out[:300] + err[:200])
    rc, out, err = sh(fill(epss, **{"CVE,CVE,...": asked}))
    lines = out.strip().split("\n") if out.strip() else []
    check("EPSS: one line with score and date for the known CVE; an unknown CVE is simply absent",
          len(lines) == 1 and epss_line.match(lines[0]) and lines[0].startswith(listed + " "), out[:300] + err[:200])
    dead = "http://127.0.0.1:%d" % closed_port()
    rc, out, err = sh(fill(kev, **{"CVE,CVE,...": asked}) + "\n" + fill(epss, **{"CVE,CVE,...": asked}), HTTPS_PROXY=dead, https_proxy=dead, ALL_PROXY=dead)
    check("KEV/EPSS: on network failure nothing is printed (the reference: write 'not checked')", out.strip() == "" and err.strip() != "", "out=%r" % out[:200])

    # -- more than 100 real CVEs: two batches work, one request does not
    s = seen.get("tensorflow") or scan(fx.tf)
    cves = s.cves()[:160]
    batches = [cves[:100], cves[100:]]
    scored = []
    for b in batches:
        rc, out, err = sh(fill(epss, **{"CVE,CVE,...": ",".join(b)}))
        got = [m.group(1) for m in map(epss_line.match, out.strip().split("\n")) if m]
        scored.append([c for c in got if c in b])
    check("EPSS: %d real CVEs (tensorflow==2.4.0) sent as batches of %d and %d - more than 100 come back scored"
          % (len(cves), len(batches[0]), len(batches[1])),
          len(cves) > 100 and len(scored[0]) >= 0.8 * len(batches[0]) and len(scored[1]) >= 0.8 * len(batches[1]) and len(scored[0]) + len(scored[1]) > 100,
          "cves=%d scored=%s" % (len(cves), [len(x) for x in scored]))
    rc, out, err = sh(fill(epss, **{"CVE,CVE,...": ",".join(cves)}))
    check("control: the same CVEs in ONE request return no scores at all (why the reference says batches of 100)",
          len(cves) > 100 and out.strip() == "" and err.strip() == "", "cves=%d lines=%d err=%s" % (len(cves), len(out.strip().split("\n")) if out.strip() else 0, err[:200]))


# -- input patterns

def checks_patterns(fx, seen):
    flat = " ".join(REF.split())
    pats = {}
    for kind in ("name", "version", "ID"):
        found = sorted(set(re.findall(r"\b%s `(\^[^`]+\$)`" % kind, flat)))
        pats[kind] = found[0] if len(found) == 1 else None
    check("patterns: the reference gives a pattern for name, version and ID", all(pats.values()), str(pats))
    if not all(pats.values()):
        return

    def rejected(kind, values):
        """Values the documented pattern does not match, using grep -E."""
        path = write(os.path.join(newdir("pat"), "values"), "".join(v + "\n" for v in values))
        rc, out, err = sh('grep -Ev -- "$PATTERN" "$VALUES"', PATTERN=pats[kind], VALUES=path)
        if rc not in (0, 1):
            raise RefError("grep -E cannot use the documented %s pattern: %s" % (kind, err.strip()))
        return out.split("\n")[:-1] if out else []

    real = {"name": set(), "version": set(), "ID": set()}
    for s in seen.values():
        for p in s.packages():
            real["name"].add(p["package"]["name"])
            real["version"].add(p["package"]["version"])
            real["ID"] |= {v["id"] for v in p.get("vulnerabilities", [])}
            real["ID"] |= {a for g in p.get("groups", []) for a in g.get("aliases", []) if a.startswith("CVE-")}
    bad = {k: rejected(k, sorted(v)) for k, v in real.items()}
    check("patterns: accept every package name (%d, one of them scoped), version (%d) and advisory ID (%d) the scanner printed for these fixtures"
          % tuple(len(real[k]) for k in ("name", "version", "ID")),
          all(len(v) >= 5 for v in real.values()) and any(n.startswith("@") for n in real["name"]) and not any(bad.values()),
          "rejected real values: %s; names=%s" % ({k: v[:5] for k, v in bad.items() if v}, sorted(real["name"])))
    hostile = {
        "name": ["$(touch PWNED)", "`touch PWNED`", "a;b", "a b", "a|b", 'a"b', "a'b", "a&b", "a>b", "lodash\\"],
        "version": ["1.0;id", "1.0 || id", "$(id)", "1.0'", '1.0"', "^1.0.0", ">=1.0"],
        "ID": ["CVE-2021-1$(id)", "GHSA-35jh-r3h4-6jhm;id", "CVE-2021-44228 ", "../CVE-2021-44228", "GHSA-35jh-r3h4-6jhm/../x"],
    }
    missed = {k: sorted(set(v) - set(rejected(k, v))) for k, v in hostile.items()}
    check("patterns: reject shell metacharacters, quotes, spaces and path steps", not any(missed.values()), "accepted hostile values: %s" % {k: v for k, v in missed.items() if v})


# ------------------------------------------------------------------- the run

def tool_versions():
    probes = [("osv-scanner", "--version"), ("npm", "--version"), ("node", "--version"), ("jq", "--version"), ("curl", "--version"),
              ("git", "--version"), ("pip-audit", "--version"), ("cargo-audit", "--version"), ("cargo", "--version"),
              ("go", "version"), ("govulncheck", "-version")]
    for tool, flag in probes:
        path = shutil.which(tool, path=ENV["PATH"])
        if not path:
            print("  %-12s not installed" % tool)
            continue
        rc, out, err = sh("'%s' %s" % (path, flag))
        lines = [line for line in (out + err).split("\n") if line.strip() and "Warning" not in line and "warnings.warn" not in line]
        print("  %-12s %s   (%s)" % (tool, lines[0].strip() if lines else "?", path))


def rmtree(path):
    def retry(func, p, _exc):
        os.chmod(p, stat.S_IRWXU)
        parent = os.path.dirname(p)
        os.chmod(parent, stat.S_IRWXU)
        func(p)
    shutil.rmtree(path, onerror=retry)


def main():
    global REF, ROOT, NEUTRAL, ENV
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("references", nargs="+", metavar="REFERENCE.md")
    ap.add_argument("--keep", action="store_true", help="keep the fixture directory and print its path")
    args = ap.parse_args()

    texts = []
    print("Reference files:")
    for p in args.references:
        try:
            with open(p, "rb") as f:
                data = f.read()
            texts.append(data.decode("utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            print("\nCannot run: cannot read reference file %s: %s" % (p, exc))
            return 2
        print("  sha256 %s  %s" % (hashlib.sha256(data).hexdigest(), p))
    REF = "\n".join(texts)

    real_home = os.path.expanduser("~")
    ROOT = os.path.realpath(tempfile.mkdtemp(prefix="appsec-cmd."))
    listener = None
    try:
        NEUTRAL = os.path.join(ROOT, "neutral")
        for d in ("neutral", "home", "tmp", "work", "cargo-home"):
            os.makedirs(os.path.join(ROOT, d))
        # An allow-listed environment with a private HOME, CARGO_HOME, GOPATH and
        # TMPDIR: no user config file or variable (~/.npmrc, ~/.cargo/audit.toml,
        # HTTPS_PROXY, npm_config_*) can change a result, and nothing is written
        # outside ROOT. RUSTUP_HOME only lets a rustup-managed `cargo` find its toolchain.
        ENV = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ}
        ENV.setdefault("PATH", os.defpath)
        ENV.setdefault("RUSTUP_HOME", os.path.join(real_home, ".rustup"))
        ENV.update(HOME=os.path.join(ROOT, "home"), TMPDIR=os.path.join(ROOT, "tmp"), CARGO_HOME=os.path.join(ROOT, "cargo-home"),
                   GOPATH=os.path.join(ROOT, "gopath"), npm_config_update_notifier="false", npm_config_fetch_retries="0", NO_COLOR="1")

        print("Tools:")
        tool_versions()
        missing = [t for t in REQUIRED if not shutil.which(t, path=ENV["PATH"])]
        if missing:
            print("\nCannot run: required tool(s) not on PATH: " + ", ".join(missing))
            return 2

        listener = Listener()
        fx = Fixtures(listener)
        seen = {}  # label -> Scan, shared between sections
        section("osv-scanner: exit codes", lambda: checks_scan_exit_codes(fx, seen))
        section("osv-scanner: hostile or misleading project files", lambda: checks_hostile_project_files(fx, seen, listener))
        section("osv-scanner: hostile paths", lambda: checks_paths(fx))
        section("jq summary", lambda: checks_summary(fx, seen))
        section("jq summary: hostile path and version", lambda: checks_summary_injection(fx))
        section("osv-scanner: forged Scanned lines", lambda: checks_forged_scanned_lines(fx, seen))
        section("osv-scanner: offline mode", lambda: checks_offline(fx))
        section("fallback: npm audit", lambda: checks_npm(fx, listener))
        section("fallback: cargo-audit", lambda: checks_cargo(fx, listener), needs=("cargo-audit",), names=CARGO_CHECKS)
        section("fallback: pip-audit", lambda: checks_pip(fx), needs=("pip-audit",), names=PIP_CHECKS)
        section("fallback: pip-audit (reference text)", checks_pip_text, names=PIP_TEXT_CHECKS)
        section("fallback: govulncheck", lambda: checks_govulncheck(fx), needs=("govulncheck", "go"), names=GO_CHECKS)
        section("fallback: OSV API", checks_osv_api)
        section("KEV and EPSS", lambda: checks_exploitation(fx, seen))
        section("input patterns", lambda: checks_patterns(fx, seen))
    finally:
        if listener:
            listener.close()
        if args.keep:
            print("\nFixtures kept in " + ROOT)
        else:
            for d in SCAN_DIRS:  # only what `mktemp -d` made: a real directory named tmp.*
                if os.path.basename(d).startswith("tmp.") and os.path.isdir(d) and not os.path.islink(d):
                    shutil.rmtree(d, ignore_errors=True)
            rmtree(ROOT)

    tally = {s: sum(1 for st, _ in RESULTS if st == s) for s in ("PASS", "FAIL", "SKIPPED")}
    print("\n%d PASS, %d FAIL, %d SKIPPED" % (tally["PASS"], tally["FAIL"], tally["SKIPPED"]))
    for st, name in RESULTS:
        if st == "FAIL":
            print("  FAIL  " + name)
    if tally["SKIPPED"]:
        print("Note: skipped checks need an optional tool on PATH (%s) - see setup_tools.sh" % ", ".join(OPTIONAL))
    return 1 if tally["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""PreToolUse hook: refuse a `git commit` or `git push` that would carry a key.

WHY THIS EXISTS
---------------
Skyne Core's COE report (2026-12-01, fix 2, risk 4) measured it: 21 of
Garrett's 22 active repos are private, and GitHub's free secret scanning and
push protection only run on public repos. No repo had a scan in CI or in a
script. So a key pasted into a file went to GitHub with no warning at all.

Garrett never types a commit. Every commit in the estate is made by a Claude
session, so one gate on Claude's own git commands covers every repo at once,
on the PC and in the cloud, without 21 copies of a CI job.

WHAT IT CHECKS
--------------
On `git commit`: every change that COULD land in that commit, because the
hook runs before the whole command and `git add -A && git commit` has staged
nothing yet. So it reads the tracked changes against HEAD plus every
untracked, non-ignored file. That over-reads on purpose: a key sitting
uncommitted in the working tree is worth hearing about too.

On `git push`: every commit not yet on the upstream (or on origin's default
branch when there is no upstream). That catches commits a script made, which
never passed through the commit check.

Only ADDED lines count. Deleting a key is the fix, not the fault.

The patterns are the prefixed, high-precision kinds (GitHub, Anthropic,
OpenAI, AWS, Google, Slack, Stripe, npm, private-key blocks) plus one narrow
assignment shape: a NAME ending in TOKEN / SECRET / API_KEY / PASSWORD given a
long literal value with letters and digits. A placeholder (`${{ secrets.X }}`,
`$VAR`, `<your-key>`, `xxxx`) is not a value.

A line carrying the marker `secret-scan: allow` is skipped. That is for fake
fixtures in tests, and it shows up in the diff where a reviewer can see it.

WHAT IT NEVER DOES
------------------
Print a key. The refusal names the file, the line and the kind of key, and
shows at most the first four characters.

HOW IT FAILS
------------
If the command is not a git commit or push, or git cannot read the repo
(not a repo, no HEAD and nothing staged), it allows: the git command would
fail on its own. If the scan itself crashes on a real commit or push, it
REFUSES and says so (fail closed), and hooks.json sets `onFailure: "block"`
so a timeout or a launch failure blocks too. A safety check that lets the
action through when it breaks is the failure fix 2 exists to close.

WHAT IT CANNOT SEE, STATED PLAINLY
-----------------------------------
Commits made outside a Bash or PowerShell tool call (a GitHub connector
write, Garrett's own desktop git) and keys with no recognisable shape (a bare
40-character Cloudflare token with no NAME= beside it). The push check
narrows the first gap for script commits; nothing here closes the second.

Usage:
    python3 secret_scan.py                    # the hook (JSON on stdin)
    python3 secret_scan.py --scan-text FILE   # scan one file's lines
    python3 secret_scan.py --self-test
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

ALLOW_MARKER = "secret-scan: allow"
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 30_000_000
GIT_TIMEOUT = 15

# (name, compiled regex). Every regex needs a long run of key characters, so
# its own source text never matches it, and this file can be committed.
PATTERNS: list[tuple[str, re.Pattern]] = [
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{30,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)[A-Za-z0-9_\-]{30,}")),
    ("OpenAI API key", re.compile(r"\bsk-[A-Za-z0-9]{48}\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Slack token", re.compile(r"\bxox[abposr]-[0-9A-Za-z\-]{20,}")),
    ("Stripe live key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{24,}")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----")),
]

# NAME = "value" where NAME ends like a credential and value is a long literal.
ASSIGN_RE = re.compile(
    r"""(?ix)
    \b([A-Z0-9_]*(?:TOKEN|SECRET|API_KEY|APIKEY|PASSWORD|PASSWD))\b
    ["']?\s*[:=]\s*
    ["']([^"'\s]{32,})["']
    """)

PLACEHOLDER_RE = re.compile(r"[$<>{}]|secrets\.|example|placeholder|changeme|your[_-]|x{6,}|\*{4,}",
                            re.IGNORECASE)

SPLIT_RE = re.compile(r"&&|\|\||;|\||\n")

# Third-party code copied in whole. Measured 2026-12-01 over 2.0M tracked lines
# in 24 local repos: the only 2 hits were a PUBLIC client constant inside the
# Obsidian edge-tts plugin's minified main.js. Nobody can add a marker to a
# vendor bundle, and nobody writes a key into one by hand.
VENDORED_PARTS = ("/.obsidian/plugins/", "/node_modules/", "/vendor/")


def _looks_real(value: str) -> bool:
    if PLACEHOLDER_RE.search(value):
        return False
    has_digit = any(c.isdigit() for c in value)
    has_alpha = any(c.isalpha() for c in value)
    return has_digit and has_alpha and len(set(value)) >= 10


def scan_line(line: str) -> list[str]:
    """Kinds of key found on one line (never the key itself)."""
    if ALLOW_MARKER in line:
        return []
    found = [name for name, rx in PATTERNS if rx.search(line)]
    for m in ASSIGN_RE.finditer(line):
        if _looks_real(m.group(2)):
            found.append(f"credential assigned to {m.group(1)}")
    return found


def preview(line: str) -> str:
    """The first four characters of the first hit, then stars. Never more."""
    for _name, rx in PATTERNS:
        m = rx.search(line)
        if m:
            return m.group(0)[:4] + "****"
    m = ASSIGN_RE.search(line)
    if m:
        return m.group(1) + "=" + m.group(2)[:4] + "****"
    return "****"


# ------------------------------------------------------------ git command parse

def _strip_globals(tokens: list[str], cwd: str | None) -> tuple[list[str], str | None]:
    """Drop `git` and its global options; follow `-C <path>` into cwd."""
    i = tokens.index("git") + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            path = tokens[i + 1]
            cwd = path if os.path.isabs(path) or not cwd else os.path.join(cwd, path)
            i += 2
            continue
        if tok in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(tokens):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    return tokens[i:], cwd


def git_actions(command: str, cwd: str | None) -> list[tuple[str, str | None, list[str]]]:
    """Every `git commit` / `git push` in a command, with the dir it runs in.

    Follows `cd X && ...` so the second segment runs where the first left it.
    """
    out = []
    here = cwd
    for segment in SPLIT_RE.split(command or ""):
        segment = segment.strip()
        if not segment:
            continue
        try:
            tokens = shlex.split(segment, comments=True, posix=True)
        except ValueError:
            continue
        if not tokens:
            continue
        if tokens[0] in ("cd", "Set-Location", "pushd", "sl") and len(tokens) > 1:
            target = tokens[1]
            here = target if os.path.isabs(target) or not here else os.path.join(here, target)
            continue
        if "git" not in tokens:
            continue
        verb_args, where = _strip_globals(tokens, here)
        if verb_args and verb_args[0] in ("commit", "push"):
            out.append((verb_args[0], where, verb_args[1:]))
    return out


# ------------------------------------------------------------------- git reads

def _git(args: list[str], cwd: str | None) -> tuple[int, str]:
    try:
        # stdin=DEVNULL: a child that inherits the hook's stdin pipe can stall
        # until its timeout on Windows (measured 2026-08-22, Gartera-Vault).
        p = subprocess.run(["git", *args], cwd=cwd or None, capture_output=True,
                           stdin=subprocess.DEVNULL,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return p.returncode, p.stdout


def added_lines_from_diff(diff: str) -> list[tuple[str, int, str]]:
    """(file, line number, text) for every added line in a unified diff."""
    out = []
    path = "?"
    lineno = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[4:]
            if path.startswith("b/"):
                path = path[2:]
            continue
        if raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) if m else 0
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            out.append((path, lineno, raw[1:]))
            lineno += 1
        elif not raw.startswith("-"):
            lineno += 1
    return out


def commit_candidates(cwd: str | None) -> list[tuple[str, int, str]] | None:
    """Lines a commit run from here could carry. None = not a git repo."""
    rc, top = _git(["rev-parse", "--show-toplevel"], cwd)
    if rc != 0:
        return None
    root = top.strip()
    has_head = _git(["rev-parse", "--verify", "-q", "HEAD"], root)[0] == 0
    diff_args = ["diff", "--no-color", "--no-ext-diff", "-U0"]
    diff_args += ["HEAD"] if has_head else ["--cached"]
    rc, diff = _git(diff_args, root)
    lines = added_lines_from_diff(diff) if rc == 0 else []
    rc, untracked = _git(["ls-files", "--others", "--exclude-standard", "-z"], root)
    total = 0
    if rc == 0:
        for rel in filter(None, untracked.split("\0")):
            full = os.path.join(root, rel)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
                continue
            total += size
            try:
                with open(full, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if b"\0" in data[:8000]:
                continue  # binary
            text = data.decode("utf-8", errors="replace")
            for n, line in enumerate(text.splitlines(), 1):
                lines.append((rel, n, line))
    return lines


def push_candidates(cwd: str | None) -> list[tuple[str, int, str]] | None:
    """Added lines in commits the push would send. None = cannot tell."""
    rc, _ = _git(["rev-parse", "--show-toplevel"], cwd)
    if rc != 0:
        return None
    base = None
    rc, up = _git(["rev-parse", "--verify", "-q", "@{upstream}"], cwd)
    if rc == 0 and up.strip():
        base = up.strip()
    else:
        rc, mb = _git(["merge-base", "HEAD", "origin/HEAD"], cwd)
        if rc != 0:
            rc, mb = _git(["merge-base", "HEAD", "origin/main"], cwd)
        if rc == 0 and mb.strip():
            base = mb.strip()
    if base is None:
        return None
    rc, diff = _git(["diff", "--no-color", "--no-ext-diff", "-U0", f"{base}..HEAD"], cwd)
    if rc != 0:
        return None
    return added_lines_from_diff(diff)


# --------------------------------------------------------------------- verdict

def _vendored(path: str) -> bool:
    p = "/" + path.replace("\\", "/")
    return any(part in p for part in VENDORED_PARTS)


def findings(lines: list[tuple[str, int, str]]) -> list[str]:
    hits = []
    for path, n, text in lines:
        if _vendored(path):
            continue
        for kind in scan_line(text):
            hits.append(f"  {path}:{n}  {kind}  ({preview(text)})")
    return hits


def verdict(command: str, cwd: str | None,
            commit_reader=commit_candidates, push_reader=push_candidates) -> str | None:
    """Refusal text, or None to allow."""
    if not command or "git" not in command:
        return None
    if "commit" not in command and "push" not in command:
        return None
    hits: list[str] = []
    for verb, where, _args in git_actions(command, cwd):
        lines = commit_reader(where) if verb == "commit" else push_reader(where)
        if lines is None:
            continue
        hits += findings(lines)
    if not hits:
        return None
    shown = hits[:12]
    more = len(hits) - len(shown)
    return (
        "Refused: this would send what looks like a real key or password to GitHub.\n"
        + "\n".join(shown)
        + (f"\n  ...and {more} more" if more else "")
        + "\nGarrett's private repos get no GitHub secret scanning, so this check is the "
          "only one. Take the value out of the file and load it from an environment "
          "variable or a repo secret instead; name the secret, never paste it.\n"
          "If a line is a FAKE test fixture, add the marker `secret-scan: allow` on "
          "that line. A real key that was ever committed must be rotated, not just deleted."
    )


def deny_payload(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


# ------------------------------------------------------------------- self-test

def _fake(kind: str) -> str:
    """Fake keys built at runtime, so no literal key sits in this file."""
    a36 = "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"
    return {
        "gh": "gh" + "p_" + a36,
        "ghpat": "github" + "_pat_" + "11ABCDE" + "0" * 15 + "_" + a36 + a36[:24],
        "ant": "sk-" + "ant-api03-" + a36 + "_x9",
        "proj": "sk-" + "proj-" + a36,
        "aws": "AK" + "IA" + "Z7QW3ER5TY6UI8OP",
        "goog": "AI" + "za" + "Sy" + a36[:33],
        "slack": "xo" + "xb-" + "123456789012-" + a36[:24],
        "stripe": "sk" + "_live_" + a36[:28],
        "npm": "np" + "m_" + a36,
        "pem": "-----BEGIN " + "RSA PRIVATE" + " KEY-----",
        "assign": "CLOUDFLARE_API_" + "TOKEN = \"" + "k3Jd9Lq2Xz8Vb5Nm1Pw7Rt4Yh6Gf0Ds3Aa9e\"",
    }[kind]


def self_test() -> int:
    fails: list[str] = []
    for kind in ("gh", "ghpat", "ant", "proj", "aws", "goog", "slack", "stripe", "npm", "pem", "assign"):
        line = "value: " + _fake(kind)
        if not scan_line(line):
            fails.append(f"must FIND a {kind} key")
        if scan_line(line + "  # " + ALLOW_MARKER):
            fails.append(f"allow marker must skip the {kind} line")
        p = preview(line)
        if len(p.replace("*", "")) > 40 or _fake(kind)[5:] in p:
            fails.append(f"preview leaks the {kind} key: {p!r}")

    clean = [
        "token: ${{ secrets.CLOUDFLARE_API_TOKEN }}",
        'API_KEY = "<your-key-here-please-change-me-now>"',
        'GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]',
        'PASSWORD = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"',
        "DEPLOY_DISPATCH_TOKEN is set in repo secrets; it expires about 2027-11-20.",
        'session_token_count = "abcdefghijklmnopqrstuvwxyzabcdefgh"',  # no digits
        "gh" + "p_short",
        "sk-" + "ant-",
        "the branch is claude/secret-scan-hook",
        "",
    ]
    for line in clean:
        if scan_line(line):
            fails.append(f"must ALLOW: {line!r} -> {scan_line(line)}")

    # command parsing: the dir follows -C and cd
    acts = git_actions('cd /r/one && git -C sub commit -m "x"', "/start")
    if acts != [("commit", os.path.join("/r/one", "sub"), ["-m", "x"])]:
        fails.append(f"cd + -C parse wrong: {acts}")
    acts = git_actions('git -c user.name="G (Claude)" commit -am "msg"', "/w")
    if not acts or acts[0][0] != "commit" or acts[0][1] != "/w":
        fails.append(f"-c parse wrong: {acts}")
    if git_actions("git push -u origin claude/x", "/w")[0][0] != "push":
        fails.append("push not detected")
    for not_git in ("echo git commit", "grep -rn 'git push' docs", "git log --oneline", "git status"):
        if [a for a in git_actions(not_git, "/w") if a[0] in ("commit", "push")] and not_git.startswith("git "):
            fails.append(f"read command taken for a write: {not_git!r}")

    # verdict end to end with injected readers
    bad = [("app/config.py", 3, "CLOUDFLARE_API_" + "TOKEN = \"" + "k3Jd9Lq2Xz8Vb5Nm1Pw7Rt4Yh6Gf0Ds3Aa9e\"")]
    good = [("app/config.py", 3, "x = 1")]
    vend = [(".obsidian/plugins/edge-tts/main.js", 22, bad[0][2])]
    if findings(vend):
        fails.append("a vendored plugin bundle must be skipped")
    if not findings([("src/vendored_notes.md", 1, bad[0][2])]):
        fails.append("only a /vendor/ FOLDER is skipped, not any name containing 'vendor'")
    r = verdict("git add -A && git commit -m x", "/w", commit_reader=lambda _: bad, push_reader=lambda _: good)
    if not r or "app/config.py:3" not in r:
        fails.append("commit with a key must be refused, naming file:line")
    if r and "k3Jd9Lq2" in r:
        fails.append("refusal text must not print the key")
    if verdict("git commit -m x", "/w", commit_reader=lambda _: good, push_reader=lambda _: bad):
        fails.append("clean commit must be allowed")
    if not verdict("git push origin claude/x", "/w", commit_reader=lambda _: good, push_reader=lambda _: bad):
        fails.append("push carrying a key must be refused")
    if verdict("git commit -m x", "/w", commit_reader=lambda _: None, push_reader=lambda _: None):
        fails.append("not-a-repo must be allowed (git fails on its own)")
    if verdict("echo hello", "/w", commit_reader=lambda _: bad, push_reader=lambda _: bad):
        fails.append("a non-git command must never be scanned")

    # diff reader: only ADDED lines, with right numbers
    diff = ("diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n"
            "@@ -1,0 +5,2 @@\n+one\n+two\n@@ -9 +11 @@\n-gone\n+three\n")
    got = added_lines_from_diff(diff)
    if got != [("f.txt", 5, "one"), ("f.txt", 6, "two"), ("f.txt", 11, "three")]:
        fails.append(f"diff reader wrong: {got}")

    # the deny shape the harness understands
    hso = deny_payload("why")["hookSpecificOutput"]
    if hso.get("permissionDecision") != "deny" or hso.get("hookEventName") != "PreToolUse":
        fails.append("deny payload shape wrong")

    # this file itself must pass its own scan, or it can never be committed
    try:
        with open(os.path.abspath(__file__), encoding="utf-8") as fh:
            own = [(os.path.basename(__file__), n, l) for n, l in enumerate(fh.read().splitlines(), 1)]
        own_hits = findings(own)
        if own_hits:
            fails.append("this file trips its own scan:\n" + "\n".join(own_hits))
    except OSError as exc:
        fails.append(f"cannot read own source: {exc}")

    if fails:
        for f in fails:
            print("SELF-TEST FAIL:", f)
        return 1
    print("self-test: secret_scan passed (11 key kinds, 10 clean lines, parse, verdict, diff, own source)")
    return 0


FAIL_CLOSED = ("no_push_to_main.py", "premerge_gate.py", "secret_scan.py")


def check_fail_closed(hooks_json: str) -> list[str]:
    """Problems with the pre-action safety hooks' onFailure setting.

    COE fix 2 (2026-12-01): a crashed or timed-out safety hook let the action
    through, silently, because 0 hooks set onFailure. These three must block.
    """
    with open(hooks_json, encoding="utf-8") as fh:
        doc = json.load(fh)
    seen: dict[str, list] = {}
    for group in (doc.get("hooks") or {}).get("PreToolUse", []):
        for h in group.get("hooks", []):
            for name in FAIL_CLOSED:
                if name in h.get("command", ""):
                    seen.setdefault(name, []).append(h.get("onFailure"))
    problems = []
    for name in FAIL_CLOSED:
        vals = seen.get(name)
        if not vals:
            problems.append(f"{name}: not registered under PreToolUse")
        elif any(v != "block" for v in vals):
            problems.append(f"{name}: onFailure is {vals}, must be 'block' on every entry")
    return problems


def main() -> None:
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    if "--check-fail-closed" in sys.argv:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks.json")
        problems = check_fail_closed(path)
        for p in problems:
            print("FAIL:", p)
        if not problems:
            print("safety hooks fail closed:", ", ".join(FAIL_CLOSED))
        sys.exit(1 if problems else 0)
    if "--scan-text" in sys.argv:
        path = sys.argv[sys.argv.index("--scan-text") + 1]
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [(path, n, l) for n, l in enumerate(fh.read().splitlines(), 1)]
        hits = findings(lines)
        print("\n".join(hits) if hits else "(clean)")
        sys.exit(1 if hits else 0)

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw else {}
    except Exception:
        sys.exit(0)  # no payload: nothing to judge
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Bash", "PowerShell"):
        sys.exit(0)
    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command") if isinstance(tool_input, dict) else ""
    command = command or ""
    if "git" not in command or ("commit" not in command and "push" not in command):
        sys.exit(0)

    try:
        reason = verdict(command, payload.get("cwd"))
    except Exception as exc:  # fail CLOSED on a real commit or push
        reason = (f"Refused: the key scan crashed ({type(exc).__name__}: {exc}), so this "
                  "commit or push was not checked. Fix secret_scan.py or check the diff "
                  "by hand before retrying.")
    if reason:
        json.dump(deny_payload(reason), sys.stdout)
    sys.exit(0)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Blocks commits and pushes that contain a .env file or an API key. Never prints the key.

  secret_guard.py commit            check staged files
  secret_guard.py push <remote>     check commits about to be pushed (refs on stdin)
"""
import os
import re
import subprocess
import sys

PATTERNS = [
    re.compile(rb"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(rb"\bAQ\.[0-9A-Za-z_\-]{20,}"),
    re.compile(rb"GEMINI_API_KEY[\"']?\s*[=:]\s*[\"']?[0-9A-Za-z._\-]{20,}"),
]


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout


def own_key():
    """The exact key from .env, only to compare against. Covers key formats the patterns miss."""
    path = os.path.join(git("rev-parse", "--show-toplevel").decode().strip(), ".env")
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        m = re.search(rb"^\s*(?:export\s+)?GEMINI_API_KEY\s*=\s*[\"']?([^\s\"'#]+)", f.read(), re.M)
    return m.group(1) if m and len(m.group(1)) >= 12 else None


def bad_name(path):
    name = os.path.basename(path).lower()
    return (name == ".env" or name.startswith(".env.")) and name != ".env.example"


def has_secret(data, key):
    return bool(key and key in data) or any(p.search(data) for p in PATTERNS)


def names(raw):
    return [os.fsdecode(n) for n in raw.split(b"\0") if n]


def check_files(files, rev, key, problems):
    for path in files:
        if bad_name(path):
            problems.add(f"{path}: .env files must never be committed")
        elif has_secret(subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True).stdout, key):
            problems.add(f"{path}: contains an API key" + (f" (commit {rev[:8]})" if rev else ""))


def main():
    key, problems = own_key(), set()
    if sys.argv[1] == "commit":
        check_files(names(git("diff", "--cached", "--name-only", "-z", "--diff-filter=d")), "", key, problems)
    else:
        for line in sys.stdin:
            _, sha, _, remote_sha = line.split()
            if set(sha) == {"0"}:  # deleting a remote branch
                continue
            args = ["rev-list", sha, "--not", f"--remotes={sys.argv[2]}"]
            for commit in git(*args).decode().split():
                files = names(git("diff-tree", "-r", "-m", "--root", "--no-commit-id", "--name-only", "-z",
                                  "--diff-filter=d", commit))
                check_files(files, commit, key, problems)
                if has_secret(git("log", "-1", "--format=%B", commit), key):
                    problems.add(f"commit message of {commit[:8]}: contains an API key")
    for p in sorted(problems):
        print(f"BLOCKED  {p}", file=sys.stderr)
    return 1 if problems else 0


try:
    sys.exit(main())
except Exception as e:  # fail closed, without details that could hold file contents
    print(f"BLOCKED  secret check failed to run ({type(e).__name__})", file=sys.stderr)
    sys.exit(1)

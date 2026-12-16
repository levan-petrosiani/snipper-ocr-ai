#!/usr/bin/env python3
"""Claude Code PreToolUse hook: deny tool calls that touch .env (.env.example is fine).

Exit code 2 blocks the call. This matches text, so it stops accidents and ordinary access, not a
deliberately obfuscated command. Anything unparseable is blocked.
"""
import json
import os
import re
import sys

ENV = re.compile(r"(?<![\w])\.env(?!\.example(?![\w.]))(?![\w])", re.I)
ENV_GLOB = re.compile(r"(?<![\w.])\.(?:e(?:nv?)?)?[*?\[{]")           # .e*, .en?, .* ...
RECURSIVE_GREP = re.compile(r"\b(?:grep|egrep|fgrep)\b[^|;&\n]*\s(?:-[a-zA-Z]*[rR]|--recursive|--dereference-recursive)"
                            r"|\brg\b[^|;&\n]*\s(?:-[a-zA-Z]*u|--hidden|--no-ignore|-\.)")
FORCE_GIT = re.compile(r"\bgit\b[^|;&\n]*\badd\b[^|;&\n]*\s(?:-[a-zA-Z]*f|--force)"
                       r"|\bgit\b[^|;&\n]*\b(?:commit|push)\b[^|;&\n]*\s--no-verify"
                       r"|\bgit\b[^|;&\n]*\bcommit\b[^|;&\n]*\s-[a-zA-Z]*n[a-zA-Z]*\b"
                       r"|core\.hooksPath")
PATH_KEYS = {"file_path", "notebook_path", "path", "paths", "file_paths", "glob", "uri", "root", "from"}


def paths(node, key=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from paths(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from paths(v, key)
    elif isinstance(node, str) and key in PATH_KEYS:
        yield node


def reason(call):
    tool, args = call.get("tool_name", ""), call.get("tool_input") or {}
    if "command" in args:
        cmd = str(args["command"])
        if ENV.search(cmd) or ENV_GLOB.search(cmd):
            return "the command refers to .env"
        if RECURSIVE_GREP.search(cmd):
            return "a recursive search could print .env (use `git grep`)"
        if FORCE_GIT.search(cmd):
            return "it bypasses the git secret checks"
    for p in paths(args):
        if ENV.search(p) or ENV.search(os.path.realpath(os.path.expanduser(p))):
            return "the path is .env"
    if tool == "Glob" and ENV.search(str(args.get("pattern", ""))):
        return "the pattern matches .env"
    return None


try:
    why = reason(json.load(sys.stdin))
except Exception as e:
    why = f"the hook could not check this call ({type(e).__name__})"
if why:
    print(f"Blocked by .claude/hooks/block_env.py: {why}.", file=sys.stderr)
    sys.exit(2)

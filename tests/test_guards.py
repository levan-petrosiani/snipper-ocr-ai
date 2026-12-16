"""Tests the Claude hook and the git hooks in a throwaway repo, with fake keys only."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, ".claude", "hooks", "block_env.py")
GOOGLE_KEY = "AI" + "za" + "F" * 35          # assembled so this file doesn't trip the guard itself
ODD_KEY = "odd-format-" + "k3y" * 6          # only the exact-value check can catch this one


def hook(tool, **args):
    p = subprocess.run(["/usr/bin/python3", HOOK], input=json.dumps({"tool_name": tool, "tool_input": args}),
                       capture_output=True, text=True)
    return p.returncode


class ClaudeHook(unittest.TestCase):
    def test_blocked(self):
        for cmd in ["cat .env", "cat ./.env", "head /a/b/.env", "source .env && env", "cat .e*", "cat .en?",
                    "cat .env.local", "grep -rn KEY .", "rg --hidden KEY", "git add -f x", "git commit --no-verify -m x",
                    "git commit -nm x", "git push --no-verify", "python3 -c \"open('.env')\"", "cp .env /tmp/x",
                    "git config core.hooksPath /dev/null"]:
            self.assertEqual(hook("Bash", command=cmd), 2, cmd)
        for tool in ("Read", "Edit", "Write"):
            self.assertEqual(hook(tool, file_path="/x/.env"), 2)
        self.assertEqual(hook("Grep", pattern="K", path="/x/.env"), 2)
        self.assertEqual(hook("Glob", pattern="**/.env"), 2)
        self.assertEqual(hook("mcp__x__publish", files=[{"as": "a", "path": "/x/.env"}]), 2)

    def test_symlink_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            os.symlink(os.path.join(d, ".env"), os.path.join(d, "notes.txt"))
            self.assertEqual(hook("Read", file_path=os.path.join(d, "notes.txt")), 2)

    def test_allowed(self):
        for cmd in ["ls", "cat .env.example", "git status", "git add -A", "git commit -m 'add note'", "git push",
                    "node -e 'process.env.HOME'", "cat .gitignore", "git grep foo", "ls *.py"]:
            self.assertEqual(hook("Bash", command=cmd), 0, cmd)
        self.assertEqual(hook("Write", file_path="/x/README.md", content="put it in .env"), 0)

    def test_garbage_fails_closed(self):
        p = subprocess.run(["/usr/bin/python3", HOOK], input="not json", capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)


class GitHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        subprocess.run(["git", "init", "-q", "--bare", os.path.join(self.tmp, "remote.git")], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        shutil.copytree(os.path.join(ROOT, ".githooks"), os.path.join(self.repo, ".githooks"))
        for k, v in {"user.name": "t", "user.email": "t@example.com", "core.hooksPath": ".githooks",
                     "commit.gpgsign": "false"}.items():
            self.git("config", k, v)
        self.git("remote", "add", "origin", os.path.join(self.tmp, "remote.git"))
        self.write(".env", f"GEMINI_API_KEY={ODD_KEY}\n")

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.repo, capture_output=True, text=True)

    def write(self, name, text):
        with open(os.path.join(self.repo, name), "w") as f:
            f.write(text)

    def blocked(self, p):
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("BLOCKED", p.stderr)
        for k in (GOOGLE_KEY, ODD_KEY):
            self.assertNotIn(k, p.stdout + p.stderr)

    def test_env_file(self):
        self.git("add", "-f", ".env")
        self.blocked(self.git("commit", "-m", "x"))

    def test_keys_in_files(self):
        for key in (GOOGLE_KEY, ODD_KEY):
            self.write("a.txt", f"k = {key}")
            self.git("add", "a.txt")
            self.blocked(self.git("commit", "-m", "x"))

    def test_clean_commit_and_push(self):
        self.write("a.txt", "hello")
        self.write(".env.example", "GEMINI_API_KEY=\n")
        self.git("add", "a.txt", ".env.example")
        self.assertEqual(self.git("commit", "-m", "x").returncode, 0)
        p = self.git("push", "origin", "main")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_push_catches_bypassed_then_deleted_key(self):
        self.write("a.txt", ODD_KEY)
        self.git("add", "a.txt")
        self.git("commit", "--no-verify", "-m", "x")
        self.git("rm", "-q", "a.txt")
        self.git("commit", "-m", "remove")
        self.blocked(self.git("push", "origin", "main"))


if __name__ == "__main__":
    unittest.main()

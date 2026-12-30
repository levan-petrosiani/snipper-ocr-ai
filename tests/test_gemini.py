"""Tests routing, cooldowns and key safety against a fake local server. Uses a fake key and temp files only."""
import contextlib
import http.client
import http.server
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gemini  # noqa: E402
import snipper  # noqa: E402

KEY = "AI" + "za" + "T" * 35


def sse(*chunks):
    return "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks).encode()


def part(text, finish=None, **extra):
    c = {"content": {"parts": [{"text": text, **extra}]}}
    if finish:
        c["finishReason"] = finish
    return {"candidates": [c]}


OK = (200, {}, sse(part("Answer: "), part("B", "STOP")))


def error(code, message="", details=(), headers=None):
    return code, headers or {}, json.dumps({"error": {"code": code, "message": message, "details": list(details)}}).encode()


class Handler(http.server.BaseHTTPRequestHandler):
    reply, seen = OK, []

    def _go(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Handler.seen.append((self.command, self.path, dict(self.headers), body))
        code, headers, out = Handler.reply
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(out)

    do_GET = do_POST = _go

    def log_message(self, *_):
        pass


RealConn = gemini._Conn


Base_go = Handler._go


class PlainConn(http.client.HTTPConnection):
    """Same debug lock as the real class, without TLS."""
    debuglevel = gemini._Conn.debuglevel
    set_debuglevel = gemini._Conn.set_debuglevel


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        Handler.reply, Handler.seen = OK, []
        for target, name, value in [
            (gemini, "ENV_PATH", os.path.join(d.name, "env")),
            (gemini, "STATE_PATH", os.path.join(d.name, "state")),
            (gemini, "HOST", f"127.0.0.1:{srv.server_port}"),
            (gemini, "_Conn", PlainConn),
            (gemini, "_secrets", set()),
            (snipper, "PRETTY", False),
            (snipper, "run_ocr", lambda _: self.ocr),
            (snipper, "to_jpeg", lambda _: b"jpeg"),
            (snipper, "stream_local", lambda *_: iter([("text", "LOCAL")])),
        ]:
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        cfg = mock.patch.dict(snipper.CONFIG, runs_dir=os.path.join(d.name, "runs"))
        cfg.start()
        self.addCleanup(cfg.stop)
        self.ocr = "Question 1"
        self.png = os.path.join(d.name, "shot.png")
        with open(self.png, "wb") as f:
            f.write(b"png")
        self.env(f"GEMINI_API_KEY={KEY}")

    def env(self, text):
        with open(gemini.ENV_PATH, "w") as f:
            f.write(text)
        self.mtime = getattr(self, "mtime", 1000) + 10
        os.utime(gemini.ENV_PATH, (self.mtime, self.mtime))

    def run_app(self, *flags, session="s1"):
        out, err = io.StringIO(), io.StringIO()
        argv = ["snipper.py", self.png, *flags] + ([f"--session={session}"] if session else [])
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            snipper.main()
        self.output = out.getvalue() + err.getvalue()
        answer, backend, done = "", None, ""
        for line in out.getvalue().splitlines():
            m = json.loads(line)
            if m["t"] == "delta":
                answer += m["v"]
            elif m["t"] == "reset":
                answer = ""
            elif m["t"] == "backend":
                backend = m["v"]
            elif m["t"] == "done":
                done = m["v"]
        return backend, answer, done

    def saved(self):
        """Everything the app wrote to disk, except the settings file."""
        data = b""
        for root, _, files in os.walk(self.dir):
            for f in files:
                if os.path.join(root, f) != gemini.ENV_PATH:
                    with open(os.path.join(root, f), "rb") as fh:
                        data += fh.read()
        return data


class Routing(Base):
    def test_gemini_answers(self):
        self.assertEqual(self.run_app()[:2], ("gemini", "Answer: B"))
        method, path, headers, body = Handler.seen[0]
        self.assertEqual((method, path), ("POST", "/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse"))
        self.assertEqual({k.lower(): v for k, v in headers.items()}["x-goog-api-key"], KEY)
        self.assertNotIn(KEY, path + body.decode())

    def test_stays_local(self):
        for env, flags in [("", []), ("GEMINI_API_KEY=", []), (f"GEMINI_API_KEY={KEY}\nFORCE_LOCAL=1", []),
                           (f"GEMINI_API_KEY={KEY}", ["--local"])]:
            self.env(env)
            self.assertEqual(self.run_app(*flags)[1], "LOCAL", env)
        self.assertEqual(Handler.seen, [])

    def test_env_formats(self):
        self.env(f"export GEMINI_API_KEY=\"{KEY}\"\nGEMINI_MODEL=models/gemini-x # note\nFORCE_LOCAL=0 # off\n")
        self.assertEqual(self.run_app()[0], "gemini")
        self.assertIn("/models/gemini-x:", Handler.seen[0][1])

    def test_mid_answer_failure_starts_over(self):
        Handler.reply = (200, {}, sse(part("Half an ans")))  # no finishReason
        backend, answer, done = self.run_app()
        self.assertEqual((backend, answer), ("local", "LOCAL"))
        self.assertIn("cut off", done)

    def test_empty_and_blocked(self):
        for reply in [sse({"promptFeedback": {"blockReason": "SAFETY"}}), sse({"candidates": [{"finishReason": "SAFETY"}]}),
                      b"data: {broken\n\n"]:
            Handler.reply = (200, {}, reply)
            self.assertEqual(self.run_app()[1], "LOCAL")

    def test_recitation_retries_gemini_once(self):
        replies = iter([(200, {}, sse(part("Answer: copied te"), {"candidates": [{"finishReason": "RECITATION"}]})), OK])
        with mock.patch.object(Handler, "do_POST", lambda h: (setattr(Handler, "reply", next(replies)), Base_go(h))):
            backend, answer, done = self.run_app()
        self.assertEqual((backend, answer), ("gemini", "Answer: B"))
        self.assertIn("shortened", done)
        self.assertIn("own words", json.loads(Handler.seen[1][3])["contents"][0]["parts"][0]["text"])

    def test_recitation_twice_goes_local(self):
        Handler.reply = (200, {}, sse({"candidates": [{"finishReason": "RECITATION"}]}))
        self.assertEqual(self.run_app()[1], "LOCAL")
        self.assertEqual(len(Handler.seen), 2)
        self.assertEqual(gemini._load_state(), {})  # no cooldown for this

    def test_offline_and_hanging_dns(self):
        with mock.patch.object(PlainConn, "connect", side_effect=socket.gaierror()):
            self.assertIn("no internet", self.run_app()[2])
        with mock.patch.object(PlainConn, "connect", lambda _: time.sleep(10)), \
                mock.patch.object(gemini, "CONNECT_TIMEOUT", 0.3):
            t = time.time()
            self.assertIn("timed out", self.run_app()[2])
            self.assertLess(time.time() - t, 2)
        self.assertEqual(self.run_app()[0], "gemini")  # no cooldown for network trouble


class Cooldowns(Base):
    def cooldown(self, reply):
        Handler.reply = reply
        self.assertEqual(self.run_app()[1], "LOCAL")
        n = len(Handler.seen)
        Handler.reply = OK
        self.run_app()
        skipped = len(Handler.seen) == n
        state = gemini._load_state()
        return skipped, round(state.get("until", 0) - time.time()), state.get("kind")

    def test_rate_limit_uses_server_delay(self):
        skipped, wait, kind = self.cooldown(error(429, headers={"Retry-After": "20"}))
        self.assertEqual((skipped, kind), (True, "rate"))
        self.assertAlmostEqual(wait, 20, delta=2)

    def test_rate_limit_retry_info_and_default(self):
        self.assertAlmostEqual(self.cooldown(error(429, details=[{"retryDelay": "33s"}]))[1], 33, delta=2)
        os.remove(gemini.STATE_PATH)
        self.assertAlmostEqual(self.cooldown(error(429, "check your plan and billing details"))[1], 60, delta=2)

    def test_rate_limit_expires(self):
        self.cooldown(error(429, headers={"Retry-After": "20"}))
        with mock.patch.object(gemini.time, "time", return_value=time.time() + 25):
            self.assertIsNone(gemini.blocked_reason(gemini.Settings(), "s1"))

    def test_quota_is_longer(self):
        for reply in [error(402), error(429, "Your prepay credits are depleted"),
                      error(429, details=[{"violations": [{"quotaId": "RequestsPerDayPerProject"}]}, {"retryDelay": "9s"}]),
                      (429, {}, b'{"error": {"code": "quota_exceeded", "message": ""}}')]:
            with contextlib.suppress(FileNotFoundError):
                os.remove(gemini.STATE_PATH)
            skipped, wait, kind = self.cooldown(reply)
            self.assertEqual((skipped, kind), (True, "quota"))
            self.assertAlmostEqual(wait, 3600, delta=2)

    def test_bad_key_off_until_restart_or_edit(self):
        self.assertEqual(self.cooldown(error(400, "API key not valid"))[::2], (True, "key"))
        self.assertEqual(self.run_app(session="s2")[0], "gemini")       # restarted
        self.assertEqual(self.cooldown(error(401))[::2], (True, "key"))
        self.env(f"GEMINI_API_KEY={KEY}")                                # edited
        self.assertEqual(self.run_app()[0], "gemini")

    def test_server_errors_retry_next_time(self):
        self.assertFalse(self.cooldown(error(503))[0])


class StartupCheck(Base):
    def check(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["snipper.py", "--check", "--session=s1"]), contextlib.redirect_stdout(out):
            snipper.main()
        self.assertNotIn(KEY, out.getvalue())
        return json.loads(out.getvalue())

    def test_check(self):
        Handler.reply = (200, {}, b'{"supportedGenerationMethods": ["generateContent"]}')
        self.assertEqual(self.check()["t"], "done")
        self.assertEqual(Handler.seen[0][:2], ("GET", "/v1beta/models/gemini-3.8-flash"))
        Handler.reply = (200, {}, b'{"supportedGenerationMethods": ["embedContent"]}')
        self.assertEqual(self.check()["t"], "error")
        Handler.reply = error(404)
        self.assertIn("GEMINI_MODEL", self.check()["v"])
        Handler.reply = OK
        self.assertEqual(self.run_app()[0], "local")  # a missing model isn't tried again


class KeySafety(Base):
    def test_debug_logging_cannot_print_headers(self):
        with mock.patch.object(http.client.HTTPConnection, "debuglevel", 1):  # debugging switched on globally
            conn = RealConn("x")
            conn.set_debuglevel(5)
            conn.debuglevel = 5
            self.assertEqual(conn.debuglevel, 0)
            self.assertEqual(self.run_app()[0], "gemini")
        self.assertNotIn(KEY, self.output)
        self.assertNotIn("x-goog-api-key", self.output)

    def test_echoed_key_is_hidden(self):
        for reply in [error(400, f"API key not valid: {KEY}"), (200, {}, sse(part(f"it is {KEY}", "STOP")))]:
            Handler.reply = reply
            self.run_app(session=None)
            self.assertNotIn(KEY, self.output)
            self.assertNotIn(KEY.encode(), self.saved())

    def test_malformed_key_not_quoted_in_error(self):
        self.env(f"GEMINI_API_KEY={KEY}\x01bad")
        self.assertEqual(self.run_app()[0], "local")
        self.assertNotIn(KEY, self.output)
        self.assertNotIn(KEY.encode(), self.saved())

    def test_key_on_screen_stays_local_and_unsaved(self):
        self.ocr = f"GEMINI_API_KEY={KEY}"
        self.assertEqual(self.run_app()[0], "local")
        self.assertEqual(Handler.seen, [])
        self.assertNotIn(KEY.encode(), self.saved())
        run = os.path.join(self.dir, "runs", os.listdir(os.path.join(self.dir, "runs"))[0])
        self.assertFalse({"screenshot.png", "sent.jpg"} & set(os.listdir(run)))


if __name__ == "__main__":
    unittest.main()

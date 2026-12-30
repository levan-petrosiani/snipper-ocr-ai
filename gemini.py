"""Gemini backend for Snipper: settings, streaming client, and cooldowns. Stdlib only.

Key safety: the key is read from .env here and nowhere else in the app. It travels only in the
x-goog-api-key header, is never put in os.environ, a URL or argv, and redact() removes it from any text
that leaves the process.
"""
import datetime
import email.utils
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
STATE_PATH = os.path.join(HERE, ".snipper-state.json")
HOST = "generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-3.8-flash"

CONNECT_TIMEOUT = 3          # seconds for DNS + TCP + TLS together
READ_TIMEOUT = 25            # max silence while waiting for data
READ_TIMEOUT_THINK = 90
MAX_TOKENS = 8192            # includes thinking tokens
MAX_TOKENS_THINK = 32768
RATE_LIMIT_COOLDOWN = 60     # when Google gives no retry delay
QUOTA_COOLDOWN = 3600        # daily quota or credits used up
MAX_COOLDOWN = 24 * 3600

KEY_SHAPES = re.compile(r"AIza[0-9A-Za-z_\-]{35}|\bAQ\.[0-9A-Za-z_\-]{20,}")
_secrets = set()


def redact(text):
    """Remove the API key (and anything shaped like a Google key) from text."""
    for s in _secrets:
        text = text.replace(s, "[API KEY HIDDEN]")
    return KEY_SHAPES.sub("[API KEY HIDDEN]", text)


class GeminiError(Exception):
    """kind: network | server | rate | quota | key | model | request | blocked | recitation"""

    def __init__(self, kind, message, retry_after=None):
        super().__init__(redact(message))
        self.kind, self.retry_after = kind, retry_after


# ----------------------------------------------------------------------------- settings (.env)
class Settings:
    def __init__(self):
        env = {}
        try:
            with open(ENV_PATH, encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"\s*(?:export\s+)?([A-Z_]+)\s*=\s*(.*?)\s*$", line)
                    if m:
                        v = m.group(2)
                        quoted = re.match(r"([\"'])(.*?)\1", v)
                        env[m.group(1)] = quoted.group(2) if quoted else re.split(r"\s+#|^#", v)[0].strip()
            self.env_mtime = os.path.getmtime(ENV_PATH)
        except (OSError, UnicodeDecodeError):
            self.env_mtime = 0
        self._key = env.get("GEMINI_API_KEY", "")
        if len(self._key) >= 8:
            _secrets.add(self._key)
        self.has_key = bool(self._key)
        self.model = re.sub(r"^models/", "", env.get("GEMINI_MODEL", "")) or DEFAULT_MODEL
        self.force_local = env.get("FORCE_LOCAL", "").lower() in ("1", "true", "yes", "on")

    def headers(self):
        # A malformed value would make http.client raise an error that quotes the header, so check first.
        if not re.fullmatch(r"[A-Za-z0-9._\-]+", self._key):
            raise GeminiError("key", "GEMINI_API_KEY contains invalid characters")
        return {"x-goog-api-key": self._key, "Content-Type": "application/json"}

    def model_path(self):
        if not re.fullmatch(r"[A-Za-z0-9._\-]+", self.model):
            raise GeminiError("model", "GEMINI_MODEL is not a valid model name")
        return f"/v1beta/models/{self.model}"


# ----------------------------------------------------------------------------- cooldowns
# snipper.py is a new process on every shortcut press, so cooldowns live in a small file (never the key).
# "session" is created when Hammerspoon loads Snipper: a bad key or model stays off until that changes.
def _load_state():
    try:
        with open(STATE_PATH) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state):
    try:
        tmp = f"{STATE_PATH}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


def clear_block(kinds=("rate", "quota", "key", "model")):
    if _load_state().get("kind") in kinds:
        _save_state({})


def blocked_reason(settings, session):
    """Why Gemini must be skipped right now, or None."""
    s = _load_state()
    if not s or s.get("env_mtime") != settings.env_mtime:  # .env was edited: try again
        return None
    if s.get("kind") in ("key", "model"):
        return s["reason"] if session and s.get("session") == session else None
    left = s.get("until", 0) - time.time()
    if left <= 0:
        return None
    wait = f"{left / 60:.0f} min" if left >= 90 else f"{left:.0f} s"
    return f"{s['reason']}, retry in {wait}"


def record_failure(settings, session, err):
    state = {"kind": err.kind, "reason": str(err), "session": session, "env_mtime": settings.env_mtime}
    if err.kind == "rate":
        wait = err.retry_after if err.retry_after is not None else RATE_LIMIT_COOLDOWN
    elif err.kind == "quota":
        wait = max(QUOTA_COOLDOWN, err.retry_after or 0)
    elif err.kind in ("key", "model"):
        wait = 0
    else:  # network, server, request, blocked: try again on the next press
        return
    state["until"] = time.time() + min(max(wait, 0), MAX_COOLDOWN)
    _save_state(state)


# ----------------------------------------------------------------------------- HTTP
class _Conn(http.client.HTTPSConnection):
    """HTTPS connection whose debug output can't be enabled: http.client's would print the headers."""

    @property
    def debuglevel(self):
        return 0

    @debuglevel.setter
    def debuglevel(self, _):
        pass

    def set_debuglevel(self, _):
        pass


def _connect():
    """Connect within CONNECT_TIMEOUT. A thread is needed because DNS lookups ignore socket timeouts."""
    result = {}

    def work():
        try:
            conn = _Conn(HOST, timeout=CONNECT_TIMEOUT)
            conn.connect()
            result["conn"] = conn
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(CONNECT_TIMEOUT)
    if "conn" in result:
        return result["conn"]
    e = result.get("error")
    if isinstance(e, socket.gaierror):
        raise GeminiError("network", "no internet connection")
    if isinstance(e, ssl.SSLError):
        raise GeminiError("network", "secure connection to Gemini failed")
    if e is None or isinstance(e, TimeoutError):
        raise GeminiError("network", "connecting to Gemini timed out")
    raise GeminiError("network", f"can't connect to Gemini ({type(e).__name__})")


def _retry_after(header, details):
    for d in details:
        m = re.fullmatch(r"([\d.]+)s", str(d.get("retryDelay", "")))
        if m:
            return float(m.group(1))
    if header:
        try:
            return float(header)
        except ValueError:
            pass
        try:
            when = email.utils.parsedate_to_datetime(header)
            return max(0.0, (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            pass
    return None


def classify(status, body, retry_header=None):
    """Turn an HTTP error into a GeminiError. Handles both body formats in Google's docs."""
    try:
        err = json.loads(body)
        err = (err[0] if isinstance(err, list) else err).get("error") or {}
        details = [d for d in err.get("details") or [] if isinstance(d, dict)]
    except (ValueError, AttributeError, IndexError):
        err, details = {}, []
    code = f"{err.get('code', '')} {err.get('status', '')}".lower()
    msg = str(err.get("message", "")).lower()
    reasons = " ".join(str(d.get("reason", "")) for d in details)
    quota_ids = " ".join(str(v.get("quotaId", "")) for d in details for v in d.get("violations") or []
                         if isinstance(v, dict))
    retry = _retry_after(retry_header, details)
    no_credit = re.search(r"prepay|credits? (?:are |is |balance )?(?:depleted|exhausted)|depleted", msg)

    if status == 402 or no_credit:
        return GeminiError("quota", "Gemini credits used up", retry)
    if status == 429:
        if "quota_exceeded" in code or "PerDay" in quota_ids or "daily quota" in msg:
            return GeminiError("quota", "Gemini daily quota used up", retry)
        return GeminiError("rate", "Gemini rate limit reached", retry)
    if status == 401 or "API_KEY_INVALID" in reasons or (status in (400, 403) and "api key" in msg):
        return GeminiError("key", "Gemini rejected the API key")
    if status == 403 or (status == 400 and "billing" in msg):
        return GeminiError("key", "Gemini denied access (check the key and billing)")
    if status == 404:
        return GeminiError("model", "Gemini model not found (check GEMINI_MODEL)")
    if status >= 500 or status == 408:
        return GeminiError("server", f"Gemini is unavailable ({status})")
    return GeminiError("request", f"Gemini refused the request ({status})")


def _request(settings, method, path, body=None, read_timeout=READ_TIMEOUT):
    headers = settings.headers()
    conn = _connect()
    try:
        conn.sock.settimeout(read_timeout)
        conn.request(method, path, body, headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise classify(resp.status, resp.read(65536), resp.getheader("Retry-After"))
        return conn, resp
    except GeminiError:
        conn.close()
        raise
    except (OSError, http.client.HTTPException) as e:
        conn.close()
        raise _dropped(e) from None


def _dropped(e):
    if isinstance(e, TimeoutError):
        return GeminiError("network", "Gemini took too long to respond")
    return GeminiError("network", "connection to Gemini dropped")


# ----------------------------------------------------------------------------- API calls
def check_model(settings):
    """Raise GeminiError unless the key works and the configured model can answer."""
    conn, resp = _request(settings, "GET", settings.model_path(), read_timeout=10)
    try:
        info = json.loads(resp.read())
    except ValueError:
        raise GeminiError("server", "unexpected reply from Gemini") from None
    except (OSError, http.client.HTTPException) as e:
        raise _dropped(e) from None
    finally:
        conn.close()
    if "generateContent" not in info.get("supportedGenerationMethods", []):
        raise GeminiError("model", f"{settings.model} can't answer questions (check GEMINI_MODEL)")


def stream(settings, system, text, jpeg_b64, think):
    """Yield ("text" | "thought", chunk). Raises GeminiError, possibly after some chunks."""
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [
            {"text": text}, {"inlineData": {"mimeType": "image/jpeg", "data": jpeg_b64}}]}],
        "generationConfig": {
            "maxOutputTokens": MAX_TOKENS_THINK if think else MAX_TOKENS,
            "thinkingConfig": {"thinkingLevel": "HIGH" if think else "LOW", "includeThoughts": think},
        },
    }).encode()
    conn, resp = _request(settings, "POST", settings.model_path() + ":streamGenerateContent?alt=sse", body,
                          READ_TIMEOUT_THINK if think else READ_TIMEOUT)
    finish, got_text = None, False
    try:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            chunk = json.loads(line[5:])
            if "error" in chunk:
                status = chunk["error"].get("code")
                raise classify(status if isinstance(status, int) else 500, json.dumps(chunk))
            if (chunk.get("promptFeedback") or {}).get("blockReason"):
                raise GeminiError("blocked", "Gemini declined this screen")
            for cand in chunk.get("candidates", []):
                for part in (cand.get("content") or {}).get("parts", []):
                    if part.get("text"):
                        got_text = got_text or not part.get("thought")
                        yield ("thought" if part.get("thought") else "text"), part["text"]
                finish = cand.get("finishReason") or finish
    except (OSError, http.client.HTTPException) as e:
        raise _dropped(e) from None
    except ValueError:
        raise GeminiError("server", "unexpected reply from Gemini") from None
    finally:
        conn.close()
    if finish is None:
        raise GeminiError("network", "Gemini's answer was cut off")
    if finish == "RECITATION":
        raise GeminiError("recitation", "Gemini stopped a reply that copied published text")
    if finish == "MAX_TOKENS" and got_text:
        yield "text", "\n\n*(answer cut off: too long)*"
    elif finish != "STOP" or not got_text:
        raise GeminiError("blocked", "Gemini gave no answer")

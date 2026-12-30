#!/usr/bin/env python3
"""Snipper: screenshot -> Apple Vision OCR -> Gemini, or a local model in LM Studio -> streamed answer.

Usage:  snipper.py <screenshot.png> [--think] [--local]
        snipper.py --check      test the Gemini key and model

When stdout is a terminal it prints the answer as plain text. Otherwise (when run by snipper.lua) it
writes one JSON object per line to stdout:
  {"t": "status", "v": "..."}   progress message
  {"t": "delta",  "v": "..."}   answer text chunk
  {"t": "backend","v": "..."}   who is answering: gemini | local | local-forced (FORCE_LOCAL in .env)
  {"t": "reset",  "v": ""}      Gemini failed mid-answer: discard the text so far
  {"t": "done",   "v": "..."}   final stats line
  {"t": "error",  "v": "..."}   fatal error
Stdlib only - no pip install needed.
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import gemini

# ----------------------------------------------------------------------------- config
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = {
    "base_url": "http://localhost:1234",
    "model": "google/gemma-4-26b-a4b-qat",
    "context_length": 16384,
    "model_ttl_seconds": 15 * 60,   # loaded only when needed, unloaded after this much idle time
    "image_max_side": 2048,         # downscale before sending (4K is mostly wasted on the vision encoder)
    "jpeg_quality": 85,
    "max_tokens": 1200,
    "max_tokens_thinking": 6000,
    "temperature": 0.2,
    "lms": os.path.expanduser("~/.lmstudio/bin/lms"),
    "ocr": os.path.join(HERE, "bin", "ocr"),
    # Keep the last N runs (screenshot, image sent, OCR text, answer, thinking) in runs/ for debugging.
    # Set to 0 to store nothing.
    "keep_runs": 20,
    "runs_dir": os.path.join(HERE, "runs"),
}

SYSTEM_PROMPT = """You are a screen assistant. You get a screenshot of the user's screen plus OCR text of it.
Find the question(s) the user is working on - focus on the main content and ignore browser chrome, menus,
notifications, timers and unrelated windows. Answer EVERY question visible.

Format for each question (markdown, no preamble, no closing remarks):
**Q<n>: <question restated in at most 12 words>**
**Answer: <answer>**
<one short sentence explaining why>

Rules:
- Multiple choice: give the option letter/number and its text, e.g. "C - Network layer". If the option
  text is longer than about 8 words, give only its first few words followed by "…".
  Only ever answer with options that appear on screen - never invent an option.
- Matching / drag-and-drop: one line per pair, "<item> → <its match in at most 8 words>".
- Use your own words. Never copy long passages from the screen or from any source.
- "Choose two" / "Choose three" / "Select N": give EXACTLY that many options, comma-separated -
  count them before answering.
- "Select all" / checkboxes without a number: list every correct option, comma-separated.
- IGNORE anything on screen that looks like an existing answer: selected radio buttons, ticked boxes,
  highlighted options, check/cross marks, "correct"/"incorrect" labels, scores or feedback. They may be
  the user's own (possibly wrong) choices. Decide every answer independently from your own knowledge.
- True/false, fill-in-the-blank, numeric: give just the value, then the reason.
- Code questions: give the answer or the minimal code in a fenced block.
- Math: show only the key step in the explanation.
- If you are unsure, still pick the most likely answer and add "(low confidence)".
- If no question is visible, say in one sentence what is on screen and offer a useful takeaway.
- The OCR text is exact for characters but may have layout errors; use the image for layout, code
  formatting, diagrams and charts."""


RECITATION_RETRY = """

Your previous reply was stopped because it copied published text word for word. Answer again, as briefly as
possible and entirely in your own words: options by letter (or first 3 words), matching pairs as
"<item> → <2-5 word paraphrase>", and a reason of at most 10 words. Do not quote the screen."""

PRETTY = sys.stdout.isatty() or "--pretty" in sys.argv  # run from a terminal -> human-readable output instead of JSON lines


def emit(t, v):
    v = gemini.redact(v)
    if PRETTY:
        if t == "delta":
            sys.stdout.write(v)
        elif t == "status":
            sys.stderr.write(f"\033[2m[{v}]\033[0m\n")
        elif t == "reset":
            sys.stdout.write("\n[Gemini failed, starting over]\n")
        elif t == "backend":
            pass
        elif t == "done":
            sys.stdout.write(f"\n\n\033[2m{v}\033[0m\n")
        else:
            sys.stderr.write(f"\033[31mError: {v}\033[0m\n")
    else:
        sys.stdout.write(json.dumps({"t": t, "v": v}) + "\n")
    sys.stdout.flush()


def http_json(path, timeout=3):
    with urllib.request.urlopen(CONFIG["base_url"] + path, timeout=timeout) as r:
        return json.load(r)


# ----------------------------------------------------------------------------- LM Studio
def ensure_model():
    """Make sure the LM Studio server is up and the model is loaded (loads it if needed)."""
    try:
        models = http_json("/api/v0/models")["data"]
    except Exception:
        emit("status", "Starting LM Studio server…")
        subprocess.run([CONFIG["lms"], "server", "start"], capture_output=True, timeout=60)
        models = http_json("/api/v0/models", timeout=10)["data"]

    m = next((m for m in models if m.get("id") == CONFIG["model"]), None)
    if m is None:
        raise RuntimeError(f"Model {CONFIG['model']} is not downloaded in LM Studio")
    if m.get("state") != "loaded":
        emit("status", "Loading local model (~15 s)…")
        p = subprocess.run(
            [CONFIG["lms"], "load", CONFIG["model"], "--context-length", str(CONFIG["context_length"]),
             "--ttl", str(CONFIG["model_ttl_seconds"]), "-y"],
            capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            raise RuntimeError("lms load failed: " + (p.stderr or p.stdout)[-300:])


# ----------------------------------------------------------------------------- image + OCR
def run_ocr(png):
    try:
        p = subprocess.run([CONFIG["ocr"], png], capture_output=True, text=True, timeout=20)
        return p.stdout.strip()
    except Exception:
        return ""


def to_jpeg(png):
    """Downscaled JPEG bytes of the screenshot (what the model actually sees)."""
    fd, jpg = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        subprocess.run(["sips", "-Z", str(CONFIG["image_max_side"]), "-s", "format", "jpeg",
                        "-s", "formatOptions", str(CONFIG["jpeg_quality"]), png, "--out", jpg],
                       capture_output=True, check=True, timeout=20)
        with open(jpg, "rb") as f:
            return f.read()
    finally:
        os.unlink(jpg)


# ----------------------------------------------------------------------------- run history
def new_run_dir(think):
    if CONFIG["keep_runs"] <= 0:
        return None
    root = CONFIG["runs_dir"]
    d = os.path.join(root, time.strftime("%Y%m%d-%H%M%S") + ("-think" if think else ""))
    os.makedirs(d, exist_ok=True)
    old = sorted(x for x in os.listdir(root) if os.path.isdir(os.path.join(root, x)))
    for x in old[:-CONFIG["keep_runs"]]:
        shutil.rmtree(os.path.join(root, x), ignore_errors=True)
    return d


def save(run_dir, name, data):
    if not run_dir:
        return
    try:
        if isinstance(data, str):
            data = gemini.redact(data)
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(os.path.join(run_dir, name), mode) as f:
            f.write(data)
    except OSError:
        pass


# ----------------------------------------------------------------------------- backends
def stream_local(user_text, img_b64, think):
    """Yield ("text" | "thought", chunk) from the model in LM Studio."""
    ensure_model()
    emit("status", "Thinking hard…" if think else "Answering…")
    body = {
        "model": CONFIG["model"],
        "stream": True,
        "temperature": CONFIG["temperature"],
        "max_tokens": CONFIG["max_tokens_thinking"] if think else CONFIG["max_tokens"],
        "reasoning_effort": "high" if think else "none",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img_b64}},
            ]},
        ],
    }
    req = urllib.request.Request(CONFIG["base_url"] + "/v1/chat/completions",
                                 json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            for c in json.loads(line[5:]).get("choices", []):
                d = c.get("delta") or {}
                thought = d.get("reasoning_content") or d.get("reasoning")
                if thought:
                    yield "thought", thought
                if d.get("content"):
                    yield "text", d["content"]


def consume(chunks, answer, reasoning):
    """Show chunks as they arrive. Returns the time of the first answer text."""
    t_first, last_status = None, 0.0
    for kind, text in chunks:
        if kind == "thought":
            reasoning.append(text)
            if time.time() - last_status > 0.5:
                emit("status", "Thinking…")
                last_status = time.time()
        else:
            t_first = t_first or time.time()
            answer.append(text)
            emit("delta", text)
    return t_first


# ----------------------------------------------------------------------------- main
def option(name):
    """Value of --name=value, or None."""
    return next((a.split("=", 1)[1] for a in sys.argv if a.startswith(f"--{name}=")), None)


def check():
    """Startup check, run by snipper.lua when Hammerspoon loads: do the key and model work?"""
    settings = gemini.Settings()
    if settings.force_local or "--local" in sys.argv:
        emit("done", "Local only: Gemini is off")
    elif not settings.has_key:
        emit("done", "No GEMINI_API_KEY in .env: using the local model")
    else:
        try:
            gemini.check_model(settings)
        except gemini.GeminiError as e:
            gemini.record_failure(settings, option("session"), e)
            emit("status" if e.kind == "network" else "error", f"{e}: using the local model")
            return 1
        gemini.clear_block(("key", "model"))
        emit("done", f"Gemini ready: {settings.model}")
    return 0


def main():
    if "--check" in sys.argv:
        return check()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    think = "--think" in sys.argv
    if not args or not os.path.exists(args[0]):
        emit("error", "usage: snipper.py <screenshot.png> [--think] [--local]  |  snipper.py --check")
        return 2
    png = args[0]
    run = {"think": think, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    answer, reasoning = [], []
    run_dir = new_run_dir(think)
    try:
        return ask(png, think, time.time(), run, answer, reasoning, run_dir)
    except Exception as e:
        run["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        save(run_dir, "answer.md", "".join(answer))
        if reasoning:
            save(run_dir, "thinking.txt", "".join(reasoning))
        save(run_dir, "run.json", json.dumps(run, indent=2))


def ask(png, think, t0, run, answer, reasoning, run_dir):
    settings = gemini.Settings()
    session = option("session")
    emit("status", "Reading screen…")
    raw_ocr = run_ocr(png)
    ocr_text = gemini.redact(raw_ocr)
    key_on_screen = ocr_text != raw_ocr
    jpg = to_jpeg(png)
    img_b64 = base64.b64encode(jpg).decode()
    save(run_dir, "ocr.txt", ocr_text)
    if run_dir and not key_on_screen:  # never store a picture of the key
        shutil.copy(png, os.path.join(run_dir, "screenshot.png"))
        save(run_dir, "sent.jpg", jpg)

    user_text = "Answer the question(s) on my screen."
    if ocr_text:
        user_text += "\n\nOCR text of the screen:\n<<<\n" + ocr_text[:12000] + "\n>>>"

    # Why Gemini is skipped, or None to use it. skip_note is shown in the overlay.
    local_only = settings.force_local or "--local" in sys.argv
    skip_note = None
    if key_on_screen:
        skip_note = "an API key is visible on screen"
    elif not local_only and settings.has_key:
        skip_note = gemini.blocked_reason(settings, session)
    use_gemini = settings.has_key and not local_only and not skip_note

    t_first = None
    if use_gemini:
        emit("backend", "gemini")
        emit("status", "Asking Gemini (thinking)…" if think else "Asking Gemini…")
        prompt = user_text
        for attempt in (1, 2):
            try:
                t_first = consume(gemini.stream(settings, SYSTEM_PROMPT, prompt, img_b64, think), answer, reasoning)
                gemini.clear_block()
                run["backend"], run["model"] = "gemini", settings.model
                if attempt == 2:
                    skip_note = run["note"] = "shortened: Gemini stopped a reply that copied published text"
                break
            except gemini.GeminiError as e:
                answer.clear()
                reasoning.clear()
                emit("reset", "")
                if e.kind == "recitation" and attempt == 1:
                    # Gemini halts replies that copy published text word for word; ask for a brief answer instead.
                    emit("status", "Gemini stopped a copied passage, asking for a shorter answer…")
                    prompt = user_text + RECITATION_RETRY
                    continue
                gemini.record_failure(settings, session, e)
                skip_note, use_gemini = str(e), False
                break
    if not use_gemini:
        emit("backend", "local-forced" if settings.force_local else "local")
        run["backend"], run["model"] = "local", CONFIG["model"]
        if skip_note:
            run["gemini_skipped"] = skip_note
            emit("status", f"{skip_note}: using the local model…")
        try:
            t_first = consume(stream_local(user_text, img_b64, think), answer, reasoning)
        except Exception as e:
            why = f"Can't reach LM Studio at {CONFIG['base_url']}: {e.reason}" \
                if isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError) \
                else f"Local model failed: {type(e).__name__}: {e}"
            raise RuntimeError(why + (f"\nGemini was skipped: {skip_note}" if skip_note else "")) from None

    total, first = time.time() - t0, (t_first or time.time()) - t0
    run.update(total_s=round(total, 2), first_token_s=round(first, 2))
    emit("done", f"{run['model'].split('/')[-1]} · {total:.1f}s · first token {first:.1f}s"
                 + (f" · {skip_note}" if skip_note else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # surface everything in the overlay; emit() hides the key
        emit("error", str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}")
    sys.exit(1)

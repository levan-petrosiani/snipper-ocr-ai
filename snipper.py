#!/usr/bin/env python3
"""Snipper: screenshot -> Apple Vision OCR -> local vision LLM (LM Studio) -> streamed answer.

Usage:  snipper.py <screenshot.png> [--think]

When stdout is a terminal it prints the answer as plain text. Otherwise (when run by snipper.lua) it
writes one JSON object per line to stdout:
  {"t": "status", "v": "..."}   progress message
  {"t": "delta",  "v": "..."}   answer text chunk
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

# ----------------------------------------------------------------------------- config
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = {
    "base_url": "http://localhost:1234",
    "model": "google/gemma-4-26b-a4b-qat",
    "context_length": 16384,
    "model_ttl_seconds": 3 * 3600,  # LM Studio unloads the model after this much idle time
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
- Multiple choice: give the option letter/number AND its text exactly as shown, e.g. "C - Network layer".
  Only ever answer with options that literally appear on screen - never invent or rephrase an option.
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


PRETTY = sys.stdout.isatty() or "--pretty" in sys.argv  # run from a terminal -> human-readable output instead of JSON lines


def emit(t, v):
    if PRETTY:
        if t == "delta":
            sys.stdout.write(v)
        elif t == "status":
            sys.stderr.write(f"\033[2m[{v}]\033[0m\n")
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
        emit("status", "Loading model (first run, ~15 s)…")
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
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(os.path.join(run_dir, name), mode) as f:
            f.write(data)
    except OSError:
        pass


# ----------------------------------------------------------------------------- main
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    think = "--think" in sys.argv
    if not args or not os.path.exists(args[0]):
        emit("error", "usage: snipper.py <screenshot.png> [--think]")
        return 2
    png = args[0]
    t0 = time.time()
    run = {"model": CONFIG["model"], "think": think, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    answer, reasoning = [], []
    run_dir = new_run_dir(think)
    try:
        if run_dir:
            shutil.copy(png, os.path.join(run_dir, "screenshot.png"))
        return ask(png, think, t0, run, answer, reasoning, run_dir)
    except Exception as e:
        run["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        save(run_dir, "answer.md", "".join(answer))
        if reasoning:
            save(run_dir, "thinking.txt", "".join(reasoning))
        save(run_dir, "run.json", json.dumps(run, indent=2))


def ask(png, think, t0, run, answer, reasoning, run_dir):
    emit("status", "Reading screen…")
    ocr_text = run_ocr(png)
    jpg = to_jpeg(png)
    img_b64 = base64.b64encode(jpg).decode()
    save(run_dir, "ocr.txt", ocr_text)
    save(run_dir, "sent.jpg", jpg)

    ensure_model()

    user_text = "Answer the question(s) on my screen."
    if ocr_text:
        user_text += "\n\nOCR text of the screen:\n<<<\n" + ocr_text[:12000] + "\n>>>"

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
    emit("status", "Thinking hard…" if think else "Answering…")

    req = urllib.request.Request(CONFIG["base_url"] + "/v1/chat/completions",
                                 json.dumps(body).encode(), {"Content-Type": "application/json"})
    t_first, n_reason, n_chunks, last_status = None, 0, 0, 0.0
    with urllib.request.urlopen(req, timeout=600) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            for c in json.loads(line[5:]).get("choices", []):
                d = c.get("delta") or {}
                if d.get("reasoning_content") or d.get("reasoning"):
                    reasoning.append(d.get("reasoning_content") or d.get("reasoning"))
                    n_reason += 1
                    if time.time() - last_status > 0.5:
                        emit("status", f"Thinking… ({n_reason} tokens)")
                        last_status = time.time()
                if d.get("content"):
                    t_first = t_first or time.time()
                    n_chunks += 1
                    answer.append(d["content"])
                    emit("delta", d["content"])

    total = time.time() - t0
    run.update(total_s=round(total, 2), first_token_s=round((t_first or time.time()) - t0, 2),
               thinking_tokens=n_reason)
    emit("done", f"{total:.1f}s · first token {((t_first or time.time()) - t0):.1f}s"
                 + (f" · {n_reason} thinking tokens" if think else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as e:
        emit("error", f"Can't reach LM Studio at {CONFIG['base_url']}: {e.reason}")
    except Exception as e:  # surface everything in the overlay
        emit("error", f"{type(e).__name__}: {e}")
    sys.exit(1)

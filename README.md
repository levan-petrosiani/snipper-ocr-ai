# Snipper

**Double-tap right ⌘ → AI reads your screen → the answer appears in the bottom-right corner.**

Snipper takes a screenshot of the screen your mouse is on, reads the text with Apple's on-device OCR, and sends both to **Gemini**. If Gemini can't answer (no internet, no credits, rate limit, bad key), it switches to a vision model running on your Mac in **LM Studio**. The answer streams into a small overlay.

> **Privacy:** with a Gemini key set, full screenshots go to Google. See [Privacy](#privacy) for how to keep everything on your Mac.

It is tuned for **multiple-choice questions**, but also handles open questions, code, math and "what is this?" screens.

```
                                                   ┌──────────────────────────────────────────┐
                                                   │ ● Done                            esc ✕  │
                                                   │ Q4: Which OSI layer routes packets?      │
                                                   │ Answer: C. Network layer                 │
                                                   │ The Network layer handles logical        │
                                                   │ addressing and routing across networks.  │
                                                   │ 6.0s · first token 4.2s                  │
                                                   └──────────────────────────────────────────┘
                                                                         bottom-right of screen
```

---

## TL;DR: what do I need running?

| Thing | Needs to be running? | Notes |
|---|---|---|
| **Hammerspoon** | **Yes, always** | It listens for the shortcut. Turn on *Launch Hammerspoon at login* and you never have to think about it. |
| **LM Studio** | Installed, with the model downloaded | Only used when Gemini can't answer, or in local-only mode. You **don't** need to open it: the script starts the server and loads the model when needed (about 10–20 s extra), and the model unloads after 15 idle minutes. If that ever fails, open LM Studio once. |
| **Internet + Gemini key** | Optional | Without them, the local model answers. |
| Any script / terminal | **No** | After the one-time `./install.sh`, you only press the shortcut. |

---

## Install (one time)

**Requirements:** macOS on Apple Silicon (16 GB+ RAM, 24 GB recommended for the default model), [Hammerspoon](https://www.hammerspoon.org), [LM Studio](https://lmstudio.ai), and the Xcode Command Line Tools (`xcode-select --install`).

```bash
# 1. Install Hammerspoon and LM Studio if you don't have them
brew install --cask hammerspoon lm-studio

# 2. Download the vision model (~15 GB)
~/.lmstudio/bin/lms get google/gemma-4-26b-a4b-qat

# 3. Install Snipper (builds the OCR helper, hooks into Hammerspoon, runs a test)
cd snipper-ocr
./install.sh --test
```

To use Gemini, get a key from [Google AI Studio](https://aistudio.google.com/apikey), then:

```bash
cp .env.example .env     # put your key in GEMINI_API_KEY
./install.sh             # makes .env readable only by you and turns on the git key checks
```

Then, **once**, in *System Settings → Privacy & Security*:

1. **Accessibility** → enable **Hammerspoon** (needed to detect the key).
2. **Screen & System Audio Recording** → enable **Hammerspoon** (needed for screenshots).
3. In the Hammerspoon menu-bar icon → *Preferences* → tick **Launch Hammerspoon at login**.

`install.sh` is safe to run again at any time (for example after you move the folder or edit `ocr.swift`).

---

## Usage

| Action | What happens |
|---|---|
| **Double-tap right ⌘** | Fast answer. About **5 s** with Gemini, **5–8 s** with the local model once loaded. |
| **Hold ⇧ + double-tap right ⌘** | **Thinking mode** for tricky questions. About **7 s** with Gemini, **30–110 s** with the local model. |
| Double-tap again while it is working | Cancel. |
| **Esc** or **click the overlay** | Close the overlay. |
| **Click the Gemini / Local chip** in the overlay | Switch local-only mode on or off. It is remembered after restarts. If Gemini is working at that moment, the request is stopped, but the screenshot may already have been sent. |

Tips:
- It captures **the display your mouse is on**, so move the mouse to the screen with the question.
- The two taps must be quick (under 0.35 s apart, each under 0.25 s), with nothing else pressed. Normal ⌘C, ⌘V and similar shortcuts never trigger it.
- Use **⇧ thinking mode** for "select all that apply", negations ("which is NOT…") and anything with a trap, especially when the local model is answering: its fast mode fell for a trap option in testing.

---

## Gemini and the local fallback

```mermaid
flowchart TD
    A[Screenshot + OCR] --> B{"Local-only mode, no key,<br/>or an API key visible on screen?"}
    B -- yes --> L[Local model in LM Studio]
    B -- no --> C{"Gemini in cooldown?"}
    C -- yes --> L
    C -- no --> G["Gemini<br/>3 s to connect"]
    G -- answered --> O[Overlay]
    G -- "failed, even mid-answer" --> R[Clear the overlay,<br/>record the cooldown] --> L
    L --> O
```

There is no separate internet or credit check: Snipper tries Gemini and reacts to the error. The footer shows which model answered and why Gemini was skipped.

| Problem | Gemini is skipped for |
|---|---|
| Offline, timeout, server error, declined screen | This request only |
| Rate limit (429) | The delay Google asks for, or 60 s if it gives none |
| Daily quota or credits used up (402 / 429) | 1 hour, or longer if Google asks |
| Key rejected, or model not found | Until you reload Hammerspoon or edit `.env` |

Each time Hammerspoon starts, Snipper checks that the key works and `GEMINI_MODEL` exists, and shows an alert if not. Run the same check by hand with `python3 snipper.py --check`.

### How the key is protected

- `.env` is git-ignored, and `install.sh` makes it readable only by you.
- The app sends the key only in a request header, never in a URL or command line. It is removed from the overlay, errors and `runs/`.
- Python's HTTP debug output, which would print headers, can't be turned on for the Gemini connection.
- If OCR finds the key on your screen, that capture stays local and its picture isn't saved.
- Git hooks (`.githooks/`) block commits and pushes that contain a `.env` file, a Google-style key, or your exact key. `--no-verify` skips them.
- A Claude Code hook (`.claude/`) blocks Claude from opening `.env`. It matches text, so it stops ordinary access, not a deliberately disguised command.

If a key ever leaks, delete it in Google AI Studio and create a new one.

---

## How it works

### Components

```mermaid
flowchart LR
    subgraph HS["Hammerspoon (always running)<br/>snipper.lua"]
        K["Key listener<br/>double-tap right ⌘"]
        S["Screenshot<br/>screen under mouse"]
        O["Overlay<br/>web view, bottom-right"]
    end

    subgraph PY["snipper.py (started per request)"]
        E["Choose backend"]
        R["Downscale to 2048 px JPEG<br/>(sips)"]
        P["Build prompt<br/>image + OCR text"]
        ST["Stream answer"]
    end

    OCR["bin/ocr<br/>Apple Vision OCR<br/>(ocr.swift)"]

    subgraph LMS["LM Studio (localhost:1234)"]
        M["gemma-4-26b-a4b-qat<br/>vision model"]
    end

    GEM["Gemini API<br/>(gemini.py)"]

    K --> S -->|PNG in /tmp| PY
    PY --> OCR -->|text lines| P
    R --> P --> E
    E -->|default| GEM
    E -->|fallback or local-only| M
    GEM -->|streamed tokens| ST
    M -->|streamed tokens| ST -->|JSON lines on stdout| O
```

### One request, step by step

This shows the local model. With Gemini, steps after the resize go to the Gemini API instead, and LM Studio isn't touched.

```mermaid
sequenceDiagram
    autonumber
    actor U as You
    participant H as Hammerspoon<br/>(snipper.lua)
    participant P as snipper.py
    participant V as bin/ocr<br/>(Apple Vision)
    participant L as LM Studio<br/>(gemma 4 26B)

    U->>H: tap right ⌘, tap right ⌘
    H->>H: hide old overlay, wait 60 ms
    H->>H: screenshot of the screen under the mouse → /tmp/xxx.png
    H->>H: show overlay "Capturing…"
    H->>P: start python3 snipper.py /tmp/xxx.png [--think]
    P->>V: ocr /tmp/xxx.png
    V-->>P: text in reading order (~0.2 s)
    P->>P: resize to 2048 px JPEG, base64
    P->>L: GET /api/v0/models (loaded?)
    alt server down / model not loaded
        P->>L: lms server start / lms load (~10–20 s, first time only)
    end
    P->>L: POST /v1/chat/completions (stream, image + OCR + prompt)
    loop each token
        L-->>P: SSE chunk
        P-->>H: {"t":"delta","v":"…"}
        H-->>U: overlay updates live
    end
    P-->>H: {"t":"done","v":"6.0s · first token 4.2s"}
    H->>H: delete /tmp/xxx.png
    U->>H: Esc / click → overlay closes
```

### Double-tap detection

The listener watches only modifier-key changes, key presses and mouse clicks, and never blocks or changes them.

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Down1: right ⌘ pressed
    Down1 --> Tapped1: released within 0.25 s
    Down1 --> Idle: held too long / other key or modifier
    Tapped1 --> Down2: right ⌘ pressed again within 0.35 s
    Tapped1 --> Idle: timeout / other key / click
    Down2 --> Fire: released within 0.25 s
    Down2 --> Idle: held too long / other key
    Fire --> Idle: run Snipper (⇧ held → thinking mode)
```

### Why OCR **and** an image?

Vision models shrink screenshots internally, so small text on a 4K screen gets blurry. Snipper therefore sends both:

| Input | Good at | Bad at |
|---|---|---|
| **OCR text** (Apple Vision, `bin/ocr`) | Exact characters, numbers, code, small fonts | Layout, checkboxes, highlights, diagrams |
| **Image** (2048 px JPEG) | Layout, which option is selected, charts, diagrams | Tiny text after downscaling |

The prompt tells the model to trust OCR for characters and the image for layout.

### Hammerspoon ↔ Python protocol

`snipper.py` prints one JSON object per line, which `snipper.lua` reads as it streams:

| `t` | `v` | Overlay effect |
|---|---|---|
| `status` | `"Reading screen…"`, `"Asking Gemini…"`, `"Loading local model…"` | Header text |
| `backend` | `gemini`, `local` or `local-forced` | Chip in the header |
| `reset` | empty | Discards a half-finished Gemini answer |
| `delta` | a chunk of answer text | Appended and rendered as markdown |
| `done` | `"gemini-3.8-flash · 4.7s · first token 4.7s"` | Footer; status set to "Done" |
| `error` | error message | Shown in red |

When run from a terminal (or with `--pretty`), it prints plain readable text instead.

---

## Running pieces by hand

```bash
# check the Gemini key and model
python3 snipper.py --check

# run the tests (offline, fake keys)
python3 -m unittest discover -s tests

# answer a screenshot from
python3 snipper.py examples/quiz.png
python3 snipper.py examples/quiz.png --think
python3 snipper.py examples/quiz.png --local

# just the OCR
./bin/ocr examples/quiz.png

# LM Studio server / model control
~/.lmstudio/bin/lms server start
~/.lmstudio/bin/lms ps                 # what's loaded
~/.lmstudio/bin/lms unload --all       # free ~15 GB RAM
```

---

## Configuration

| What | Where | Default |
|---|---|---|
| Gemini key, model, local-only | `GEMINI_API_KEY`, `GEMINI_MODEL`, `FORCE_LOCAL` in `.env` | `gemini-3.8-flash`; `FORCE_LOCAL=1` overrides the overlay chip |
| Gemini timeouts and cooldowns | Constants at the top of `gemini.py` | 3 s to connect, 60 s rate limit, 1 h quota |
| Local model, LM Studio URL, context, idle-unload time | `CONFIG` in `snipper.py` | `google/gemma-4-26b-a4b-qat`, `localhost:1234`, 16k context, unload after 15 min idle |
| Image size / quality | `CONFIG["image_max_side"]`, `jpeg_quality` | 2048 px, 85 |
| Answer length | `max_tokens`, `max_tokens_thinking` | 1200 / 6000 |
| Answer format and rules | `SYSTEM_PROMPT` in `snipper.py` | MCQ format: **Q**, **Answer**, one-line reason. Gives exactly N options for "Choose N". Ignores answers already selected or marked on screen. |
| Run history | `CONFIG["keep_runs"]`, `runs_dir` | Keeps the last 20 runs in `runs/`. `0` stores nothing. |
| Trigger key | `CFG.keyCode` + `CFG.flag` in `snipper.lua` | `54` + `"cmd"` (right ⌘). Right ⌥ = `61` + `"alt"`, left ⌘ = `55`, left ⌥ = `58` |
| Tap timing | `CFG.tapMax`, `CFG.gapMax` | 0.25 s, 0.35 s |
| Overlay width, max height | `CFG.width`, `CFG.maxHeightFrac` | 500 px, 70% of the screen |

Changes to `snipper.py` apply on the next shortcut press. Changes to `snipper.lua` need a Hammerspoon reload (menu-bar icon → *Reload Config*).

### Choosing a local model

Snipper needs a model that accepts **images**. Some options you can download in LM Studio:

| Model | RAM | Speed | Quality | Notes |
|---|---|---|---|---|
| **google/gemma-4-26b-a4b-qat** *(default)* | ~15 GB | fast (MoE, ~4B active) | ★★★★ | Best balance on a 24 GB Mac |
| google/gemma-4-12b-qat | ~7 GB | fast | ★★★ | Use if you need RAM for other apps |
| google/gemma-4-e4b | ~6.5 GB | fastest | ★★ | Simple questions only |
| qwen/qwen3.8-27b | ~16 GB | slow (dense 27B) | ★★★ | Scored lower than gemma in testing (15/18 vs 18/18), and ran out of GPU memory on 2048 px images with 24 GB |

Text-only models (Llama 3.1, Qwen3-8B, gpt-oss, …) **will not work** because they can't see the image. Change `CONFIG["model"]` to the LM Studio model key (`lms ls`).

### Measured performance

Gemini 3.8 Flash on `examples/quiz.png` (single runs): **4.7 s** fast, **7.4 s** thinking, both questions right each time.

Local model (M4 Pro, 24 GB, 4K screen, already loaded):

| Step | Time |
|---|---|
| Screenshot + OCR | ~0.2 s |
| Model reads the image (time to first token) | ~4–5 s |
| Full fast answer (2 questions) | ~6–7 s |
| Thinking mode (2 questions, ~1,400 thinking tokens) | ~28 s |
| Loading the model when it isn't loaded | about 10–20 s extra, once |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Nothing happens on double-tap | Is Hammerspoon running (menu-bar icon)? Check **Accessibility** permission. Look in `snipper.log`: a `loaded …` line should show `accessibility=true tapEnabled=true`, and every detected double tap adds a `TRIGGER` line. |
| "Screenshot failed" in the overlay | Grant **Screen & System Audio Recording** to Hammerspoon, then *Reload Config*. |
| "Can't reach LM Studio" | Open LM Studio once, or run `~/.lmstudio/bin/lms server start`. |
| "Model … is not downloaded" | `~/.lmstudio/bin/lms get google/gemma-4-26b-a4b-qat` |
| The footer says why Gemini was skipped | See the cooldown table above. `python3 snipper.py --check` tests the key and model. |
| First local answer is slow | The model was being loaded. It unloads after 15 idle minutes. |
| Wrong answer on a tricky question | Use **⇧ + double-tap** (thinking mode). |
| Esc doesn't work in other apps | While the overlay is open, Snipper uses Esc to close it. Close the overlay first. |
| Mac feels memory-starved | `lms unload --all`, or switch to `gemma-4-12b-qat`. |
| Hammerspoon console | Menu-bar icon → *Console* shows Lua errors. |
| An answer is wrong and you want to know why | Open the newest folder in `runs/` (see below). |

### Run history (`runs/`)

Each run saves a folder `runs/<date-time>[-think]/` with:

| File | What it shows |
|---|---|
| `screenshot.png` | The full screenshot |
| `sent.jpg` | The downscaled image the model actually saw |
| `ocr.txt` | The text Apple Vision read from the screen |
| `answer.md` | The model's answer |
| `thinking.txt` | The model's reasoning (thinking mode only) |
| `run.json` | Model, mode, timings, and any error |

Comparing these files tells you what went wrong. If `ocr.txt` has garbled text, it's a screen-reading problem. If the text is right but the answer is wrong, it's the model's knowledge: try ⇧ thinking mode. Only the last 20 runs are kept.

---

## Uninstall

```bash
./uninstall.sh                       # removes the Snipper block from ~/.hammerspoon/init.lua
~/.lmstudio/bin/lms unload --all     # frees model RAM
```

The rest of your Hammerspoon config is left untouched. `install.sh` backs up `init.lua` the first time it adds Snipper (`init.lua.bak-snipper-*`).

---

## Project layout

```
snipper-ocr/
├── snipper.lua      Hammerspoon module: double-tap listener, screenshot, overlay (HTML/CSS/JS inline)
├── snipper.py       Pipeline: OCR → downscale → Gemini or LM Studio → streamed JSON lines
├── gemini.py        Gemini client: settings from .env, cooldowns, key hiding
├── .env.example     Template for .env (your key, git-ignored)
├── .githooks/       Block commits and pushes that contain a key
├── .claude/         Stops Claude Code from opening .env
├── tests/           Offline tests
├── ocr.swift        Apple Vision OCR helper (source)
├── bin/ocr          Compiled OCR helper (built by install.sh, git-ignored)
├── install.sh       Build + hook into Hammerspoon + check LM Studio (+ --test)
├── uninstall.sh     Remove the Hammerspoon hook
├── examples/
│   └── quiz.png     Sample 4K quiz screenshot for testing
├── runs/            Last 20 runs: screenshot, OCR, answer (git-ignored)
└── snipper.log      Debug log (load status + triggers, git-ignored)
```

## Privacy

- **With a Gemini key set, each capture sends the full screenshot and its text to Google**, including anything else visible on that display. [Google's terms](https://ai.google.dev/gemini-api/terms) say free-tier content may be used to improve its products and read by human reviewers (outside the EEA, Switzerland and the UK). With billing enabled, it isn't used to improve products.
- **To keep everything on your Mac,** set `FORCE_LOCAL=1` in `.env`, or click the chip in the overlay. The setting in `.env` is the one to use before your first capture.
- **The last 20 runs (screenshots, OCR text, answers) are kept in `runs/`** for debugging. They stay on your Mac and are git-ignored. Set `CONFIG["keep_runs"] = 0` in `snipper.py` to store nothing, and delete `runs/` to clear the history.
- `snipper.log` records only load status and when a double tap fired, never screen content or answers.

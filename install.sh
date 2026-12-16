#!/usr/bin/env bash
# Snipper installer. Safe to run again: it rebuilds and re-checks everything.
#   ./install.sh           build + wire into Hammerspoon + check LM Studio
#   ./install.sh --test    same, then run a test answer on examples/quiz.png
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
INIT="$HOME/.hammerspoon/init.lua"
LMS="$HOME/.lmstudio/bin/lms"
MODEL="$(sed -n 's/^ *"model": "\(.*\)",/\1/p' "$DIR/snipper.py" | head -1)"
BEGIN="-- >>> snipper >>>"
END="-- <<< snipper <<<"

ok()   { printf "  \033[32m✓\033[0m %s\n" "$*"; }
warn() { printf "  \033[33m!\033[0m %s\n" "$*"; }
die()  { printf "  \033[31m✗\033[0m %s\n" "$*"; exit 1; }

echo "Snipper installer"

# 1. Requirements ---------------------------------------------------------------
[[ "$(uname)" == "Darwin" ]] || die "macOS only"
[[ -d /Applications/Hammerspoon.app ]] || die "Hammerspoon not found. Install it: brew install --cask hammerspoon"
ok "Hammerspoon installed"
command -v swiftc >/dev/null || die "swiftc not found. Install the Command Line Tools: xcode-select --install"
[[ -x /opt/homebrew/bin/python3 || -x /usr/bin/python3 ]] || die "python3 not found"
ok "python3 + swiftc available"

# 2. Build the OCR helper ---------------------------------------------------------
mkdir -p "$DIR/bin"
swiftc -O "$DIR/ocr.swift" -o "$DIR/bin/ocr" 2>/dev/null || die "OCR build failed (run: swiftc -O ocr.swift -o bin/ocr)"
ok "built bin/ocr (Apple Vision OCR)"
chmod +x "$DIR/snipper.py"

# 3. Wire into Hammerspoon --------------------------------------------------------
mkdir -p "$(dirname "$INIT")"
touch "$INIT"
if ! grep -qF -e "$BEGIN" "$INIT"; then
  cp "$INIT" "$INIT.bak-snipper-$(date +%Y%m%d%H%M%S)"
fi
# drop any previous snipper block, then append a fresh one pointing at this folder
awk -v b="$BEGIN" -v e="$END" '$0==b{skip=1} !skip{print} $0==e{skip=0}' "$INIT" > "$INIT.tmp" && mv "$INIT.tmp" "$INIT"
cat >> "$INIT" <<EOF
$BEGIN
-- Snipper: double-tap right ⌘ → screenshot → Gemini or local LLM answer (hold ⇧ for thinking mode)
package.path = package.path .. ";$DIR/?.lua"
snipper = require("snipper")
$END
EOF
ok "added Snipper to $INIT"

# 4. API key protection --------------------------------------------------------------
if [[ -f "$DIR/.env" ]]; then
  chmod 600 "$DIR/.env"
  ok ".env is readable only by you"
else
  warn "no .env: only the local model will be used. For Gemini: cp .env.example .env, then add your key"
fi
if git -C "$DIR" rev-parse --git-dir >/dev/null 2>&1; then
  HOOKS="$(git -C "$DIR" config core.hooksPath || true)"
  if [[ -z "$HOOKS" || "$HOOKS" == ".githooks" ]]; then
    git -C "$DIR" config core.hooksPath .githooks
    ok "git hooks on: commits and pushes containing a key are blocked"
  else
    warn "git already uses hooks in $HOOKS, so the key checks in .githooks are NOT active"
  fi
fi

# 5. LM Studio + model ---------------------------------------------------------------
if [[ -x "$LMS" ]]; then
  ok "LM Studio CLI found"
  if "$LMS" ls --json 2>/dev/null | grep -q "\"modelKey\":\"$MODEL\""; then
    ok "model $MODEL is downloaded"
  else
    warn "model $MODEL not downloaded. Run: $LMS get $MODEL"
  fi
else
  warn "LM Studio CLI not found. Install LM Studio (https://lmstudio.ai), open it once, then run this again."
fi

# 6. (Re)start Hammerspoon ------------------------------------------------------------
killall Hammerspoon 2>/dev/null || true
sleep 1
open -a Hammerspoon
ok "Hammerspoon restarted"

cat <<'EOF'

Done. One-time manual steps (if not done yet):
  • System Settings → Privacy & Security → Accessibility → enable Hammerspoon
  • System Settings → Privacy & Security → Screen & System Audio Recording → enable Hammerspoon
  • Hammerspoon menu-bar icon → Preferences → "Launch Hammerspoon at login"

Then double-tap right ⌘ on any screen with a question.
EOF

if [[ "${1:-}" == "--test" ]]; then
  echo; echo "Test run on examples/quiz.png:"; echo
  /usr/bin/env python3 "$DIR/snipper.py" "$DIR/examples/quiz.png" --pretty
fi

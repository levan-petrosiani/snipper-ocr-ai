#!/usr/bin/env bash
# Removes Snipper from ~/.hammerspoon/init.lua and restarts Hammerspoon.
# Leaves this folder, LM Studio and its models untouched.
set -euo pipefail
INIT="$HOME/.hammerspoon/init.lua"
[[ -f "$INIT" ]] || { echo "nothing to do"; exit 0; }
awk '$0=="-- >>> snipper >>>"{skip=1} !skip{print} $0=="-- <<< snipper <<<"{skip=0}' "$INIT" > "$INIT.tmp" && mv "$INIT.tmp" "$INIT"
killall Hammerspoon 2>/dev/null || true; sleep 1; open -a Hammerspoon
echo "Snipper removed from Hammerspoon. To also free the model's RAM: ~/.lmstudio/bin/lms unload --all"

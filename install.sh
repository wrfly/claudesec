#!/bin/sh
# Put claudesec on PATH. Nothing else is installed: hooks are passed per session via --settings.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
chmod +x "$here/bin/claudesec" "$here/bin/claudesec-agy-statusline" "$here/bin/claude-ark-deepseek" "$here/bin/claude-ferry" "$here/bin/ttadk-pool"
mkdir -p "$HOME/.local/bin"
ln -sf "$here/bin/claudesec" "$HOME/.local/bin/claudesec"
ln -sf "$here/bin/claude-ark-deepseek" "$HOME/.local/bin/claude-ark-deepseek"
ln -sf "$here/bin/claude-ferry" "$HOME/.local/bin/claude-ferry"
ln -sf "$here/bin/ttadk-pool" "$HOME/.local/bin/ttadk-pool"
rm -f "$HOME/.local/bin/cmux" "$HOME/.local/bin/aidecamp"
echo "linked $HOME/.local/bin/claudesec -> $here/bin/claudesec"
echo "linked $HOME/.local/bin/claude-ark-deepseek -> $here/bin/claude-ark-deepseek"
echo "linked $HOME/.local/bin/claude-ferry -> $here/bin/claude-ferry"
echo "linked $HOME/.local/bin/ttadk-pool -> $here/bin/ttadk-pool"

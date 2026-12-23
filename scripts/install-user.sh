#!/usr/bin/env bash
# Operator-controlled user-local install. No sudo. No apt. No agent download.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
prefix="${1:-$HOME/.local/bin}"
if ! command -v python3 >/dev/null 2>&1; then
  printf 'Error: python3 is required.\n' >&2
  exit 1
fi
mkdir -p "$prefix"
if [ -L "$prefix/vortex" ]; then
  printf 'Error: refusing to overwrite symlink %s/vortex\n' "$prefix" >&2
  exit 1
fi
target_script="$root/cli/vortex.py"
escaped_script=$(printf '%s' "$target_script" | sed "s/'/'\\\\''/g")
tmp=$(mktemp "$prefix/.vortex.XXXXXX")
trap 'rm -f "$tmp"' EXIT
{
  printf '#!/usr/bin/env sh\n'
  printf "exec python3 '%s' \"\$@\"\n" "$escaped_script"
} > "$tmp"
chmod 0755 "$tmp"
mv -f "$tmp" "$prefix/vortex"
trap - EXIT
printf 'Installed user-local launcher: %s/vortex\n' "$prefix"
printf 'Source tree: %s\n' "$root"
printf 'No packages, agents, Docker, or models were installed.\n'
printf 'Add %s to PATH if needed, then run: vortex doctor\n' "$prefix"

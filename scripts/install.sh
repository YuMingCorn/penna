#!/bin/sh
# penna installer for Linux and macOS:
#   curl -fsSL https://raw.githubusercontent.com/<repository>/master/scripts/install.sh | sh
#
# It installs uv when uv is missing, then installs the `penna` command with `uv tool install`.
# Source, in this order: $PENNA_SOURCE (a git URL, a wheel path or URL, or a local folder),
# else the wheel from the latest GitHub release of $REPO.
set -eu

# PLACEHOLDER: set this to the public GitHub repository before you publish.
REPO="OWNER/penna"
PYTHON_VERSION="3.12"   # pyproject.toml requires Python 3.11 or newer

if ! command -v uv >/dev/null 2>&1; then
	echo "Installing uv ..."
	curl -LsSf https://astral.sh/uv/install.sh | sh
	PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$HOME/.cargo/bin:$PATH"
	export PATH
	if ! command -v uv >/dev/null 2>&1; then
		echo "uv was installed but is not on PATH. Open a new terminal and run this installer again." >&2
		exit 1
	fi
fi

SOURCE="${PENNA_SOURCE:-}"
if [ -z "$SOURCE" ]; then
	echo "Finding the latest release of $REPO ..."
	SOURCE=$(curl -fsSL -H "User-Agent: penna-installer" "https://api.github.com/repos/$REPO/releases/latest" \
		| grep -o '"browser_download_url": *"[^"]*\.whl"' | head -n 1 | sed 's/.*"\(https[^"]*\)"/\1/')
	if [ -z "$SOURCE" ]; then
		echo "The latest release of $REPO has no wheel. Set PENNA_SOURCE to a git URL, a wheel or a folder." >&2
		exit 1
	fi
fi

echo "Installing penna from $SOURCE ..."
uv tool install --force --python "$PYTHON_VERSION" "$SOURCE"

cat <<EOF

penna is installed. Next steps:
  1. penna setup        # creates ~/.penna/.env
  2. Open ~/.penna/.env and set OPENAI_BASE_URL (and OPENAI_API_KEY, AGENT_MODEL if needed).
  3. penna              # start penna in the current folder
If the penna command is not found, run 'uv tool update-shell' and open a new terminal.
EOF

#!/usr/bin/env sh
set -eu

REPO="${PENNA_REPO:-YuMingCorn/penna}"
INSTALL_DIR="${PENNA_INSTALL_DIR:-$HOME/.local/bin}"
VERSION="${PENNA_VERSION:-latest}"

OS="$(uname -s)"
ARCH="$(uname -m)"

case "$OS" in
  Linux)
    case "$ARCH" in
      x86_64|amd64) ASSET="penna-linux-x64.tar.gz" ;;
      *)
        echo "Unsupported Linux architecture: $ARCH. Install via: uv tool install git+https://github.com/$REPO.git" >&2
        exit 1
        ;;
    esac
    ;;
  Darwin)
    case "$ARCH" in
      arm64|aarch64) ASSET="penna-macos-arm64.tar.gz" ;;
      *)
        echo "Unsupported macOS architecture: $ARCH. Install via: uv tool install git+https://github.com/$REPO.git" >&2
        exit 1
        ;;
    esac
    ;;
  *)
    echo "Unsupported OS: $OS. On Windows PowerShell, run: irm https://raw.githubusercontent.com/$REPO/master/install.ps1 | iex" >&2
    exit 1
    ;;
esac

if [ "$VERSION" = "latest" ]; then
  URL="https://github.com/$REPO/releases/latest/download/$ASSET"
else
  URL="https://github.com/$REPO/releases/download/$VERSION/$ASSET"
fi

TMP_DIR="$(mktemp -d)"
STAGED=""
trap 'rm -rf "$TMP_DIR"; [ -z "$STAGED" ] || rm -f "$STAGED"' EXIT

echo "Downloading $URL ..."
if ! curl -fsSL --retry 3 --retry-delay 2 "$URL" -o "$TMP_DIR/$ASSET"; then
  echo "Failed to download $URL after retries." >&2
  echo "Check your network connection or proxy settings (HTTP_PROXY / HTTPS_PROXY), or install via:" >&2
  echo "  uv tool install git+https://github.com/$REPO.git" >&2
  exit 1
fi
tar -xzf "$TMP_DIR/$ASSET" -C "$TMP_DIR"

mkdir -p "$INSTALL_DIR"
STAGED="$INSTALL_DIR/penna.new"
install -m 755 "$TMP_DIR/penna" "$STAGED"
mv -f "$STAGED" "$INSTALL_DIR/penna"
STAGED=""

echo "Installed penna to $INSTALL_DIR/penna"
case ":$PATH:" in
  *":$INSTALL_DIR:"*) ;;
  *)
    echo "Add $INSTALL_DIR to your PATH, e.g.:"
    echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
    ;;
esac
"$INSTALL_DIR/penna" --version || true

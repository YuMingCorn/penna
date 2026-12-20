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
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Downloading $URL ..."
curl -fsSL "$URL" -o "$TMP_DIR/$ASSET"
tar -xzf "$TMP_DIR/$ASSET" -C "$TMP_DIR"

mkdir -p "$INSTALL_DIR"
install -m 755 "$TMP_DIR/penna" "$INSTALL_DIR/penna"

echo "Installed penna to $INSTALL_DIR/penna"
case ":$PATH:" in
  *":$INSTALL_DIR:"*) ;;
  *)
    echo "Add $INSTALL_DIR to your PATH, e.g.:"
    echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
    ;;
esac
"$INSTALL_DIR/penna" --version || true

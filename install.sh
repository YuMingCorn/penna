#!/usr/bin/env sh
set -eu

REPO="${PENNA_REPO:-YuMingCorn/penna}"
INSTALL_DIR="${PENNA_INSTALL_DIR:-$HOME/.local/bin}"
APP_DIR="${PENNA_APP_DIR:-$HOME/.local/share/penna}"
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
  BASE_URL="https://github.com/$REPO/releases/latest/download"
else
  BASE_URL="https://github.com/$REPO/releases/download/$VERSION"
fi
URL="$BASE_URL/$ASSET"
SUMS_URL="$BASE_URL/SHA256SUMS.txt"

TMP_DIR="$(mktemp -d)"
STAGED=""
trap 'rm -rf "$TMP_DIR"; [ -z "$STAGED" ] || rm -rf "$STAGED"' EXIT

download_file() {
  src="$1"
  dst="$2"
  if command -v curl >/dev/null 2>&1; then
    if curl -fsSL --connect-timeout 20 --retry 3 --retry-delay 2 "$src" -o "$dst"; then
      return 0
    fi
  fi
  if command -v wget >/dev/null 2>&1; then
    if wget -qO "$dst" --tries=3 --timeout=30 "$src"; then
      return 0
    fi
  fi
  return 1
}

compute_sha256() {
  target="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target" | awk '{print tolower($1)}'
    return 0
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$target" | awk '{print tolower($1)}'
    return 0
  fi
  return 1
}

echo "Downloading $URL ..."
if ! download_file "$URL" "$TMP_DIR/$ASSET"; then
  echo "Failed to download $URL after retries." >&2
  echo "Check your network connection or proxy settings (HTTP_PROXY / HTTPS_PROXY), or install via:" >&2
  echo "  uv tool install git+https://github.com/$REPO.git" >&2
  exit 1
fi

if [ "${PENNA_SKIP_CHECKSUM:-0}" = "1" ]; then
  echo "Warning: skipping SHA-256 checksum verification because PENNA_SKIP_CHECKSUM=1." >&2
else
  echo "Downloading $SUMS_URL ..."
  if ! download_file "$SUMS_URL" "$TMP_DIR/SHA256SUMS.txt"; then
    echo "Failed to download $SUMS_URL for checksum verification." >&2
    echo "Refusing to install unverified archive. Set PENNA_SKIP_CHECKSUM=1 to bypass (not recommended)." >&2
    exit 1
  fi
  EXPECTED_HASH="$(awk -v asset="$ASSET" '{ sub(/\r$/, ""); if ($2 == asset || $2 == "*" asset) { print tolower($1); exit } }' "$TMP_DIR/SHA256SUMS.txt")"
  if [ -z "$EXPECTED_HASH" ]; then
    echo "Checksum entry for $ASSET not found in SHA256SUMS.txt." >&2
    echo "Refusing to install unverified archive. Set PENNA_SKIP_CHECKSUM=1 to bypass (not recommended)." >&2
    exit 1
  fi
  case "$EXPECTED_HASH" in
    *[!0-9a-f]*|"")
      echo "Invalid SHA-256 entry for $ASSET in SHA256SUMS.txt: $EXPECTED_HASH" >&2
      exit 1
      ;;
  esac
  if [ "${#EXPECTED_HASH}" -ne 64 ]; then
    echo "Invalid SHA-256 length for $ASSET in SHA256SUMS.txt: $EXPECTED_HASH" >&2
    exit 1
  fi
  if ! ACTUAL_HASH="$(compute_sha256 "$TMP_DIR/$ASSET")"; then
    echo "Neither sha256sum nor shasum is available to verify SHA-256 checksums." >&2
    echo "Install coreutils/shasum or set PENNA_SKIP_CHECKSUM=1 to bypass (not recommended)." >&2
    exit 1
  fi
  if [ "$ACTUAL_HASH" != "$EXPECTED_HASH" ]; then
    echo "SHA-256 checksum mismatch for $ASSET." >&2
    echo "  Expected: $EXPECTED_HASH" >&2
    echo "  Actual:   $ACTUAL_HASH" >&2
    echo "Refusing to extract or install archive." >&2
    exit 1
  fi
  echo "Verified SHA-256 checksum for $ASSET."
fi
mkdir -p "$TMP_DIR/extract"
tar -xzf "$TMP_DIR/$ASSET" -C "$TMP_DIR/extract"
if [ ! -s "$TMP_DIR/extract/penna" ]; then
  echo "Downloaded archive did not contain a valid penna binary." >&2
  exit 1
fi

mkdir -p "$INSTALL_DIR"
if [ -d "$TMP_DIR/extract/_internal" ]; then
  APP_PARENT="$(dirname "$APP_DIR")"
  mkdir -p "$APP_PARENT"
  STAGED="${APP_DIR}.new.$$"
  BACKUP="${APP_DIR}.old.$$"
  rm -rf "$STAGED" "$BACKUP"
  mkdir -p "$STAGED"
  cp -R "$TMP_DIR/extract/." "$STAGED/"
  chmod 755 "$STAGED/penna"
  if [ -e "$APP_DIR" ]; then
    mv "$APP_DIR" "$BACKUP"
  fi
  if ! mv "$STAGED" "$APP_DIR"; then
    if [ -e "$BACKUP" ] && [ ! -e "$APP_DIR" ]; then
      mv "$BACKUP" "$APP_DIR"
    fi
    exit 1
  fi
  STAGED=""
  rm -rf "$BACKUP"
  ln -sfn "$APP_DIR/penna" "$INSTALL_DIR/penna"
else
  STAGED="$INSTALL_DIR/penna.new.$$"
  install -m 755 "$TMP_DIR/extract/penna" "$STAGED"
  mv -f "$STAGED" "$INSTALL_DIR/penna"
  STAGED=""
fi

VERSION_OUT="$("$INSTALL_DIR/penna" --version 2>&1 || true)"
echo "Installed ${VERSION_OUT:-penna} to $INSTALL_DIR/penna"
case ":$PATH:" in
  *":$INSTALL_DIR:"*)
    echo "Ready! Run: penna"
    ;;
  *)
    echo "Add $INSTALL_DIR to your PATH to run 'penna' directly, e.g.:"
    echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
    echo "Or run now: \"$INSTALL_DIR/penna\""
    ;;
esac

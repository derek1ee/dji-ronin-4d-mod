#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${HOME}/.local/bin"
CLONE_DIR="${TMPDIR:-/tmp}/TetherKit-build"

echo "TetherKit installer for DJI Ronin 4D mod scripts"
echo

if [ "${EUID:-$(id -u)}" -eq 0 ]; then
    echo "ERROR: Do not run this script with sudo."
    echo "Run as your normal user: bash scripts/setup_tetherkit.sh"
    exit 1
fi

if ! xcode-select -p &>/dev/null; then
    echo "ERROR: Xcode Command Line Tools not found."
    echo "Install with: xcode-select --install"
    exit 1
fi

if ! command -v cmake &>/dev/null; then
    if ! command -v brew &>/dev/null; then
        echo "ERROR: cmake not found and Homebrew is not installed."
        echo "Install Homebrew from https://brew.sh then run: brew install cmake libusb"
        exit 1
    fi
    echo "ERROR: cmake not found. Install with: brew install cmake"
    exit 1
fi

if ! command -v brew &>/dev/null; then
    echo "ERROR: Homebrew not found (needed for libusb)."
    echo "Install from https://brew.sh"
    exit 1
fi

if ! brew list libusb &>/dev/null; then
    echo "ERROR: libusb not found. Install with: brew install libusb"
    exit 1
fi

trap 'rm -rf "$CLONE_DIR"' EXIT

# TetherKit is third-party code that the mod scripts run as root. It is built
# from exactly this commit (tag v0.1.5), the one every camera test used. Keep
# it equal to TETHERKIT_COMMIT in mod_common.py.
TETHERKIT_REPO="https://github.com/XiaoMiku01/TetherKit"
TETHERKIT_COMMIT="1ded051fd243c547fd6e250a898f0164cc30561d"

rm -rf "$CLONE_DIR"
echo "Fetching TetherKit at commit ${TETHERKIT_COMMIT}..."
git init -q "$CLONE_DIR"
if ! git -C "$CLONE_DIR" fetch -q --depth 1 "$TETHERKIT_REPO" "$TETHERKIT_COMMIT"; then
    # Some servers refuse a fetch by commit: take the history and check out.
    rm -rf "$CLONE_DIR"
    git clone -q "$TETHERKIT_REPO" "$CLONE_DIR"
    git -C "$CLONE_DIR" checkout -q --detach "$TETHERKIT_COMMIT"
else
    git -C "$CLONE_DIR" checkout -q --detach FETCH_HEAD
fi
if [ "$(git -C "$CLONE_DIR" rev-parse HEAD)" != "$TETHERKIT_COMMIT" ]; then
    echo "ERROR: the source is not the pinned commit. Nothing was built."
    exit 1
fi

echo "Building..."
cd "$CLONE_DIR"
cmake -B build
cmake --build build

if [ ! -f build/bin/tetherkit-cli ]; then
    echo "ERROR: Build succeeded but tetherkit-cli binary not found."
    exit 1
fi

mkdir -p "$INSTALL_DIR"
cp build/bin/tetherkit-cli "$INSTALL_DIR/tetherkit-cli"
{
    echo "commit=${TETHERKIT_COMMIT}"
    echo "built=$(date '+%Y-%m-%d %H:%M:%S')"
    echo "sha256=$(shasum -a 256 "$INSTALL_DIR/tetherkit-cli" | cut -d' ' -f1)"
} > "$INSTALL_DIR/tetherkit-cli.build-info"

echo
echo "Installed: ${INSTALL_DIR}/tetherkit-cli"
echo "The mod scripts will find it automatically."

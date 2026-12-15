#!/usr/bin/env bash
# Idempotent user-space toolchain installer for Morphe APK patching.
# Installs JDK 21 (Temurin), morphe-desktop CLI JAR, and jadx into TOOLS_DIR (default: ~/Projects/Fun/MorphePatches/tools).
set -euo pipefail

TOOLS_DIR="${1:-$HOME/Projects/Fun/MorphePatches/tools}"
mkdir -p "$TOOLS_DIR"

echo "=== Morphe Patcher Toolchain Installer ==="
echo "Target directory: $TOOLS_DIR"

# 1. Check required base OS commands
MISSING_APT=()
for bin in curl unzip tar git adb; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    case "$bin" in
      adb) MISSING_APT+=("android-tools-adb") ;;
      *)   MISSING_APT+=("$bin") ;;
    esac
  fi
done

if [ "${#MISSING_APT[@]}" -gt 0 ]; then
  echo ""
  echo "[!] Missing system packages. Run this as root / sudo first:"
  echo "    sudo apt-get update && sudo apt-get install -y ${MISSING_APT[*]}"
  echo ""
fi

# 2. Install Temurin JDK 21 (required by morphe-desktop / class file version 65)
if [ -x "$TOOLS_DIR/jdk21/bin/java" ]; then
  echo "[OK] JDK 21 already installed: $("$TOOLS_DIR/jdk21/bin/java" -version 2>&1 | head -n 1)"
else
  echo "[..] Downloading Eclipse Temurin JDK 21..."
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64)  ADOPTIUM_ARCH="x64" ;;
    aarch64) ADOPTIUM_ARCH="aarch64" ;;
    *) echo "[ERR] Unsupported architecture: $ARCH"; exit 1 ;;
  esac
  mkdir -p "$TOOLS_DIR/jdk21"
  curl -fsSL "https://api.adoptium.net/v3/binary/latest/21/ga/linux/${ADOPTIUM_ARCH}/jdk/hotspot/normal/eclipse" \
    -o "$TOOLS_DIR/jdk21.tar.gz"
  tar -xzf "$TOOLS_DIR/jdk21.tar.gz" --strip-components=1 -C "$TOOLS_DIR/jdk21"
  rm -f "$TOOLS_DIR/jdk21.tar.gz"
  echo "[OK] Installed JDK 21: $("$TOOLS_DIR/jdk21/bin/java" -version 2>&1 | head -n 1)"
fi

# 3. Install latest morphe-desktop CLI fat JAR
EXISTING_MORPHE="$(ls "$TOOLS_DIR"/morphe-desktop-*-all.jar 2>/dev/null | tail -n 1 || true)"
if [ -n "$EXISTING_MORPHE" ]; then
  echo "[OK] Morphe CLI already installed: $EXISTING_MORPHE"
else
  echo "[..] Fetching latest morphe-desktop release URL..."
  MORPHE_URL="$(curl -fsSL https://api.github.com/repos/MorpheApp/morphe-cli/releases/latest \
    | grep -oE 'https://[^"]+morphe-desktop-[^"]+-all\.jar' | head -n 1)"
  if [ -z "$MORPHE_URL" ]; then
    echo "[ERR] Could not resolve morphe-desktop download URL from GitHub API."
    exit 1
  fi
  MORPHE_FILE="$TOOLS_DIR/$(basename "$MORPHE_URL")"
  curl -fsSL "$MORPHE_URL" -o "$MORPHE_FILE"
  echo "[OK] Installed Morphe CLI: $MORPHE_FILE"
fi

# 4. Install latest jadx
if [ -x "$TOOLS_DIR/jadx/bin/jadx" ]; then
  echo "[OK] jadx already installed: $("$TOOLS_DIR/jadx/bin/jadx" --version)"
else
  echo "[..] Fetching latest jadx release..."
  JADX_URL="$(curl -fsSL https://api.github.com/repos/skylot/jadx/releases/latest \
    | grep -oE 'https://[^"]+jadx-[0-9.]+\.zip' | head -n 1)"
  mkdir -p "$TOOLS_DIR/jadx"
  curl -fsSL "$JADX_URL" -o "$TOOLS_DIR/jadx.zip"
  unzip -qo "$TOOLS_DIR/jadx.zip" -d "$TOOLS_DIR/jadx"
  rm -f "$TOOLS_DIR/jadx.zip"
  echo "[OK] Installed jadx: $("$TOOLS_DIR/jadx/bin/jadx" --version)"
fi

# 5. Check Android SDK
SDK_FOUND=""
for candidate in "${ANDROID_HOME:-}" "${ANDROID_SDK_ROOT:-}" "$HOME/Android/sdk" "$HOME/Android/Sdk" "/usr/lib/android-sdk"; do
  if [ -n "$candidate" ] && [ -d "$candidate/platforms" ]; then
    SDK_FOUND="$candidate"
    break
  fi
done
if [ -n "$SDK_FOUND" ]; then
  echo "[OK] Android SDK found at: $SDK_FOUND"
else
  echo "[!] Android SDK not found. Install Android commandlinetools and at least one platform + build-tools,"
  echo "    then export ANDROID_HOME=<sdk_path>."
fi

# 6. Check GitHub Packages read:packages auth (required by Gradle to fetch app.morphe:morphe-patcher)
if command -v gh >/dev/null 2>&1; then
  SCOPES="$(gh auth status 2>&1 | grep -i 'Token scopes:' || true)"
  if echo "$SCOPES" | grep -q 'read:packages'; then
    echo "[OK] gh CLI authenticated with read:packages scope."
  else
    echo "[!] gh CLI is missing the 'read:packages' scope (needed for maven.pkg.github.com/MorpheApp/registry)."
    echo "    Run: gh auth refresh -s read:packages"
  fi
else
  echo "[!] gh CLI not installed. Either install gh and run 'gh auth login -s read:packages',"
  echo "    or set gpr.user and gpr.key (PAT with read:packages) in ~/.gradle/gradle.properties."
fi

echo ""
echo "=== Done ==="

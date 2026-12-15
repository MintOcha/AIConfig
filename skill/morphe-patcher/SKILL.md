---
name: morphe-patcher
description: Reverse-engineer Android APKs over ADB, write clean fingerprint-based Morphe (.mpp) bytecode/resource patches with Kotlin/Java extensions, stack patch bundles, and test patched APKs on non-root Android devices. Use when patching Android apps, fixing app bugs with Morphe, or setting up a Morphe patch project.
---

# Morphe Patcher Skill

Build, debug, and apply **Morphe** (`.mpp`) patches for Android APKs/APKMs using the 2-layer architecture: **1–5 line smali hooks** matched by bytecode fingerprints delegating to **normal Java/Kotlin extension classes** compiled to DEX and merged into the APK.

## 1. Prerequisites & Toolchain Installation

The Morphe toolchain is **not installed by default** on a fresh machine. Run the bundled installer script first:

```bash
bash /home/nas/Projects/AIConfig/skill/morphe-patcher/scripts/install.sh [TOOLS_DIR]
```

Default `TOOLS_DIR` is `~/Projects/Fun/MorphePatches/tools`. The script installs (idempotently, user-space, no root required):
- **Eclipse Temurin JDK 21** (`$TOOLS_DIR/jdk21`) — required because `morphe-desktop` targets Java 21 (class file version 65.0).
- **`morphe-desktop-*-all.jar`** — Morphe CLI engine (`list-patches`, `patch`).
- **`jadx`** (`$TOOLS_DIR/jadx/bin/jadx`) — targeted class decompilation.

### Manual / Root Prerequisites (check script output)
1. **System packages (root/sudo if missing):**
   ```bash
   sudo apt-get update && sudo apt-get install -y android-tools-adb curl unzip tar git
   ```
2. **Android SDK (`ANDROID_HOME`):** Must have at least one `platforms/android-*` and `build-tools/*` (e.g., `~/Android/sdk`).
3. **GitHub Packages `read:packages` scope (required for Gradle):**
   Morphe's Gradle plugin and `app.morphe:morphe-patcher` live on `maven.pkg.github.com/MorpheApp/registry`, which returns HTTP 401 without `read:packages`:
   ```bash
   gh auth refresh -s read:packages
   ```
   (Or set `gpr.user=<username>` and `gpr.key=<PAT with read:packages>` in `~/.gradle/gradle.properties`.)

---

## 2. Workspace Layout

Keep shared tools in one folder and each app's patch repo in its own clean Git repository scaffolded from `MorpheApp/morphe-patches-template`:

```text
MorphePatches/
├── tools/
│   ├── jdk21/
│   ├── jadx/
│   └── morphe-desktop-*-all.jar
└── <AppName>/                  # Git repo (ready to push to GitHub)
    ├── patches/                # Kotlin Morphe patches (fingerprints + minimal smali hooks)
    ├── extensions/extension/   # Java/Kotlin runtime code merged into target APK
    ├── apks/                   # (gitignored) Pulled stock APKs/APKMs
    ├── ref/                    # (gitignored) Upstream .mpp bundles to stack against
    └── work/                   # (gitignored) Extracted DEX, jadx output, patched APKs
```

Always add `apks/`, `ref/`, `work/`, `*.apk`, `*.apkm`, `*.keystore` to `.gitignore`.

---

## 3. Fast Recon & Root-Cause Workflow (Never Guess!)

1. **Pull stock APK(s) from connected device:**
   ```bash
   adb shell pm path <package.name> | tr -d '\r' | sed 's/^package://' | while read -r p; do adb pull "$p" apks/; done
   ```
   Check installed version and installer with `adb shell dumpsys package <package.name> | grep -E 'versionName|versionCode|installerPackageName'`.
2. **Fast DEX scan before decompiling:**
   Never run full-APK `jadx` on a 100+ MB app. Scan `classes*.dex` in Python (`zipfile` + regex) or `dexdump` to locate the exact classes, then decompile **only those classes** in seconds:
   ```bash
   $TOOLS_DIR/jadx/bin/jadx -d work/src --no-res --single-class com.example.TargetClass work/classes5.dex
   ```
3. **Inspect upstream `.mpp` bundles before duplicating work:**
   `.mpp` files are ZIP/JAR archives containing compiled Kotlin classes + `classes.dex`. List them with `unzip -l` or `morphe-desktop list-patches --patches bundle.mpp -p -v -x`, and inspect entrypoints with `javap` or `jadx --single-class`.
4. **Live-verify unclear bugs via ADB before finalizing the fix:**
   If multiple code paths could cause a bug, inject minimal `android.util.Log.d("Tag", ...)` calls via an extension class on your first test build, reproduce on-device, read `adb logcat -d -s Tag:D` to prove the exact root cause, then **strip all temporary debug logging** before building the release `.mpp`.

---

## 4. Morphe 2.8.x Patch Engineering Rules & Gotchas

- **Always use fingerprints, never hardcoded obfuscated names:** Match methods by unique log strings, parameter/return types, or opcode sequences.
- **Declare explicit `Compatibility` targets:** In Morphe 2.8+, `Compatibility("com.pkg")` without `targets` is rejected as a universal patch with `default = true`. Always pass `targets`:
  ```kotlin
  compatibleWith(
      Compatibility(
          packageName = "com.example.app",
          name = "Example App",
          targets = listOf(
              AppTarget(version = "1.2.3"),
              AppTarget(version = null, isExperimental = true),
          ),
      ),
  )
  ```
- **Use `invoke-static/range` for parameter hooks:** Methods with >16 total registers map `p1..pN` to `v16+`, where plain `invoke-static {p1, p2}` fails compilation (`Invalid register: v17`). Prefer `invoke-static/range {p1 .. pN}`.
- **Non-root re-signing checklist:**
  1. **Native anti-tamper:** Check if the app has native signature checks (e.g., OneNote's `libplat.so`) — stack an upstream native bypass patch if available.
  2. **`android:sharedUserId` conflicts:** If other apps from the same vendor are installed (`INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`), add a tiny `resourcePatch`:
     ```kotlin
     private val removeSharedUserIdPatch = resourcePatch {
         execute {
             document("AndroidManifest.xml").use { doc ->
                 doc.documentElement.removeAttribute("android:sharedUserId")
             }
         }
     }
     ```
  3. **OAuth / MSAL redirect URI mismatch (`AADSTS50011`):** Extract the stock APK's signing cert SHA-1/SHA-512 from `META-INF/*.RSA` via `openssl pkcs7 -inform DER -print_certs | openssl x509 -outform DER` and spoof `PackageHelper.getSha1SignatureForPackage` / `getSha512SignatureForPackage` for the target package.
  4. **Never rename package name** if the app relies on OAuth redirect URIs bound to its package name.
  5. **Always remind the user to sync/backup app data** before uninstalling a stock APK to install a re-signed build.

---

## 5. Build, Stack, & Install Loop

### Compile `.mpp` bundle (use `--daemon` for ~5–8s incremental builds)
```bash
JAVA_HOME="$TOOLS_DIR/jdk21" \
ANDROID_HOME="$HOME/Android/sdk" \
GITHUB_ACTOR="$(gh api user -q .login)" \
GITHUB_TOKEN="$(gh auth token)" \
./gradlew buildAndroid generatePatchesList --daemon --console=plain
```

### Patch APK (stacking multiple `.mpp` bundles)
Note: `-d` / `-e` flags apply to the `--patches` bundle immediately preceding them:
```bash
"$TOOLS_DIR/jdk21/bin/java" -jar "$TOOLS_DIR"/morphe-desktop-*-all.jar patch \
  --patches ref/upstream.mpp -d "Patch To Skip" \
  --patches patches/build/libs/patches-1.0.0.mpp \
  -o work/patched.apk \
  apks/base.apk
```

### Install & Verify on Device
- First install (different signature): `adb uninstall <pkg> && adb install work/patched.apk`
- Subsequent iterations (same Morphe keystore): `adb install -r work/patched.apk`
- **Xiaomi / HyperOS gotcha:** `INSTALL_FAILED_USER_RESTRICTED` means the on-screen "Install via USB" popup timed out or needs to be enabled in Developer Options — have the user watch the screen and tap **Install**.

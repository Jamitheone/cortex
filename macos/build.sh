#!/bin/bash
# Builds Cortex.app for the Mac App Store. No Xcode project: swiftc + PyInstaller + codesign.
#
#   ./build.sh            ad-hoc signed with the sandbox ON, for testing on this Mac
#   ./build.sh --check    build, then prove the sandboxed app serves its demo notes (opens the app in the background)
#
# For the store (see README.md), set:
#   SIGN="Apple Distribution: Name (TEAMID)"
#   INSTALLER="3rd Party Mac Developer Installer: Name (TEAMID)"
#   PROFILE=/path/to/Cortex_Mac_App_Store.provisionprofile
#   PYTHON=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3   (python.org build, so the app runs on older macOS)
set -euo pipefail
cd "$(dirname "$0")"
SRC="$PWD"; ROOT="$(cd .. && pwd)"; OUT="${OUT:-$SRC/build}"; APP="$OUT/Cortex.app"
SIGN="${SIGN:--}"; PY="${PYTHON:-python3}"
ID=$(/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$SRC/Info.plist")
rm -rf "$OUT"; mkdir -p "$OUT/work"

echo "1/5 freezing the Python server"
"$PY" -m PyInstaller --noconfirm --windowed --name CortexServer --add-data "$ROOT/notes:notes" \
  --distpath "$OUT" --workpath "$OUT/work" --specpath "$OUT/work" "$ROOT/brain_app.py" >"$OUT/work/pyinstaller.log" 2>&1 \
  || { tail -20 "$OUT/work/pyinstaller.log"; exit 1; }
mv "$OUT/CortexServer.app" "$APP"

echo "2/5 compiling the window"
swiftc -O -swift-version 5 -target arm64-apple-macos12.0 -o "$APP/Contents/MacOS/Cortex" "$SRC/Cortex.swift"

echo "3/5 icon and Info.plist"
swift "$SRC/icon.swift" "$OUT/work/icon.png"
SET="$OUT/work/Cortex.iconset"; mkdir -p "$SET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$OUT/work/icon.png" --out "$SET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$OUT/work/icon.png" --out "$SET/icon_${s}x${s}@2x.png" >/dev/null
done
rm -f "$APP/Contents/Resources/"*.icns
iconutil -c icns "$SET" -o "$APP/Contents/Resources/Cortex.icns"
cp "$SRC/Info.plist" "$APP/Contents/Info.plist"
# the app cannot promise an older macOS than the Python inside it was built for
PYLIB=$(find "$APP/Contents/Frameworks" -type f \( -name Python -o -name 'libpython*.dylib' \) | head -1)
PYMIN=$(otool -l "$PYLIB" | awk '/minos/{print $2; exit}')
MIN=$(printf '%s\n12.0\n' "${PYMIN:-12.0}" | sort -V | tail -1)
/usr/libexec/PlistBuddy -c "Set :LSMinimumSystemVersion $MIN" "$APP/Contents/Info.plist"

echo "4/5 signing as: $SIGN"
ENT="$OUT/work/app.entitlements"; cp "$SRC/Cortex.entitlements" "$ENT"
# Hardened runtime is required for Developer ID notarization and allowed for the store; --timestamp only when really signing.
# The MAS application-identifier/team entitlements need a provisioning profile, so add them only for a store build (PROFILE set).
RT=""; TS=""
if [ "$SIGN" != "-" ]; then
  RT="--options runtime"; TS="--timestamp"   # hardened runtime: needed for Developer ID notarization, breaks an ad-hoc PyInstaller launch
  if [ -n "${PROFILE:-}" ]; then
    TEAM=$(sed -E 's/.*\(([A-Z0-9]{10})\)$/\1/' <<<"$SIGN")
    /usr/libexec/PlistBuddy -c "Add :com.apple.application-identifier string $TEAM.$ID" -c "Add :com.apple.developer.team-identifier string $TEAM" "$ENT"
    cp "$PROFILE" "$APP/Contents/embedded.provisionprofile"
  fi
fi
# inside out: every library, then the frameworks, then the server (it inherits the sandbox), then the app
find "$APP/Contents/Frameworks" -type f | while read -r f; do
  if file -b "$f" | grep -q "Mach-O"; then codesign --force $RT $TS --sign "$SIGN" "$f" 2>/dev/null; fi
done
find "$APP/Contents/Frameworks" -type d -name "*.framework" | while read -r f; do codesign --force $RT $TS --sign "$SIGN" "$f" 2>/dev/null; done
codesign --force $RT $TS --sign "$SIGN" -i "$ID.server" --entitlements "$SRC/Server.entitlements" "$APP/Contents/MacOS/CortexServer"
codesign --force $RT $TS --sign "$SIGN" --entitlements "$ENT" "$APP"
codesign --verify --deep --strict "$APP"

echo "5/5 done: $APP (macOS $MIN or later, $(du -sh "$APP" | cut -f1))"
if [ -n "${INSTALLER:-}" ]; then
  productbuild --component "$APP" /Applications --sign "$INSTALLER" "$OUT/Cortex.pkg"
  echo "store package: $OUT/Cortex.pkg"
fi

if [ "${1:-}" = "--check" ]; then
  # the one runnable check: launch hidden, find the server the sandboxed app started, ask it a question
  pkill -f "Cortex.app/Contents/MacOS/" 2>/dev/null || true
  rm -f "$HOME/Library/Containers/$ID/Data/.cortex/config.json"; defaults delete "$ID" folder 2>/dev/null || true   # start from the bundled demo notes
  open -g -j "$APP"
  for _ in $(seq 1 240); do
    PID=$(pgrep -f "Cortex.app/Contents/MacOS/CortexServer" | head -1 || true)
    PORT=$([ -n "$PID" ] && lsof -a -p "$PID" -iTCP -sTCP:LISTEN -n -P 2>/dev/null | awk 'NR>1{sub(/.*:/,"",$9); print $9; exit}' || true)
    [ -n "${PORT:-}" ] && curl -sf "http://127.0.0.1:$PORT/api/config" >/dev/null && break
    sleep 0.5
  done
  [ -n "${PORT:-}" ] || { echo "check FAILED: the server never came up"; exit 1; }
  codesign -d --entitlements - "$APP" 2>/dev/null | grep -q "app-sandbox" || { echo "check FAILED: sandbox entitlement missing"; exit 1; }
  lsof -p "$PID" 2>/dev/null | grep -q "Library/Containers/$ID/" || { echo "check FAILED: the index is not inside the sandbox container"; exit 1; }
  curl -sf "http://127.0.0.1:$PORT/api/recall?q=when+does+the+Lichen+Atlas+go+to+press" | grep -q "Lichen Atlas" || { echo "check FAILED: recall"; exit 1; }
  osascript -e "tell application id \"$ID\" to quit" >/dev/null 2>&1 || pkill -f "Cortex.app/Contents/MacOS/" || true
  echo "macos build --check OK (sandbox on, port $PORT)"
fi

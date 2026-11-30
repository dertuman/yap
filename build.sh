#!/bin/zsh
# Build "Pushkin Voice.app" into build/, signed with the Apple Development identity so the
# microphone grant survives rebuilds.
set -e
cd "$(dirname "$0")"
APP="build/Pushkin Voice.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
swiftc -O Sources/*.swift -o "$APP/Contents/MacOS/PushkinVoice"
cp Info.plist "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :PushkinRoot string ${PUSHKIN_ROOT:-$PWD}" "$APP/Contents/Info.plist"
# Sign with the Apple Development identity when there is one: its designated requirement is
# identity-based, so the microphone grant survives every later rebuild. Ad-hoc (cdhash) loses it.
# PUSHKIN_SIGN="<identity>" overrides, PUSHKIN_SIGN=- forces ad-hoc.
DEV_ID=$(security find-identity -v -p codesigning 2>/dev/null | awk '/Apple Development/ {print $2; exit}')
IDENTITY="${PUSHKIN_SIGN:-${DEV_ID:--}}"
[[ -n "$SRC_HASH" ]] && echo "$SRC_HASH" > "$APP/Contents/Resources/src-hash"
codesign --force --sign "$IDENTITY" "$APP"
echo "built $APP"

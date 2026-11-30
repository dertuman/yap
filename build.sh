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
# Ad-hoc by default: a Developer ID signature needs the keychain password. PUSHKIN_SIGN="<identity>" to use one.
IDENTITY="${PUSHKIN_SIGN:--}"
[[ -n "$SRC_HASH" ]] && echo "$SRC_HASH" > "$APP/Contents/Resources/src-hash"
codesign --force --sign "$IDENTITY" "$APP"
echo "built $APP"

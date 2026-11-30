#!/bin/zsh
# Set up and install Pushkin Voice: venv, models, cues, app in ~/Applications, start at login.
#   ./install.sh            install or update, then (re)start
#   ./install.sh --uninstall
set -e
cd "$(dirname "$0")"
ROOT=$PWD
APP="$HOME/Applications/Pushkin Voice.app"
LABEL=com.talkartech.pushkin-voice
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "$1" == "--uninstall" ]]; then
  launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
  rm -f "$PLIST"; rm -rf "$APP"
  echo "uninstalled"; exit 0
fi

[[ -x .venv/bin/python ]] || uv venv -q -p 3.12 .venv
uv pip install -q -p .venv vosk sounddevice numpy soundfile
mkdir -p .models
for m in vosk-model-small-en-us-0.15 vosk-model-en-us-0.22-lgraph; do
  if [[ ! -d .models/$m ]]; then
    curl -sSL -o .models/$m.zip https://alphacephei.com/vosk/models/$m.zip
    (cd .models && unzip -q $m.zip && rm $m.zip)
  fi
done
ls ~/.cache/whisper-models/ggml-large-v3-turbo-q5_0.bin "$HOME/Library/Application Support/Yap/models/ggml-large-v3-turbo-q5_0.bin" 2>/dev/null | head -1 | grep -q . || {
  mkdir -p ~/.cache/whisper-models
  curl -sSL -o ~/.cache/whisper-models/ggml-large-v3-turbo-q5_0.bin \
    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
}
[[ -f assets/go.wav ]] || python3 tools/make_cues.py

# Runtime outside ~/Documents (a protected folder: reading it would make macOS ask the owner).
RT="$HOME/Library/Application Support/PushkinVoice/runtime"
mkdir -p "$RT"
rsync -a --delete engine assets "$RT/"
rsync -a .models/vosk-model-small-en-us-0.15 .models/vosk-model-en-us-0.22-lgraph "$RT/.models/"
[[ -x "$RT/.venv/bin/python" ]] || uv venv -q -p 3.12 "$RT/.venv"
uv pip install -q -p "$RT/.venv" vosk sounddevice numpy
THREAD=$(ls -t "$ROOT"/../memory/door/*/thread 2>/dev/null | head -1 | xargs cat 2>/dev/null)
printf '{"thread": "%s"}\n' "$THREAD" > "$RT/config.json"

# Rebuild the app only when its sources change: an ad-hoc signature is new on every build and
# macOS then asks for the microphone again. Engine-only updates keep the existing grant.
SRC_HASH=$( (cat Sources/*.swift Info.plist build.sh; echo "$RT") | shasum | cut -c1-16)
if [[ "$(cat "$APP/Contents/Resources/src-hash" 2>/dev/null)" != "$SRC_HASH" ]]; then
  SRC_HASH=$SRC_HASH PUSHKIN_ROOT="$RT" ./build.sh
  mkdir -p "$HOME/Applications"
  rm -rf "$APP"; cp -R "build/Pushkin Voice.app" "$APP"
  echo "app rebuilt: macOS will ask once for the microphone"
fi

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/PushkinVoice</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
</dict>
</plist>
PL
launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
pkill -f "Pushkin Voice.app/Contents/MacOS/PushkinVoice" 2>/dev/null || true
launchctl bootstrap gui/$(id -u) "$PLIST"
echo "installed $APP, running at login ($LABEL)"

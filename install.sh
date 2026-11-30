#!/bin/zsh
# Set up and install the Pushkin engine. Yap hosts it (one app owns the mic, and Yap pauses
# wake detection while you dictate), so by default this installs the runtime, retires the
# standalone menu-bar app and restarts Yap so it picks up the new engine.
#   ./install.sh               install or update the engine, restart Yap
#   ./install.sh --standalone  old setup: Pushkin Voice.app in ~/Applications, start at login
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
uv pip install -q -p .venv vosk sounddevice numpy soundfile sherpa-onnx==2.0.3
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
# Talk-back voice: Kokoro on device, plus the merged lexicon it reads words from.
K=kokoro-int8-multi-lang-v1_0
if [[ ! -f .models/$K/model.int8.onnx ]]; then
  curl -sSL -o .models/$K.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/$K.tar.bz2
  (cd .models && tar xjf $K.tar.bz2 && rm $K.tar.bz2)
fi
[[ -f .models/$K/lexicon-pushkin.sqlite ]] || .venv/bin/python tools/build_lexicon.py
[[ -f assets/go.wav ]] || python3 tools/make_cues.py

# Runtime outside ~/Documents (a protected folder: reading it would make macOS ask the owner).
RT="$HOME/Library/Application Support/PushkinVoice/runtime"
mkdir -p "$RT"
rsync -a --delete --exclude __pycache__ engine assets bin "$RT/"
rsync -a .models/vosk-model-small-en-us-0.15 .models/vosk-model-en-us-0.22-lgraph "$RT/.models/"
rsync -a --exclude 'lexicon-*.txt' --exclude '*-zh.*' --exclude '*.tmp' .models/$K "$RT/.models/"
[[ -x "$RT/.venv/bin/python" ]] || uv venv -q -p 3.12 "$RT/.venv"
uv pip install -q -p "$RT/.venv" vosk sounddevice numpy sherpa-onnx==2.0.3
THREAD=$(ls -t "$ROOT"/../memory/door/*/thread 2>/dev/null | head -1 | xargs cat 2>/dev/null)
printf '{"thread": "%s"}\n' "$THREAD" > "$RT/config.json"

if [[ "$1" != "--standalone" ]]; then
  # Retire the standalone app: two listeners would both wake on "Pushkin".
  launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
  pkill -f "Pushkin Voice.app/Contents/MacOS/PushkinVoice" 2>/dev/null || true
  rm -f "$PLIST"; rm -rf "$APP"
  if pgrep -xq Yap; then
    # Yap restarts the engine it hosts when it exits; quitting Yap reloads everything.
    osascript -e 'quit app "Yap"' 2>/dev/null || pkill -x Yap || true
    for _ in {1..20}; do pgrep -xq Yap || break; sleep 0.25; done
  fi
  open -a Yap 2>/dev/null || echo "Yap is not installed: build it from the yap repo (./install.sh)"
  echo "engine installed at $RT, hosted by Yap (standalone app retired)"
  exit 0
fi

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

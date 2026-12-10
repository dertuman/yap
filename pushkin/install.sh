#!/bin/zsh
# Set up and install the Pushkin engine. Yap hosts it (one app owns the mic, and Yap pauses
# wake detection while you dictate): this installs the runtime, removes any old standalone
# Pushkin Voice app and restarts Yap so it picks up the new engine.
#   pushkin/install.sh               install or update the engine, restart Yap
#   pushkin/install.sh --uninstall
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
# Talk-back engines (engine/talkback.py): kokoro-mlx on Apple Silicon (mlx-audio, misaki + spaCy for
# text to phones), kokoro-int8 (sherpa-onnx) everywhere and as its fallback.
DEPS=(vosk sounddevice numpy soundfile sherpa-onnx==2.0.3 onnxruntime)
[[ $(uname -m) == arm64 ]] && DEPS+=(mlx-audio==0.6.10 misaki==0.9.4 num2words spacy
  "en_core_web_sm @ https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl")
uv pip install -q -p .venv "${DEPS[@]}"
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
# kokoro-mlx: the same Kokoro v1.0 at full precision, English voices only (340 MB).
KM=kokoro-82m-mlx-bf16
if [[ $(uname -m) == arm64 && ! -f .models/$KM/kokoro-v1_0.safetensors ]]; then
  .venv/bin/python -c "from huggingface_hub import snapshot_download as d; d('mlx-community/Kokoro-82M-bf16',
    revision='a71e4d38b236d968966a2002c4c895dbd12b1c3c', local_dir='.models/$KM',
    allow_patterns=['config.json', 'kokoro-v1_0.safetensors', 'voices/a*', 'voices/b*'])"
fi
# End of turn (engine/turn.py): Smart Turn v3.2 (pipecat-ai, BSD-2) and Silero VAD (MIT), 11 MB, pinned
# by hash. Without them the engine falls back to the end word and the key.
ST=.models/smart-turn-v3
mkdir -p $ST
fetch() {  # url file sha256
  [[ -f $ST/$2 ]] && shasum -a 256 $ST/$2 | grep -q $3 && return
  curl -sSL -o $ST/$2.tmp "$1" && shasum -a 256 $ST/$2.tmp | grep -q $3 && mv $ST/$2.tmp $ST/$2 \
    || { rm -f $ST/$2.tmp; echo "warning: $2 failed to download or verify; end of turn stays on the end word" >&2; }
}
fetch https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx smart-turn-v3.2-cpu.onnx \
  2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f
fetch https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx silero_vad.onnx \
  f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31

# Runtime outside ~/Documents (a protected folder: reading it would make macOS ask the owner).
RT="$HOME/Library/Application Support/PushkinVoice/runtime"
mkdir -p "$RT"
rsync -a --delete --exclude __pycache__ engine assets bin "$RT/"
rsync -a .models/vosk-model-small-en-us-0.15 .models/vosk-model-en-us-0.22-lgraph "$RT/.models/"
rsync -a --exclude 'lexicon-*.txt' --exclude '*-zh.*' --exclude '*.tmp' .models/$K "$RT/.models/"
[[ -d .models/$KM ]] && rsync -a --exclude .cache .models/$KM "$RT/.models/"
rsync -a --exclude '*.tmp' --exclude '*.md' $ST "$RT/.models/"
[[ -x "$RT/.venv/bin/python" ]] || uv venv -q -p 3.12 "$RT/.venv"
uv pip install -q -p "$RT/.venv" "${DEPS[@]}"
# This Mac's door (scripts/door names its folder after the hardware UUID), never the newest of all:
# another machine's or the cloud twin's door folder syncs in too, and its thread does not exist here
# (06.12: every message failed with "Thread mcp:launch:... was not found").
MID=$(ioreg -rd1 -c IOPlatformExpertDevice | awk -F'"' '/IOPlatformUUID/{print tolower(substr($4,1,8))}')
THREAD=$(cat "$ROOT/../../memory/door/${DOOR_MACHINE:-$MID}/thread" 2>/dev/null)
if [[ -n "$THREAD" ]] && "$HOME/.t3/bin/t3" thread show "$THREAD" >/dev/null 2>&1; then
  # keeps the other keys (tts: the voice engine, set with `talkback.py engine`)
  python3 -c 'import json,sys; p=sys.argv[1]
try: c=json.load(open(p))
except Exception: c={}
c["thread"]=sys.argv[2]; open(p,"w").write(json.dumps(c)+"\n")' "$RT/config.json" "$THREAD"
else
  echo "warning: no door thread for this Mac (memory/door/${DOOR_MACHINE:-$MID}/thread), kept $(cat "$RT/config.json" 2>/dev/null)" >&2
fi

# Remove the old standalone app: two listeners would both wake on "Pushkin".
launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null || true
pkill -f "Pushkin Voice.app/Contents/MacOS/PushkinVoice" 2>/dev/null || true
rm -f "$PLIST"; rm -rf "$APP"
if pgrep -xq Yap; then
  # Yap restarts the engine it hosts when it exits; quitting Yap reloads everything.
  osascript -e 'quit app "Yap"' 2>/dev/null || pkill -x Yap || true
  for _ in {1..20}; do pgrep -xq Yap || break; sleep 0.25; done
fi
open -a Yap 2>/dev/null || echo "Yap is not installed: build it from the yap repo (./install.sh)"
echo "engine installed at $RT, hosted by Yap"

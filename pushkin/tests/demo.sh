#!/bin/zsh
# Record a demo of the INSTALLED app: it is pointed at the BlackHole loopback for the take, a
# spoken clip plays into it, the screen (menu bar) and the loopback audio (clip + cues) are
# recorded, then the app goes back to the real microphone. Sends ONE real message to the door.
set -e
cd "$(dirname "$0")/.."
OUT=${1:-build/demo}
mkdir -p $OUT
LABEL=gui/$(id -u)/com.talkartech.pushkin-voice
LOG=~/Library/Logs/PushkinVoice.log
[[ "$(SwitchAudioSource -c -t output)" == "BlackHole 2ch" ]] || { echo "default output must be BlackHole 2ch"; exit 1; }

say -v Daniel -o $OUT/clip.aiff "Pushkin. [[slnc 700]] This is a test of the new voice front door. No action needed. Over."
ffmpeg -loglevel error -y -i $OUT/clip.aiff -ar 16000 -ac 1 -af "adelay=1000,apad=pad_dur=1" $OUT/clip.wav

launchctl setenv PUSHKIN_DEVICE "BlackHole 2ch"
launchctl kickstart -k $LABEL
trap 'launchctl unsetenv PUSHKIN_DEVICE; launchctl kickstart -k '$LABEL'' EXIT
n=$(wc -l < $LOG)
until tail -n +$((n+1)) $LOG | grep -q "state listening"; do sleep 0.3; done
sleep 1

ffmpeg -loglevel error -y -f avfoundation -capture_cursor 0 -framerate 30 -i "Capture screen 0:BlackHole 2ch" \
  -c:v h264_videotoolbox -b:v 12M -c:a aac $OUT/raw.mov &
FF=$!
sleep 2
n=$(wc -l < $LOG)
afplay $OUT/clip.wav
until tail -n +$((n+1)) $LOG | grep -qE "sent \(|cancelled|error"; do sleep 0.2; done
sleep 1.2
osascript -e 'tell application "System Events" to tell process "PushkinVoice" to click menu bar item 1 of menu bar 1' >/dev/null
sleep 3
osascript -e 'tell application "System Events" to key code 53' >/dev/null
sleep 0.5
kill -INT $FF; wait $FF || true
tail -n +$((n+1)) $LOG

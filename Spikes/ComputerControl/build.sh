#!/bin/zsh
# Builds the computer-control spike as its own binary. Not part of Yap.app (build.sh compiles
# Sources/*.swift only), so dictation is untouched. Reuses Yap's Vocabulary for Whisper spelling.
set -e
cd "$(dirname "$0")"
mkdir -p .build
swiftc -O main.swift ../../Sources/Vocabulary.swift -o .build/yap-control
echo "built Spikes/ComputerControl/.build/yap-control"

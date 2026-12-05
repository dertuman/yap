#!/bin/zsh
set -e
cd "$(dirname "$0")"
TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
swiftc Sources/Stats.swift Sources/History.swift Sources/Settings.swift Sources/Wav.swift \
    Tests/StatsTests.swift -o "$TEST_DIR/StatsTests"
"$TEST_DIR/StatsTests"
swiftc Sources/ChatStyle.swift Tests/ChatStyleTests.swift -o "$TEST_DIR/ChatStyleTests"
"$TEST_DIR/ChatStyleTests"
swiftc Sources/Vocabulary.swift Tests/VocabularyTests.swift -o "$TEST_DIR/VocabularyTests"
swiftc Sources/SpeechAPI.swift Sources/Transcriber.swift Sources/Vocabulary.swift Sources/Wav.swift \
    Tests/SpeechAPITests.swift -o "$TEST_DIR/SpeechAPITests"
"$TEST_DIR/SpeechAPITests"
"$TEST_DIR/VocabularyTests"
swiftc Sources/Conversation.swift Sources/AX.swift Sources/Agent.swift Sources/Meetings.swift Sources/Overlay.swift \
    Sources/Pushkin.swift Sources/SentCue.swift Sources/Vocabulary.swift Sources/Settings.swift Tests/RouterTests.swift -o "$TEST_DIR/RouterTests"
"$TEST_DIR/RouterTests"
node --test callpilot/vocab.test.mjs

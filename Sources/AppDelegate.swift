import AppKit
import AVFoundation
import ApplicationServices

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let recorder = Recorder()
    private let transcriber = Transcriber()
    private lazy var speechAPI = SpeechAPI(transcriber: transcriber)
    private let paster = Paster()
    private var hotKey: HotKey?
    private var statusItem: NSStatusItem!
    private var hintItem: NSMenuItem!
    private var soundsItem: NSMenuItem!
    private var chatStyleItem: NSMenuItem!
    private var triggerItems: [NSMenuItem] = []
    private var accessItem: NSMenuItem!
    private var historyMenu: NSMenu!
    private var statsMenu: NSMenu!
    private let stats = Stats.shared
    private var player: NSSound?
    private let copilot = CallCopilot()
    private var callItem: NSMenuItem!
    private var callStatusItem: NSMenuItem!
    private let pushkin = PushkinHost()
    private var pushkinItem: NSMenuItem!
    private var pushkinMenu: NSMenu!
    private var conversation: Conversation!
    private var baseIcon: (name: String, tint: NSColor?) = ("mic", nil)

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Variable length: Pushkin briefly shows "Sent" or "Discarded" next to the icon.
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        setIcon("mic")
        statusItem.menu = buildMenu()
        refreshMenu()

        AVCaptureDevice.requestAccess(for: .audio) { _ in }
        promptForTriggerAccess()

        transcriber.startServer()
        speechAPI.start()  // the same whisper and vocabulary for every other mic on this Mac (port 8766)
        installHotKey()

        copilot.onChange = { [weak self] in self?.refreshCallState() }
        copilot.startPolling()

        pushkin.onChange = { [weak self] in self?.refreshPushkin() }
        conversation = Conversation(host: pushkin)
        // Door mode has no conversation overlay of its own: flash "Sent" there too.
        pushkin.onSent = { [weak self] text in
            guard let self, !self.pushkin.conversation, let overlay = self.conversation?.overlay else { return }
            overlay.show(heard: text, answer: "Sent", state: .idle)
            overlay.hide(after: 2.5)
        }
        conversation?.overlay.onSend = { [weak self] in self?.sendPushkinTurn() }
        conversation?.overlay.onDrop = { [weak self] in self?.dropPushkinTurn(by: "panel") }
        pushkin.onDelivered = { [weak self] ok, text in self?.showDelivery(ok: ok, text: text) }
        pushkin.onDropped = { [weak self] text in
            guard let overlay = self?.conversation?.overlay else { return }
            overlay.show(heard: text, answer: "Dropped, nothing sent. Pushkin menu: Send Dropped Words", state: .idle)
            overlay.hide(after: 8)
        }
        // Escape cancels a request being recorded. Seen, not swallowed: the front app gets it too.
        escMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] e in
            if e.keyCode == 53 { DispatchQueue.main.async { self?.dropPushkinTurn(by: "escape") } }
        }
        // Silent tests press Send and Cancel through the same path as the hotkey and Escape.
        let dnc = DistributedNotificationCenter.default()
        dnc.addObserver(forName: .init("com.alexk.yap.pushkin.send"), object: nil, queue: .main) { [weak self] _ in
            self?.sendPushkinTurn()
        }
        dnc.addObserver(forName: .init("com.alexk.yap.pushkin.drop"), object: nil, queue: .main) { [weak self] _ in
            self?.dropPushkinTurn(by: "test")
        }
        dnc.addObserver(forName: .init("com.alexk.yap.pushkin.resend"), object: nil, queue: .main) { [weak self] _ in
            self?.pushkin.resendDropped()
        }
        pushkin.start()
    }

    private func refreshCallState() {
        DispatchQueue.main.async {
            let on = self.copilot.capturing
            // A call is talk, not instructions: Pushkin stays asleep while it is captured.
            if on { self.pushkin.hold("call") } else { self.pushkin.release("call") }
            self.callItem.title = on ? "End Call" : "Start Call Copilot"
            self.callStatusItem.isHidden = self.copilot.lastError == nil
            self.callStatusItem.title = self.copilot.lastError ?? ""
            self.setIcon(on ? "waveform.circle.fill" : "mic", tint: on ? .systemOrange : nil)
        }
    }

    @objc private func toggleCall() {
        copilot.toggleCall()
    }

    @objc private func openCommandCenter() {
        copilot.openCommandCenter()
    }

    /// The trigger needs Input Monitoring. Pasting the result needs Accessibility.
    private func promptForTriggerAccess() {
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        AXIsProcessTrustedWithOptions(options)
        if !CGPreflightListenEventAccess() { _ = CGRequestListenEventAccess() }
        if !CGPreflightPostEventAccess() { _ = CGRequestPostEventAccess() }
    }

    func applicationWillTerminate(_ notification: Notification) {
        pushkin.stop()
        speechAPI.stop()
        transcriber.stopServer()
        copilot.shutdown()
    }

    private func buildMenu() -> NSMenu {
        let menu = NSMenu()

        hintItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        hintItem.isEnabled = false
        menu.addItem(hintItem)
        accessItem = NSMenuItem(title: "Open Accessibility Settings", action: #selector(openAccessibility), keyEquivalent: "")
        accessItem.target = self
        menu.addItem(accessItem)
        menu.addItem(.separator())

        callItem = NSMenuItem(title: "Start Call Copilot", action: #selector(toggleCall), keyEquivalent: "")
        callItem.target = self
        callItem.toolTip = "Transcribe your mic and the Mac's audio locally, map the call into topics and send decisions to your agent."
        menu.addItem(callItem)
        let center = NSMenuItem(title: "Open Command Center", action: #selector(openCommandCenter), keyEquivalent: "")
        center.target = self
        menu.addItem(center)
        callStatusItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
        callStatusItem.isEnabled = false
        callStatusItem.isHidden = true
        menu.addItem(callStatusItem)
        menu.addItem(.separator())

        pushkinMenu = NSMenu()
        pushkinMenu.delegate = self
        pushkinItem = NSMenuItem(title: "Pushkin", action: nil, keyEquivalent: "")
        pushkinItem.submenu = pushkinMenu
        pushkinItem.toolTip = "Say \u{201C}Pushkin\u{201D}, speak, end with \u{201C}over\u{201D}. Sent to your agent. Paused while you dictate."
        menu.addItem(pushkinItem)
        menu.addItem(.separator())

        let triggerMenu = NSMenu()
        for key in TriggerKey.allCases {
            let item = NSMenuItem(title: key.title, action: #selector(selectTriggerKey(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = key
            triggerMenu.addItem(item)
            triggerItems.append(item)
        }
        let triggerItem = NSMenuItem(title: "Trigger Key", action: nil, keyEquivalent: "")
        triggerItem.submenu = triggerMenu
        menu.addItem(triggerItem)

        soundsItem = NSMenuItem(title: "Start / Stop Sounds", action: #selector(toggleSounds), keyEquivalent: "")
        soundsItem.target = self
        menu.addItem(soundsItem)

        chatStyleItem = NSMenuItem(title: "Chat Style", action: #selector(toggleChatStyle), keyEquivalent: "")
        chatStyleItem.target = self
        chatStyleItem.toolTip = "Write like a chat message: your slang, no ¿ ¡ or closing periods, lowercase starts.\nHold \u{2325} to edit the style files."
        menu.addItem(chatStyleItem)
        let editStyle = NSMenuItem(title: "Edit Chat Style\u{2026}", action: #selector(editChatStyle), keyEquivalent: "")
        editStyle.target = self
        editStyle.keyEquivalentModifierMask = .option
        editStyle.isAlternate = true
        menu.addItem(editStyle)
        let vocabulary = NSMenuItem(title: "Edit Vocabulary\u{2026}", action: #selector(editVocabulary), keyEquivalent: "")
        vocabulary.target = self
        vocabulary.toolTip = "Names Yap should spell your way, and fixes like aurita -> ahorita.\nEdits apply on the next dictation."
        menu.addItem(vocabulary)

        historyMenu = NSMenu()
        historyMenu.delegate = self
        let historyItem = NSMenuItem(title: "History", action: nil, keyEquivalent: "")
        historyItem.submenu = historyMenu
        menu.addItem(historyItem)

        statsMenu = NSMenu()
        statsMenu.delegate = self
        let statsItem = NSMenuItem(title: "Stats", action: nil, keyEquivalent: "")
        statsItem.submenu = statsMenu
        menu.addItem(statsItem)

        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit Yap", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        return menu
    }

    @objc private func openAccessibility() {
        guard let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") else { return }
        NSWorkspace.shared.open(url)
    }

    private func refreshMenu() {
        let key = Settings.shared.triggerKey
        let listening = hotKey?.isActive == true
        let canPaste = AXIsProcessTrusted() || CGPreflightPostEventAccess()
        if !listening {
            hintItem.title = "Trigger key needs Accessibility access"
        } else if !canPaste {
            hintItem.title = "Enable Accessibility so the text can be pasted"
        } else {
            hintItem.title = "Hold or tap \(key.title) to dictate"
        }
        accessItem.isHidden = listening && canPaste
        for item in triggerItems {
            item.state = (item.representedObject as? TriggerKey) == key ? .on : .off
        }
        soundsItem.state = Settings.shared.soundsEnabled ? .on : .off
        chatStyleItem.state = Settings.shared.chatStyleEnabled ? .on : .off
    }

    @objc private func selectTriggerKey(_ sender: NSMenuItem) {
        guard
            let key = sender.representedObject as? TriggerKey,
            key != Settings.shared.triggerKey
        else { return }
        // The old tap is about to disappear, so drop any recording it started.
        cancelRecording()
        Settings.shared.triggerKey = key
        installHotKey()
        refreshMenu()
    }

    @objc private func toggleSounds() {
        Settings.shared.soundsEnabled.toggle()
        refreshMenu()
        // Let them hear what they just switched on.
        if Settings.shared.soundsEnabled { Chime.shared.recordingStarted() }
    }

    @objc private func toggleChatStyle() {
        Settings.shared.chatStyleEnabled.toggle()
        refreshMenu()
    }

    @objc private func editChatStyle() {
        _ = ChatStyle.load()
        NSWorkspace.shared.activateFileViewerSelecting([ChatStyle.promptURL, ChatStyle.wordsURL])
    }

    @objc private func editVocabulary() {
        _ = Vocabulary.load()
        NSWorkspace.shared.open(Vocabulary.wordsURL)
    }

    // The event tap fails until Accessibility is granted; keep retrying so no relaunch is needed.
    private func installHotKey() {
        hotKey?.stop()
        hotKey = HotKey(
            key: Settings.shared.triggerKey,
            onStart: { [weak self] in self?.beginRecording() },
            onStop: { [weak self] in self?.endRecording() },
            onCancel: { [weak self] in self?.cancelRecording() }
        )
        // While Pushkin records a request, a tap of the same key sends it instead of dictating.
        hotKey?.intercept = { [weak self] in self?.pushkinRecording ?? false }
        hotKey?.onIntercept = { [weak self] in self?.sendPushkinTurn() }
        if hotKey?.isActive != true {
            hotKey = nil
            DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
                // A pending retry must not stomp a tap that has since come up.
                guard let self, self.hotKey == nil else { return }
                self.installHotKey()
            }
        }
        refreshMenu()
    }

    private var escMonitor: Any?

    /// Pushkin is recording a request (after the wake word): keys decide when it is sent.
    private var pushkinRecording: Bool { pushkin.conversation && pushkin.state == .awake }

    private func sendPushkinTurn() {
        guard pushkinRecording else { return }
        pushkin.sendNow()
        conversation?.overlay.show(heard: nil, answer: "Sending", state: .working)
    }

    private func dropPushkinTurn(by: String) {
        guard pushkinRecording else { return }
        pushkin.dropTurn(by: by)
    }

    /// Every message to the door ends in one of two visible outcomes: "Pushkin has it" on the
    /// panel, or a notification that stays in Notification Centre when it never reached the thread.
    private func showDelivery(ok: Bool, text: String) {
        if let overlay = conversation?.overlay {
            overlay.show(heard: nil, answer: ok ? "Pushkin has it" : "Not delivered to Pushkin", state: .idle)
            overlay.hide(after: ok ? 2.5 : 8)
        }
        if !ok { Notify.post(title: "Pushkin did not get your message", body: text) }
    }

    private func beginRecording() {
        // First, before anything is said: nothing of this dictation may wake Pushkin.
        pushkin.hold("dictation")
        paster.rememberTarget()
        do {
            try recorder.start()
            Chime.shared.recordingStarted()
            setIcon("mic.fill", tint: .systemRed)
        } catch {
            NSSound.beep()
            setIcon("mic")
        }
    }

    private func endRecording() {
        let recording = recorder.stop()
        pushkin.release("dictation")
        Chime.shared.recordingStopped()
        guard let wav = recording else {
            setIcon("mic")
            return
        }
        setIcon("ellipsis.circle")
        // Capture now: the next recording can overwrite the temporary WAV.
        let duration = Wav.duration(of: wav)
        let staged = History.shared.stage(wav)
        let style = Settings.shared.chatStyleEnabled ? ChatStyle.load() : nil
        let vocabulary = Vocabulary.load()
        transcriber.transcribe(wav, prompt: vocabulary.prompt(before: style?.prompt)) { [weak self] raw in
            DispatchQueue.main.async {
                let text = raw.map { vocabulary.apply($0) }.map { style?.apply($0) ?? $0 }
                if let text, !text.isEmpty {
                    self?.stats.record(text: text, duration: duration)
                    if self?.paster.paste(text) != true { NSSound.beep() }
                    if let staged { History.shared.commit(staged, text: text) }
                } else {
                    if let staged { History.shared.discard(staged) }
                    NSSound.beep()
                }
                self?.setIcon("mic")
            }
        }
    }

    private func cancelRecording() {
        recorder.cancel()
        pushkin.release("dictation")
        setIcon("mic")
    }

    private func refreshPushkin() {
        pushkinItem.title = pushkin.title
        renderIcon()
    }

    private func updatePushkinMenu(_ menu: NSMenu) {
        menu.removeAllItems()
        let last = NSMenuItem(title: pushkin.lastTitle, action: nil, keyEquivalent: "")
        last.isEnabled = false
        menu.addItem(last)
        guard pushkin.installed else { return }
        menu.addItem(.separator())
        let listen = NSMenuItem(title: "Listen for \u{201C}Pushkin\u{201D}", action: #selector(togglePushkin), keyEquivalent: "p")
        listen.keyEquivalentModifierMask = [.control, .option, .command]
        listen.target = self
        listen.state = pushkin.muted ? .off : .on
        menu.addItem(listen)
        let auto = NSMenuItem(title: "Send After a Pause", action: #selector(togglePushkinAutoSend), keyEquivalent: "")
        auto.target = self
        if pushkin.conversation {
            auto.state = pushkin.turnOnPause ? .on : .off
            auto.toolTip = "On: a pause that sounds finished sends (about 1 s). Keep talking within 3 s and it carries on.\nOff: only \u{201C}over\u{201D}, \u{201C}roger\u{201D} or the send key ends it."
        } else {
            auto.state = pushkin.autoSend ? .on : .off
            auto.toolTip = "On: 8 s of quiet sends without \u{201C}over\u{201D}.\nOff: only \u{201C}over\u{201D} ends it, or 2 minutes of quiet after a closing sound."
        }
        menu.addItem(auto)
        let convo = NSMenuItem(title: "Conversation Mode", action: #selector(togglePushkinConversation), keyEquivalent: "")
        convo.target = self
        convo.state = pushkin.conversation ? .on : .off
        convo.toolTip = "On: Pushkin answers and acts on this Mac (calendar, apps, Chrome).\nOff: everything is sent to your agent."
        menu.addItem(convo)
        let talk = NSMenuItem(title: "Talk Back", action: nil, keyEquivalent: "")
        let talkMenu = NSMenu()
        for (mode, title) in PushkinHost.talkbackModes {
            let item = NSMenuItem(title: title, action: #selector(setPushkinTalkback(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = mode
            item.state = pushkin.talkback == mode ? .on : .off
            talkMenu.addItem(item)
        }
        talkMenu.addItem(.separator())
        let voiceHeader = NSMenuItem(title: "Voice", action: nil, keyEquivalent: "")
        voiceHeader.isEnabled = false
        talkMenu.addItem(voiceHeader)
        for (sid, name) in PushkinHost.voices {
            let item = NSMenuItem(title: name, action: #selector(setPushkinVoice(_:)), keyEquivalent: "")
            item.target = self
            item.tag = sid
            item.state = pushkin.voice == sid ? .on : .off
            item.indentationLevel = 1
            talkMenu.addItem(item)
        }
        talk.submenu = talkMenu
        talk.toolTip = "Questions Only: replies to questions or \u{201C}tell me\u{201D} are read aloud.\nSay \u{201C}stop\u{201D} to cut it off."
        menu.addItem(talk)
        let sentSound = NSMenuItem(title: "Sound When Sent", action: #selector(togglePushkinSentSound), keyEquivalent: "")
        sentSound.target = self
        sentSound.state = Settings.shared.sentSoundEnabled ? .on : .off
        sentSound.toolTip = "A short sound when a request is sent (a finished pause, \u{201C}over and out\u{201D} or the send key).\nMuted Mac: the screen still shows Sent."
        menu.addItem(sentSound)
        if Settings.shared.sentSoundEnabled { menu.addItem(sentVolumeItem()) }
        if pushkin.speaking {
            let stop = NSMenuItem(title: "Stop Speaking", action: #selector(stopPushkinSpeaking), keyEquivalent: "")
            stop.target = self
            menu.addItem(stop)
        }
        if pushkin.lastDropped != nil {
            let resend = NSMenuItem(title: "Send Dropped Words", action: #selector(resendPushkinDropped), keyEquivalent: "")
            resend.target = self
            resend.toolTip = pushkin.lastDropped
            menu.addItem(resend)
        }
        let hour = NSMenuItem(title: "Mute for 1 Hour", action: #selector(mutePushkinHour), keyEquivalent: "")
        hour.target = self
        menu.addItem(hour)
        let log = NSMenuItem(title: "Open Log", action: #selector(openPushkinLog), keyEquivalent: "")
        log.target = self
        menu.addItem(log)
    }

    /// The sent sound's own level, as a slider row inside the menu.
    private func sentVolumeItem() -> NSMenuItem {
        let slider = NSSlider(value: Double(Settings.shared.sentSoundVolume), minValue: 0, maxValue: 1,
                              target: self, action: #selector(setSentVolume(_:)))
        slider.isContinuous = false
        slider.controlSize = .small
        slider.toolTip = "Volume of the sent sound, relative to the Mac\u{2019}s volume"
        slider.setAccessibilityLabel("Sent sound volume")
        let icon = NSImageView(image: NSImage(systemSymbolName: "speaker.wave.1", accessibilityDescription: nil) ?? NSImage())
        icon.contentTintColor = .secondaryLabelColor
        let row = NSStackView(views: [icon, slider])
        row.spacing = 6
        row.edgeInsets = NSEdgeInsets(top: 2, left: 20, bottom: 2, right: 14)
        row.frame = NSRect(x: 0, y: 0, width: 220, height: 24)
        let item = NSMenuItem()
        item.view = row
        return item
    }

    @objc private func setSentVolume(_ sender: NSSlider) {
        Settings.shared.sentSoundVolume = Float(sender.doubleValue)
        SentCue.shared.preview()
    }

    @objc private func togglePushkinSentSound() { Settings.shared.sentSoundEnabled.toggle() }
    @objc private func togglePushkin() { pushkin.toggleMute() }
    @objc private func togglePushkinAutoSend() {
        if pushkin.conversation { pushkin.turnOnPause.toggle() } else { pushkin.autoSend.toggle() }
    }
    @objc private func togglePushkinConversation() { pushkin.conversation.toggle() }
    @objc private func setPushkinTalkback(_ sender: NSMenuItem) {
        if let mode = sender.representedObject as? String { pushkin.talkback = mode }
    }
    @objc private func setPushkinVoice(_ sender: NSMenuItem) { pushkin.voice = sender.tag }
    @objc private func stopPushkinSpeaking() { pushkin.stopSpeaking() }
    @objc private func mutePushkinHour() { pushkin.muteForAnHour() }
    @objc private func resendPushkinDropped() { pushkin.resendDropped() }
    @objc private func openPushkinLog() { pushkin.openLog() }

    @objc private func toggleHistory() {
        Settings.shared.historyEnabled.toggle()
    }

    @objc private func copyEntryText(_ sender: NSMenuItem) {
        guard let entry = sender.representedObject as? HistoryEntry else { return }
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        pasteboard.setString(entry.text, forType: .string)
    }

    @objc private func playEntryAudio(_ sender: NSMenuItem) {
        guard let entry = sender.representedObject as? HistoryEntry else { return }
        player?.stop()
        player = NSSound(contentsOf: History.shared.audioURL(for: entry), byReference: true)
        player?.play()
    }

    @objc private func clearHistory() {
        History.shared.clear()
    }

    @objc private func resetStats() {
        stats.reset()
    }

    private func setIcon(_ name: String, tint: NSColor? = nil) {
        baseIcon = (name, tint)
        renderIcon()
    }

    private func renderIcon() {
        // Between dictations, the menu bar shows a call being captured, or what Pushkin is doing.
        var (name, tint) = baseIcon
        if name == "mic" && tint == nil {
            if copilot.capturing {
                name = "waveform.circle.fill"
                tint = .systemOrange
            } else if let icon = pushkin.icon {
                (name, tint) = icon
            }
        }
        let flash = pushkin.flashText.map { " " + $0 } ?? ""
        DispatchQueue.main.async {
            self.statusItem.button?.title = flash
            var image = NSImage(systemSymbolName: name, accessibilityDescription: "Yap")
            if let tint {
                image = image?.withSymbolConfiguration(.init(paletteColors: [tint]))
            } else {
                image?.isTemplate = true
            }
            self.statusItem.button?.image = image
        }
    }
}

// Rebuild submenus when they open to show the latest dictations and totals.
extension AppDelegate: NSMenuDelegate {
    func menuNeedsUpdate(_ menu: NSMenu) {
        if menu === statsMenu {
            updateStatsMenu(menu)
            return
        }
        if menu === pushkinMenu {
            updatePushkinMenu(menu)
            return
        }
        guard menu === historyMenu else { return }
        menu.removeAllItems()

        let toggle = NSMenuItem(title: "Save History", action: #selector(toggleHistory), keyEquivalent: "")
        toggle.target = self
        toggle.state = Settings.shared.historyEnabled ? .on : .off
        menu.addItem(toggle)

        let entries = History.shared.entries
        guard !entries.isEmpty else {
            let empty = NSMenuItem(title: "No Dictations Yet", action: nil, keyEquivalent: "")
            empty.isEnabled = false
            menu.addItem(.separator())
            menu.addItem(empty)
            return
        }

        menu.addItem(.separator())
        for entry in entries.prefix(20) {
            // One row per dictation: click it and the text is on the clipboard.
            // Holding option swaps the row for a play button for the recording.
            let tooltip = "\(entry.text)\n\n\(dateLabel(entry.date))  ·  \(durationLabel(entry.duration))\nHold \u{2325} to play the recording"
            let item = NSMenuItem(title: shortTitle(entry.text), action: #selector(copyEntryText(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = entry
            item.toolTip = tooltip
            menu.addItem(item)

            let play = NSMenuItem(title: "\u{25B6}\u{FE0E}  \(shortTitle(entry.text, max: 46))", action: #selector(playEntryAudio(_:)), keyEquivalent: "")
            play.target = self
            play.representedObject = entry
            play.keyEquivalentModifierMask = .option
            play.isAlternate = true
            play.toolTip = tooltip
            menu.addItem(play)
        }
        menu.addItem(.separator())
        let clear = NSMenuItem(title: "Clear History", action: #selector(clearHistory), keyEquivalent: "")
        clear.target = self
        menu.addItem(clear)
    }

    private func updateStatsMenu(_ menu: NSMenu) {
        menu.removeAllItems()
        let totals = stats.totals
        let formatter = NumberFormatter()
        formatter.numberStyle = .decimal
        func number(_ value: Int) -> String {
            formatter.string(from: NSNumber(value: value)) ?? String(value)
        }
        let time = DateComponentsFormatter()
        time.allowedUnits = totals.duration >= 3600 ? [.hour, .minute] : [.minute, .second]
        time.unitsStyle = .abbreviated
        time.zeroFormattingBehavior = .dropAll
        let rows = [
            ("\(number(totals.words)) words", "Words in successfully transcribed dictations."),
            ("\(number(totals.characters)) characters", "Includes spaces and punctuation."),
            ("\(number(totals.recordings)) recordings", "Successfully transcribed recordings only."),
            ("\(time.string(from: totals.duration) ?? "0s") recorded", "Time spent recording successful dictations.")
        ]
        for (title, tooltip) in rows {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.isEnabled = false
            item.toolTip = tooltip
            menu.addItem(item)
        }
        menu.addItem(.separator())
        let reset = NSMenuItem(title: "Reset Stats", action: #selector(resetStats), keyEquivalent: "")
        reset.target = self
        reset.toolTip = "Reset totals to zero. Saved history is kept. Totals continue with Save History off."
        reset.isEnabled = totals.recordings > 0
        menu.addItem(reset)
    }

    private func shortTitle(_ text: String, max: Int = 50) -> String {
        let flat = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return flat.count <= max ? flat : String(flat.prefix(max - 1)) + "\u{2026}"
    }

    private func dateLabel(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        formatter.doesRelativeDateFormatting = true
        return formatter.string(from: date)
    }

    private func durationLabel(_ duration: TimeInterval) -> String {
        let seconds = Int(duration.rounded())
        return seconds < 60 ? "\(seconds)s" : "\(seconds / 60)m \(seconds % 60)s"
    }
}

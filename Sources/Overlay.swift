import AppKit

/// Pushkin's small panel under the menu bar: what was heard (gray) and the answer or current step.
/// It never takes focus, so the agent's clicks and keys still land in the app being driven.
final class Overlay {
    enum State { case idle, listening, working, confirm }

    private var panel: NSPanel?
    private let heardField = NSTextField(labelWithString: "")
    private let answerField = NSTextField(labelWithString: "")
    private let listField = NSTextField(labelWithString: "")
    private let sendButton = NSButton(title: "Send", target: nil, action: nil)
    private let dropButton = NSButton(title: "", target: nil, action: nil)
    private let controls = NSStackView()
    private var hideWork: DispatchWorkItem?
    private var heard = ""
    /// The panel's Send and X while a request is being recorded (same as the hotkey and Escape).
    var onSend: (() -> Void)?
    var onDrop: (() -> Void)?

    var enabled: Bool { UserDefaults.standard.object(forKey: "pushkinOverlay") as? Bool ?? true }

    private func build() -> NSPanel {
        let p = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 380, height: 60),
                        styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: true)
        p.level = .statusBar
        p.isFloatingPanel = true
        p.hidesOnDeactivate = false
        p.ignoresMouseEvents = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        p.backgroundColor = .clear
        p.isOpaque = false
        p.hasShadow = true

        let bg = NSVisualEffectView()
        bg.material = .hudWindow
        bg.state = .active
        bg.wantsLayer = true
        bg.layer?.cornerRadius = 10
        bg.layer?.masksToBounds = true
        bg.layer?.borderWidth = 1.5
        bg.layer?.borderColor = NSColor.clear.cgColor

        heardField.font = .systemFont(ofSize: 12)
        heardField.textColor = .secondaryLabelColor
        answerField.font = .systemFont(ofSize: 13, weight: .medium)
        answerField.textColor = .labelColor
        listField.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        listField.textColor = .labelColor
        for f in [heardField, answerField, listField] {
            f.lineBreakMode = .byTruncatingTail
            f.maximumNumberOfLines = f === listField ? 5 : 1
            f.cell?.truncatesLastVisibleLine = true
            // Long text truncates inside the panel instead of widening the stack past its insets.
            f.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            f.preferredMaxLayoutWidth = 356
        }
        sendButton.bezelStyle = .rounded
        sendButton.keyEquivalent = ""
        sendButton.target = self
        sendButton.action = #selector(sendClicked)
        sendButton.title = "Send (\(Settings.shared.triggerKey.title))"
        dropButton.bezelStyle = .rounded
        dropButton.image = NSImage(systemSymbolName: "xmark", accessibilityDescription: "Cancel")
        dropButton.toolTip = "Cancel (Esc)"
        dropButton.target = self
        dropButton.action = #selector(dropClicked)
        controls.orientation = .horizontal
        controls.spacing = 6
        controls.setViews([sendButton, dropButton], in: .leading)
        controls.isHidden = true
        let stack = NSStackView(views: [heardField, answerField, listField, controls])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 3
        stack.edgeInsets = NSEdgeInsets(top: 9, left: 12, bottom: 9, right: 12)
        stack.translatesAutoresizingMaskIntoConstraints = false
        bg.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: bg.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: bg.trailingAnchor),
            stack.topAnchor.constraint(equalTo: bg.topAnchor),
            stack.bottomAnchor.constraint(equalTo: bg.bottomAnchor),
            stack.widthAnchor.constraint(equalToConstant: 380),
        ])
        p.contentView = bg
        return p
    }

    /// nil leaves a line as it was; "" clears it.
    func show(heard: String?, answer: String?, state: State) {
        guard enabled else { return }
        if !Thread.isMainThread { DispatchQueue.main.async { self.show(heard: heard, answer: answer, state: state) }; return }
        let p = panel ?? build()
        panel = p
        hideWork?.cancel()
        if let heard {
            self.heard = heard
            heardField.stringValue = heard
            listField.stringValue = ""
        }
        if let answer { answerField.stringValue = answer }
        heardField.isHidden = heardField.stringValue.isEmpty
        answerField.isHidden = answerField.stringValue.isEmpty
        listField.isHidden = listField.stringValue.isEmpty
        // Send and X only while a request is being recorded; otherwise clicks pass through.
        controls.isHidden = state != .listening
        p.ignoresMouseEvents = state != .listening
        let border: NSColor = state == .confirm ? .systemOrange : .clear
        p.contentView?.layer?.borderColor = border.cgColor
        answerField.textColor = state == .confirm ? .systemOrange : .labelColor
        place(p)
        if !p.isVisible {
            p.alphaValue = 0
            p.orderFrontRegardless()
            NSAnimationContext.runAnimationGroup { $0.duration = 0.12; p.animator().alphaValue = 1 }
        } else {
            p.alphaValue = 1
        }
    }

    func list(_ lines: [String]) {
        DispatchQueue.main.async {
            guard let p = self.panel else { return }
            self.listField.stringValue = lines.joined(separator: "\n")
            self.listField.isHidden = lines.isEmpty
            self.place(p)
        }
    }

    func hide(after seconds: Double) {
        DispatchQueue.main.async {
            self.hideWork?.cancel()
            let work = DispatchWorkItem { [weak self] in
                guard let p = self?.panel, p.isVisible else { return }
                NSAnimationContext.runAnimationGroup({ $0.duration = 0.3; p.animator().alphaValue = 0 }) {
                    if p.alphaValue == 0 {
                        p.orderOut(nil)
                        self?.heardField.stringValue = ""
                        self?.answerField.stringValue = ""
                        self?.listField.stringValue = ""
                    }
                }
            }
            self.hideWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
        }
    }

    @objc private func sendClicked() { onSend?() }
    @objc private func dropClicked() { onDrop?() }

    /// Top right of the screen with the mouse, just under the menu bar.
    private func place(_ p: NSPanel) {
        p.contentView?.layoutSubtreeIfNeeded()
        let size = p.contentView?.fittingSize ?? NSSize(width: 380, height: 60)
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main
        guard let vf = screen?.visibleFrame else { return }
        p.setFrame(NSRect(x: vf.maxX - size.width - 12, y: vf.maxY - size.height - 8, width: size.width, height: size.height), display: true)
    }
}

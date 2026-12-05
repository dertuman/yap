import AVFoundation
import CoreAudio

/// Pushkin's "request received" sound: a soft rising pair, 0.24 s, synthesized here.
/// Played through AVAudioPlayer at its own volume (the menu slider), which scales relative to
/// the Mac's output volume: macOS never plays louder than the system output level.
final class SentCue {
    static let shared = SentCue()

    enum Outcome: Equatable {
        case played(volume: Float)
        case off
        case silentOutput(String)   // muted or zero volume: only the visual cue says "sent"
        case testSink
        case failed
    }

    private lazy var player: AVAudioPlayer? = {
        let p = try? AVAudioPlayer(data: Self.render())
        p?.prepareToPlay()
        return p
    }()

    var duration: TimeInterval { player?.duration ?? 0.24 }

    /// Silent test mode (engine --tts-sink): nothing reaches a speaker, the cue is logged there.
    var testSink: URL? {
        guard let args = UserDefaults.standard.stringArray(forKey: "pushkinArgs"),
              let i = args.firstIndex(of: "--tts-sink"), i + 1 < args.count else { return nil }
        return URL(fileURLWithPath: args[i + 1])
    }

    func play() -> Outcome {
        guard Settings.shared.sentSoundEnabled else { return .off }
        if let sink = testSink {
            let line = String(format: "%.3f yap-sent %.2f\n", Date().timeIntervalSince1970, Settings.shared.sentSoundVolume)
            let url = sink.appendingPathComponent("cues.log")
            if let h = try? FileHandle(forWritingTo: url) {
                h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close()
            } else {
                try? Data(line.utf8).write(to: url)
            }
            return .testSink
        }
        if let why = Self.silentOutput() { return .silentOutput(why) }
        guard let player else { return .failed }
        player.volume = Settings.shared.sentSoundVolume
        player.currentTime = 0
        return player.play() ? .played(volume: player.volume) : .failed
    }

    /// For the menu slider: play at the new level so it can be judged by ear.
    func preview() {
        guard Self.silentOutput() == nil, let player else { return }
        player.volume = Settings.shared.sentSoundVolume
        player.currentTime = 0
        player.play()
    }

    // MARK: output state

    /// Why the default output cannot be heard right now, or nil when it can.
    static func silentOutput() -> String? {
        var dev = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultOutputDevice,
                                              mScope: kAudioObjectPropertyScopeGlobal,
                                              mElement: kAudioObjectPropertyElementMain)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &dev) == noErr,
              dev != 0 else { return nil }
        if let why = silent(dev) { return why }
        guard isVirtual(dev) else { return nil }
        // A virtual default (BlackHole under VolKnob) forwards to a real device: when every real
        // output that is playing is muted or at zero, nothing is heard.
        let real = outputDevices().filter { $0 != dev && !isVirtual($0) && runningSomewhere($0) }
        if !real.isEmpty, real.allSatisfy({ silent($0) != nil }) { return "output muted" }
        // VolKnob keeps the hardware at full and applies its own level, saved here.
        if let gain = UserDefaults(suiteName: "com.volknob.app")?.object(forKey: "gain") as? Double, gain <= 0.001 {
            return "VolKnob volume 0"
        }
        return nil
    }

    private static func silent(_ dev: AudioDeviceID) -> String? {
        var mute = UInt32(0)
        if read(dev, kAudioDevicePropertyMute, element: kAudioObjectPropertyElementMain, into: &mute), mute != 0 {
            return "output muted"
        }
        // Main volume when the device has one, otherwise the loudest channel.
        var levels: [Float32] = []
        for element in [kAudioObjectPropertyElementMain, 1, 2] {
            var v = Float32(0)
            if read(dev, kAudioDevicePropertyVolumeScalar, element: element, into: &v) { levels.append(v) }
            if element == kAudioObjectPropertyElementMain && !levels.isEmpty { break }
        }
        if let loudest = levels.max(), loudest <= 0.001 { return "output volume 0" }
        return nil
    }

    private static func outputDevices() -> [AudioDeviceID] {
        var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices,
                                              mScope: kAudioObjectPropertyScopeGlobal,
                                              mElement: kAudioObjectPropertyElementMain)
        var size = UInt32(0)
        let system = AudioObjectID(kAudioObjectSystemObject)
        guard AudioObjectGetPropertyDataSize(system, &addr, 0, nil, &size) == noErr else { return [] }
        var ids = [AudioDeviceID](repeating: 0, count: Int(size) / MemoryLayout<AudioDeviceID>.size)
        guard AudioObjectGetPropertyData(system, &addr, 0, nil, &size, &ids) == noErr else { return [] }
        return ids.filter { id in
            var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreams,
                                               mScope: kAudioDevicePropertyScopeOutput,
                                               mElement: kAudioObjectPropertyElementMain)
            var n = UInt32(0)
            return AudioObjectGetPropertyDataSize(id, &a, 0, nil, &n) == noErr && n > 0
        }
    }

    private static func isVirtual(_ dev: AudioDeviceID) -> Bool {
        var t = UInt32(0)
        return global(dev, kAudioDevicePropertyTransportType, into: &t)
            && (t == kAudioDeviceTransportTypeVirtual || t == kAudioDeviceTransportTypeAggregate)
    }

    private static func runningSomewhere(_ dev: AudioDeviceID) -> Bool {
        var r = UInt32(0)
        return global(dev, kAudioDevicePropertyDeviceIsRunningSomewhere, into: &r) && r != 0
    }

    private static func global<T: BitwiseCopyable>(_ dev: AudioDeviceID, _ selector: AudioObjectPropertySelector,
                                                   into value: inout T) -> Bool {
        var addr = AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                                              mElement: kAudioObjectPropertyElementMain)
        var size = UInt32(MemoryLayout<T>.size)
        return AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &value) == noErr
    }

    private static func read<T: BitwiseCopyable>(_ dev: AudioDeviceID, _ selector: AudioObjectPropertySelector,
                                element: AudioObjectPropertyElement, into value: inout T) -> Bool {
        var addr = AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioDevicePropertyScopeOutput,
                                              mElement: element)
        guard AudioObjectHasProperty(dev, &addr) else { return false }
        var size = UInt32(MemoryLayout<T>.size)
        return AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &value) == noErr
    }

    // MARK: sound

    /// Two soft mallet notes a fifth apart (C#5 then G#5), each a sine with a quiet octave,
    /// fast attack and exponential decay. Peaks near -9 dBFS before the player's volume.
    private static func render() -> Data {
        let rate = 44100.0
        let total = Int(rate * 0.24)
        var out = [Float](repeating: 0, count: total)
        let notes: [(start: Double, hz: Double, gain: Double, decay: Double)] = [
            (0.000, 554.37, 0.75, 0.045),
            (0.070, 830.61, 1.00, 0.060),
        ]
        for n in notes {
            let s0 = Int(n.start * rate)
            for i in s0..<total {
                let t = Double(i - s0) / rate
                let attack = min(1, t / 0.004)
                let env = attack * exp(-t / n.decay)
                let v = sin(2 * .pi * n.hz * t) + 0.18 * sin(4 * .pi * n.hz * t)
                out[i] += Float(v * env * n.gain * 0.3)
            }
        }
        // Last 20 ms fade to zero so the end never clicks.
        let fade = Int(rate * 0.02)
        for i in 0..<fade { out[total - fade + i] *= Float(1 - Double(i) / Double(fade)) }
        return wav(out, rate: UInt32(rate))
    }

    private static func wav(_ samples: [Float], rate: UInt32) -> Data {
        var d = Data()
        func u32(_ v: UInt32) { withUnsafeBytes(of: v.littleEndian) { d.append(contentsOf: $0) } }
        func u16(_ v: UInt16) { withUnsafeBytes(of: v.littleEndian) { d.append(contentsOf: $0) } }
        let size = UInt32(samples.count * 2)
        d.append(contentsOf: Array("RIFF".utf8)); u32(36 + size)
        d.append(contentsOf: Array("WAVEfmt ".utf8)); u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        d.append(contentsOf: Array("data".utf8)); u32(size)
        let pcm = samples.map { Int16(max(-1, min(1, $0)) * 32767) }
        pcm.withUnsafeBytes { d.append(contentsOf: $0) }
        return d
    }
}

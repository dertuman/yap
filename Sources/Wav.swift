import Foundation

/// 16 kHz mono 16-bit WAV encoding for the recorder.
enum Wav {
    /// Duration of a recording written by this encoder (44-byte header, 16 kHz PCM).
    static func duration(of url: URL) -> TimeInterval {
        let bytes = (try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? Int) ?? 0
        return Double(max(0, bytes - 44)) / 2 / 16000
    }

    static func data(_ samples: [Float]) -> Data {
        let sampleRate: UInt32 = 16000
        let dataSize = UInt32(samples.count * 2)

        var data = Data()
        func append(_ value: UInt32) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }
        func append(_ value: UInt16) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }

        data.append(contentsOf: Array("RIFF".utf8))
        append(36 + dataSize)
        data.append(contentsOf: Array("WAVE".utf8))
        data.append(contentsOf: Array("fmt ".utf8))
        append(UInt32(16))
        append(UInt16(1))          // PCM
        append(UInt16(1))          // mono
        append(sampleRate)
        append(sampleRate * 2)     // byte rate
        append(UInt16(2))          // block align
        append(UInt16(16))         // bits per sample
        data.append(contentsOf: Array("data".utf8))
        append(dataSize)

        var pcm = [Int16](repeating: 0, count: samples.count)
        for (i, sample) in samples.enumerated() {
            pcm[i] = Int16(max(-1, min(1, sample)) * 32767)
        }
        pcm.withUnsafeBytes { data.append(contentsOf: $0) }
        return data
    }

    static func write(_ samples: [Float], to url: URL) throws {
        try data(samples).write(to: url)
    }

    /// Samples of a 16-bit PCM WAV (any header layout: chunks are walked, not assumed), with its
    /// sample rate and channel count. Nil for anything else.
    static func samples(_ data: Data) -> (samples: [Float], rate: Int, channels: Int)? {
        let b = [UInt8](data)
        guard b.count >= 12, b[0..<4] == [0x52, 0x49, 0x46, 0x46][...], b[8..<12] == [0x57, 0x41, 0x56, 0x45][...] else { return nil }
        func u16(_ i: Int) -> Int { Int(b[i]) | Int(b[i + 1]) << 8 }
        func u32(_ i: Int) -> Int { u16(i) | u16(i + 2) << 16 }
        var i = 12, rate = 0, channels = 0, bits = 0, format = 0
        while i + 8 <= b.count {
            let id = String(bytes: b[i..<i + 4], encoding: .ascii) ?? ""
            let size = u32(i + 4)
            let body = i + 8
            if id == "fmt ", body + 16 <= b.count {
                format = u16(body); channels = u16(body + 2); rate = u32(body + 4); bits = u16(body + 14)
            } else if id == "data" {
                guard format == 1 || format == 0xFFFE, bits == 16, channels > 0, rate > 0 else { return nil }
                let end = min(b.count, body + size)
                let frames = (end - body) / (2 * channels)
                var out = [Float](repeating: 0, count: frames)
                for f in 0..<frames {
                    let at = body + f * 2 * channels  // first channel
                    out[f] = Float(Int16(bitPattern: UInt16(b[at]) | UInt16(b[at + 1]) << 8)) / 32768
                }
                return (out, rate, channels)
            }
            i = body + size + (size & 1)
        }
        return nil
    }

    /// True if some stretch of the take is loud enough to be speech. Framed RMS rather than
    /// peak, since the start tick bleeds through the speakers and would supply the peak in an
    /// otherwise empty recording. The bar is the louder of a fixed floor and 8 dB over this
    /// room's own noise, so a hot mic in a loud room does not read as speech.
    static func hasSpeech(_ samples: [Float]) -> Bool {
        let frame = 480                                  // 30ms at 16 kHz
        let skip = min(samples.count, 2048)              // 128ms, where the start tick lands
        var levels: [Double] = []
        var i = skip
        while i + frame <= samples.count {
            var sum = 0.0
            for j in i..<(i + frame) { sum += Double(samples[j]) * Double(samples[j]) }
            levels.append((sum / Double(frame)).squareRoot())
            i += frame
        }
        guard levels.count >= 4 else { return false }

        let noiseFloor = levels.sorted()[levels.count / 10]
        let threshold = max(0.0025, noiseFloor * 2.5)    // -52 dBFS, or 8 dB over the room
        var run = 0
        for level in levels {
            run = level > threshold ? run + 1 : 0
            if run >= 3 { return true }                  // 90ms of speech-level audio
        }
        return false
    }
}

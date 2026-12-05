import Foundation

// The local transcription API: request parsing, who may call it, WAV reading and the speech gate.
// SPEECH_API_LIVE=<wav> also starts it on a spare port against the running whisper-server (8767)
// and posts that file, end to end, without touching the installed Yap.
@main
enum SpeechAPITests {
    static var failures = 0
    static func check(_ ok: Bool, _ what: String) { if !ok { failures += 1; print("FAIL: \(what)") } }

    static func request(_ head: String, _ body: Data = Data()) -> Data { Data(head.utf8) + body }

    static func main() {
        // Parsing: complete, split across reads, bad, too large.
        let body = Data([1, 2, 3, 4])
        let full = request("POST /v1/transcribe?partial=1&x=a%20b HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: https://command.talkartech.com\r\nContent-Length: 4\r\n\r\n", body)
        if case .request(let r) = HTTPRequest.parse(full, maxBody: 100) {
            check(r.method == "POST" && r.path == "/v1/transcribe", "method and path")
            check(r.query["partial"] == "1" && r.query["x"] == "a b", "query: \(r.query)")
            check(r.headers["origin"] == "https://command.talkartech.com", "headers lowercased")
            check(r.body == body, "body")
        } else { check(false, "complete request parses") }
        if case .incomplete = HTTPRequest.parse(full.prefix(full.count - 2), maxBody: 100) {} else { check(false, "body still arriving") }
        if case .incomplete = HTTPRequest.parse(Data("GET /v1/health HTTP/1.1\r\nHost: x".utf8), maxBody: 100) {} else { check(false, "headers still arriving") }
        if case .bad = HTTPRequest.parse(request("NOT HTTP\r\n\r\n"), maxBody: 100) {} else { check(false, "garbage is bad") }
        if case .bad = HTTPRequest.parse(request("POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"), maxBody: 100) {} else { check(false, "chunked refused") }
        if case .tooLarge = HTTPRequest.parse(request("POST / HTTP/1.1\r\nContent-Length: 101\r\n\r\n"), maxBody: 100) {} else { check(false, "too large") }
        if case .request(let r) = HTTPRequest.parse(request("GET /v1/health HTTP/1.1\r\nHost: x\r\n\r\n"), maxBody: 100) {
            check(r.method == "GET" && r.path == "/v1/health" && r.body.isEmpty, "GET without body")
        } else { check(false, "GET parses") }

        // Who may call from a browser.
        check(SpeechAPI.allowed(origin: nil), "local tools (no Origin)")
        check(SpeechAPI.allowed(origin: "https://command.talkartech.com"), "the command centre")
        check(SpeechAPI.allowed(origin: "http://localhost:3001"), "a local dev server")
        check(SpeechAPI.allowed(origin: "http://127.0.0.1:3000"), "loopback dev server")
        check(!SpeechAPI.allowed(origin: "https://evil.example"), "any other site refused")
        check(!SpeechAPI.allowed(origin: "https://command.talkartech.com.evil.example"), "look-alike refused")
        check(!SpeechAPI.allowed(origin: "http://localhost.evil.example"), "localhost look-alike refused")
        check(!SpeechAPI.allowed(origin: "null"), "opaque origin refused")
        let cors = SpeechAPI.corsHeaders(origin: "https://command.talkartech.com")
        check(cors.contains { $0 == ("Access-Control-Allow-Private-Network", "true") }, "Chrome local network header")
        check(cors.contains { $0 == ("Access-Control-Allow-Origin", "https://command.talkartech.com") }, "origin echoed")
        check(SpeechAPI.corsHeaders(origin: "https://evil.example").isEmpty, "no CORS for others")

        // WAV round trip and the speech gate.
        let tone = (0..<16000).map { Float(sin(Double($0) * 2 * .pi * 220 / 16000) * 0.3) }
        let parsed = Wav.samples(Wav.data(tone))
        check(parsed?.rate == 16000 && parsed?.channels == 1 && parsed?.samples.count == 16000, "WAV parses")
        check(abs((parsed?.samples[100] ?? 0) - tone[100]) < 0.001, "samples survive")
        // A steady sound is the room's noise; a burst over quiet is speech.
        check(Wav.hasSpeech([Float](repeating: 0.0005, count: 8000) + tone), "a burst over quiet reads as speech")
        check(!Wav.hasSpeech(tone), "a steady tone is noise")
        check(!Wav.hasSpeech([Float](repeating: 0, count: 16000)), "silence is not speech")
        check(Wav.samples(Data("RIFF....WAVEjunk".utf8)) == nil, "broken WAV refused")
        check(SpeechAPI.dropNonSpeech(" [BLANK_AUDIO]\n Hello\n there (music)") == "Hello there", "non-speech markers")

        if let live = ProcessInfo.processInfo.environment["SPEECH_API_LIVE"] { liveCheck(live) }
        if failures > 0 { print("\(failures) failed"); exit(1) }
        print("SpeechAPI tests passed")
    }

    static func liveCheck(_ path: String) {
        let api = SpeechAPI(transcriber: Transcriber(), port: 18766)
        api.start()
        Thread.sleep(forTimeInterval: 0.5)
        let wav = try! Data(contentsOf: URL(fileURLWithPath: path))
        for origin in ["https://command.talkartech.com", "https://evil.example"] {
            var req = URLRequest(url: URL(string: "http://127.0.0.1:18766/v1/transcribe")!)
            req.httpMethod = "POST"
            req.setValue(origin, forHTTPHeaderField: "Origin")
            req.httpBody = wav
            let done = DispatchSemaphore(value: 0)
            let t0 = Date()
            URLSession.shared.dataTask(with: req) { data, res, _ in
                let status = (res as? HTTPURLResponse)?.statusCode ?? 0
                print("live \(origin): \(status) \(Int(Date().timeIntervalSince(t0) * 1000)) ms \(String(data: data ?? Data(), encoding: .utf8) ?? "")")
                check(origin.contains("evil") ? status == 403 : status == 200, "live status for \(origin)")
                done.signal()
            }.resume()
            done.wait()
        }
        api.stop()
    }
}

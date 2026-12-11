import Foundation
import Network

/// One local transcriber for every microphone on this Mac. Anything that records speech (the
/// command centre's dictation in Chrome, scripts, spikes) posts a 16 kHz WAV here and gets the same
/// text Yap's own dictation would paste: Yap's always-loaded whisper-server (large-v3-turbo, port
/// 8767), the words.txt names in Whisper's prompt, then the words.txt and repos.txt fixes.
///
///   GET  http://127.0.0.1:8766/v1/health          {"ok":true,"ready":true,"model":...}
///   POST http://127.0.0.1:8766/v1/transcribe      body: 16 kHz 16-bit WAV (mono or the first channel)
///        ?partial=1                               a live preview: no retries while the model loads
///        -> {"text":"fixed text","raw":"whisper's text","speech":true,"ms":412,"audio_s":3.2}
///
/// Loopback only. Browsers may call it from the command centre or a local dev server (CORS, with
/// Chrome's local network access header); any other web page is refused, so a site cannot use the
/// Mac's transcriber. Audio and text stay in memory and are never logged.
final class SpeechAPI {
    static let defaultPort: UInt16 = 8766
    static let maxBody = 60 * 1024 * 1024        // about 30 minutes of 16 kHz audio
    static let modelName = "ggml-large-v3-turbo-q5_0"

    private let port: UInt16
    private let transcriber: Transcriber
    private let queue = DispatchQueue(label: "com.alexk.yap.speech-api")
    private var listener: NWListener?
    private var stopped = false

    init(transcriber: Transcriber, port: UInt16 = SpeechAPI.defaultPort) {
        self.transcriber = transcriber
        self.port = port
    }

    func start() {
        stopped = false
        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        params.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: port)!)
        guard let listener = try? NWListener(using: params) else { return retryLater() }
        listener.newConnectionHandler = { [weak self] c in self?.accept(c) }
        listener.stateUpdateHandler = { [weak self] state in
            if case .failed = state { self?.listener?.cancel(); self?.listener = nil; self?.retryLater() }
        }
        listener.start(queue: queue)
        self.listener = listener
    }

    func stop() {
        stopped = true
        listener?.cancel()
        listener = nil
    }

    /// The port can still be held by a Yap that is quitting: try again shortly.
    private func retryLater() {
        queue.asyncAfter(deadline: .now() + 5) { [weak self] in
            guard let self, !self.stopped, self.listener == nil else { return }
            self.start()
        }
    }

    // MARK: connections

    private func accept(_ c: NWConnection) {
        c.start(queue: queue)
        // A client that never finishes its request does not hold a connection forever.
        queue.asyncAfter(deadline: .now() + 60) { if c.state != .cancelled { c.cancel() } }
        read(c, Data())
    }

    private func read(_ c: NWConnection, _ buffer: Data) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 20) { [weak self] data, _, done, error in
            guard let self else { return c.cancel() }
            var buffer = buffer
            if let data { buffer.append(data) }
            switch HTTPRequest.parse(buffer, maxBody: Self.maxBody) {
            case .incomplete:
                if done || error != nil { c.cancel() } else { self.read(c, buffer) }
            case .tooLarge:
                self.respond(c, 413, ["error": "Too long"], origin: nil)
            case .bad:
                self.respond(c, 400, ["error": "Bad request"], origin: nil)
            case .request(let r):
                self.handle(r, c)
            }
        }
    }

    private func handle(_ r: HTTPRequest, _ c: NWConnection) {
        let origin = r.headers["origin"]
        guard Self.allowed(origin: origin) else {
            return respond(c, 403, ["error": "Origin not allowed"], origin: nil)
        }
        switch (r.method, r.path) {
        case ("OPTIONS", _):
            respond(c, 204, nil, origin: origin)
        case ("GET", "/v1/health"), ("GET", "/health"):
            let store = VoiceProfileStore.load()
            whisperReady { [weak self] ready in
                self?.respond(c, 200, ["ok": true, "ready": ready, "engine": "whisper.cpp", "model": Self.modelName,
                                       "vocabulary_terms": Vocabulary.load().terms.count,
                                       "active_profile": store.activeProfileId], origin: origin)
            }
        case ("GET", "/v1/profiles"):
            let store = VoiceProfileStore.load()
            let profiles = store.profiles.map { p -> [String: Any] in
                ["id": p.id, "name": p.name, "description": p.description, "languages": p.languages,
                 "vocabulary": p.vocabulary, "style": p.style, "instructions": p.instructions, "isDefault": p.isDefault]
            }
            respond(c, 200, ["activeProfileId": store.activeProfileId, "profiles": profiles], origin: origin)
        case ("POST", "/v1/profiles"):
            updateProfiles(r, c, origin: origin)
        case ("POST", "/v1/transcribe"):
            transcribe(r, c, origin: origin)
        default:
            respond(c, 404, ["error": "Not found"], origin: origin)
        }
    }

    private func transcribe(_ r: HTTPRequest, _ c: NWConnection, origin: String?) {
        guard let wav = Wav.samples(r.body) else {
            return respond(c, 415, ["error": "Send a 16-bit PCM WAV"], origin: origin)
        }
        guard wav.rate == 16000 else {
            return respond(c, 415, ["error": "Send 16 kHz audio (got \(wav.rate) Hz)"], origin: origin)
        }
        let seconds = Double(wav.samples.count) / 16000
        // Fed silence, Whisper invents "Thank you." The same gate as Yap's own dictation.
        guard Wav.hasSpeech(wav.samples) else {
            return respond(c, 200, ["text": "", "raw": "", "speech": false, "ms": 0, "audio_s": seconds], origin: origin)
        }
        // Mono 16 kHz is what whisper-server reads; re-encode anything else.
        let audio = wav.channels == 1 ? r.body : Wav.data(wav.samples)
        let vocabulary = Vocabulary.load()
        let store = VoiceProfileStore.load()
        let profile = store.resolve(r.query["profile"])
        let partial = r.query["partial"] == "1"
        let started = Date()
        transcriber.transcribe(audio: audio, prompt: vocabulary.prompt(for: profile), retries: partial ? 0 : 60) { [weak self] raw in
            guard let self else { return }
            guard let raw else {
                return self.respond(c, 503, ["error": "Whisper is not ready"], origin: origin)
            }
            let cleaned = Self.dropNonSpeech(raw)
            self.respond(c, 200, ["text": vocabulary.apply(cleaned, profile: profile), "raw": raw, "speech": true,
                                  "profileId": profile.id,
                                  "ms": Int(Date().timeIntervalSince(started) * 1000), "audio_s": seconds],
                         origin: origin)
        }
    }

    private func updateProfiles(_ r: HTTPRequest, _ c: NWConnection, origin: String?) {
        guard let obj = try? JSONSerialization.jsonObject(with: r.body) as? [String: Any] else {
            return respond(c, 400, ["error": "Body must be JSON"], origin: origin)
        }
        var store = VoiceProfileStore.load()
        if let active = obj["activeProfileId"] as? String {
            guard store.profiles.contains(where: { $0.id == active }) else {
                return respond(c, 400, ["error": "Unknown profile"], origin: origin)
            }
            store.activeProfileId = active
            store.save()
        }
        respond(c, 200, ["ok": true, "activeProfileId": store.activeProfileId], origin: origin)
    }

    private func whisperReady(_ done: @escaping (Bool) -> Void) {
        var req = URLRequest(url: URL(string: "http://127.0.0.1:\(Transcriber.port)/")!)
        req.timeoutInterval = 1
        URLSession.shared.dataTask(with: req) { _, res, _ in
            done((res as? HTTPURLResponse)?.statusCode == 200)
        }.resume()
    }

    // MARK: responses

    private func respond(_ c: NWConnection, _ status: Int, _ json: [String: Any]?, origin: String?) {
        let body = json.flatMap { try? JSONSerialization.data(withJSONObject: $0, options: [.sortedKeys]) } ?? Data()
        var head = "HTTP/1.1 \(status) \(Self.reason(status))\r\n"
        if json != nil { head += "Content-Type: application/json; charset=utf-8\r\n" }
        head += "Content-Length: \(body.count)\r\nConnection: close\r\nCache-Control: no-store\r\n"
        for (k, v) in Self.corsHeaders(origin: origin) { head += "\(k): \(v)\r\n" }
        head += "\r\n"
        queue.async {
            c.send(content: Data(head.utf8) + body, completion: .contentProcessed { _ in c.cancel() })
        }
    }

    static func reason(_ status: Int) -> String {
        [200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
         413: "Payload Too Large", 415: "Unsupported Media Type", 503: "Service Unavailable"][status] ?? "Error"
    }

    // MARK: rules (unit tested)

    /// Who may call from a browser. No Origin header: a local tool (curl, a script), allowed.
    static func allowed(origin: String?) -> Bool {
        guard let origin else { return true }
        if origin == "https://command.talkartech.com" || origin == "tauri://localhost" || origin == "http://tauri.localhost" { return true }
        let extra = UserDefaults.standard.stringArray(forKey: "speechAPIOrigins") ?? []
        if extra.contains(origin) { return true }
        guard let url = URL(string: origin), url.scheme == "http", let host = url.host else { return false }
        return host == "localhost" || host == "127.0.0.1"
    }

    static func corsHeaders(origin: String?) -> [(String, String)] {
        guard let origin, allowed(origin: origin) else { return [] }
        return [
            ("Access-Control-Allow-Origin", origin),
            ("Vary", "Origin"),
            ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
            ("Access-Control-Allow-Headers", "Content-Type"),
            ("Access-Control-Allow-Private-Network", "true"),
            ("Access-Control-Max-Age", "600"),
        ]
    }

    /// Whisper marks non-speech as [BLANK_AUDIO], (music) and the like. Segments joined into one line.
    static func dropNonSpeech(_ text: String) -> String {
        text.replacingOccurrences(of: #"\[[^\]]*\]|\([^)]*\)"#, with: " ", options: .regularExpression)
            .components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }.joined(separator: " ")
    }
}

/// Just enough HTTP/1.1 for one request per connection with a Content-Length body.
struct HTTPRequest {
    let method: String
    let path: String
    let query: [String: String]
    let headers: [String: String]   // lowercased names
    let body: Data

    enum Parse {
        case incomplete, bad, tooLarge
        case request(HTTPRequest)
    }

    static func parse(_ data: Data, maxBody: Int) -> Parse {
        guard let split = data.range(of: Data("\r\n\r\n".utf8)) else {
            return data.count > 64 * 1024 ? .bad : .incomplete
        }
        guard let head = String(data: data[data.startIndex..<split.lowerBound], encoding: .utf8) else { return .bad }
        let lines = head.components(separatedBy: "\r\n")
        let parts = lines[0].split(separator: " ")
        guard parts.count == 3, parts[2].hasPrefix("HTTP/1.") else { return .bad }
        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            guard let colon = line.firstIndex(of: ":") else { return .bad }
            headers[line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()] =
                line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
        }
        if headers["transfer-encoding"] != nil { return .bad }
        let length = headers["content-length"].map { Int($0) ?? -1 } ?? 0
        guard length >= 0 else { return .bad }
        guard length <= maxBody else { return .tooLarge }
        let bodyStart = split.upperBound
        guard data.endIndex - bodyStart >= length else { return .incomplete }
        let target = String(parts[1])
        let pieces = target.split(separator: "?", maxSplits: 1).map(String.init)
        var query: [String: String] = [:]
        if pieces.count == 2 {
            for pair in pieces[1].split(separator: "&") {
                let kv = pair.split(separator: "=", maxSplits: 1).map { String($0).removingPercentEncoding ?? String($0) }
                query[kv[0]] = kv.count == 2 ? kv[1] : ""
            }
        }
        return .request(HTTPRequest(method: String(parts[0]), path: pieces.first ?? "/", query: query,
                                    headers: headers, body: Data(data[bodyStart..<bodyStart + length])))
    }
}

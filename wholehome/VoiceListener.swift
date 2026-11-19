import AppKit
import AVFoundation
import Speech

private struct VoiceConnectionSafety {
    private(set) var consecutiveFailures = 0
    private(set) var suspended = false
    mutating func failed() -> Bool {
        consecutiveFailures += 1
        let newlySuspended = consecutiveFailures >= 3 && !suspended
        if consecutiveFailures >= 3 { suspended = true }
        return newlySuspended
    }
    mutating func succeeded() { consecutiveFailures = 0; suspended = false }
    static func authenticationFailed(_ status: Int) -> Bool { status == 401 || status == 403 }
}

private enum CaptureConfigurationRoute {
    case begin, keep, end, idle
    static func decide(currentID: String?, desiredID: String?) -> CaptureConfigurationRoute {
        if let desiredID = desiredID { return desiredID == currentID ? .keep : .begin }
        return currentID == nil ? .idle : .end
    }
}

private enum VoiceMode: String {
    case idle, enrollment, commands
    func permitsRecognition(paused: Bool, hasCapture: Bool, disconnected: Bool) -> Bool {
        self == .commands && !paused && !hasCapture && !disconnected
    }
}

private struct CaptureTiming {
    let suggested: Double
    let minimum: Double
    let maximum: Double
    let silence: Double
    static let standard = CaptureTiming(suggested: 15, minimum: 15, maximum: 30, silence: 1.6)
    init(suggested: Double, minimum: Double, maximum: Double, silence: Double) {
        self.minimum = min(30, max(15, minimum))
        self.maximum = min(30, max(self.minimum, maximum))
        self.suggested = min(self.maximum, max(self.minimum, suggested))
        self.silence = min(5, max(0.5, silence))
    }
}

// The diagnostic contains only time, opaque capture ID and lifecycle stage.
// It never includes names, prompts, transcripts, tokens, PCM or embeddings.
private enum CaptureDiagnostics {
    static let queue = DispatchQueue(label: "local.xiaofang.capture-diagnostics")
    static func record(id: String, stage: String) {
        let value: [String: Any] = ["at": Date().timeIntervalSince1970, "capture_id": id, "stage": stage]
        guard var line = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) else { return }
        line.append(10)
        queue.async {
            let path = Bundle.main.bundleURL.deletingLastPathComponent().appendingPathComponent("wholehome-voice-capture.log")
            if let size = (try? FileManager.default.attributesOfItem(atPath: path.path)[.size]) as? NSNumber,
               size.intValue > 65536 { try? FileManager.default.removeItem(at: path) }
            if !FileManager.default.fileExists(atPath: path.path) {
                FileManager.default.createFile(atPath: path.path, contents: nil, attributes: [.posixPermissions: 0o600])
            }
            if let handle = try? FileHandle(forWritingTo: path) {
                handle.seekToEndOfFile(); handle.write(line); handle.closeFile()
            }
        }
    }
}

// PCM exists only in memory: either one requested capture or the last utterance.
private final class PCMStore {
    static let sampleRate = 16_000
    static let rollingLimit = sampleRate * 15 * 2
    private let lock = NSLock()
    private var epoch = 0
    private var enabled = false
    private var rolling = Data()
    private var captureID: String?
    private var captured = Data()
    private var captureLimit = 0
    private var complete = false
    private var timing = CaptureTiming.standard
    private var pendingAnalysis = Data()
    private var analysedFrames = 0
    private var activeFrames = 0
    private var lastActiveFrame = 0
    struct Update { let elapsed: Double; let id: String?; let pcm: Data?; let reason: String? }

    @discardableResult
    func reset(enabled: Bool = false, captureID: String? = nil, timing: CaptureTiming = .standard) -> Int {
        lock.lock(); defer { lock.unlock() }
        epoch += 1
        self.enabled = enabled; self.captureID = captureID
        rolling = Data(); captured = Data(); complete = false
        self.timing = timing
        captureLimit = Int(Double(PCMStore.sampleRate) * timing.maximum) * 2
        pendingAnalysis = Data(); analysedFrames = 0; activeFrames = 0; lastActiveFrame = 0
        return epoch
    }
    func isCurrent(_ value: Int) -> Bool {
        lock.lock(); defer { lock.unlock() }; return value == epoch
    }
    func append(_ pcm: Data, epoch value: Int) -> Update? {
        lock.lock(); defer { lock.unlock() }
        guard epoch == value else { return nil }
        if let id = captureID {
            guard !complete else { return nil }
            let available = Data(pcm.prefix(max(0, captureLimit - captured.count)))
            captured.append(available)
            pendingAnalysis.append(available)
            // 20ms amplitude frames, not speech recognition or semantic analysis.
            // Require prior sustained activity so silence alone never auto-finishes.
            let frameBytes = 320 * 2
            var used = 0
            while pendingAnalysis.count - used >= frameBytes {
                let energy: Double = pendingAnalysis.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) in
                    var sum = 0.0
                    for index in stride(from: used, to: used + frameBytes, by: 2) {
                        let bits = UInt16(bytes[index]) | (UInt16(bytes[index + 1]) << 8)
                        let value = Double(Int16(bitPattern: bits)) / 32768
                        sum += value * value
                    }
                    return sqrt(sum / 320)
                }
                used += frameBytes; analysedFrames += 320
                if energy >= 0.008 { activeFrames += 320; lastActiveFrame = analysedFrames }
                if Double(analysedFrames) / Double(PCMStore.sampleRate) >= timing.minimum,
                   activeFrames >= PCMStore.sampleRate / 2,
                   Double(analysedFrames - lastActiveFrame) / Double(PCMStore.sampleRate) >= timing.silence {
                    captured = Data(captured.prefix(analysedFrames * 2))
                    return completeCapture(id: id, reason: "silence")
                }
            }
            if used > 0 { pendingAnalysis.removeFirst(used) }
            let elapsed = Double(captured.count) / Double(PCMStore.sampleRate * 2)
            if captured.count == captureLimit {
                return completeCapture(id: id, reason: "maximum")
            }
            return Update(elapsed: elapsed, id: nil, pcm: nil, reason: nil)
        }
        if enabled {
            rolling.append(pcm)
            if rolling.count > PCMStore.rollingLimit { rolling = Data(rolling.suffix(PCMStore.rollingLimit)) }
        }
        return Update(elapsed: 0, id: nil, pcm: nil, reason: nil)
    }
    private func completeCapture(id: String, reason: String) -> Update {
        complete = true
        let result = captured; captured = Data(); pendingAnalysis = Data()
        return Update(elapsed: Double(result.count) / Double(PCMStore.sampleRate * 2), id: id, pcm: result, reason: reason)
    }
    func finishManually(minimumSeconds: Double = 5) -> Update? {
        lock.lock(); defer { lock.unlock() }
        guard let id = captureID, !complete,
              Double(captured.count) / Double(PCMStore.sampleRate * 2) >= minimumSeconds else { return nil }
        return completeCapture(id: id, reason: "manual")
    }
    func consumeRolling() -> Data {
        lock.lock(); defer { lock.unlock() }
        let result = rolling; rolling = Data(); return result
    }
    static func wav(_ pcm: Data) -> Data {
        var result = Data()
        func text(_ value: String) { result.append(contentsOf: value.utf8) }
        func number<T: FixedWidthInteger>(_ value: T) {
            var little = value.littleEndian
            withUnsafeBytes(of: &little) { result.append(contentsOf: $0) }
        }
        text("RIFF"); number(UInt32(36 + pcm.count)); text("WAVE")
        text("fmt "); number(UInt32(16)); number(UInt16(1)); number(UInt16(1))
        number(UInt32(sampleRate)); number(UInt32(sampleRate * 2))
        number(UInt16(2)); number(UInt16(16)); text("data"); number(UInt32(pcm.count))
        result.append(pcm)
        return result
    }
}

// One converter per tap, used only by its audio callback. This truly resamples
// 44.1/48kHz and downmixes to mono; the WAV does not just relabel the input rate.
private final class PCMConverter {
    private let converter: AVAudioConverter
    private let format: AVAudioFormat
    private let ratio: Double
    init?(input: AVAudioFormat) {
        guard let output = AVAudioFormat(commonFormat: .pcmFormatInt16,
                                        sampleRate: Double(PCMStore.sampleRate),
                                        channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: input, to: output) else { return nil }
        self.converter = converter; format = output; ratio = output.sampleRate / input.sampleRate
    }
    func convert(_ input: AVAudioPCMBuffer) -> (pcm: Data, rms: Float)? {
        let capacity = AVAudioFrameCount(ceil(Double(input.frameLength) * ratio) + 128)
        guard let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return nil }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, inputStatus in
            if supplied { inputStatus.pointee = .noDataNow; return nil }
            supplied = true; inputStatus.pointee = .haveData; return input
        }
        guard error == nil, status != .error, output.frameLength > 0,
              let samples = output.int16ChannelData?[0] else { return nil }
        let count = Int(output.frameLength)
        var sum: Float = 0
        for index in 0..<count { let sample = Float(samples[index]) / 32768; sum += sample * sample }
        return (Data(bytes: samples, count: count * 2), sqrt(sum / Float(count)))
    }
}

private struct SpeakerCapture {
    let id: String
    let kind: String
    let prompt: String
    let timing: CaptureTiming
    let finishRequested: Bool
    init?(_ json: [String: Any]) {
        guard let id = json["id"] as? String, !id.isEmpty,
              let kind = json["kind"] as? String, ["enroll", "verify"].contains(kind) else { return nil }
        self.id = id; self.kind = kind
        prompt = json["prompt"] as? String ?? "请自然朗读完整句子，保持适当音量。"
        func number(_ key: String, _ fallback: Double) -> Double {
            guard let value = json[key] as? NSNumber, value.doubleValue.isFinite else { return fallback }
            return value.doubleValue
        }
        timing = CaptureTiming(suggested: number("duration_seconds", 15), minimum: number("min_duration_seconds", 15),
                               maximum: number("max_duration_seconds", 30), silence: number("silence_seconds", 1.6))
        finishRequested = json["finish_requested"] as? Bool == true
    }
}

// A bundled macOS microphone client. Enrollment is started only by a capture
// requested through the web client's recording button, never by polling itself.
final class VoiceListener: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    let label = NSTextField(wrappingLabelWithString: "正在请求麦克风与语音识别权限…")
    let transcript = NSTextField(wrappingLabelWithString: "请说：小方，我觉得客厅有点闷热")
    let meter = NSTextField(labelWithString: "麦克风输入：等待声音")
    let finishButton = NSButton(title: "我读完了，结束本段", target: nil, action: nil)
    let engine = AVAudioEngine()
    let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN"))
    private let audio = PCMStore()
    var request: SFSpeechAudioBufferRecognitionRequest?
    var task: SFSpeechRecognitionTask?
    var running = false
    var recognitionPaused = false
    var speakingMode = false
    var speechEpoch: Int?
    var tapInstalled = false
    var generation = 0
    var lastSent = ""
    var lastSentAt = Date.distantPast
    private var lastSentGeneration = -1
    var settle: DispatchWorkItem?
    var base = "http://127.0.0.1:8877"
    var token = ""
    private var voiceSession = ""
    private var autoIdentify = false
    private var mode = VoiceMode.idle
    private var speechAuthorizationPending = false
    private var reportedSpeechAuthorizationFailure = false
    private var activeCapture: SpeakerCapture?
    private enum CapturePhase { case recording, processing, failed }
    private var capturePhase: CapturePhase?
    private var captureWatchdog: DispatchWorkItem?
    private var captureUpload: URLSessionDataTask?
    private var latestConfig: [String: Any]?
    private var configSequence = 0
    private var appliedConfigSequence = 0
    private var connectionSafety = VoiceConnectionSafety()
    private var pendingCaptureError: (id: String, detail: String)?
    private var failureEventInFlight = false
    private var captureErrorDeliveryAttempts = 0
    private var receivedAudioForCapture: String?
    private var terminating = false
    private var configurationTimer: Timer?
    private var pollingActivity: NSObjectProtocol?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--url"), i + 1 < args.count { base = args[i+1] }
        if let i = args.firstIndex(of: "--token"), i + 1 < args.count { token = args[i+1] }
        if let i = args.firstIndex(of: "--session"), i + 1 < args.count { voiceSession = args[i+1] }
        window = NSWindow(contentRect: NSRect(x: 0,y: 0,width: 550,height: 500), styleMask: [.titled,.closable,.miniaturizable], backing: .buffered, defer: false)
        window.title = "小方 · 语音监听"; window.center()
        label.font = .systemFont(ofSize: 14, weight: .medium)
        transcript.font = .systemFont(ofSize: 16)
        let stop = NSButton(title: "停止监听并退出", target: self, action: #selector(stopListening))
        finishButton.target = self; finishButton.action = #selector(requestCaptureFinish)
        finishButton.isHidden = true; finishButton.isEnabled = false
        let note = NSTextField(wrappingLabelWithString: "声纹录音：建议朗读15秒，此后停顿1.6秒自动结束，最长30秒；满5秒可手动结束。这里只检测声音和停顿，不理解句意。录入结束后麦克风关闭，只有在网页明确开始语音指令后才识别“小方”指令。注册音频不发送给Apple语音识别。")
        note.font = .systemFont(ofSize: 11); note.textColor = .secondaryLabelColor
        let stack = NSStackView(views: [label, meter, transcript, finishButton, note, stop])
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 18
        stack.translatesAutoresizingMaskIntoConstraints = false
        window.contentView!.addSubview(stack)
        NSLayoutConstraint.activate([stack.leadingAnchor.constraint(equalTo: window.contentView!.leadingAnchor, constant: 24), stack.trailingAnchor.constraint(equalTo: window.contentView!.trailingAnchor, constant: -24), stack.topAnchor.constraint(equalTo: window.contentView!.topAnchor, constant: 22)])
        window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps: true)
        // Keep control-plane polling alive while this window is behind the web
        // client, and during text selection/event tracking. Allow normal Mac sleep.
        pollingActivity = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical], reason: "保持本机语音配置心跳和录音状态同步")
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in self?.fetchConfiguration() }
        configurationTimer = timer
        RunLoop.main.add(timer, forMode: .common)
        fetchConfiguration()
        AVCaptureDevice.requestAccess(for: .audio) { allowed in
            DispatchQueue.main.async {
                guard allowed else { self.fail("请在系统设置 → 隐私与安全性 → 麦克风中允许 小方。"); return }
                self.running = true
                if let config = self.latestConfig { self.applyConfiguration(config) }
                else { self.showStandby() }
            }
        }
    }

    private func fetchConfiguration() {
        guard let url = URL(string: base + "/api/voice/config") else { return }
        configSequence += 1; let sequence = configSequence
        var req = URLRequest(url: url)
        authenticate(&req)
        req.setValue("1.3.0", forHTTPHeaderField: "X-Voice-Client")
        req.timeoutInterval = 5
        URLSession.shared.dataTask(with: req) { data, response, _ in
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            let json: [String: Any]? = status == 200 ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            DispatchQueue.main.async {
                guard sequence >= self.appliedConfigSequence else { return }
                self.appliedConfigSequence = sequence
                if VoiceConnectionSafety.authenticationFailed(status) {
                    CaptureDiagnostics.record(id: self.activeCapture?.id ?? "-", stage: "authentication_rejected_stopping")
                    self.stopListening()
                    return
                }
                guard let json = json else {
                    if self.connectionSafety.failed() {
                        let captureID = self.activeCapture?.id
                        self.captureUpload?.cancel(); self.captureUpload = nil
                        self.stopAudio(); self.recognitionPaused = true
                        if let id = captureID {
                            self.reportCaptureFailure(id: id, detail: "与本机服务连续断联，已停止录音，请恢复连接后重试。", stage: "configuration_connection_lost")
                        } else { CaptureDiagnostics.record(id: "-", stage: "configuration_connection_lost") }
                        self.label.stringValue = "与本机服务断联 · 已停止麦克风，等待重新连接"
                        self.meter.stringValue = "麦克风已停止"
                    }
                    return
                }
                self.connectionSafety.succeeded(); self.latestConfig = json
                self.applyConfiguration(json)
            }
        }.resume()
    }
    private func authenticate(_ request: inout URLRequest) {
        request.setValue(token, forHTTPHeaderField: "X-Home-Token")
        request.setValue(voiceSession, forHTTPHeaderField: "X-Voice-Session")
    }
    private func applyConfiguration(_ json: [String: Any]) {
        if json["enabled"] as? Bool == false { stopListening(); return }
        let speaking = json["speaking"] as? Bool == true
        let epoch = json["recognition_epoch"] as? Int ?? 0
        let epochChanged = (speechEpoch != nil && speechEpoch != epoch) || (speakingMode && !speaking)
        let nextAuto = json["auto_identify"] as? Bool == true
        let autoChanged = autoIdentify != nextAuto
        autoIdentify = nextAuto; speechEpoch = epoch; speakingMode = speaking
        mode = VoiceMode(rawValue: json["mode"] as? String ?? "") ?? .idle
        recognitionPaused = json["paused"] as? Bool == true
        guard running else { return }
        let desiredCapture = (json["speaker_capture"] as? [String: Any]).flatMap(SpeakerCapture.init)
        switch CaptureConfigurationRoute.decide(currentID: activeCapture?.id, desiredID: desiredCapture?.id) {
        case .begin:
            if mode == .enrollment { startSpeakerCapture(desiredCapture!) }
            else {
                activeCapture = desiredCapture
                reportCaptureFailure(id: desiredCapture!.id, detail: "录音模式未就绪，已关闭麦克风，请重新进入声纹录入。", stage: "capture_mode_rejected")
            }
            return
        case .keep:
            if let pending = pendingCaptureError, pending.id == desiredCapture!.id {
                sendCaptureEvent(id: pending.id, status: "error", detail: pending.detail)
            } else if mode != .enrollment && capturePhase == .recording {
                reportCaptureFailure(id: desiredCapture!.id, detail: "声纹录入模式已结束，本段录音已停止。", stage: "capture_mode_changed")
            } else if desiredCapture!.finishRequested && capturePhase == .recording {
                requestCaptureFinish()
            }
            return
        case .end:
            // null can mean cancellation OR completed processing. Discard pending
            // PCM/upload without incorrectly calling a completed recording cancelled.
            CaptureDiagnostics.record(id: activeCapture!.id, stage: "server_completed_or_cancelled")
            captureWatchdog?.cancel(); captureUpload?.cancel(); captureUpload = nil
            pendingCaptureError = nil; failureEventInFlight = false; receivedAudioForCapture = nil
            activeCapture = nil; capturePhase = nil; stopAudio()
            finishButton.isHidden = true
        case .idle:
            break
        }
        if mode != .commands { showStandby(); return }
        if recognitionPaused {
            if tapInstalled || task != nil { stopAudio() }
            label.stringValue = "执行中 · 暂停监听，结束后自动恢复"
            meter.stringValue = "麦克风暂时暂停"
        } else if epochChanged || autoChanged || !engine.isRunning { startRecognition() }
        if speaking && !recognitionPaused {
            label.stringValue = "正在播报 · 可说“好了好了停止”或“不用说了”打断"
        }
    }
    private func showStandby() {
        if tapInstalled || task != nil || engine.isRunning { stopAudio() }
        finishButton.isHidden = true
        label.stringValue = mode == .enrollment ? "声纹录入待命 · 麦克风已关闭" : "语音待命 · 麦克风已关闭"
        meter.stringValue = "不会识别或执行语音指令"
        transcript.stringValue = mode == .enrollment
            ? "请在网页查看结果或开始下一段。只有明确开始语音指令后，才会监听“小方”指令。"
            : "请在网页选择声纹录入，或明确开始语音指令。"
    }
    func post(_ data: [String: Any]) {
        guard let url = URL(string: base + "/api/voice/event") else { return }
        var req = URLRequest(url: url); req.httpMethod = "POST"
        authenticate(&req)
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: data)
        req.timeoutInterval = data["audio_b64"] == nil ? 8 : 45
        URLSession.shared.dataTask(with: req) { _, response, _ in
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if VoiceConnectionSafety.authenticationFailed(status) {
                DispatchQueue.main.async { self.stopListening() }
            }
        }.resume()
    }
    func fail(_ text: String) { label.stringValue = text; post(["status": "error", "detail": text]) }
    private func sendCaptureEvent(id: String, status: String, detail: String) {
        guard activeCapture?.id == id, let url = URL(string: base + "/api/speaker/event") else { return }
        if status == "error" {
            guard !failureEventInFlight && captureErrorDeliveryAttempts < 3 else { return }
            failureEventInFlight = true
            captureErrorDeliveryAttempts += 1
        }
        var req = URLRequest(url: url); req.httpMethod = "POST"
        authenticate(&req)
        req.setValue(id, forHTTPHeaderField: "X-Speaker-Capture")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type"); req.timeoutInterval = 8
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["capture_id": id, "status": status, "detail": detail])
        URLSession.shared.dataTask(with: req) { _, response, error in
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            DispatchQueue.main.async {
                guard self.activeCapture?.id == id else { return }
                if status == "error" { self.failureEventInFlight = false }
                if VoiceConnectionSafety.authenticationFailed(code) {
                    self.stopListening(); return
                }
                if (200..<300).contains(code) && error == nil {
                    CaptureDiagnostics.record(id: id, stage: "event_" + status + "_acknowledged")
                    if status == "error" { self.pendingCaptureError = nil }
                } else {
                    CaptureDiagnostics.record(id: id, stage: "event_" + status + "_delivery_failed")
                    if status == "recording" {
                        self.reportCaptureFailure(id: id, detail: "本机服务未确认录音启动，已停止本段，请在网页重试。", stage: "recording_acknowledgement_failed")
                    }
                }
            }
        }.resume()
    }
    private func reportCaptureFailure(id: String, detail: String, stage: String) {
        guard activeCapture?.id == id else { return }
        capturePhase = .failed; captureWatchdog?.cancel()
        captureUpload?.cancel(); captureUpload = nil; stopAudio()
        finishButton.isHidden = true
        pendingCaptureError = (id, detail)
        CaptureDiagnostics.record(id: id, stage: stage)
        label.stringValue = detail
        meter.stringValue = "本段录音已停止 · 已保存的前段声纹保留"
        sendCaptureEvent(id: id, status: "error", detail: detail)
    }
    private func stopAudio() {
        settle?.cancel(); settle = nil; generation += 1
        task?.cancel(); task = nil; request?.endAudio(); request = nil
        if engine.isRunning { engine.stop() }
        if tapInstalled { engine.inputNode.removeTap(onBus: 0); tapInstalled = false }
        audio.reset()
    }
    private func installTap(activeRequest: SFSpeechAudioBufferRecognitionRequest?, audioEpoch: Int) throws {
        let node = engine.inputNode; let format = node.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0,
              let converter = PCMConverter(input: format) else {
            throw NSError(domain: "XiaofangMicrophone", code: 1, userInfo: [NSLocalizedDescriptionKey: "没有可用麦克风或无法转换音频格式。"])
        }
        var lastMeterAt = Date.distantPast
        node.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            activeRequest?.append(buffer)
            guard let converted = converter.convert(buffer),
                  let update = self.audio.append(converted.pcm, epoch: audioEpoch) else { return }
            if let id = update.id, let pcm = update.pcm {
                DispatchQueue.main.async { self.finishSpeakerCapture(id: id, pcm: pcm, reason: update.reason ?? "completed") }
            }
            if Date().timeIntervalSince(lastMeterAt) > 0.2 {
                lastMeterAt = Date()
                let bars = String(repeating: "▮", count: min(20, Int(converted.rms * 250)))
                DispatchQueue.main.async {
                    guard self.audio.isCurrent(audioEpoch) else { return }
                    if let id = self.activeCapture?.id, self.capturePhase == .recording, self.receivedAudioForCapture != id {
                        self.receivedAudioForCapture = id
                        CaptureDiagnostics.record(id: id, stage: "audio_frames_received")
                    }
                    if let capture = self.activeCapture {
                        self.meter.stringValue = String(format: "● 录音 %.1f秒 · 最长%.0f秒 · 音量 %@", update.elapsed, capture.timing.maximum, bars)
                        self.finishButton.isEnabled = self.capturePhase == .recording && update.elapsed >= 5
                        if update.elapsed >= capture.timing.minimum {
                            self.label.stringValue = "● 正在录音 · 停顿后自动结束，也可手动结束"
                        }
                    } else { self.meter.stringValue = "麦克风输入：" + bars }
                }
            }
        }
        tapInstalled = true; engine.prepare(); try engine.start()
    }
    private func startSpeakerCapture(_ capture: SpeakerCapture) {
        captureWatchdog?.cancel(); captureUpload?.cancel(); captureUpload = nil; stopAudio()
        activeCapture = capture; capturePhase = .recording
        pendingCaptureError = nil; failureEventInFlight = false; captureErrorDeliveryAttempts = 0; receivedAudioForCapture = nil
        CaptureDiagnostics.record(id: capture.id, stage: "capture_received")
        let audioEpoch = audio.reset(captureID: capture.id, timing: capture.timing)
        label.stringValue = capture.kind == "enroll" ? "● 声纹录入中 · 建议朗读15秒" : "● 声纹验证中 · 建议朗读15秒"
        transcript.stringValue = capture.prompt + "\n建议15秒后自然停顿，最长30秒；满5秒可手动结束。"
        meter.stringValue = "● 正在录音 0.0秒 · 等待声音"
        finishButton.isHidden = false; finishButton.isEnabled = false
        window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps: true)
        do { try installTap(activeRequest: nil, audioEpoch: audioEpoch) }
        catch {
            reportCaptureFailure(id: capture.id, detail: "声纹录音启动失败：\(error.localizedDescription)，请在网页重试。", stage: "microphone_start_failed")
            return
        }
        CaptureDiagnostics.record(id: capture.id, stage: "recording_started")
        sendCaptureEvent(id: capture.id, status: "recording", detail: "Mac麦克风已启动；15秒后停顿自动结束，最长30秒，满5秒可手动结束。")
        let watchdog = DispatchWorkItem { [weak self] in
            guard let self = self, self.activeCapture?.id == capture.id, self.capturePhase == .recording else { return }
            self.reportCaptureFailure(id: capture.id, detail: "麦克风未能完成本段音频采集，请检查输入设备后在网页重试。", stage: "audio_capture_watchdog_failed")
        }
        captureWatchdog = watchdog
        DispatchQueue.main.asyncAfter(deadline: .now() + capture.timing.maximum + 4, execute: watchdog)
    }
    @objc private func requestCaptureFinish() {
        guard activeCapture != nil, capturePhase == .recording else { return }
        guard let update = audio.finishManually(), let id = update.id, let pcm = update.pcm else {
            meter.stringValue = "请至少录制5秒，再结束本段。"
            return
        }
        finishSpeakerCapture(id: id, pcm: pcm, reason: "manual")
    }
    private func finishSpeakerCapture(id: String, pcm: Data, reason: String) {
        guard running, activeCapture?.id == id, capturePhase == .recording else { return }
        capturePhase = .processing; captureWatchdog?.cancel(); stopAudio()
        finishButton.isHidden = true
        CaptureDiagnostics.record(id: id, stage: "recording_completed_" + reason)
        let seconds = Double(pcm.count) / Double(PCMStore.sampleRate * 2)
        sendCaptureEvent(id: id, status: "processing", detail: String(format: "已采集%.1f秒音频，麦克风已关闭，正在提交本机声纹模型。", seconds))
        label.stringValue = "录音完成 · 正在本机提取声纹，请稍候…"
        meter.stringValue = String(format: "已采集%.1f秒音频 · 麦克风已关闭，不接收指令", seconds)
        guard let url = URL(string: base + "/api/speaker/audio") else { return }
        var req = URLRequest(url: url); req.httpMethod = "POST"
        authenticate(&req)
        req.setValue(id, forHTTPHeaderField: "X-Speaker-Capture")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type"); req.timeoutInterval = 90
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["capture_id": id, "audio_b64": PCMStore.wav(pcm).base64EncodedString()])
        // Main-queue cancellation serializes with this submission. The server
        // also verifies capture ID again before committing extracted embeddings.
        guard activeCapture?.id == id else { return }
        captureUpload = URLSession.shared.dataTask(with: req) { data, response, error in
            DispatchQueue.main.async {
                guard self.activeCapture?.id == id else { return }
                self.captureUpload = nil
                let code = (response as? HTTPURLResponse)?.statusCode ?? 0
                if VoiceConnectionSafety.authenticationFailed(code) { self.stopListening(); return }
                if let response = response as? HTTPURLResponse, (200..<300).contains(response.statusCode), error == nil {
                    CaptureDiagnostics.record(id: id, stage: "upload_processed_successfully")
                    self.label.stringValue = "声纹音频已处理 · 请在网页查看结果"
                } else {
                    let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                    let detail = json?["error"] as? String ?? json?["detail"] as? String ?? error?.localizedDescription ?? "请在网页查看失败原因并重试。"
                    self.reportCaptureFailure(id: id, detail: "声纹录音未完成：" + detail, stage: "audio_upload_failed")
                }
            }
        }
        captureUpload?.resume()
    }
    func startRecognition() {
        guard running && mode.permitsRecognition(paused: recognitionPaused, hasCapture: activeCapture != nil, disconnected: connectionSafety.suspended) else { return }
        let authorization = SFSpeechRecognizer.authorizationStatus()
        guard authorization == .authorized else {
            if authorization == .notDetermined && !speechAuthorizationPending {
                speechAuthorizationPending = true
                SFSpeechRecognizer.requestAuthorization { status in
                    DispatchQueue.main.async {
                        self.speechAuthorizationPending = false
                        if status == .authorized { self.startRecognition() }
                        else if self.mode == .commands && !self.reportedSpeechAuthorizationFailure {
                            self.reportedSpeechAuthorizationFailure = true
                            self.fail("语音指令需要Apple语音识别权限；声纹录入不使用此权限。")
                        }
                    }
                }
            } else if authorization != .notDetermined && !reportedSpeechAuthorizationFailure {
                reportedSpeechAuthorizationFailure = true
                fail("请在系统设置中允许语音识别后使用语音指令；声纹录入不受影响。")
            }
            return
        }
        stopAudio(); let current = generation
        let activeRequest = SFSpeechAudioBufferRecognitionRequest(); request = activeRequest
        activeRequest.shouldReportPartialResults = true
        activeRequest.contextualStrings = ["小方", "小芳", "客厅", "闷热", "太暗了", "暖光", "温馨"]
        if recognizer?.supportsOnDeviceRecognition == true { activeRequest.requiresOnDeviceRecognition = true }
        guard let recognizer = recognizer, recognizer.isAvailable else { fail("Apple 语音服务暂不可用，请检查网络和系统语音语言。"); return }
        let audioEpoch = audio.reset(enabled: autoIdentify)
        do { try installTap(activeRequest: activeRequest, audioEpoch: audioEpoch) }
        catch { stopAudio(); fail("麦克风启动失败：\(error.localizedDescription)"); return }
        label.stringValue = "● 正在监听 · 请以 小方 开头"
        post(["status": "listening", "detail": "Mac 麦克风正在监听；请以 小方 开头"])
        task = recognizer.recognitionTask(with: activeRequest) { result, error in
            DispatchQueue.main.async {
                guard self.running && self.mode == .commands && self.generation == current && self.activeCapture == nil else { return }
                if let result = result {
                    let text = result.bestTranscription.formattedString; self.transcript.stringValue = text
                    // Partial text remains lightweight for immediate local interruption.
                    self.post(["status": "listening", "transcript": text, "final": false])
                    self.settle?.cancel()
                    let work = DispatchWorkItem { [weak self] in
                        guard let self = self, self.mode == .commands && self.generation == current && self.running && self.activeCapture == nil else { return }
                        self.commit(text); self.startRecognition()
                    }
                    self.settle = work
                    if result.isFinal { self.commit(text); self.startRecognition() }
                    else { DispatchQueue.main.asyncAfter(deadline: .now() + 1.6, execute: work) }
                } else if error != nil {
                    self.stopAudio(); self.label.stringValue = "语音会话重连中…"
                    let reconnectGeneration = self.generation
                    DispatchQueue.main.asyncAfter(deadline: .now()+1) {
                        if self.running && self.generation == reconnectGeneration { self.startRecognition() }
                    }
                }
            }
        }
    }
    func commit(_ text: String) {
        settle?.cancel()
        let raw = text.trimmingCharacters(in: .whitespacesAndNewlines)
        // Even ignored utterances clear PCM so the previous person's voice cannot
        // enter the following utterance's speaker decision.
        let pcm = audio.consumeRolling()
        guard mode == .commands, activeCapture == nil, !raw.isEmpty else { return }
        // Deduplicate only within this ASR session. A second speaker is allowed
        // to issue the same words immediately in the next utterance.
        if raw == lastSent && lastSentGeneration == generation && Date().timeIntervalSince(lastSentAt) < 8 { return }
        lastSent = raw; lastSentAt = Date(); lastSentGeneration = generation
        var payload: [String: Any] = ["status": "listening", "transcript": raw, "raw_transcript": raw, "wake_method": "chinese_single", "final": true]
        if autoIdentify && !pcm.isEmpty { payload["audio_b64"] = PCMStore.wav(pcm).base64EncodedString() }
        post(payload)
    }
    @objc func stopListening() {
        guard !terminating else { return }
        terminating = true
        configurationTimer?.invalidate(); configurationTimer = nil
        if let activity = pollingActivity { ProcessInfo.processInfo.endActivity(activity); pollingActivity = nil }
        if let id = activeCapture?.id {
            CaptureDiagnostics.record(id: id, stage: "native_client_stopping")
            sendCaptureEvent(id: id, status: "error", detail: "Mac语音客户端已停止，本段录音未继续。")
        }
        running = false; captureWatchdog?.cancel(); captureUpload?.cancel(); captureUpload = nil
        activeCapture = nil; stopAudio()
        post(["status": "stopped", "detail": "语音监听已停止"])
        DispatchQueue.main.asyncAfter(deadline: .now()+0.3) { NSApp.terminate(nil) }
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ notification: Notification) {
        if !terminating, let id = activeCapture?.id {
            CaptureDiagnostics.record(id: id, stage: "native_window_closed")
            sendCaptureEvent(id: id, status: "error", detail: "Mac语音窗口已关闭，本段录音已停止。")
        }
        terminating = true
        configurationTimer?.invalidate(); configurationTimer = nil
        if let activity = pollingActivity { ProcessInfo.processInfo.endActivity(activity); pollingActivity = nil }
        running = false; captureWatchdog?.cancel(); captureUpload?.cancel(); stopAudio()
        post(["status": "stopped", "detail": "语音监听已停止"])
    }
}

// Permission-free regression checks; never starts the microphone or ASR.
if CommandLine.arguments.contains("--audio-self-test") {
    func check(_ condition: @autoclosure () -> Bool, _ message: String) {
        if !condition() { fputs("FAIL: \(message)\n", stderr); exit(1) }
    }
    // Exercise the same routing policy used before the paused/ASR branch.
    check(CaptureConfigurationRoute.decide(currentID: nil, desiredID: "first") == .begin, "first capture starts")
    check(CaptureConfigurationRoute.decide(currentID: "first", desiredID: "first") == .keep, "repeated config does not restart capture")
    check(CaptureConfigurationRoute.decide(currentID: "first", desiredID: nil) == .end, "first completion clears capture")
    check(CaptureConfigurationRoute.decide(currentID: nil, desiredID: nil) == .idle, "normal ASR interval stays idle")
    check(CaptureConfigurationRoute.decide(currentID: nil, desiredID: "second") == .begin, "second capture starts after normal ASR interval")
    check(CaptureConfigurationRoute.decide(currentID: "first", desiredID: "second") == .begin, "second capture starts even if first null config was missed")
    var safety = VoiceConnectionSafety()
    check(!safety.failed() && !safety.failed(), "first two failed polls do not suspend")
    check(safety.failed() && safety.suspended, "third failed poll suspends microphone")
    check(!safety.failed(), "suspended state does not repeatedly trigger failure handling")
    safety.succeeded()
    check(!safety.suspended && safety.consecutiveFailures == 0, "valid config permits reconnect")
    check(VoiceConnectionSafety.authenticationFailed(401) && VoiceConnectionSafety.authenticationFailed(403), "authentication rejection terminates client")
    for standbyMode in [VoiceMode.idle, .enrollment] {
        check(!standbyMode.permitsRecognition(paused: false, hasCapture: false, disconnected: false), "standby/completed/cancelled enrollment cannot start ASR")
    }
    check(VoiceMode.commands.permitsRecognition(paused: false, hasCapture: false, disconnected: false), "explicit commands mode permits ASR")
    check(!VoiceMode.commands.permitsRecognition(paused: false, hasCapture: true, disconnected: false), "capture blocks command ASR")
    check(!VoiceMode.commands.permitsRecognition(paused: true, hasCapture: false, disconnected: false), "paused commands cannot start ASR")
    check(!VoiceMode.commands.permitsRecognition(paused: false, hasCapture: false, disconnected: true), "disconnected commands cannot start ASR")
    let requestedFinish = SpeakerCapture(["id": "manual", "kind": "enroll", "finish_requested": true,
                                        "duration_seconds": 15, "min_duration_seconds": 15,
                                        "max_duration_seconds": 30, "silence_seconds": 1.6])!
    check(requestedFinish.finishRequested && requestedFinish.timing.maximum == 30, "web manual finish and timing fields are accepted")
    func pcm(seconds: Double, active: Bool) -> Data {
        let values = [Int16](repeating: active ? 3276 : 0, count: Int((seconds * Double(PCMStore.sampleRate)).rounded()))
        return values.withUnsafeBytes { Data($0) }
    }
    let endpointStore = PCMStore()
    var endpointEpoch = endpointStore.reset(captureID: "silence-after-15")
    check(endpointStore.append(pcm(seconds: 15, active: true), epoch: endpointEpoch)?.id == nil, "15 seconds of speech continues until a pause")
    check(endpointStore.append(pcm(seconds: 1.58, active: false), epoch: endpointEpoch)?.id == nil, "pause shorter than 1.6 seconds does not finish")
    let paused = endpointStore.append(pcm(seconds: 0.02, active: false), epoch: endpointEpoch)
    check(paused?.id == "silence-after-15" && paused?.reason == "silence" && abs((paused?.elapsed ?? 0) - 16.6) < 0.001, "15 seconds of speech plus 1.6-second pause auto-finishes")
    endpointEpoch = endpointStore.reset(captureID: "never-before-15")
    _ = endpointStore.append(pcm(seconds: 5, active: true), epoch: endpointEpoch)
    check(endpointStore.append(pcm(seconds: 9.98, active: false), epoch: endpointEpoch)?.id == nil, "automatic end never occurs before 15 seconds")
    check(endpointStore.append(pcm(seconds: 0.02, active: false), epoch: endpointEpoch)?.elapsed == 15, "prior speech and sustained silence may finish at 15 seconds")
    endpointEpoch = endpointStore.reset(captureID: "continuous")
    let hardStop = endpointStore.append(pcm(seconds: 35, active: true), epoch: endpointEpoch)
    check(hardStop?.reason == "maximum" && hardStop?.pcm?.count == PCMStore.sampleRate * 30 * 2, "continuous speech hard-stops at exactly 30 seconds")
    endpointEpoch = endpointStore.reset(captureID: "silence-only")
    let silentStop = endpointStore.append(pcm(seconds: 35, active: false), epoch: endpointEpoch)
    check(silentStop?.reason == "maximum", "silence without prior voice only reaches the hard stop for backend quality rejection")
    endpointEpoch = endpointStore.reset(captureID: "manual")
    _ = endpointStore.append(pcm(seconds: 4.98, active: true), epoch: endpointEpoch)
    check(endpointStore.finishManually() == nil, "manual end rejects audio shorter than five seconds")
    _ = endpointStore.append(pcm(seconds: 0.02, active: true), epoch: endpointEpoch)
    let manual = endpointStore.finishManually()
    check(manual?.reason == "manual" && manual?.elapsed == 5, "native/web manual finish accepts five seconds")
    check(endpointStore.append(pcm(seconds: 2, active: true), epoch: endpointEpoch) == nil, "speech after finish is not captured as another utterance")
    for rate in [44_100.0, 48_000.0] {
        let inputFormat = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 2)!
        let converter = PCMConverter(input: inputFormat)!
        var converted = Data()
        for block in 0..<100 {
            let frames = Int(rate / 100)
            let input = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: AVAudioFrameCount(frames))!
            input.frameLength = AVAudioFrameCount(frames)
            for channel in 0..<2 {
                for frame in 0..<frames {
                    let position = Double(block * frames + frame) / rate
                    input.floatChannelData![channel][frame] = Float(sin(position * 2 * .pi * 440) * 0.2)
                }
            }
            if let output = converter.convert(input) { converted.append(output.pcm) }
        }
        check(abs(converted.count / 2 - 16_000) < 256, "\(rate)Hz must resample to approximately 16000 frames")
        check(converted.contains { $0 != 0 }, "resampled audio must contain sound")
        let wav = PCMStore.wav(converted)
        check(wav.count == 44 + converted.count, "WAV header size")
        check(String(data: wav.prefix(4), encoding: .ascii) == "RIFF", "RIFF header")
        check(Array(wav[24..<28]) == [0x80, 0x3e, 0, 0], "WAV sample rate must be 16000")
        let store = PCMStore(); let epoch = store.reset(enabled: true)
        _ = store.append(Data(repeating: 1, count: PCMStore.rollingLimit + 4000), epoch: epoch)
        check(store.consumeRolling().count == PCMStore.rollingLimit, "rolling buffer bounded to 15 seconds")
        check(store.consumeRolling().isEmpty, "commit clears utterance audio")
        let captureEpoch = store.reset(captureID: "test")
        let complete = store.append(pcm(seconds: 35, active: true), epoch: captureEpoch)
        check(complete?.pcm?.count == PCMStore.sampleRate * 30 * 2, "capture remains bounded to 30 seconds")
        store.reset()
        check(store.append(Data([1, 2]), epoch: captureEpoch) == nil, "cancellation rejects stale callbacks")
        let secondEpoch = store.reset(captureID: "second")
        check(store.append(Data(repeating: 9, count: 3200), epoch: captureEpoch) == nil, "first capture cannot append into second capture")
        let second = store.append(Data(repeating: 2, count: PCMStore.sampleRate * 30 * 2), epoch: secondEpoch)
        check(second?.id == "second" && second?.pcm?.allSatisfy { $0 == 2 } == true, "second capture remains independent and complete")
    }
    print("PASS: 15s minimum + 1.6s amplitude pause endpoint, 30s hard stop, 5s manual finish, enrollment/idle ASR isolation, explicit commands mode, two-capture lifecycle, real resampling, network/session safety")
    exit(0)
}
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = VoiceListener()
app.delegate = delegate
app.run()

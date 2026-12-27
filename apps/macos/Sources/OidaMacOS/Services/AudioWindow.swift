import AVFoundation
import Foundation

/// Owned by the tap's serial queue. A past ring overwrites the oldest frames.
/// A finite next window stops accepting samples at the requested frame.
struct AudioWindow {
    static let capacitySeconds = 120.0
    private var samples: [Float] = []
    private var index = 0
    private var count = 0
    private var rate = 0.0
    private var armed = false
    private var nextSeconds: Double?

    mutating func arm(nextSeconds: Double?) {
        self = AudioWindow()
        armed = true
        self.nextSeconds = nextSeconds
    }

    mutating func clear() { self = AudioWindow() }

    var isComplete: Bool { nextSeconds != nil && count > 0 && count == samples.count }
    var duration: Double { rate > 0 ? Double(count) / rate : 0 }

    mutating func append(_ frames: [Float], sampleRate: Double) {
        guard armed, !frames.isEmpty, !isComplete, sampleRate.isFinite, sampleRate > 0 else { return }
        if rate != sampleRate {
            rate = sampleRate
            let length = min(Self.capacitySeconds, nextSeconds ?? Self.capacitySeconds)
            samples = .init(repeating: 0, count: max(1, Int((length * rate).rounded())))
            count = 0
            index = 0
        }
        for sample in frames {
            if isComplete { break }
            samples[index] = sample
            index = (index + 1) % samples.count
            count = min(count + 1, samples.count)
        }
    }

    func snapshot(seconds: Double) throws -> CapturedAudio {
        guard count > 0 else { throw DaemonClientError.refused("No past audio is buffered yet. Arm Past or choose Next.") }
        let n = min(count, max(1, Int((seconds * rate).rounded())))
        let start = (index - n + samples.count) % samples.count
        let first = min(samples.count - start, n)
        return CapturedAudio(samples: Array(samples[start..<(start + first)]) + samples.prefix(n - first), rate: rate)
    }
}

struct CapturedAudio {
    let samples: [Float]
    let rate: Double
    var duration: Double { Double(samples.count) / rate }

    // Only this process's unfinished captures. Never scan the operator's
    // audio directory or delete files from another process or prior run.
    @MainActor private static var pending: Set<URL> = []

    @MainActor static func cleanPending() {
        for url in pending { try? FileManager.default.removeItem(at: url) }
        pending.removeAll()
    }

    @MainActor
    func withWAV<T>(
        system: Bool, directory: URL? = nil, ownerRetains: (T) -> Bool = { _ in false },
        perform: (URL) async throws -> T
    ) async throws -> T {
        let root = directory ?? FileManager.default.temporaryDirectory
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let source = system ? "native-system-output" : "mic-input"
        let url = root.appendingPathComponent("\(UUID().uuidString)-oida-\(source)-\(Int(duration.rounded()))s.wav")
        Self.pending.insert(url)
        var keep = false
        defer {
            Self.pending.remove(url)
            if !keep { try? FileManager.default.removeItem(at: url) }
        }
        try await Task.detached(priority: .userInitiated) { try write(to: url) }.value
        try Task.checkCancellation()
        let result = try await perform(url)
        keep = system && ownerRetains(result)
        return result
    }

    private func write(to url: URL) throws {
        guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 1, interleaved: false),
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(samples.count)),
              let channel = buffer.floatChannelData?[0] else { throw MicTapError.unsupportedFormat }
        buffer.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { pointer in
            if let base = pointer.baseAddress { channel.update(from: base, count: samples.count) }
        }
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        try file.write(from: buffer)
    }
}

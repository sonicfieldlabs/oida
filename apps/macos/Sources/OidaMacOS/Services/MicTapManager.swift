import AVFoundation
import Foundation

enum MicTapError: LocalizedError {
    case unsupportedFormat

    var errorDescription: String? {
        "The audio format is not supported."
    }
}

/// Ring-buffered microphone capture via AVAudioEngine, mirroring the system
/// tap so the floating listener can listen to the default input natively.
final class MicTapManager: @unchecked Sendable {
    var onLevel: (@Sendable (Double) -> Void)?

    private let engine = AVAudioEngine()
    private let queue = DispatchQueue(label: "org.sonicfield.oida.mic-tap")
    private var window = AudioWindow()
    private(set) var isCapturing = false

    var progress: (duration: Double, complete: Bool) {
        queue.sync { (window.duration, window.isComplete) }
    }

    func snapshot(seconds: Double) throws -> CapturedAudio {
        try queue.sync { try window.snapshot(seconds: seconds) }
    }

    func start(nextSeconds: Double?) throws {
        guard !isCapturing else { return }
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0 else { throw MicTapError.unsupportedFormat }
        queue.sync { window.arm(nextSeconds: nextSeconds) }
        input.installTap(onBus: 0, bufferSize: 4096, format: format) { [weak self] buffer, _ in
            self?.ingest(buffer)
        }
        engine.prepare()
        do {
            try engine.start()
        } catch {
            input.removeTap(onBus: 0)
            engine.stop()
            queue.sync { window.clear() }
            throw error
        }
        isCapturing = true
    }

    func stop() {
        guard isCapturing else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        isCapturing = false
        queue.sync { window.clear() }
    }

    private func ingest(_ buffer: AVAudioPCMBuffer) {
        guard let channelData = buffer.floatChannelData else { return }
        let frames = Int(buffer.frameLength)
        guard frames > 0 else { return }
        let channels = Int(buffer.format.channelCount)
        var mono = [Float](repeating: 0, count: frames)
        for channel in 0..<channels {
            let data = channelData[channel]
            for frame in 0..<frames {
                mono[frame] += data[frame] / Float(channels)
            }
        }
        var energy: Double = 0
        for value in mono { energy += Double(value * value) }
        let rms = (energy / Double(frames)).squareRoot()
        onLevel?(min(1.0, rms * 3.2))
        let capturedMono = mono
        let sampleRate = buffer.format.sampleRate
        queue.async { [weak self] in
            self?.window.append(capturedMono, sampleRate: sampleRate)
        }
    }
}

import Foundation

/// Pin the complete owner identity for this app session. The PID can change
/// across restarts. The workspace, generation and data binding cannot.
struct OwnerIdentity: Decodable, Equatable {
    let contract: String
    let owner: String
    let mode: String
    let workspace_id: String?
    let generation: String?
    let binding: String

    var label: String {
        if let workspace_id, let generation { return "\(workspace_id) · \(generation)" }
        return "Standalone · \(binding.prefix(10))"
    }

    func validate(environment: [String: String]) throws {
        func value(_ suffix: String) throws -> String? {
            let values = Set(["KHIPU", "TELAR", "LISTENINGSTACK"].compactMap { environment["\($0)_WORKSPACE_\(suffix)"] })
            guard values.count <= 1 else { throw OwnerError.mismatch }
            return values.first
        }
        let expectedID = try value("ID")
        let expectedGeneration = try value("GENERATION")
        let expectedBinding = try value("BINDING")
        guard contract == "centaur/owner-identity/v1", owner == "oida",
              binding.utf8.count == 64, binding.allSatisfy(\.isHexDigit),
              expectedID == nil || expectedID == workspace_id,
              expectedGeneration == nil || expectedGeneration == generation,
              expectedBinding == nil || expectedBinding == binding else { throw OwnerError.mismatch }
        if mode == "legacy", workspace_id == nil, generation == nil { return }
        guard mode == "workspace", let workspace_id, let generation,
              [workspace_id, generation].allSatisfy({ !$0.isEmpty && $0.utf8.allSatisfy { (33...126).contains($0) } })
        else { throw OwnerError.mismatch }
    }

    func apply(to request: inout URLRequest) {
        guard mode == "workspace" else { return }
        request.setValue(workspace_id, forHTTPHeaderField: "X-Khipu-Workspace")
        request.setValue(generation, forHTTPHeaderField: "X-Khipu-Generation")
        request.setValue(binding, forHTTPHeaderField: "X-Khipu-Binding")
    }
}

enum OwnerError: LocalizedError {
    case pair(OwnerIdentity)
    case mismatch

    var errorDescription: String? {
        switch self {
        case .pair(let owner): return "Confirm the Oída owner in Control Center. \(owner.label)"
        case .mismatch: return "The Oída owner differs from the configured workspace. Check your workspace and restart."
        }
    }
}

actor OwnerBinding {
    private var pinned: OwnerIdentity?
    private let environment: [String: String]

    init(environment: [String: String] = ProcessInfo.processInfo.environment) {
        self.environment = environment
    }

    func check(_ owner: OwnerIdentity) throws {
        try owner.validate(environment: environment)
        if let pinned {
            guard owner == pinned else { throw OwnerError.mismatch }
        } else {
            let specified = ["KHIPU", "TELAR", "LISTENINGSTACK"].contains { environment["\($0)_WORKSPACE_ID"] != nil }
            guard owner.mode == "legacy" || specified else { throw OwnerError.pair(owner) }
            pinned = owner
        }
    }

    func pair(_ owner: OwnerIdentity) throws {
        try owner.validate(environment: environment)
        guard pinned == nil || pinned == owner else { throw OwnerError.mismatch }
        pinned = owner
    }
}

final class LocalDaemonDelegate: NSObject, URLSessionTaskDelegate {
    // No redirected bearer, capture path, or workspace headers.
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

import Foundation

struct AudioModelSelector: Codable, Equatable {
    let provider_id: String
    let model_id: String
    let deployment_id: String

    var isLocal: Bool { ["oida_moss", "local_audio"].contains(provider_id) }
}

struct ListeningModel: Decodable, Identifiable {
    let id: String
    let name: String
    let audio_model: AudioModelSelector?
    let available: Bool
    let configured: Bool?
    let installed: Bool?
    let loaded: Bool?
    let unavailable_reason: String?
    struct Capability: Decodable {
        struct Usage: Decodable { let execution: String? }
        let usage: Usage?
    }
    let capability: Capability?

    var isLocal: Bool { capability?.usage?.execution != "external" && (audio_model?.isLocal ?? (installed == true)) }
    var canListen: Bool { isLocal && available }
    var canLoad: Bool {
        audio_model?.provider_id == "oida_moss" && installed == true && available && loaded != true
    }
    var status: String {
        guard canListen else { return unavailable_reason ?? "Unavailable" }
        return loaded == true ? "Loaded" : (installed == true ? "Installed" : "Available")
    }
}

struct ListeningOptions: Decodable {
    struct Controls: Decodable { let selectable_modes: [String] }
    let models: [ListeningModel]
    let route_presets: [RoutePresetModel]
    let controls: Controls

    var localModels: [ListeningModel] {
        var seen = Set<String>()
        return models.filter { $0.isLocal && seen.insert($0.audio_model?.deployment_id ?? $0.id).inserted }
    }

    // The floating surface is private. Memory and agent-native requests have
    // separate workflows and need parameters this surface does not collect.
    var presets: [RoutePresetModel] {
        route_presets.filter { $0.enabledByDefault == true && !["remember", "recall", "agent-native"].contains($0.id) }
    }
}

struct LoadModelRequest: Encodable {
    let audio_model: AudioModelSelector
    let operation_id = UUID().uuidString
}

struct LoadModelResponse: Decodable {
    let operation_id: String
    let deployment_id: String
    let status: String
    let model_id: String
}

/// A value captured at the listen gesture. Grants and questions never enter
/// preferences or leak from the floating surface into dashboard requests.
struct ListeningSelection {
    var audioModel: AudioModelSelector?
    var modelID: String?
    var mode: String?
    var question: String?
    var consent = false
    let operationID = UUID().uuidString

    func validated(for preset: String, models: [ListeningModel], modes: [String]) throws -> Self {
        var result = self
        result.question = question?.trimmingCharacters(in: .whitespacesAndNewlines)
        if result.question?.isEmpty == true { result.question = nil }
        guard (result.question?.unicodeScalars.count ?? 0) <= 4096 else {
            throw DaemonClientError.refused("Use a focus question of up to 4096 characters.")
        }
        if let mode, !modes.contains(mode) {
            throw DaemonClientError.refused("The selected listening mode is unavailable. Refresh the listening options.")
        }
        if preset == "signal" {
            result.audioModel = nil
            result.modelID = nil
        } else if let audioModel {
            guard modelID == nil, models.contains(where: { $0.canListen && $0.audio_model == audioModel }) else {
                throw DaemonClientError.refused("The selected deployment is unavailable for local listening. Choose another model or Signal.")
            }
        } else if let modelID {
            guard models.contains(where: { $0.canListen && $0.id == modelID }) else {
                throw DaemonClientError.refused("The selected local model is unavailable. Choose another model or Signal.")
            }
        }
        return result
    }
}

struct ListeningOutcome: Codable {
    struct Receipt: Codable { let recovery: String? }
    struct Decision: Codable { let reason: String? }
    let receipt: Receipt?
    let route_decision: Decision?

    static func requireEvent(_ event: ListeningEventSummary?, outcome: String?, route: Self?) throws -> ListeningEventSummary {
        guard outcome != "refused", let event, event.aggregate != nil else {
            let reason = route?.route_decision?.reason ?? (outcome == "refused" ? "Listening was refused." : "No reading was returned.")
            throw DaemonClientError.refused([reason, route?.receipt?.recovery].compactMap { $0 }.joined(separator: " "))
        }
        return event
    }
}

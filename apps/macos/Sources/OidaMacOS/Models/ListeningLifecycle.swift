import Foundation

enum ListeningPhase: String, Codable {
    case idle
    case capturing
    case processing
    case result
    case failed
}

struct DashboardNativeState: Encodable {
    let latestReading: ListeningEventSummary?
    let phase: String
    let source: String
    let preset: String
    let direction: String
    let captureSeconds: Double
    let progress: Double
    let secondsRemaining: Double?
    let status: String
    let error: String?
    let eventId: String?
    let logs: [String]
    let customMode: Bool
    let selectedSkillIDs: [String]?
    let musicIDEnabled: Bool
    let appearance: String
    let settingsRequestID: Int
    let listenHotkey: String
    let summonHotkey: String
    let hotkeyStatus: String
}

struct DashboardShellMessage {
    let selection: ListeningSelection
    let action: String
    let source: String?
    let preset: String?
    let direction: String?
    let seconds: Double?
    let customMode: Bool?
    let selectedSkillIDs: [String]?
    let musicIDEnabled: Bool?
    let appearance: String?
    let sessionName: String?
    let listenHotkey: String?
    let summonHotkey: String?

    init?(body: Any) {
        if let action = body as? String {
            selection = ListeningSelection()
            self.action = action
            source = nil
            preset = nil
            direction = nil
            seconds = nil
            customMode = nil
            selectedSkillIDs = nil
            musicIDEnabled = nil
            appearance = nil
            sessionName = nil
            listenHotkey = nil
            summonHotkey = nil
            return
        }
        guard let payload = body as? [String: Any], let action = payload["action"] as? String else {
            return nil
        }
        var selection = ListeningSelection()
        if let raw = payload["consentGranted"] {
            guard let value = raw as? NSNumber, CFGetTypeID(value) == CFBooleanGetTypeID() else { return nil }
            selection.consent = value.boolValue
        }
        selection.mode = payload["listeningMode"] as? String
        selection.question = payload["focusQuestion"] as? String
        selection.modelID = payload["modelId"] as? String
        if let value = payload["audioModel"], !(value is NSNull) {
            guard JSONSerialization.isValidJSONObject(value),
                  let data = try? JSONSerialization.data(withJSONObject: value),
                  let selector = try? JSONDecoder().decode(AudioModelSelector.self, from: data) else { return nil }
            selection.audioModel = selector
        }
        self.selection = selection
        self.action = action
        source = payload["source"] as? String
        preset = payload["preset"] as? String
        direction = payload["direction"] as? String
        customMode = (payload["custom"] as? NSNumber)?.boolValue
        selectedSkillIDs = payload["skills"] as? [String]
        musicIDEnabled = (payload["musicId"] as? NSNumber)?.boolValue
        appearance = payload["appearance"] as? String
        sessionName = payload["sessionName"] as? String
        listenHotkey = payload["listenHotkey"] as? String
        summonHotkey = payload["summonHotkey"] as? String
        if let value = payload["seconds"] as? NSNumber {
            seconds = value.doubleValue
        } else {
            seconds = nil
        }
    }
}

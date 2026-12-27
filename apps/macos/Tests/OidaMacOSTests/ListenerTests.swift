import Foundation
import Testing
@testable import OidaMacOS

@Test func pastSnapshotDoesNotBorrowFutureFrames() throws {
    var audio = AudioWindow()
    audio.arm(nextSeconds: nil)
    #expect(throws: DaemonClientError.self) { try audio.snapshot(seconds: 10) }
    audio.append([1, 2], sampleRate: 1)
    let past = try audio.snapshot(seconds: 10)
    audio.append([3, 4], sampleRate: 1)
    #expect(past.samples == [1, 2])
    #expect(past.duration == 2)
    #expect(try audio.snapshot(seconds: 2).samples == [3, 4])
    audio.clear()
    audio.append([5], sampleRate: 1)
    #expect(audio.duration == 0)
}

@Test func futureWindowStopsOnTheRequestedFrame() throws {
    var audio = AudioWindow()
    audio.arm(nextSeconds: 2)
    audio.append([1, 2, 3, 4, 5], sampleRate: 2)
    audio.append([6], sampleRate: 2)
    #expect(audio.isComplete)
    #expect(try audio.snapshot(seconds: 2).samples == [1, 2, 3, 4])
}

@Test func ringWrapAndRateChangeKeepWindowsSeparate() throws {
    var audio = AudioWindow()
    audio.arm(nextSeconds: nil)
    audio.append((1...124).map(Float.init), sampleRate: 1)
    #expect(try audio.snapshot(seconds: 6).samples == [119, 120, 121, 122, 123, 124])
    audio.append([5, 6], sampleRate: 2)
    #expect(try audio.snapshot(seconds: 6).samples == [5, 6])
}

@Test @MainActor func onlyThisGesturesTemporaryAudioIsRemoved() async throws {
    let manager = FileManager.default
    let directory = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try manager.createDirectory(at: directory, withIntermediateDirectories: true)
    defer { try? manager.removeItem(at: directory) }
    let old = directory.appendingPathComponent("existing-oida-mic-input-1s.wav")
    try Data([1]).write(to: old)
    let snapshot = CapturedAudio(samples: .init(repeating: 0, count: 160), rate: 16_000)
    for system in [true, false] {
        let path = try await snapshot.withWAV(system: system, directory: directory) { url in
            #expect(manager.fileExists(atPath: url.path))
            return url
        }
        #expect(!manager.fileExists(atPath: path.path))
        do {
            try await snapshot.withWAV(system: system, directory: directory) { _ in
                throw CancellationError()
            }
            Issue.record("Expected cancellation")
        } catch is CancellationError {}
        #expect(try manager.contentsOfDirectory(atPath: directory.path) == [old.lastPathComponent])
    }
}

private func workspace(_ id: String = "A", generation: String = "1", binding: Character = "a") -> OwnerIdentity {
    OwnerIdentity(
        contract: "centaur/owner-identity/v1", owner: "oida", mode: "workspace",
        workspace_id: id, generation: generation, binding: String(repeating: binding, count: 64)
    )
}

@Test func unknownOwnerNeedsPairingAndCannotRetarget() async throws {
    let binding = OwnerBinding(environment: [:])
    let owner = workspace()
    await #expect(throws: OwnerError.self) { try await binding.check(owner) }
    try await binding.pair(owner)
    try await binding.check(owner)
    for replacement in [workspace("B"), workspace(generation: "2"), workspace(binding: "b")] {
        await #expect(throws: OwnerError.self) { try await binding.check(replacement) }
        await #expect(throws: OwnerError.self) { try await binding.pair(replacement) }
    }
    var request = URLRequest(url: URL(string: "http://127.0.0.1:8765")!)
    owner.apply(to: &request)
    #expect(request.value(forHTTPHeaderField: "X-Khipu-Workspace") == "A")
    #expect(request.value(forHTTPHeaderField: "X-Khipu-Generation") == "1")
    #expect(request.value(forHTTPHeaderField: "X-Khipu-Binding") == owner.binding)
}

@Test func conflictingLegacyOrStaleWorkspaceFailsClosed() throws {
    let owner = workspace()
    try owner.validate(environment: ["TELAR_WORKSPACE_ID": "A", "KHIPU_WORKSPACE_GENERATION": "1"])
    #expect(throws: OwnerError.self) {
        try owner.validate(environment: ["KHIPU_WORKSPACE_ID": "A", "LISTENINGSTACK_WORKSPACE_ID": "B"])
    }
    #expect(throws: OwnerError.self) { try owner.validate(environment: ["KHIPU_WORKSPACE_GENERATION": "2"]) }
    #expect(throws: OwnerError.self) { try owner.validate(environment: ["KHIPU_WORKSPACE_BINDING": "new"]) }
}

@Test func acceptOnlyLoopbackOrigins() throws {
    for url in ["http://127.0.0.1:8765", "https://localhost", "http://[::1]:8000"] {
        #expect(try DaemonClient(baseURLString: url).baseURL.absoluteString == url)
    }
    for url in ["https://example.org", "http://127.0.0.1@other", "file:///tmp",
                "http://localhost:8080/secret", "http://localhost?token=demo", "http://localhost#other"] {
        #expect(throws: DaemonClientError.self) { try DaemonClient(baseURLString: url).baseURL }
    }
}

@Test func nativeInputsAreOneShotAndPermissionMustBeBoolean() throws {
    let first = try #require(DashboardShellMessage(body: ["action": "listen", "focusQuestion": "texture?", "consentGranted": true]))
    #expect(first.selection.consent)
    #expect(first.selection.question == "texture?")
    let next = try #require(DashboardShellMessage(body: ["action": "listen"]))
    #expect(!next.selection.consent)
    #expect(next.selection.question == nil)
    #expect(first.selection.operationID != next.selection.operationID)
    #expect(DashboardShellMessage(body: ["action": "listen", "consentGranted": 1]) == nil)
    #expect(DashboardShellMessage(body: ["action": "listen", "audioModel": ["model_id": "missing deployment"]]) == nil)
}

@Test func allChoicesComeFromTheOwnerAndSignalDropsTheModel() throws {
    let manifest = #"""
    {"controls":{"selectable_modes":["field"]},"route_presets":[
        {"id":"basic","name":"General","enabled_by_default":true},
        {"id":"auto","name":"Auto","enabled_by_default":true},
        {"id":"remember","name":"Remember","enabled_by_default":true},
        {"id":"other","name":"Other","enabled_by_default":false}],
     "models":[
        {"id":"A","name":"MOSS","installed":true,"available":true,
         "audio_model":{"provider_id":"oida_moss","model_id":"test","deployment_id":"deploy-A"}},
        {"id":"B","name":"External","available":true,
         "audio_model":{"provider_id":"google","model_id":"test","deployment_id":"deploy-B"}},
        {"id":"C","name":"Offline","available":false,"installed":true}]}
    """#
    let options = try JSONDecoder().decode(ListeningOptions.self, from: Data(manifest.utf8))
    #expect(options.presets.map(\.id) == ["basic", "auto"])
    #expect(options.localModels.map(\.id) == ["A", "C"])
    #expect(options.localModels[0].canLoad)
    let selection = ListeningSelection(audioModel: options.models[0].audio_model, mode: "field", question: "  ")
    let signal = try selection.validated(for: "signal", models: options.models, modes: options.controls.selectable_modes)
    #expect(signal.audioModel == nil && signal.modelID == nil && signal.question == nil)
    let explicit = try selection.validated(for: "basic", models: options.models, modes: options.controls.selectable_modes)
    #expect(explicit.audioModel?.deployment_id == "deploy-A")
    #expect(throws: DaemonClientError.self) { try selection.validated(for: "basic", models: [], modes: ["field"]) }
    #expect(throws: DaemonClientError.self) { try selection.validated(for: "basic", models: options.models, modes: []) }
    #expect(throws: DaemonClientError.self) {
        try ListeningSelection(audioModel: options.models[1].audio_model).validated(for: "basic", models: options.models, modes: [])
    }
}

@Test func identityRequiresCompleteRevisionAndCountsScalars() throws {
    let revision = String(repeating: "a", count: 64)
    let full = String(repeating: "b", count: 64)
    func document(_ truncated: Bool) -> ListeningDocument {
        ListeningDocument(text: "", sha256: revision, document_sha256: full, max_characters: 1, truncated: truncated, path: "")
    }
    let edit = try document(false).edit("🎧")
    #expect(edit.expected_sha256 == revision)
    #expect(edit.expected_document_sha256 == full)
    #expect(throws: DaemonClientError.self) { try document(true).edit("a") }
    #expect(throws: DaemonClientError.self) { try document(false).edit("aa") }
}

@Test @MainActor func backgroundRefreshCannotPopulatePrivateReadings() throws {
    let store = ShellStore()
    for id in ["historical", "other-instance"] {
        let fixture = #"{"config":{},"state":{"latest_event":{"id":"\#(id)"}}}"#
        store.applyBackgroundStatus(try JSONDecoder().decode(BackgroundStatusResponse.self, from: Data(fixture.utf8)))
        #expect(store.latestEvent?.id == id)
        #expect(store.floatingEvent == nil && store.dashboardReading == nil)
    }
}

@Test func refusalIsNeverRenderedAsAReading() throws {
    let data = #"{"outcome":"refused","route_outcome":{"route_decision":{"reason":"Missing consent"},"receipt":{"recovery":"Confirm permission."}},"background":{}}"#
    let result = try JSONDecoder().decode(ListenEventResponse.self, from: Data(data.utf8))
    do {
        _ = try ListeningOutcome.requireEvent(result.listeningEvent, outcome: result.outcome, route: result.route_outcome)
        Issue.record("Refusal silently became a reading")
    } catch {
        #expect(error.localizedDescription == "Missing consent Confirm permission.")
    }
}

@Test @MainActor func ungrantedAndUnarmedCapturesFailBeforeOpeningATap() throws {
    let store = ShellStore()
    store.health = try JSONDecoder().decode(HealthResponse.self, from: Data(#"{"ok":true,"name":"fixture"}"#.utf8))
    store.presets = try JSONDecoder().decode([RoutePresetModel].self, from: Data(#"[{"id":"basic","name":"General"}]"#.utf8))
    store.listenNow(preset: "basic", source: "system", direction: "future")
    #expect(store.floatingError?.contains("permission") == true)
    store.permitSourceOnce = true
    store.listenNow(preset: "basic", source: "mic", direction: "past")
    #expect(store.floatingError?.contains("Arm Past") == true)
    #expect(!store.permitSourceOnce)
    #expect(store.armedSource == nil)
    #expect(!store.isListenBusy)
    #expect(!store.nativeSystemAudioActive)
}

@Test @MainActor func onlyOwnerAcceptedSystemCapturesMayOutliveTheRequest() async throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let audio = CapturedAudio(samples: .init(repeating: 0, count: 128), rate: 16_000)
    for system in [true, false] {
        let url = try await audio.withWAV(system: system, directory: directory, ownerRetains: { _ in true }) { $0 }
        #expect(FileManager.default.fileExists(atPath: url.path) == system)
    }
}

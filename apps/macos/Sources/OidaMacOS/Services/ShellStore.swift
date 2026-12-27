import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

@MainActor
final class ShellStore: ObservableObject {
    @Published var enableDAW = UserDefaults.standard.bool(forKey: "oida.enableDAW") {
        didSet { UserDefaults.standard.set(enableDAW, forKey: "oida.enableDAW") }
    }
    var dawSocket: String { ProcessInfo.processInfo.environment["OIDA_DAW_SOCKET"] ?? "~/.oida/daw.sock" }
    var dawEnabledByEnvironment: Bool { ProcessInfo.processInfo.environment["OIDA_DAW_ENABLE"] == "1" }
    @Published var permitSourceOnce = false
    @Published private(set) var dashboardError: String?
    let daemonBaseURL: String
    @Published private(set) var ownerToPair: OwnerIdentity?
    @Published private(set) var ownerLabel: String?
    @Published private(set) var canStartDaemon = false
    @Published private(set) var models: [ListeningModel] = []
    @Published private(set) var modes: [String] = []
    @Published var selectedModel: ListeningModel?
    @Published var selectedMode: String?
    @Published private(set) var loadingModel = false
    @Published private(set) var cancelling = false
    private var currentOperationID: String?
    @Published private(set) var armedSource: String?
    @Published private(set) var isArming = false
    @Published private(set) var floatingError: String?
    @Published private(set) var floatingRequestedModel: String?
    @Published private(set) var dashboardReading: ListeningEventSummary?
    @Published var health: HealthResponse?
    @Published var background: BackgroundStatusResponse?
    @Published var liveSignal: LiveSignalResponse?
    @Published var latestEvent: ListeningEventSummary?
    /// Session-scoped reading shown by the floating listener. Persisted
    /// background history still hydrates `latestEvent` for the control center,
    /// but must not fill a newly launched floating panel with an old result.
    @Published private(set) var floatingEvent: ListeningEventSummary?
    @Published var recentEvents: [ListeningEventSummary] = []
    @Published var pinnedEvents: [ListeningEventSummary] = []
    @Published var latestHistoryExport: BackgroundHistoryResponse?
    @Published var latestHistoryArchive: BackgroundHistoryArchiveResponse?
    @Published var historyActionMessage: String?
    @Published var latestConversation: ConversationAskResponse?
    @Published var isAskingConversation = false
    @Published var latestGeneration: GenerationRecord?
    @Published var latestGenerationHistory: GenerationHistoryResponse?
    @Published var generationActionMessage: String?
    @Published var isCreatingGenerationPrompt = false
    @Published var latestRouteComparison: RouteComparisonSummary?
    @Published var errorMessage: String?
    @Published var isRefreshing = false
    @Published var isCapturing = false
    @Published var isRerunningRoute = false
    @Published var latestNativeSystemAudioTempPath: String?
    @Published var nativeSystemAudioTempStatus: NativeSystemAudioTempStatusResponse?
    @Published var isCleaningNativeSystemAudioTemp = false
    @Published var isStartingDaemon = false
    @Published var managedDaemonRunning = false
    @Published var daemonLogLines: [String] = []
    @Published var launchAtLoginStatus = LaunchAtLoginManager.statusLabel
    @Published var nativeSystemAudioState = SystemAudioTapState.idle
    @Published var nativeSystemAudioBands: [Double] = []
    @Published var nativeSystemAudioRMS = 0.0
    @Published var nativeSystemAudioPeak = 0.0
    @Published var nativeSystemAudioSampleRate: Double?
    @Published var nativeSystemAudioChannelCount: Int?
    @Published var nativeSystemAudioUpdatedAt: Date?
    @Published var nativeSystemAudioRoute: NativeSystemAudioRoutePayload?
    @Published var listenHotkey: String {
        didSet {
            UserDefaults.standard.set(listenHotkey, forKey: Defaults.captureHotkey)
        }
    }
    @Published var summonHotkey: String {
        didSet {
            UserDefaults.standard.set(summonHotkey, forKey: Defaults.summonHotkey)
        }
    }
    @Published var hotkeyStatus = "No global hotkey"
    @Published private(set) var settingsRequestID = 0
    @Published private(set) var listeningPhase = ListeningPhase.idle
    @Published private(set) var listeningProgress = 0.0
    @Published private(set) var listeningSecondsRemaining: Double?
    @Published private(set) var listeningStatusText = "Ready"
    @Published var micLevel: Double = 0
    @Published var presets: [RoutePresetModel] = []
    @Published var customSkillIDs: [String]?
    @Published var musicIDEnabled: Bool {
        didSet {
            UserDefaults.standard.set(musicIDEnabled, forKey: Defaults.musicIDEnabled)
        }
    }
    @Published var appearanceMode: String {
        didSet {
            let normalized = appearanceMode == "dark" ? "dark" : "light"
            UserDefaults.standard.set(normalized, forKey: Defaults.appearanceMode)
            floatingPanel?.setAppearance(
                NSAppearance(named: normalized == "dark" ? .darkAqua : .aqua)
            )
        }
    }
    @Published var currentSessionName = ""
    @Published var selectedSource: String {
        didSet {
            if oldValue != selectedSource { permitSourceOnce = false; disarmPast() }
            UserDefaults.standard.set(selectedSource, forKey: Defaults.listenSource)
        }
    }
    @Published var selectedPreset: String {
        didSet {
            UserDefaults.standard.set(selectedPreset, forKey: Defaults.routePreset)
            if oldValue != selectedPreset {
                permitSourceOnce = false
                customSkillIDs = nil
            }
        }
    }
    /// Temporal direction of the listen gesture (spec v1.2 capture):
    /// "past" slices what the ring buffer already heard before the trigger;
    /// "future" records the window after it.
    @Published var selectedDirection: String {
        didSet {
            if oldValue != selectedDirection { permitSourceOnce = false; disarmPast() }
            UserDefaults.standard.set(selectedDirection, forKey: Defaults.listenDirection)
        }
    }
    @Published var selectedCaptureSeconds: Double {
        didSet {
            if oldValue != selectedCaptureSeconds { permitSourceOnce = false }
            UserDefaults.standard.set(selectedCaptureSeconds, forKey: Defaults.captureSeconds)
        }
    }

    private let client: DaemonClient
    private let supervisor = DaemonSupervisor()
    private let systemAudioTap = SystemAudioTapManager()
    private let micTap = MicTapManager()
    private var pollingTask: Task<Void, Never>?
    private var listenTask: Task<Void, Never>?
    private var floatingPanel: FloatingPanelController?
    private var hasBootstrapped = false
    private var claimedCaptureRequestIds: Set<String> = []

    init() {
        let url = UserDefaults.standard.string(forKey: Defaults.daemonBaseURL) ?? "http://127.0.0.1:8765"
        daemonBaseURL = url
        listenHotkey = UserDefaults.standard.string(forKey: Defaults.captureHotkey) ?? "control+option+l"
        summonHotkey = UserDefaults.standard.string(forKey: Defaults.summonHotkey) ?? "control+option+h"
        selectedSource = UserDefaults.standard.string(forKey: Defaults.listenSource) ?? "system"
        selectedPreset = UserDefaults.standard.string(forKey: Defaults.routePreset) ?? "basic"
        customSkillIDs = nil
        musicIDEnabled = UserDefaults.standard.bool(forKey: Defaults.musicIDEnabled)
        appearanceMode = UserDefaults.standard.string(forKey: Defaults.appearanceMode) == "dark" ? "dark" : "light"
        selectedDirection = UserDefaults.standard.string(forKey: Defaults.listenDirection) ?? "future"
        let savedSeconds = UserDefaults.standard.double(forKey: Defaults.captureSeconds)
        selectedCaptureSeconds = (0.25...AudioWindow.capacitySeconds).contains(savedSeconds) ? savedSeconds : 10
        client = DaemonClient(baseURLString: url)
        micTap.onLevel = { [weak self] level in
            Task { @MainActor in
                if self?.micTap.isCapturing == true { self?.micLevel = level }
            }
        }
        supervisor.onLogLine = { [weak self] line in
            self?.appendDaemonLog(line)
        }
        supervisor.onExit = { [weak self] status in
            self?.managedDaemonRunning = false
            self?.appendDaemonLog("Managed daemon exited with status \(status)")
        }
        systemAudioTap.onStateChange = { [weak self] state in
            self?.nativeSystemAudioState = state
            switch state {
            case .failed(let reason):
                if self?.armedSource == "system" { self?.disarmPast() }
                self?.appendDaemonLog("System audio tap failed: \(reason)")
            case .unavailable(let reason):
                self?.appendDaemonLog("System audio tap unavailable: \(reason)")
            case .capturing:
                self?.appendDaemonLog("System audio tap ready")
            default:
                break
            }
        }
        systemAudioTap.onSnapshot = { [weak self] snapshot in
            self?.nativeSystemAudioBands = snapshot.bands
            self?.nativeSystemAudioRMS = snapshot.rms
            self?.nativeSystemAudioPeak = snapshot.peak
            self?.nativeSystemAudioSampleRate = snapshot.sampleRate
            self?.nativeSystemAudioChannelCount = snapshot.channelCount
            self?.nativeSystemAudioUpdatedAt = snapshot.updatedAt
        }
        systemAudioTap.onRouteChange = { [weak self] route in
            self?.nativeSystemAudioRoute = route
        }
        // The managed daemon's stdout/stderr are pipes into this app; if the app
        // quits without stopping it, the orphan dies on its next log write
        // (SIGPIPE). Stop it cleanly instead. Externally-started daemons are
        // never touched.
        NotificationCenter.default.addObserver(
            forName: NSApplication.willTerminateNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.shutdownManagedDaemon()
            }
        }
    }

    var daemonOnline: Bool {
        health?.ok == true
    }

    var isListening: Bool {
        listeningPhase == .capturing
    }

    var isProcessing: Bool {
        listeningPhase == .processing
    }

    var isListenBusy: Bool {
        isListening || isProcessing
    }

    var engineState: String {
        health?.engine?.state ?? "unknown"
    }

    var engineLabel: String {
        switch engineState {
        case "ready": return "MOSS ready"
        case "warming": return "MOSS warming…"
        case "cold": return "MOSS cold"
        case "degraded": return "MOSS unavailable"
        case "stub": return "DSP only"
        default: return health?.engine?.profile ?? "engine"
        }
    }

    var preferredColorScheme: ColorScheme {
        appearanceMode == "dark" ? .dark : .light
    }

    var floatingStatusText: String {
        if !daemonOnline { return "daemon offline" }
        if isListening { return listeningStatusText }
        if isProcessing { return "operating listening…" }
        if engineState == "warming" { return "warming the ear" }
        if nativeSystemAudioActive { return "hearing the system" }
        return engineState == "ready" ? "idle · ready" : "idle · \(engineLabel.lowercased())"
    }

    var statusLabel: String {
        if let errorMessage {
            return shortLabel(errorMessage, maxLength: 42)
        }
        if background?.config.paused == true {
            return "Paused"
        }
        if let status = background?.state.status, !status.isEmpty {
            return displayStatus(status)
        }
        return daemonOnline ? "Idle" : "Offline"
    }

    var hasActiveLiveSession: Bool {
        background?.state.activeLiveSessionId?.isEmpty == false
    }

    var defaultCaptureSeconds: Double {
        background?.config.defaultCaptureSeconds ?? 10
    }

    var defaultRoutePreset: String {
        background?.config.defaultRoutePreset ?? "basic"
    }

    var isPaused: Bool {
        background?.config.paused == true
    }

    var memoryMatchCount: Int {
        latestEvent?.memory?.similarTraceIds?.count ?? 0
    }

    var floatingMemoryMatchCount: Int {
        floatingEvent?.memory?.similarTraceIds?.count ?? 0
    }

    var recentHistoryPersistent: Bool {
        background?.config.recentHistory?.persist != false
    }

    var canRerunLatestEvent: Bool {
        latestEvent?.segment?.dataRef?.uri?.isEmpty == false
    }

    var signalBands: [Double] {
        if nativeSystemAudioState == .capturing, !nativeSystemAudioBands.isEmpty {
            return nativeSystemAudioBands
        }
        return liveSignal?.bands ?? []
    }

    var signalMeterLabel: String {
        if nativeSystemAudioState == .capturing {
            let rms = Int(round(nativeSystemAudioRMS * 100))
            let peak = Int(round(nativeSystemAudioPeak * 100))
            return "System RMS \(rms)% / peak \(peak)%"
        }
        guard let meter = liveSignal?.meter else { return "No live signal" }
        let rms = Int(round((meter.rms ?? 0) * 100))
        let peak = Int(round((meter.peak ?? 0) * 100))
        return "RMS \(rms)% / peak \(peak)%"
    }

    var nativeSystemAudioActive: Bool {
        nativeSystemAudioState == .capturing
    }

    var nativeSystemAudioTempFileCount: Int {
        nativeSystemAudioTempStatus?.fileCount ?? 0
    }

    var nativeSystemAudioTempSummary: String {
        let count = nativeSystemAudioTempFileCount
        let noun = count == 1 ? "file" : "files"
        return "\(count) temp \(noun) / \(byteCountLabel(nativeSystemAudioTempStatus?.bytes)) / \(nativeSystemAudioRetentionLabel)"
    }

    var nativeSystemAudioRetentionLabel: String {
        let retention = background?.config.nativeTempAudioRetention ?? nativeSystemAudioTempStatus?.retention
        switch retention?.policy {
        case "keep":
            return "keep until cleaned"
        case "delete_after_days":
            let days = retention?.deleteAfterDays ?? 1
            return "delete after \(formatDays(days))"
        case "delete_after_session":
            return "delete after session"
        default:
            return "temp policy"
        }
    }

    var nativeSystemAudioRouteLabel: String {
        guard let route = nativeSystemAudioRoute else { return "Display system mix" }
        if let displayId = route.displayId {
            return "\(route.label) / display \(displayId)"
        }
        return route.label
    }

    var signalSourceLabel: String {
        if nativeSystemAudioActive {
            return "Native system output tap / \(nativeSystemAudioRouteLabel)"
        }
        return liveSignal?.source?.label ?? "No live source"
    }

    /// One-time app startup: hotkeys, polling, daemon supervision,
    /// and the floating listener. Everything converges on one daemon instance.
    func bootstrap() async {
        guard !hasBootstrapped else { return }
        hasBootstrapped = true
        registerHotkeys()
        await refresh()
        if canStartDaemon { await startDaemon() }
        startPolling()
        showFloatingListener()
    }

    func shutdownManagedDaemon() {
        listenTask?.cancel()
        CapturedAudio.cleanPending()
        micTap.stop()
        supervisor.stop()
    }

    func pairOwner(_ owner: OwnerIdentity) async {
        do {
            try await client.binding.pair(owner)
            await refresh()
        } catch { errorMessage = error.localizedDescription }
    }

    func loadSelectedModel() async {
        guard !loadingModel, !isListenBusy, let selectedModel, selectedModel.canLoad,
              let audioModel = selectedModel.audio_model else { return }
        let request = LoadModelRequest(audio_model: audioModel)
        loadingModel = true
        currentOperationID = request.operation_id
        defer { loadingModel = false; currentOperationID = nil; cancelling = false }
        do {
            try await client.load(request)
            floatingError = nil
            await loadPresets()
        } catch { floatingError = error.localizedDescription }
    }

    func loadPresets() async {
        do {
            let manifest = try await client.listeningOptions()
            let loaded = manifest.presets
            presets = loaded
            models = manifest.localModels
            modes = manifest.controls.selectable_modes
            if let previous = selectedModel {
                // An unavailable explicit selection must stay visible. Do not
                // silently substitute a different deployment on refresh.
                if let updated = models.first(where: { $0.id == previous.id && $0.audio_model == previous.audio_model }) {
                    selectedModel = updated
                }
            }
            // Pre-v0.6 preset ids saved in UserDefaults follow the rename instead of
            // resetting to the first preset (mirrors the daemon's LEGACY_PRESET_ALIASES).
            let legacyAliases = ["environment": "field", "speech": "voice"]
            if let renamed = legacyAliases[selectedPreset], loaded.contains(where: { $0.id == renamed }) {
                selectedPreset = renamed
            }
            if !loaded.contains(where: { $0.id == selectedPreset }) {
                selectedPreset = loaded.first?.id ?? "basic"
            }
        } catch {
            floatingError = "Could not load listening options. " + error.localizedDescription
        }
    }

    func startPolling() {
        guard pollingTask == nil else { return }
        pollingTask = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.refresh()
                try? await Task.sleep(nanoseconds: 2_000_000_000)
            }
        }
    }

    func refresh() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        do {
            let owner = try await client.verifiedOwner()
            ownerToPair = nil
            canStartDaemon = false
            ownerLabel = owner.label
            let needsOptions = !daemonOnline || presets.isEmpty
            async let healthTask = client.health()
            async let statusTask = client.backgroundStatus()
            let currentHealth = try await healthTask
            let status = try await statusTask
            health = currentHealth
            if needsOptions { await loadPresets() }
            applyBackgroundStatus(status)
            nativeSystemAudioTempStatus = try? await client.nativeSystemAudioTempStatus()
            if let sessionId = status.state.activeLiveSessionId, !sessionId.isEmpty {
                liveSignal = try? await client.liveSignal(sessionId: sessionId)
            } else {
                liveSignal = nil
            }
            managedDaemonRunning = supervisor.isManagedRunning
            launchAtLoginStatus = LaunchAtLoginManager.statusLabel
            errorMessage = nil
            await claimPendingCaptureRequestIfAny(status.state.captureRequest)
        } catch {
            if case OwnerError.pair(let owner) = error { ownerToPair = owner } else { ownerToPair = nil }
            if error is OwnerError {
                dashboardReading = nil
                dashboardError = nil
            }
            canStartDaemon = (error as? URLError)?.code == .cannotConnectToHost && daemonBaseURL == "http://127.0.0.1:8765"
            ownerLabel = nil
            permitSourceOnce = false
            disarmPast()
            if isListening { stopListening() }
            health = nil
            background = nil
            liveSignal = nil
            nativeSystemAudioTempStatus = nil
            // keep recentEvents/pinnedEvents: stale history beats an empty
            // panel during a transient refresh failure
            errorMessage = error.localizedDescription
            managedDaemonRunning = supervisor.isManagedRunning
            launchAtLoginStatus = LaunchAtLoginManager.statusLabel
        }
    }

    /// The web dashboard (or any surface) can file a system-capture request;
    /// this native shell is the only process that can actually hear the
    /// system output, so it claims and performs the capture.
    private func claimPendingCaptureRequestIfAny(_ request: CaptureRequestModel?) async {
        guard let request, !isListenBusy, !loadingModel, !isArming, armedSource == nil,
              request.direction == "future", ["mic", "system"].contains(request.source ?? "system"),
              !claimedCaptureRequestIds.contains(request.id) else { return }
        claimedCaptureRequestIds.insert(request.id)
        if claimedCaptureRequestIds.count > 32 {
            claimedCaptureRequestIds.removeAll()
            claimedCaptureRequestIds.insert(request.id)
        }
        guard let claim = try? await client.claimCaptureRequest(id: request.id), claim.claimed else {
            // A transient daemon/network error must not poison this request ID;
            // the next poll should be allowed to retry the atomic claim.
            claimedCaptureRequestIds.remove(request.id)
            return
        }
        guard let claimed = claim.captureRequest, claimed.id == request.id else { return }
        let selection = ListeningSelection(
            audioModel: claimed.audio_model, modelID: claimed.model_id, mode: claimed.listening_mode,
            question: claimed.focus_question, consent: claimed.consent_granted == true
        )
        listenNow(
            seconds: claimed.seconds, preset: claimed.routePreset, source: claimed.source ?? "system",
            direction: claimed.direction, enabledSkillIDs: claimed.enabledSkillIDs,
            musicID: claimed.songID, dashboard: selection, queued: true
        )
    }

    /// The click takes an immutable past slice before any suspension, daemon
    /// probe, file operation or task scheduling can admit more frames.
    func listenNow(
        seconds: Double? = nil, preset: String? = nil, source: String? = nil,
        direction: String? = nil, enabledSkillIDs: [String]? = nil, musicID: Bool? = nil,
        dashboard: ListeningSelection? = nil, queued: Bool = false,
        question: String? = nil, consent: Bool = false
    ) {
        guard listenTask == nil else { return }
        guard !isArming, !loadingModel else {
            let message = "Wait for the current source or model change to finish."
            if dashboard == nil { floatingError = message } else { dashboardError = message }
            return
        }
        let length = seconds ?? selectedCaptureSeconds
        let route = preset ?? selectedPreset
        let input = source ?? selectedSource
        let temporal = direction ?? selectedDirection
        let floating = dashboard == nil
        let authorized = consent || permitSourceOnce
        if floating { permitSourceOnce = false }
        let skills = floating ? customSkillIDs : enabledSkillIDs
        let songID = route == "music" && (musicID ?? (floating && musicIDEnabled))
        if floating {
            floatingEvent = nil
            floatingRequestedModel = nil
            floatingError = nil
        } else {
            dashboardReading = nil
            dashboardError = nil
        }
        do {
            guard daemonOnline else { throw DaemonClientError.refused("Connect to Oída in Control Center before listening.") }
            guard ["system", "mic", "file"].contains(input), ["past", "future"].contains(temporal),
                  input == "file" || (0.25...AudioWindow.capacitySeconds).contains(length) else {
                throw DaemonClientError.refused("Select a source and a window of 0.25 to 120 seconds.")
            }
            guard presets.contains(where: { $0.id == route }) else {
                throw DaemonClientError.refused("The selected route is unavailable for private listening.")
            }
            let options = try (dashboard ?? ListeningSelection(
                audioModel: selectedModel?.audio_model,
                modelID: selectedModel?.audio_model == nil ? selectedModel?.id : nil,
                mode: selectedMode, question: question, consent: authorized
            )).validated(for: route, models: models, modes: modes)
            guard input == "file" || options.consent else {
                throw DaemonClientError.refused("Confirm permission for this source before starting a capture.")
            }
            let past: CapturedAudio?
            if temporal == "past", input != "file" {
                guard !queued else { throw DaemonClientError.refused("Queued captures support Next only. Use the floating listener for Past.") }
                guard armedSource == input else {
                    throw DaemonClientError.refused("Arm Past in the floating listener first, or choose Next.")
                }
                past = try snapshot(input, length)
            } else {
                past = nil
            }
            let routeInfo = nativeSystemAudioRoute
            listeningPhase = .capturing
            listeningProgress = 0
            listeningSecondsRemaining = length
            listeningStatusText = input == "file" ? "Choose an audio file" : "Listening…"
            errorMessage = nil
            listenTask = Task { @MainActor [weak self] in
                guard let self else { return }
                defer {
                    self.listenTask = nil
                    self.currentOperationID = nil
                    self.cancelling = false
                    self.listeningPhase = .idle
                }
                do {
                    try Task.checkCancellation()
                    let event: ListeningEventSummary
                    if input == "file" {
                        let panel = NSOpenPanel()
                        panel.title = "Choose audio to listen to"
                        panel.allowedContentTypes = [.audio, .movie]
                        NSApp.activate(ignoringOtherApps: true)
                        guard panel.runModal() == .OK, let url = panel.url else { throw CancellationError() }
                        try Task.checkCancellation()
                        self.beginProcessing(options.operationID)
                        event = try await self.submitFile(
                            url: url, route: route, selection: options, skills: skills, songID: songID
                        )
                    } else {
                        let slice: CapturedAudio
                        let sourceRoute: NativeSystemAudioRoutePayload?
                        if let past {
                            slice = past
                            sourceRoute = routeInfo
                        } else {
                            (slice, sourceRoute) = try await self.captureNext(input, length)
                        }
                        try Task.checkCancellation()
                        self.beginProcessing(options.operationID)
                        if input == "mic" {
                            event = try await slice.withWAV(system: false) { url in
                                try await self.submitFile(
                                    url: url, route: route, selection: options, skills: skills, songID: songID,
                                    micDirection: temporal, duration: slice.duration, privateDelivery: !queued
                                )
                            }
                        } else {
                            let directory = queued ? oidaAudioDirectory() : FileManager.default.temporaryDirectory
                            let result = try await slice.withWAV(
                                system: true, directory: directory,
                                ownerRetains: { (value: NativeSystemAudioAnalyzeResponse) in
                                    queued && value.discard_capture == false && value.listeningEvent != nil
                                }
                            ) { url in
                                try await self.client.analyzeNativeSystemAudio(
                                    path: url.path, durationSeconds: slice.duration, routePreset: route,
                                    remember: false, sourceRoute: sourceRoute, captureDirection: temporal,
                                    privateDelivery: !queued,
                                    captureTrigger: floating ? "floating-listener" : "dashboard",
                                    enabledSkillIDs: skills, songID: songID, selection: options
                                )
                            }
                            event = try ListeningOutcome.requireEvent(
                                result.listeningEvent, outcome: result.outcome, route: result.route_outcome
                            )
                        }
                    }
                    try Task.checkCancellation()
                    if floating {
                        self.floatingRequestedModel = options.audioModel?.model_id ?? options.modelID
                        self.floatingEvent = event
                    } else if !queued {
                        self.dashboardReading = event
                    }
                    self.listeningPhase = .result
                    self.listeningStatusText = "Result ready"
                    self.errorMessage = nil
                } catch is CancellationError {
                    self.listeningPhase = .idle
                    self.listeningStatusText = "Stopped"
                } catch {
                    self.failListening(error, floating: floating)
                }
                self.listeningProgress = 0
                self.listeningSecondsRemaining = nil
            }
        } catch {
            failListening(error, floating: floating)
        }
    }

    private func submitFile(
        url: URL, route: String, selection: ListeningSelection, skills: [String]?, songID: Bool,
        micDirection: String? = nil, duration: Double? = nil, privateDelivery: Bool = true
    ) async throws -> ListeningEventSummary {
        let response = try await client.listenEvent(
            path: url.path, routePreset: route, sourceType: micDirection == nil ? "file" : "live_input",
            sourceLabel: micDirection == nil ? nil : "Native microphone",
            privacyMode: privateDelivery ? "incognito" : "session", rawAudioPolicy: "not_stored",
            captureDirection: micDirection, captureSeconds: duration, captureTrigger: "oida-listener",
            enabledSkillIDs: skills, songID: songID, selection: selection
        )
        return try ListeningOutcome.requireEvent(response.listeningEvent, outcome: response.outcome, route: response.route_outcome)
    }

    func stopListening() {
        if isListening {
            listenTask?.cancel()
            listeningStatusText = "Stopping…"
            return
        }
        guard let operation = currentOperationID, !cancelling else { return }
        cancelling = true
        Task { @MainActor in
            do {
                let accepted = try await client.cancel(operation)
                guard currentOperationID == operation else { return }
                // The operation owns the temporary WAV until the worker settles.
                cancelling = accepted
                listeningStatusText = accepted ? "Stopping…" : "Cancellation unavailable"
            } catch {
                guard currentOperationID == operation else { return }
                cancelling = false
                listeningStatusText = "Cancellation failed"
            }
        }
    }

    private func beginProcessing(_ operation: String) {
        currentOperationID = operation
        listeningPhase = .processing
        listeningProgress = 1
        listeningSecondsRemaining = nil
        listeningStatusText = "Listening…"
    }

    private func failListening(_ error: Error, floating: Bool) {
        listeningPhase = .idle
        listeningStatusText = "Listen failed"
        if floating { floatingError = error.localizedDescription }
        else { dashboardError = error.localizedDescription }
    }

    private func snapshot(_ input: String, _ seconds: Double) throws -> CapturedAudio {
        try input == "mic" ? micTap.snapshot(seconds: seconds) : systemAudioTap.snapshot(seconds: seconds)
    }

    private func startTap(_ input: String, length: Double?) async throws {
        if input == "mic" {
            try micTap.start(nextSeconds: length)
        } else {
            await systemAudioTap.start(nextSeconds: length)
            guard nativeSystemAudioActive else {
                throw DaemonClientError.refused(nativeSystemAudioState.label)
            }
        }
    }

    private func stopTap(_ input: String) async {
        if input == "mic" {
            micTap.stop()
            micLevel = 0
        } else {
            await systemAudioTap.stop()
            nativeSystemAudioBands = []
            nativeSystemAudioRMS = 0
            nativeSystemAudioPeak = 0
            nativeSystemAudioSampleRate = nil
            nativeSystemAudioChannelCount = nil
            nativeSystemAudioUpdatedAt = nil
            nativeSystemAudioRoute = nil
        }
    }

    func armPast() async {
        guard !isListenBusy, !isArming, armedSource == nil, selectedSource != "file", daemonOnline else { return }
        let source = selectedSource
        isArming = true
        defer { isArming = false }
        do {
            _ = try await client.verifiedOwner()
            try await startTap(source, length: nil)
            guard selectedSource == source, selectedDirection == "past", daemonOnline, floatingPanel?.isVisible == true else {
                await stopTap(source)
                return
            }
            armedSource = source
            floatingError = nil
        } catch {
            floatingError = error.localizedDescription
        }
    }

    func disarmPast() {
        guard let source = armedSource else { return }
        armedSource = nil
        isArming = true
        Task { @MainActor in
            await stopTap(source)
            isArming = false
        }
    }

    private func captureNext(_ input: String, _ length: Double) async throws -> (CapturedAudio, NativeSystemAudioRoutePayload?) {
        guard armedSource == nil else { throw DaemonClientError.refused("Disarm Past before starting a Next capture.") }
        _ = try await client.verifiedOwner()
        try Task.checkCancellation()
        do {
            try await startTap(input, length: length)
            let deadline = ContinuousClock.now.advanced(by: .seconds(length + 5))
            while true {
                try Task.checkCancellation()
                let progress = input == "mic" ? micTap.progress : systemAudioTap.progress
                if progress.complete { break }
                guard ContinuousClock.now < deadline else {
                    throw DaemonClientError.refused("The input did not deliver enough audio. Check your source and try again.")
                }
                listeningProgress = progress.duration / length
                listeningSecondsRemaining = length - progress.duration
                listeningStatusText = "Listening · \(Int(ceil(length - progress.duration)))s"
                try await Task.sleep(for: .milliseconds(100))
            }
            let audio = try snapshot(input, length)
            let route = nativeSystemAudioRoute
            await stopTap(input)
            return (audio, route)
        } catch {
            await stopTap(input)
            throw error
        }
    }

    func startDaemon() async {
        guard canStartDaemon, !daemonOnline else {
            appendDaemonLog("Cannot start a second daemon at \(daemonBaseURL)")
            return
        }
        guard !isStartingDaemon else { return }
        isStartingDaemon = true
        defer { isStartingDaemon = false }
        do {
            try supervisor.start(enableDAW: enableDAW)
            managedDaemonRunning = true
            try? await Task.sleep(nanoseconds: 1_000_000_000)
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
            appendDaemonLog(error.localizedDescription)
        }
    }

    func stopManagedDaemon() async {
        supervisor.stop()
        managedDaemonRunning = false
        try? await Task.sleep(nanoseconds: 500_000_000)
        await refresh()
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        do {
            try LaunchAtLoginManager.setEnabled(enabled)
            launchAtLoginStatus = LaunchAtLoginManager.statusLabel
            errorMessage = nil
        } catch {
            launchAtLoginStatus = LaunchAtLoginManager.statusLabel
            errorMessage = error.localizedDescription
        }
    }

    func openSystemAudioCaptureSettings() {
        guard let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") else {
            errorMessage = SystemAudioTapManager.capturePermissionMessage
            return
        }
        NSWorkspace.shared.open(url)
        appendDaemonLog("Opened Screen & System Audio Recording privacy settings")
    }

    func cleanupNativeSystemAudioTemp() async {
        guard !isCleaningNativeSystemAudioTemp else { return }
        isCleaningNativeSystemAudioTemp = true
        defer { isCleaningNativeSystemAudioTemp = false }
        do {
            let response = try await client.cleanupNativeSystemAudioTemp(deleteAll: true)
            nativeSystemAudioTempStatus = response.status
            applyBackgroundStatus(response.background)
            if let latest = latestNativeSystemAudioTempPath,
               response.deleted?.contains(where: { $0.path == latest }) == true {
                latestNativeSystemAudioTempPath = nil
            } else if response.status?.fileCount == 0 {
                latestNativeSystemAudioTempPath = nil
            }
            errorMessage = nil
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func pause() async {
        await mutateBackground {
            try await client.pause()
        }
    }

    func resume() async {
        await mutateBackground {
            try await client.resume()
        }
    }

    func togglePause() async {
        if isPaused {
            await resume()
        } else {
            await pause()
        }
    }

    func capture(remember: Bool = false) async {
        guard !isCapturing else { return }
        // The UI disables the capture button without a live session, but the global hotkey
        // bypasses that gate. Guard here so the hotkey can't fire a request the daemon
        // rejects with HTTP 400 ("no active live session" / "paused").
        guard hasActiveLiveSession else {
            errorMessage = "Start a live session before quick-capturing."
            return
        }
        guard !isPaused else {
            errorMessage = "Background capture is paused; resume before capturing."
            return
        }
        isCapturing = true
        defer { isCapturing = false }
        do {
            let response = try await client.capture(
                seconds: defaultCaptureSeconds,
                routePreset: defaultRoutePreset,
                remember: remember
            )
            latestRouteComparison = nil
            latestEvent = response.listeningEvent
            resetConversation()
            applyBackgroundStatus(response.background)
            historyActionMessage = nil
            errorMessage = nil
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
            await refresh()
        }
    }

    func rerunLatestEvent(routePreset: String, remember: Bool = false) async {
        guard !isRerunningRoute else { return }
        guard let event = latestEvent, event.segment?.dataRef?.uri?.isEmpty == false else {
            errorMessage = "No routed listening event is ready to rerun."
            return
        }
        isRerunningRoute = true
        defer { isRerunningRoute = false }
        do {
            let response = try await client.rerun(event: event, routePreset: routePreset, remember: remember)
            latestRouteComparison = response.routeComparison
            latestEvent = response.listeningEvent
            resetConversation()
            applyBackgroundStatus(response.background)
            historyActionMessage = nil
            errorMessage = nil
            await refresh()
        } catch {
            errorMessage = error.localizedDescription
            await refresh()
        }
    }

    var requiresBearer: Bool { client.requiresBearer }

    func listeningDocument(_ edit: ListeningEdit?) async throws -> ListeningDocument {
        try await client.listeningDocument(edit)
    }

    func openDashboard(listeningIdentity: Bool = false) {
        guard daemonOnline, let base = try? client.baseURL,
              let url = URL(string: listeningIdentity ? "/#settings-listening" : "/", relativeTo: base)?.absoluteURL else {
            errorMessage = "Connect to Oída before opening the dashboard."
            return
        }
        NSWorkspace.shared.open(url)
    }

    func selectRecentEvent(_ event: ListeningEventSummary) {
        latestEvent = event
        latestRouteComparison = nil
        resetConversation()
        historyActionMessage = nil
        errorMessage = nil
    }

    func isPinned(_ event: ListeningEventSummary?) -> Bool {
        guard let id = event?.id else { return false }
        return pinnedEvents.contains { $0.id == id }
    }

    func togglePinned(_ event: ListeningEventSummary) async {
        await setHistoryPinned(event: event, pinned: !isPinned(event))
    }

    func setHistoryPinned(event: ListeningEventSummary, pinned: Bool) async {
        do {
            let response = try await client.setHistoryPinned(eventId: event.id, pinned: pinned)
            applyBackgroundStatus(response.background)
            applyHistory(response.history)
            historyActionMessage = pinned ? "Pinned recent result." : "Unpinned recent result."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func setHistoryPinned(eventIds: [String], pinned: Bool) async {
        let ids = uniqueEventIds(eventIds)
        guard !ids.isEmpty else {
            historyActionMessage = "Select history results first."
            return
        }
        do {
            let response = try await client.setHistoryPinned(eventIds: ids, pinned: pinned)
            applyBackgroundStatus(response.background)
            applyHistory(response.history)
            let count = response.pinnedEventIds?.count ?? ids.count
            let verb = pinned ? "Pinned" : "Unpinned"
            historyActionMessage = "\(verb) \(count) selected result\(count == 1 ? "" : "s")."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func clearRecentHistory(keepPinned: Bool) async {
        do {
            let response = try await client.clearHistory(keepPinned: keepPinned)
            applyBackgroundStatus(response.background)
            applyHistory(response.history)
            latestRouteComparison = nil
            historyActionMessage = keepPinned ? "Cleared recent results; pinned results kept." : "Cleared all recent history."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func exportRecentHistory() async {
        do {
            let response = try await client.exportHistory()
            latestHistoryExport = response
            applyHistory(response)

            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            let data = try encoder.encode(response)
            let payload = String(data: data, encoding: .utf8) ?? "{}"
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(payload, forType: .string)

            historyActionMessage = "History export copied to clipboard."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func askLatestConversation(question: String) async {
        let trimmed = question.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            errorMessage = "Question is required."
            return
        }
        guard let latestEvent else {
            errorMessage = "No listening event is ready for conversation."
            return
        }
        guard !isAskingConversation else { return }
        isAskingConversation = true
        defer { isAskingConversation = false }
        do {
            latestConversation = try await client.askConversation(
                event: latestEvent,
                conversationId: latestConversation?.conversationId,
                question: trimmed
            )
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func createGenerationPrompt(prompt: String? = nil) async {
        let trimmed = prompt?.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let latestEvent else {
            errorMessage = "No listening event is ready for generation prompting."
            return
        }
        guard !isCreatingGenerationPrompt else { return }
        isCreatingGenerationPrompt = true
        defer { isCreatingGenerationPrompt = false }
        do {
            latestGeneration = try await client.createGenerationPrompt(
                event: latestEvent,
                prompt: trimmed?.isEmpty == false ? trimmed : nil
            )
            generationActionMessage = "Prompt ready."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func refreshGenerationHistory() async {
        do {
            latestGenerationHistory = try await client.generationHistory(limit: 5)
            let count = latestGenerationHistory?.recordCount ?? latestGenerationHistory?.records?.count ?? 0
            generationActionMessage = "\(count) prompt record\(count == 1 ? "" : "s")."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func archiveRecentHistory(eventIds: [String], label: String? = nil) async {
        let ids = uniqueEventIds(eventIds)
        do {
            let response = try await client.archiveHistory(eventIds: ids, label: label)
            latestHistoryArchive = response
            if let path = response.archivePath {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(path, forType: .string)
            }
            let count = response.eventCount ?? ids.count
            historyActionMessage = "Archived \(count) result\(count == 1 ? "" : "s"); path copied."
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - Floating listener panel

    func toggleFloatingListener() {
        if floatingPanel?.isVisible == true { permitSourceOnce = false; disarmPast() }
        ensureFloatingPanel().toggle()
    }

    func showFloatingListener() {
        ensureFloatingPanel().show()
    }

    @discardableResult
    func renameFloatingEvent(to requestedTitle: String) async -> Bool {
        let title = requestedTitle
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty else { return false }
        guard let event = floatingEvent else { return false }
        guard title != event.aggregate?.title else { return true }
        // There is no server-side rename target for a private reading.
        var renamed = event
        renamed.aggregate?.title = title
        floatingEvent = renamed
        return true
    }

    private func ensureFloatingPanel() -> FloatingPanelController {
        if let floatingPanel {
            return floatingPanel
        }
        let controller = FloatingPanelController { [weak self] in
            guard let self else { return NSView() }
            return ListenerHostingView(rootView: FloatingListenerView().environmentObject(self))
        }
        controller.setAppearance(
            NSAppearance(named: appearanceMode == "dark" ? .darkAqua : .aqua)
        )
        floatingPanel = controller
        return controller
    }

    func openControlCenter() {
        NSApp.activate(ignoringOtherApps: true)
        for window in NSApp.windows where window.identifier?.rawValue.contains("main") == true {
            window.makeKeyAndOrderFront(nil)
            return
        }
        NSApp.windows.first(where: { $0.canBecomeMain })?.makeKeyAndOrderFront(nil)
    }

    func presentSettings() {
        settingsRequestID &+= 1
        openControlCenter()
    }

    // MARK: - Hotkeys

    private enum HotkeyID {
        static let listen: UInt32 = 1
        static let summon: UInt32 = 2
    }

    func registerHotkeys() {
        var parts: [String] = []
        switch GlobalHotkeyManager.shared.register(id: HotkeyID.listen, bindingText: listenHotkey, action: { [weak self] in
            Task { @MainActor in
                self?.showFloatingListener()
                self?.listenNow()
            }
        }) {
        case .registered(let display):
            parts.append("listen \(display)")
        case .invalid(let reason):
            parts.append("listen: \(reason)")
        case .failed(let status):
            parts.append("listen failed (\(status))")
        }
        switch GlobalHotkeyManager.shared.register(id: HotkeyID.summon, bindingText: summonHotkey, action: { [weak self] in
            self?.showFloatingListener()
        }) {
        case .registered(let display):
            parts.append("summon \(display)")
        case .invalid(let reason):
            parts.append("summon: \(reason)")
        case .failed(let status):
            parts.append("summon failed (\(status))")
        }
        hotkeyStatus = parts.joined(separator: " · ")
    }

    private func mutateBackground(_ operation: () async throws -> BackgroundStatusResponse) async {
        do {
            applyBackgroundStatus(try await operation())
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    func applyBackgroundStatus(_ status: BackgroundStatusResponse?) {
        guard let status else { return }
        let previousEventId = latestEvent?.id
        let nextEvent = status.state.latestEvent
        background = status
        latestEvent = nextEvent
        if nextEvent?.id != previousEventId {
            resetConversation()
        }
        pinnedEvents = status.state.pinnedEvents ?? pinnedEvents
        recentEvents = status.state.recentEvents ?? recentEvents
    }

    private func applyHistory(_ history: BackgroundHistoryResponse?) {
        guard let history else { return }
        latestEvent = history.latestEvent
        resetConversation()
        pinnedEvents = history.pinnedEvents ?? []
        recentEvents = history.recentEvents ?? []
    }

    private func resetConversation() {
        latestConversation = nil
        latestGeneration = nil
        latestGenerationHistory = nil
        generationActionMessage = nil
    }

    private func uniqueEventIds(_ ids: [String]) -> [String] {
        var unique: [String] = []
        var seen: Set<String> = []
        for id in ids {
            let trimmed = id.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, !seen.contains(trimmed) else { continue }
            seen.insert(trimmed)
            unique.append(trimmed)
        }
        return unique
    }

    private func appendDaemonLog(_ line: String) {
        daemonLogLines.append(line)
        if daemonLogLines.count > 40 {
            daemonLogLines.removeFirst(daemonLogLines.count - 40)
        }
    }

    private func byteCountLabel(_ bytes: Int?) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(bytes ?? 0), countStyle: .file)
    }

    private func formatDays(_ value: Double) -> String {
        if value.rounded() == value {
            let days = Int(value)
            return "\(days)d"
        }
        return String(format: "%.1fd", value)
    }
}

private enum Defaults {
    static let daemonBaseURL = "oida.daemonBaseURL"
    static let captureHotkey = "oida.captureHotkey"
    // Preserve the original defaults key so existing user bindings migrate
    // from the old toggle behavior to the new summon-only behavior.
    static let summonHotkey = "oida.toggleHotkey"
    static let listenSource = "oida.listenSource"
    static let routePreset = "oida.routePreset"
    static let listenDirection = "oida.listenDirection"
    static let captureSeconds = "oida.captureSeconds"
    static let musicIDEnabled = "oida.musicIDEnabled"
    static let appearanceMode = "oida.appearanceMode"
}

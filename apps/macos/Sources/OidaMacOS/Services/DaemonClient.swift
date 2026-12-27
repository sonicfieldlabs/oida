import Foundation

enum DaemonClientError: LocalizedError {
    case invalidBaseURL(String)
    case invalidURL(String)
    case requestFailed(Int, String)
    case emptyResponse
    case refused(String)

    var errorDescription: String? {
        switch self {
        case .invalidBaseURL(let value):
            return "Invalid daemon URL: \(value)"
        case .invalidURL(let value):
            return "Invalid endpoint URL: \(value)"
        case .requestFailed(let statusCode, let detail):
            return "Daemon request failed (\(statusCode)): \(detail)"
        case .refused(let reason): return reason
        case .emptyResponse:
            return "Daemon returned an empty response."
        }
    }
}

struct DaemonClient {
    private static let analysisTimeout: TimeInterval = 15 * 60

    let baseURLString: String
    let session: URLSession
    let binding: OwnerBinding

    init(baseURLString: String, session: URLSession? = nil, binding: OwnerBinding = OwnerBinding()) {
        self.binding = binding
        self.baseURLString = baseURLString
        self.session = session ?? URLSession(configuration: .ephemeral, delegate: LocalDaemonDelegate(), delegateQueue: nil)
    }

    var baseURL: URL {
        get throws {
            let trimmed = baseURLString.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let url = URL(string: trimmed), ["http", "https"].contains(url.scheme?.lowercased()),
                  let host = url.host?.lowercased(), ["127.0.0.1", "localhost", "[::1]", "::1"].contains(host),
                  url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
                  ["", "/"].contains(url.path), (1...65535).contains(url.port ?? 80) else {
                throw DaemonClientError.invalidBaseURL("Use a loopback HTTP(S) origin.")
            }
            return url
        }
    }

    func verifiedOwner() async throws -> OwnerIdentity {
        var request = URLRequest(url: try endpoint("/owner/identity"), cachePolicy: .reloadIgnoringLocalCacheData)
        applyAuth(to: &request)
        let owner: OwnerIdentity = try await receive(request)
        try await binding.check(owner)
        return owner
    }

    private var authToken: String? {
        let environment = ProcessInfo.processInfo.environment
        let token = environment["OIDA_AUTH_TOKEN"] ?? environment["HMM_AUTH_TOKEN"] ?? environment["AEAR_AUTH_TOKEN"]
        return token?.isEmpty == false ? token : nil
    }

    var requiresBearer: Bool { authToken != nil }

    func listeningDocument(_ edit: ListeningEdit?) async throws -> ListeningDocument {
        guard let edit else { return try await get("/listening") }
        var request = URLRequest(url: try endpoint("/listening"))
        request.httpMethod = "PUT"
        request.setValue("application/json", forHTTPHeaderField: "content-type")
        request.httpBody = try JSONEncoder().encode(edit)
        applyAuth(to: &request)
        return try await send(request)
    }

    func health() async throws -> HealthResponse {
        try await get("/health")
    }

    func cancel(_ operationID: String) async throws -> Bool {
        struct Cancellation: Decodable { let cancel_requested: Bool }
        let result: Cancellation = try await post("/operations/\(operationID)/cancel", payload: EmptyPayload())
        return result.cancel_requested
    }

    func backgroundStatus() async throws -> BackgroundStatusResponse {
        try await get("/background/status")
    }

    func pause() async throws -> BackgroundStatusResponse {
        try await post("/background/pause", payload: EmptyPayload())
    }

    func resume() async throws -> BackgroundStatusResponse {
        try await post("/background/resume", payload: EmptyPayload())
    }

    func capture(seconds: Double?, routePreset: String?, remember: Bool) async throws -> CaptureResponse {
        let payload = BackgroundCapturePayload(
            sessionId: nil,
            seconds: seconds,
            routePreset: routePreset,
            remember: remember
        )
        return try await post(
            "/background/capture",
            payload: payload,
            timeoutInterval: Self.analysisTimeout
        )
    }

    func rerun(event: ListeningEventSummary, routePreset: String, remember: Bool = false) async throws -> RouteRerunResponse {
        let payload = RouteRerunPayload(event: event, routePreset: routePreset, remember: remember)
        return try await post(
            "/listen-event/rerun",
            payload: payload,
            timeoutInterval: Self.analysisTimeout
        )
    }

    func askConversation(event: ListeningEventSummary?, conversationId: String?, question: String) async throws -> ConversationAskResponse {
        let payload = ConversationAskPayload(
            question: question,
            eventId: event?.id,
            conversationId: conversationId,
            includeMemory: true,
            allowRemoteModel: false,
            provider: "local_structured"
        )
        return try await post("/conversation/ask", payload: payload)
    }

    func createGenerationPrompt(event: ListeningEventSummary?, prompt: String? = nil) async throws -> GenerationRecord {
        let payload = GenerationPromptPayload(
            event: event,
            intent: "transform",
            prompt: prompt,
            negativePrompt: nil,
            adapter: "prompt_only",
            durationSeconds: nil,
            generate: false
        )
        return try await post("/generation/prompt", payload: payload)
    }

    func generationHistory(limit: Int = 10) async throws -> GenerationHistoryResponse {
        try await get("/generation/history?limit=\(limit)")
    }

    func exportHistory() async throws -> BackgroundHistoryResponse {
        try await get("/background/history/export")
    }

    func setHistoryPinned(eventId: String, pinned: Bool) async throws -> BackgroundHistoryMutationResponse {
        let payload = BackgroundHistoryPinPayload(eventId: eventId, pinned: pinned)
        return try await post("/background/history/pin", payload: payload)
    }

    func setHistoryPinned(eventIds: [String], pinned: Bool) async throws -> BackgroundHistoryMutationResponse {
        let payload = BackgroundHistoryBatchPinPayload(eventIds: eventIds, pinned: pinned)
        return try await post("/background/history/batch-pin", payload: payload)
    }

    func archiveHistory(eventIds: [String], label: String? = nil) async throws -> BackgroundHistoryArchiveResponse {
        let payload = BackgroundHistoryArchivePayload(eventIds: eventIds, label: label)
        return try await post("/background/history/archive", payload: payload)
    }

    func clearHistory(keepPinned: Bool) async throws -> BackgroundHistoryMutationResponse {
        let payload = BackgroundHistoryClearPayload(keepPinned: keepPinned)
        return try await post("/background/history/clear", payload: payload)
    }

    func liveSignal(sessionId: String, bands: Int = 14) async throws -> LiveSignalResponse {
        try await get("/live/signal/\(sessionId)?bands=\(bands)")
    }

    func analyzeNativeSystemAudio(
        path: String,
        durationSeconds: Double?,
        routePreset: String?,
        remember: Bool,
        sourceRoute: NativeSystemAudioRoutePayload?,
        captureDirection: String?,
        privateDelivery: Bool = true,
        captureTrigger: String?,
        enabledSkillIDs: [String]? = nil,
        songID: Bool = false,
        selection: ListeningSelection
    ) async throws -> NativeSystemAudioAnalyzeResponse {
        let payload = NativeSystemAudioAnalyzePayload(
            path: path,
            routePreset: routePreset,
            privacyMode: privateDelivery ? "incognito" : "session",
            sourceLabel: "Native system audio",
            durationSeconds: durationSeconds,
            remember: remember,
            sourceRoute: sourceRoute,
            captureDirection: captureDirection,
            captureTrigger: captureTrigger,
            enabledSkillIDs: enabledSkillIDs,
            songID: songID,
            consent_granted: selection.consent,
            audio_model: selection.audioModel,
            model_id: selection.modelID,
            listening_mode: selection.mode,
            focus_question: selection.question,
            operation_id: selection.operationID
        )
        return try await post(
            "/native/system-audio/analyze",
            payload: payload,
            timeoutInterval: Self.analysisTimeout
        )
    }

    func nativeSystemAudioTempStatus() async throws -> NativeSystemAudioTempStatusResponse {
        try await get("/native/system-audio/temp")
    }

    func claimCaptureRequest(id: String) async throws -> CaptureRequestClaimResponse {
        try await post("/background/capture-request/claim", payload: CaptureRequestClaimPayload(id: id))
    }

    func listenEvent(
        path: String,
        routePreset: String,
        sourceType: String? = nil,
        sourceLabel: String? = nil,
        deviceId: String? = nil,
        privacyMode: String? = nil,
        rawAudioPolicy: String? = nil,
        captureDirection: String? = nil,
        captureSeconds: Double? = nil,
        captureTrigger: String? = nil,
        enabledSkillIDs: [String]? = nil,
        songID: Bool = false,
        selection: ListeningSelection
    ) async throws -> ListenEventResponse {
        let payload = ListenEventPayload(
            path: path,
            routePreset: routePreset,
            sourceType: sourceType,
            sourceLabel: sourceLabel,
            deviceId: deviceId,
            privacyMode: privacyMode,
            rawAudioPolicy: rawAudioPolicy,
            captureDirection: captureDirection,
            captureSeconds: captureSeconds,
            captureTrigger: captureTrigger,
            enabledSkillIDs: enabledSkillIDs,
            songID: songID,
            consent_granted: selection.consent,
            audio_model: selection.audioModel,
            model_id: selection.modelID,
            listening_mode: selection.mode,
            focus_question: selection.question,
            operation_id: selection.operationID,
            response_mode: "full",
            ephemeral_delivery: privacyMode == "incognito" && !songID
        )
        return try await post(
            "/gateway/listen",
            payload: payload,
            timeoutInterval: Self.analysisTimeout
        )
    }

    func renameListeningEvent(sessionId: String, eventId: String, title: String) async throws -> EventRenameResponse {
        try await patch(
            "/sessions/\(sessionId)/events/\(eventId)",
            payload: EventRenamePayload(title: title)
        )
    }

    func listeningOptions() async throws -> ListeningOptions {
        try await get("/listening/options")
    }

    func load(_ request: LoadModelRequest) async throws {
        let model = request.audio_model
        let response: LoadModelResponse = try await post(
            "/engine/warm-selection", payload: request,
            timeoutInterval: Self.analysisTimeout
        )
        guard response.status == "ready", response.model_id == model.model_id,
              response.deployment_id == model.deployment_id, response.operation_id == request.operation_id else {
            throw DaemonClientError.refused("The requested model did not report ready.")
        }
    }

    func cleanupNativeSystemAudioTemp(deleteAll: Bool = true, dryRun: Bool = false) async throws -> NativeSystemAudioCleanupResponse {
        let payload = NativeSystemAudioCleanupPayload(deleteAll: deleteAll, dryRun: dryRun)
        return try await post("/native/system-audio/cleanup", payload: payload)
    }

    private func get<T: Decodable>(_ path: String) async throws -> T {
        var request = URLRequest(url: try endpoint(path))
        request.httpMethod = "GET"
        applyAuth(to: &request)
        return try await send(request)
    }

    private func post<T: Decodable, P: Encodable>(
        _ path: String,
        payload: P,
        timeoutInterval: TimeInterval? = nil
    ) async throws -> T {
        var request = URLRequest(url: try endpoint(path))
        request.httpMethod = "POST"
        if let timeoutInterval {
            request.timeoutInterval = timeoutInterval
        }
        request.setValue("application/json", forHTTPHeaderField: "content-type")
        request.httpBody = try JSONEncoder().encode(payload)
        applyAuth(to: &request)
        return try await send(request)
    }

    private func patch<T: Decodable, P: Encodable>(_ path: String, payload: P) async throws -> T {
        var request = URLRequest(url: try endpoint(path))
        request.httpMethod = "PATCH"
        request.setValue("application/json", forHTTPHeaderField: "content-type")
        request.httpBody = try JSONEncoder().encode(payload)
        applyAuth(to: &request)
        return try await send(request)
    }

    private func applyAuth(to request: inout URLRequest) {
        guard let authToken else { return }
        request.setValue("Bearer \(authToken)", forHTTPHeaderField: "authorization")
    }

    private func send<T: Decodable>(_ request: URLRequest) async throws -> T {
        let owner = try await verifiedOwner()
        var bound = request
        owner.apply(to: &bound)
        return try await receive(bound)
    }

    private func receive<T: Decodable>(_ request: URLRequest) async throws -> T {
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw DaemonClientError.emptyResponse
        }
        guard (200..<300).contains(http.statusCode) else {
            // Validation payloads can echo the focus question and audio path.
            let detail = (try? JSONDecoder().decode(DaemonErrorEnvelope.self, from: data).detail)
                ?? HTTPURLResponse.localizedString(forStatusCode: http.statusCode)
            throw DaemonClientError.requestFailed(http.statusCode, detail)
        }
        if data.isEmpty {
            throw DaemonClientError.emptyResponse
        }
        return try JSONDecoder().decode(T.self, from: data)
    }

    private func endpoint(_ path: String) throws -> URL {
        let base = try baseURL
        guard let url = URL(string: path, relativeTo: base)?.absoluteURL,
              url.host == base.host, url.port == base.port, url.scheme == base.scheme else {
            throw DaemonClientError.invalidURL(path)
        }
        return url
    }
}

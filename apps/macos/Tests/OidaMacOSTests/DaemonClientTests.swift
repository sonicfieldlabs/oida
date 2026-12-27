import Foundation
import Testing
@testable import OidaMacOS

/// All requests are intercepted locally. Unexpected paths and wrong bindings
/// fail the test without contacting a daemon or touching any input device.
private final class FixtureOwner: URLProtocol, @unchecked Sendable {
    static let digest = String(repeating: "a", count: 64)

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        do {
            let url = try #require(request.url)
            let reply = try respond(url.path)
            let response = try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: try JSONSerialization.data(withJSONObject: reply))
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    private func respond(_ path: String) throws -> [String: Any] {
        if path == "/owner/identity" {
            return ["owner": "oida", "mode": "workspace", "workspace_id": "A", "generation": "1",
                    "contract": "centaur/owner-identity/v1", "binding": Self.digest]
        }
        #expect(request.value(forHTTPHeaderField: "X-Khipu-Workspace") == "A")
        #expect(request.value(forHTTPHeaderField: "X-Khipu-Generation") == "1")
        #expect(request.value(forHTTPHeaderField: "X-Khipu-Binding") == Self.digest)
        let body: Data
        if let bytes = request.httpBody {
            body = bytes
        } else {
            let stream = try #require(request.httpBodyStream)
            stream.open()
            defer { stream.close() }
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable {
                let read = stream.read(&buffer, maxLength: buffer.count)
                guard read > 0 else { break }
                data.append(contentsOf: buffer.prefix(read))
            }
            body = data
        }
        let payload = try #require(try JSONSerialization.jsonObject(with: body) as? [String: Any])
        if path == "/listening" {
            #expect(request.httpMethod == "PUT")
            #expect(payload["expected_sha256"] as? String == Self.digest)
            #expect(payload["expected_document_sha256"] as? String == Self.digest)
            #expect(payload["text"] as? String == "Edited")
            return ["sha256": Self.digest, "document_sha256": Self.digest, "text": "Edited",
                    "truncated": false, "max_characters": 4000, "path": "LISTENING.md"]
        }
        #expect(request.httpMethod == "POST")
        if path == "/operations/load-fixture/cancel" { return ["cancel_requested": true] }
        let operation = try #require(payload["operation_id"] as? String)
        #expect(UUID(uuidString: operation) != nil)
        let selector = try #require(payload["audio_model"] as? [String: String])
        #expect(selector["deployment_id"] == "audio-fixture")
        #expect(selector["provider_id"] == "oida_moss")
        #expect(selector["model_id"] == "fixture")
        if path == "/engine/warm-selection" {
            return ["status": "ready", "operation_id": operation, "model_id": "fixture", "deployment_id": "audio-fixture"]
        }
        #expect(payload["model_id"] == nil)
        #expect(payload["consent_granted"] as? Bool == true)
        #expect(payload["focus_question"] as? String == "texture?")
        #expect(payload["listening_mode"] as? String == "test-mode")
        #expect(payload["privacy_mode"] as? String == "incognito")
        #expect(payload["route_preset"] as? String == "basic")
        #expect(payload["allow_external_audio"] == nil)
        if path == "/gateway/listen" {
            #expect(payload["response_mode"] as? String == "full")
            #expect(payload["ephemeral_delivery"] as? Bool == true)
            #expect(payload["raw_audio_policy"] as? String == "not_stored")
        } else {
            #expect(path == "/native/system-audio/analyze")
            #expect(payload["duration_s"] as? Double == 2)
            #expect(payload["remember"] as? Bool == false)
        }
        return ["outcome": "listened", "discard_capture": true,
                "listening_event": ["id": "private", "aggregate": ["title": "Test"],
                                    "listening_plan": ["resolved_preset": "basic", "modes": ["test-mode"]],
                                    "apparatus": ["model_ids": ["fixture"]]]]
    }
}

private func fixtureClient(workspace: String = "A") -> DaemonClient {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [FixtureOwner.self]
    return DaemonClient(
        baseURLString: "http://127.0.0.1:8765", session: URLSession(configuration: configuration),
        binding: OwnerBinding(environment: ["KHIPU_WORKSPACE_ID": workspace, "KHIPU_WORKSPACE_GENERATION": "1"])
    )
}

@Test func ownerBoundGatewayAndNativeUseAnExplicitLocalDeployment() async throws {
    let client = fixtureClient()
    let model = AudioModelSelector(provider_id: "oida_moss", model_id: "fixture", deployment_id: "audio-fixture")
    let options = ListeningSelection(audioModel: model, mode: "test-mode", question: "texture?", consent: true)
    try await client.load(LoadModelRequest(audio_model: model))
    let gateway = try await client.listenEvent(
        path: "fixture.wav", routePreset: "basic", sourceType: "live_input", privacyMode: "incognito",
        rawAudioPolicy: "not_stored", selection: options
    )
    #expect(gateway.listeningEvent?.apparatus?.model_ids == ["fixture"])
    let native = try await client.analyzeNativeSystemAudio(
        path: "fixture.wav", durationSeconds: 2, routePreset: "basic", remember: false,
        sourceRoute: nil, captureDirection: "past", captureTrigger: "floating-listener", selection: options
    )
    #expect(native.discard_capture == true)
    #expect(native.listeningEvent?.listening_plan?.modes == ["test-mode"])
    #expect(try await client.cancel("load-fixture"))
}

@Test func privateEditorUsesRevisionCheckedBoundPut() async throws {
    let edit = ListeningEdit(text: "Edited", expected_sha256: FixtureOwner.digest, expected_document_sha256: FixtureOwner.digest)
    let response = try await fixtureClient().listeningDocument(edit)
    #expect(response.text == "Edited")
    await #expect(throws: OwnerError.self) {
        try await fixtureClient(workspace: "B").listeningDocument(edit)
    }
}

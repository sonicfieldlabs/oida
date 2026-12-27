import SwiftUI
import WebKit

/// Holds a weak reference to the embedded dashboard WebView.
final class WebViewHolder: ObservableObject {
    weak var webView: WKWebView?
}

/// The control center IS the daemon's dashboard — the same page a browser
/// shows, embedded, so the mac app and the web dashboard never diverge. The
/// page's own controls carry listening and result actions. Sidebar collapse is
/// native window chrome so it stays reachable even when a rail is closed. The
/// only native content overlay is a Start button when the daemon is offline.
struct ContentView: View {
    @EnvironmentObject private var store: ShellStore
    @StateObject private var web = WebViewHolder()

    var body: some View {
        ZStack {
            if store.daemonOnline && store.requiresBearer {
                VStack(spacing: 12) {
                    Text("Authenticated owner · \(store.ownerLabel ?? "Oída")")
                    Text("The browser cannot use the app’s bearer token. Use the floating listener and the private editor here.")
                        .foregroundStyle(.secondary)
                    Button("Show floating listener") { store.showFloatingListener() }
                    ListeningIdentityEditor()
                }
            } else if store.daemonOnline {
                DashboardWebView(
                    urlString: store.daemonBaseURL,
                    holder: web,
                    nativeState: dashboardNativeState,
                    onShellMessage: handleShellMessage
                )
                .id(store.daemonBaseURL)
                .padding(.top, 4)
            } else {
                offlineOverlay
            }
        }
        // Match the selected semantic appearance so the transparent WebView
        // never flashes the opposite theme during navigation.
        .background(chromeBackgroundColor.ignoresSafeArea())
        .preferredColorScheme(store.preferredColorScheme)
        .background(WindowChromeConfigurator(
            title: store.currentSessionName,
            appearance: store.appearanceMode,
            selectedSource: store.selectedSource,
            captureSeconds: store.selectedCaptureSeconds,
            direction: store.selectedDirection,
            micLevel: store.micLevel,
            onToggleLeft: { toggleDashboardSidebar("left") },
            onSelectSource: { source in selectDashboardSource(source) },
            onChangeCaptureSeconds: { store.selectedCaptureSeconds = $0 },
            onChangeDirection: { store.selectedDirection = $0 },
            onChooseFile: {
                guard !store.isListenBusy else { return }
                if let page = web.webView {
                    // Collect exactly the model, mode and one-shot question
                    // the operator selected in this dashboard.
                    page.evaluateJavaScript("window.oidaSelectSource?.('file'); document.getElementById('listenButton')?.click();")
                } else {
                    store.selectedSource = "file"
                    store.showFloatingListener()
                    store.listenNow(source: "file")
                }
            },
            onToggleFloating: { store.toggleFloatingListener() },
            onOpenSettings: { store.presentSettings() },
            onToggleRight: { toggleDashboardSidebar("right") }
        ))
    }

    private var chromeBackgroundColor: Color {
        store.appearanceMode == "dark"
            ? Color(red: 0.106, green: 0.106, blue: 0.098)
            : Color(red: 0.965, green: 0.965, blue: 0.957)
    }

    private var offlineOverlay: some View {
        VStack(spacing: 12) {
            if let owner = store.ownerToPair {
                Text("Connect to workspace \(owner.label)?")
                Text("Binding \(owner.binding.prefix(12)) · \(store.daemonBaseURL)")
                    .foregroundStyle(.secondary)
                Button("Connect for this session") { Task { await store.pairOwner(owner) } }
            } else {
                Text(store.errorMessage ?? "Connecting to Oída…")
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: 380)
                if store.canStartDaemon {
                    Button(store.isStartingDaemon ? "Starting…" : "Start daemon") {
                        Task { await store.startDaemon() }
                    }
                    .disabled(store.isStartingDaemon)
                }
            }
        }
        .padding(28)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private var dashboardNativeState: DashboardNativeState {
        DashboardNativeState(
            latestReading: store.dashboardReading,
            phase: store.listeningPhase.rawValue,
            source: store.selectedSource,
            preset: store.selectedPreset,
            direction: store.selectedDirection,
            captureSeconds: store.selectedCaptureSeconds,
            progress: store.listeningProgress,
            secondsRemaining: store.listeningSecondsRemaining,
            status: store.listeningStatusText,
            error: store.dashboardError ?? store.errorMessage,
            eventId: store.dashboardReading?.id ?? store.latestEvent?.id,
            logs: store.daemonLogLines,
            customMode: store.customSkillIDs != nil,
            selectedSkillIDs: store.customSkillIDs,
            musicIDEnabled: store.musicIDEnabled,
            appearance: store.appearanceMode,
            settingsRequestID: store.settingsRequestID,
            listenHotkey: store.listenHotkey,
            summonHotkey: store.summonHotkey,
            hotkeyStatus: store.hotkeyStatus
        )
    }

    private func toggleDashboardSidebar(_ side: String) {
        web.webView?.evaluateJavaScript("window.oidaToggleSidebar?.('\(side)');")
    }

    private func selectDashboardSource(_ source: String) {
        store.selectedSource = source
        web.webView?.evaluateJavaScript("window.oidaSelectSource?.('\(source)');")
    }

    private func handleShellMessage(_ message: DashboardShellMessage) {
        if let source = message.source, ["system", "mic", "file"].contains(source) {
            store.selectedSource = source
        }
        if let preset = message.preset, !preset.isEmpty {
            store.selectedPreset = preset
        }
        if let direction = message.direction, ["past", "future"].contains(direction) {
            store.selectedDirection = direction
        }
        if let seconds = message.seconds, seconds >= 0.25, seconds <= 600 {
            store.selectedCaptureSeconds = seconds
        }
        if let customMode = message.customMode {
            store.customSkillIDs = customMode ? message.selectedSkillIDs : nil
        }
        if let musicIDEnabled = message.musicIDEnabled {
            store.musicIDEnabled = musicIDEnabled
        }
        if let appearance = message.appearance {
            store.appearanceMode = appearance == "dark" ? "dark" : "light"
        }
        if let sessionName = message.sessionName {
            store.currentSessionName = sessionName
        }

        switch message.action {
        case "floating":
            store.toggleFloatingListener()
        case "browser":
            store.openDashboard()
        case "capture-permission":
            store.openSystemAudioCaptureSettings()
        case "hotkeys":
            if let listenHotkey = message.listenHotkey?.trimmingCharacters(in: .whitespacesAndNewlines),
               !listenHotkey.isEmpty {
                store.listenHotkey = listenHotkey
            }
            if let summonHotkey = message.summonHotkey?.trimmingCharacters(in: .whitespacesAndNewlines),
               !summonHotkey.isEmpty {
                store.summonHotkey = summonHotkey
            }
            store.registerHotkeys()
        case "listen":
            store.listenNow(
                seconds: message.seconds, preset: message.preset,
                source: message.source, direction: message.direction,
                enabledSkillIDs: message.customMode == true ? message.selectedSkillIDs : nil,
                musicID: message.musicIDEnabled,
                dashboard: message.selection
            )
        case "stop":
            store.stopListening()
        default:
            break // sync-only updates and reload require no further action
        }
    }
}

struct DashboardWebView: NSViewRepresentable {
    let urlString: String
    let holder: WebViewHolder
    let nativeState: DashboardNativeState
    let onShellMessage: (DashboardShellMessage) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    func makeNSView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        // Tell the page it runs inside the native shell (reveals the shell-action
        // icons in its right rail) and receive those actions back.
        let controller = WKUserContentController()
        controller.addUserScript(WKUserScript(
            source: "window.__oidaNative = true;",
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        ))
        controller.add(context.coordinator, name: "oidaShell")
        configuration.userContentController = controller

        context.coordinator.ownerURL = URL(string: urlString)
        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.uiDelegate = context.coordinator
        webView.navigationDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = true
        webView.setValue(false, forKey: "drawsBackground")
        holder.webView = webView
        context.coordinator.onShellMessage = onShellMessage
        context.coordinator.pendingNativeState = nativeState
        if let url = URL(string: urlString) {
            webView.load(URLRequest(url: url))
        }
        return webView
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        holder.webView = webView
        context.coordinator.onShellMessage = onShellMessage
        context.coordinator.push(nativeState, to: webView)
    }

    static func dismantleNSView(_ webView: WKWebView, coordinator: Coordinator) {
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "oidaShell")
    }

    final class Coordinator: NSObject, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler {
        var onShellMessage: ((DashboardShellMessage) -> Void)?
        var pendingNativeState: DashboardNativeState?
        private var lastNativeState: Data?
        var ownerURL: URL?

        private func isOwner(_ url: URL?) -> Bool {
            guard let ownerURL, let url else { return false }
            return url.host == ownerURL.host && url.scheme == ownerURL.scheme && url.port == ownerURL.port
                && url.user == nil && url.password == nil
        }

        private func isDashboard(_ url: URL?) -> Bool {
            isOwner(url) && (url?.path == "/" || url?.path == "")
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void
        ) {
            let allowed = navigationAction.targetFrame == nil || isOwner(navigationAction.request.url)
            decisionHandler(allowed ? .allow : .cancel)
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            guard message.frameInfo.isMainFrame, isDashboard(message.frameInfo.request.url),
                  let shellMessage = DashboardShellMessage(body: message.body) else { return }
            if shellMessage.action == "reload" {
                message.webView?.reload()
                return
            }
            onShellMessage?(shellMessage)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            if let pendingNativeState {
                push(pendingNativeState, to: webView, force: true)
            }
        }

        func push(_ state: DashboardNativeState, to webView: WKWebView, force: Bool = false) {
            pendingNativeState = state
            guard !webView.isLoading, isDashboard(webView.url) else { return }
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            guard let data = try? encoder.encode(state), force || data != lastNativeState,
                  let json = String(data: data, encoding: .utf8) else { return }
            webView.evaluateJavaScript("window.oidaNativeState?.(\(json));") { [weak self] _, error in
                guard error == nil else { return }
                self?.lastNativeState = data
            }
        }

        // Keep browser consent separate from the operating system grant.
        func webView(
            _ webView: WKWebView,
            requestMediaCapturePermissionFor origin: WKSecurityOrigin,
            initiatedByFrame frame: WKFrameInfo,
            type: WKMediaCaptureType,
            decisionHandler: @escaping @MainActor @Sendable (WKPermissionDecision) -> Void
        ) {
            decisionHandler(type == .microphone && frame.isMainFrame && isDashboard(frame.request.url) ? .prompt : .deny)
        }

        // target=_blank links (API docs, health) open in the default browser
        // so the embedded dashboard never navigates away.
        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            if let url = navigationAction.request.url, let scheme = url.scheme, ["http", "https"].contains(scheme) {
                NSWorkspace.shared.open(url)
            }
            return nil
        }
    }
}

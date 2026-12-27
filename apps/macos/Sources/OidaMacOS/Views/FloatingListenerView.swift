import AppKit
import SwiftUI

/// The floating listener: the listening-result box IS the window. The reading
/// is always shown; a small reactive waveform sits in its corner while
/// listening. Keep model and identity controls reachable without hovering.
/// Focus and permission apply only to a single listen from the popover.
struct FloatingListenerView: View {
    @EnvironmentObject private var store: ShellStore
    @ViewState private var showFocus = false
    @ViewState private var showIdentity = false
    @ViewState private var showModels = false
    @ViewState private var question = ""
    @ViewState private var consent = false
    @ViewState private var isEditingTitle = false
    @ViewState private var titleDraft = ""
    @ViewState private var copied = false
    @FocusState private var titleIsFocused: Bool

    private let boxWidth: CGFloat = 394

    private let sources: [(id: String, label: String, icon: String, hint: String)] = [
        ("system", "System", "speaker.wave.2", "Listen to what the computer is playing"),
        ("mic", "Mic", "mic", "Listen to the microphone"),
        ("file", "File", "folder", "Listen to an audio file"),
    ]

    private let directions: [(id: String, icon: String, hint: String)] = [
        ("past", "gobackward", "Past: capture the seconds the ear already heard before the trigger"),
        ("future", "goforward", "Future: record the seconds after the trigger"),
    ]

    var body: some View {
        VStack(spacing: 9) {
            topControls
            resultBox
            bottomControls
        }
        .padding(14)
        .frame(width: boxWidth + 28)
        .onChange(of: showFocus) { open in
            if !open {
                question = ""
                consent = false
            }
        }
        .onChange(of: store.selectedSource) { _ in showFocus = false }
        .onChange(of: store.selectedDirection) { _ in showFocus = false }
        .onChange(of: store.selectedPreset) { _ in showFocus = false }
        .onChange(of: store.selectedCaptureSeconds) { _ in showFocus = false }
        .onChange(of: store.daemonOnline) { online in if !online { showFocus = false } }
        .preferredColorScheme(store.preferredColorScheme)
    }

    // MARK: - The result box (the main surface)

    private var resultBox: some View {
        VStack(alignment: .leading, spacing: 10) {
            // Empty until something has actually been heard.
            if let failure = store.floatingError {
                ScrollView {
                    Text(failure)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                }
                .frame(height: 152)
            } else if let aggregate = store.floatingEvent?.aggregate {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    editableTitle(aggregate.title ?? "Untitled reading")
                    Spacer(minLength: 4)
                    if store.floatingMemoryMatchCount > 0 {
                        Label("\(store.floatingMemoryMatchCount)", systemImage: "sparkles")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(.secondary)
                            .help("\(store.floatingMemoryMatchCount) similar Akousmata trace\(store.floatingMemoryMatchCount == 1 ? "" : "s")")
                    }
                }
                ScrollView(.vertical, showsIndicators: false) {
                    VStack(alignment: .leading, spacing: 12) {
                        Text(floatingSummary(aggregate))
                            .font(.system(size: 13.5))
                        if let event = store.floatingEvent {
                            Text(receipt(event))
                                .font(.caption)
                        }
                    }
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .topLeading)
                    .textSelection(.enabled)
                }
                .frame(height: 152)
            } else {
                VStack(spacing: 10) {
                    if store.selectedSource != "file", store.selectedDirection == "past", !store.isListenBusy {
                        Text(store.armedSource == nil ? "Arm Past to buffer this source in memory. Listen takes only the audio already heard." : "Past is armed. Listen takes up to the last \(Int(store.selectedCaptureSeconds)) seconds.")
                    } else if !store.isListenBusy {
                        Text(store.selectedSource == "file" ? "Choose a file with Listen." : "Next \(store.selectedCaptureSeconds.formatted()) s · \(store.selectedSource.capitalized)")
                    }
                }
                .font(.callout)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity)
                .frame(height: 152)
            }

            footerStrip
        }
        .padding(18)
        .frame(width: boxWidth, alignment: .topLeading)
        .frost(cornerRadius: 18)
        .help(store.floatingEvent == nil ? "Press Listen or \(store.listenHotkey) to hear what is playing." : "The latest reading. \(store.listenHotkey) listens again.")
    }

    /// Status word on the left, the small reactive waveform tucked into the
    /// bottom-right corner of the box.
    private var footerStrip: some View {
        HStack(spacing: 8) {
            if !store.isListenBusy, store.daemonOnline, store.selectedSource != "file", !store.loadingModel {
                if store.selectedDirection == "past" { pastButton }
                Toggle("Allow once", isOn: $store.permitSourceOnce)
                    .controlSize(.small)
                    .help("I have permission to listen to this \(store.selectedSource) source for one capture.")
            } else if let status = footerStatusText {
                Text(status)
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            Spacer(minLength: 6)
            if store.isProcessing {
                ProgressView()
                    .controlSize(.small)
                    .frame(width: 20, height: 18)
            } else if store.isListening {
                ProgressView(value: store.listeningProgress)
                    .progressViewStyle(.linear)
                    .frame(width: 52)
            }
            if store.floatingEvent != nil, !store.isListenBusy {
                shareButton
                copyButton
            }
            MiniWaveformView(bands: store.signalBands, level: waveLevel, active: waveActive)
                .frame(width: 58, height: 18)
        }
    }

    /// Only speak up when there is something to say; a fresh, idle box is quiet.
    private var footerStatusText: String? {
        if !store.daemonOnline { return "daemon offline" }
        // The progress line and live meter already communicate hearing. Keep
        // the compact footer from repeating a second listening label.
        if store.isListening { return store.listeningStatusText }
        if store.loadingModel { return "Loading local model…" }
        if store.isProcessing { return store.listeningStatusText }
        if store.engineState == "warming" { return "warming the ear" }
        return nil
    }

    private var pastButton: some View {
        Button(store.armedSource == nil ? "Arm Past" : "Disarm Past") {
            if store.armedSource == nil { Task { await store.armPast() } }
            else { store.disarmPast() }
        }
        .controlSize(.small)
        .disabled(store.isArming || store.isListenBusy || !store.daemonOnline)
    }

    private func receipt(_ event: ListeningEventSummary) -> String {
        let actual = event.apparatus?.model_ids?.joined(separator: ", ") ?? ""
        var details = [actual.isEmpty ? (event.apparatus?.substrate == "dsp_toolchain" ? "DSP only" : "Model unreported") : "Reported \(actual)"]
        if let requested = store.floatingRequestedModel { details.insert("Requested \(requested)", at: 0) }
        if let plan = event.listening_plan {
            if let preset = plan.resolved_preset { details.append(preset) }
            if let modes = plan.modes, !modes.isEmpty { details.append(modes.joined(separator: ", ")) }
            if let status = plan.pass_status, !status.isEmpty {
                details.append(status.keys.sorted().map { "\($0) \(status[$0] ?? "unknown")" }.joined(separator: ", "))
            }
        }
        if let duration = event.segment?.durationMs {
            details.append("\((Double(duration) / 1000).formatted()) s")
        }
        if let identity = event.listening_identity, let state = identity.application {
            details.append("LISTENING.md \(state) \(identity.sha256?.prefix(8) ?? "")")
        }
        return details.joined(separator: " · ")
    }

    // MARK: - Controls around the box

    private var topControls: some View {
        HStack(spacing: 8) {
            presetMenu
            modelButton
            Spacer(minLength: 0)
            focusButton
            identityButton
            closeButton
        }
        .frame(width: boxWidth)
    }

    private var bottomControls: some View {
        HStack(spacing: 6) {
            sourcePill
            if store.selectedSource != "file" {
                directionPill
                durationMenu
            }
            Spacer(minLength: 0)
            listenButton
            controlCenterButton
        }
        .frame(width: boxWidth)
    }

    private var presetMenu: some View {
        Menu {
            Menu(store.selectedMode ?? "AKOÚŌ mode") {
                Button("Route default") { store.selectedMode = nil }
                ForEach(store.modes, id: \.self) { mode in
                    Button { store.selectedMode = mode } label: {
                        if mode == store.selectedMode { Label(mode, systemImage: "checkmark") }
                        else { Text(mode) }
                    }
                }
            }
            Divider()
            ForEach(store.presets) { preset in
                Button {
                    store.selectedPreset = preset.id
                } label: {
                    if preset.id == store.selectedPreset {
                        Label(preset.name, systemImage: "checkmark")
                    } else {
                        Text(preset.name)
                    }
                }
                .help(preset.description ?? "")
            }
        } label: {
            HStack(spacing: 6) {
                Image(systemName: "slider.horizontal.3")
                    .font(.system(size: 11.5, weight: .medium))
                Text(currentPresetName)
                    .font(.system(size: 13, weight: .medium))
                    .lineLimit(1)
                    .frame(maxWidth: 82)
            }
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        // Padding sits outside the native Menu label so AppKit cannot collapse
        // the top/bottom breathing room. Horizontal padding stays narrower.
        .padding(.horizontal, 9)
        .padding(.vertical, 7)
        .contentShape(RoundedRectangle(cornerRadius: 13, style: .continuous))
        .foregroundStyle(.secondary)
        .frost(cornerRadius: 13)
        .help(currentPresetDescription)
        .disabled(store.isListenBusy)
    }

    private var identityButton: some View {
        Button {
            if store.requiresBearer { showIdentity = true }
            else { store.openDashboard(listeningIdentity: true) }
        } label: {
            Image(systemName: "doc.text")
                .frame(width: 28, height: 28)
        }
        .buttonStyle(.plain)
        .frost(cornerRadius: 13)
        .help("Edit LISTENING.md")
        .accessibilityLabel("Edit LISTENING.md")
        .disabled(!store.daemonOnline)
        .popover(isPresented: $showIdentity) { ListeningIdentityEditor().environmentObject(store) }
    }

    private var focusButton: some View {
        Button { showFocus = true } label: {
            Image(systemName: "plus.bubble")
                .frame(width: 28, height: 28)
        }
        .buttonStyle(.plain)
        .frost(cornerRadius: 13)
        .help("Add a focus question or confirm source permission for one listen")
        .accessibilityLabel("Add question or consent")
        .disabled(store.isListenBusy || store.isArming || store.loadingModel || !store.daemonOnline)
        .popover(isPresented: $showFocus) {
            VStack(alignment: .leading, spacing: 12) {
                Text("One listen · \(store.selectedSource.capitalized)").font(.headline)
                TextField("Optional focus question", text: $question, axis: .vertical)
                    .lineLimit(2...6)
                Toggle("I have permission to use this source for this listen.", isOn: $consent)
                if question.unicodeScalars.count > 4096 {
                    Text("Shorten the question to 4096 characters.").foregroundStyle(.secondary)
                }
                HStack {
                    Button("Cancel") { showFocus = false }
                    Spacer()
                    Button("Listen once") {
                        store.listenNow(question: question, consent: consent)
                        showFocus = false
                    }
                    .disabled(store.isListenBusy || question.unicodeScalars.count > 4096
                              || (store.selectedSource != "file" && !store.permitSourceOnce && !consent))
                }
            }
            .padding()
            .frame(width: 318)
        }
    }

    private var modelButton: some View {
        let signal = store.selectedPreset == "signal"
        let name = signal ? "DSP only" : (store.selectedModel?.name ?? "Owner defaults")
        return Button { showModels = true } label: {
            HStack(spacing: 5) {
                Image(systemName: "cpu")
                Text(name).lineLimit(1).truncationMode(.middle)
            }
            .font(.system(size: 12, weight: .medium))
            .padding(.horizontal, 9)
            .frame(height: 28)
        }
        .buttonStyle(.plain)
        .frost(cornerRadius: 13)
        .help(signal ? "Signal uses no model" : "Select or load a local model · \(name)")
        .accessibilityLabel("Listening model · \(name)")
        .disabled((signal && !store.loadingModel) || store.isListenBusy)
        .popover(isPresented: $showModels) {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Text("Local listening model").font(.headline)
                    Spacer()
                    Button("Refresh") { Task { await store.loadPresets() } }
                }
                Text("For this listener only · \(store.ownerLabel ?? "Oída")").foregroundStyle(.secondary)
                ScrollView {
                    VStack(alignment: .leading, spacing: 8) {
                        Button {
                            store.selectedModel = nil
                        } label: {
                            Label("Owner defaults", systemImage: store.selectedModel == nil ? "checkmark.circle.fill" : "circle")
                        }
                        .buttonStyle(.plain)
                        .disabled(store.loadingModel)
                        ForEach(store.models) { model in
                            Button {
                                store.selectedModel = model
                            } label: {
                                HStack {
                                    Image(systemName: model.id == store.selectedModel?.id ? "checkmark.circle.fill" : "circle")
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text(model.name)
                                        Text(model.status).font(.caption).foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .disabled(!model.canListen || store.loadingModel)
                        }
                    }
                }
                .frame(height: 190)
                HStack {
                    Button(store.loadingModel ? "Cancel load" : "Load selected model") {
                        if store.loadingModel { store.stopListening() }
                        else { Task { await store.loadSelectedModel() } }
                    }
                    .disabled(store.cancelling || (!store.loadingModel && store.selectedModel?.canLoad != true))
                    Spacer()
                    Button("Done") { showModels = false }
                }
            }
            .padding()
            .frame(width: 330)
        }
    }

    private var closeButton: some View {
        Button {
            store.toggleFloatingListener()
        } label: {
            Image(systemName: "xmark")
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.secondary)
                .frame(width: 26, height: 26)
        }
        .buttonStyle(.plain)
        .frost(cornerRadius: 13)
        .help("Hide the floating listener")
    }

    private var sourcePill: some View {
        HStack(spacing: 3) {
            ForEach(sources, id: \.id) { source in
                Button {
                    store.selectedSource = source.id
                } label: {
                    Image(systemName: source.icon)
                        .font(.system(size: 12, weight: .medium))
                        .frame(width: 30, height: 24)
                        .background(
                            RoundedRectangle(cornerRadius: 9, style: .continuous)
                                .fill(store.selectedSource == source.id ? Color.primary : Color.clear)
                        )
                        .foregroundStyle(store.selectedSource == source.id ? Color(nsColor: .windowBackgroundColor) : .secondary)
                }
                .buttonStyle(.plain)
                .help(source.hint)
                .disabled(store.isListenBusy)
            }
        }
        .padding(3)
        .frost(cornerRadius: 13)
    }

    /// Past ⟲ / future ⟳ — the temporal direction of the next listen.
    private var directionPill: some View {
        HStack(spacing: 3) {
            ForEach(directions, id: \.id) { direction in
                Button {
                    store.selectedDirection = direction.id
                } label: {
                    Image(systemName: direction.icon)
                        .font(.system(size: 12, weight: .medium))
                        .frame(width: 30, height: 24)
                        .background(
                            RoundedRectangle(cornerRadius: 9, style: .continuous)
                                .fill(store.selectedDirection == direction.id ? Color.primary : Color.clear)
                        )
                        .foregroundStyle(store.selectedDirection == direction.id ? Color(nsColor: .windowBackgroundColor) : .secondary)
                }
                .buttonStyle(.plain)
                .help(direction.hint)
                .disabled(store.isListenBusy)
            }
        }
        .padding(3)
        .frost(cornerRadius: 13)
    }

    private var durationMenu: some View {
        Menu {
            ForEach([1, 5, 10, 15, 30, 60, 120], id: \.self) { seconds in
                Button("\(seconds) seconds") { store.selectedCaptureSeconds = Double(seconds) }
            }
        } label: {
            Text("\(store.selectedCaptureSeconds.formatted())s")
                .font(.system(size: 11, weight: .medium))
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        .padding(6)
        .frost(cornerRadius: 13)
        .help("Capture duration")
        .disabled(store.isListenBusy)
    }

    private var listenButton: some View {
        Button {
            if store.isListenBusy {
                store.stopListening()
            } else {
                store.listenNow()
            }
        } label: {
            HStack(spacing: 6) {
                OidaListeningGlyph(motion: glyphMotion)
                    .frame(width: 18, height: 18)
                    .padding(2)
                    .overlay {
                        Circle()
                            .stroke(Color.primary.opacity(0.22), lineWidth: 0.75)
                    }
                Text(store.cancelling ? "Stopping" : (store.isListenBusy ? "Stop" : "Listen"))
                    .font(.system(size: 13, weight: .semibold))
            }
            .padding(.horizontal, 12)
            .frame(height: 30)
            .background(
                RoundedRectangle(cornerRadius: 13, style: .continuous)
                    .fill(store.isListening ? Color(red: 0.69, green: 0.29, blue: 0.24) : (store.isProcessing ? Color.secondary : Color.primary))
            )
            .foregroundStyle(Color(nsColor: .windowBackgroundColor))
        }
        .buttonStyle(.plain)
        .disabled(store.cancelling || store.isArming || store.loadingModel || !store.daemonOnline
                  || (!store.isListenBusy && store.selectedSource != "file" && !store.permitSourceOnce))
        .help(store.isListenBusy ? "Stop listening" : "Listen \(store.selectedDirection == "future" ? "forward" : "back") on the \(store.selectedSource) source in \(currentPresetName) mode (\(store.listenHotkey))")
    }

    private var glyphMotion: OidaListeningGlyph.Motion {
        if store.isListening { return .hearing }
        if store.isProcessing { return .operating }
        return .idle
    }

    private var controlCenterButton: some View {
        Button {
            store.openControlCenter()
        } label: {
            Image(systemName: "macwindow")
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.secondary)
                .frame(width: 30, height: 30)
        }
        .buttonStyle(.plain)
        .frost(cornerRadius: 13)
        .help("Open the control center")
    }

    // MARK: - Derived

    private var currentPresetName: String {
        store.presets.first(where: { $0.id == store.selectedPreset })?.name ?? store.selectedPreset.capitalized
    }

    private var currentPresetDescription: String {
        let preset = store.presets.first(where: { $0.id == store.selectedPreset })
        return "Listening mode: \(store.selectedMode ?? preset?.name ?? store.selectedPreset). \(preset?.description ?? "")"
    }

    @ViewBuilder
    private func editableTitle(_ title: String) -> some View {
        if isEditingTitle {
            TextField("Listening result title", text: $titleDraft)
                .textFieldStyle(.plain)
                .font(.system(size: 15.5, weight: .semibold))
                .focused($titleIsFocused)
                .onSubmit { commitTitle(original: title) }
                .onExitCommand { cancelTitleEdit(original: title) }
                .onChange(of: titleIsFocused) { focused in
                    if !focused, isEditingTitle { commitTitle(original: title) }
                }
        } else {
            Button {
                titleDraft = title
                isEditingTitle = true
                DispatchQueue.main.async { titleIsFocused = true }
            } label: {
                Text(title)
                    .font(.system(size: 15.5, weight: .semibold))
                    .lineLimit(2)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .buttonStyle(.plain)
            .contentShape(Rectangle())
            .help("Click to rename this listening result")
        }
    }

    private func commitTitle(original: String) {
        guard isEditingTitle else { return }
        let requested = titleDraft
        isEditingTitle = false
        titleIsFocused = false
        Task {
            if !(await store.renameFloatingEvent(to: requested)) {
                titleDraft = original
            }
        }
    }

    private func cancelTitleEdit(original: String) {
        titleDraft = original
        isEditingTitle = false
        titleIsFocused = false
    }

    private var shareButton: some View {
        ShareLink(item: floatingShareText, subject: Text(floatingTitle)) {
            Image(systemName: "square.and.arrow.up")
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.secondary)
                .frame(width: 20, height: 18)
        }
        .buttonStyle(.plain)
        .help("Share or export this listening result")
    }

    private var copyButton: some View {
        Button {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(floatingShareText, forType: .string)
            copied = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.1) { copied = false }
        } label: {
            Image(systemName: copied ? "checkmark" : "doc.on.doc")
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.secondary)
                .frame(width: 20, height: 18)
        }
        .buttonStyle(.plain)
        .help(copied ? "Copied" : "Copy this listening result")
    }

    private var floatingTitle: String {
        store.floatingEvent?.aggregate?.title ?? "Listening result"
    }

    private var floatingShareText: String {
        guard let aggregate = store.floatingEvent?.aggregate else { return "" }
        return [floatingTitle, floatingSummary(aggregate)]
            .filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
            .joined(separator: "\n\n")
    }

    private var waveLevel: Double {
        if store.selectedSource == "mic", store.micLevel > 0 { return store.micLevel }
        if store.nativeSystemAudioActive { return store.nativeSystemAudioRMS }
        return store.liveSignal?.meter?.rms ?? 0
    }

    private var waveActive: Bool {
        store.isListenBusy || waveLevel > 0.02
    }

    private func floatingSummary(_ aggregate: ListeningAggregateSummary) -> String {
        let reading = aggregate.shortSummary ?? aggregate.detailedSummary ?? ""
        guard let musicID = store.floatingEvent?.musicID, musicID.matched == true else {
            return reading
        }
        let song = musicID.title?.trimmingCharacters(in: .whitespacesAndNewlines)
        let artist = musicID.artist?.trimmingCharacters(in: .whitespacesAndNewlines)
        let identity = "\(song?.isEmpty == false ? song! : "Identified song") by \(artist?.isEmpty == false ? artist! : "Unknown artist")."
        return [identity, reading].filter { !$0.isEmpty }.joined(separator: " ")
    }

}

/// The same concentric listening mark used by the dashboard. During hearing
/// each arc turns independently; while the captured sound is being operated
/// on, the arcs rotate around the vertical axis and briefly form a sphere.
private struct OidaListeningGlyph: View {
    enum Motion: Equatable { case idle, hearing, operating }

    let motion: Motion

    var body: some View {
        TimelineView(AnimationTimelineSchedule(minimumInterval: 1.0 / 30.0, paused: motion == .idle)) { timeline in
            let seconds = timeline.date.timeIntervalSinceReferenceDate
            ZStack(alignment: .center) {
                ring(diameter: 17.5, width: 1.45, opacity: 0.62)
                    .rotationEffect(rotation(for: 0, seconds: seconds), anchor: .center)
                    .rotation3DEffect(verticalRotation(for: 0, seconds: seconds), axis: (x: 0, y: 1, z: 0), anchor: .center, anchorZ: 0, perspective: 0)
                ring(diameter: 12.7, width: 1.7, opacity: 0.82)
                    .rotationEffect(rotation(for: 1, seconds: seconds), anchor: .center)
                    .rotation3DEffect(verticalRotation(for: 1, seconds: seconds), axis: (x: 0, y: 1, z: 0), anchor: .center, anchorZ: 0, perspective: 0)
                ring(diameter: 8.1, width: 2, opacity: 1)
                    .rotationEffect(rotation(for: 2, seconds: seconds), anchor: .center)
                    .rotation3DEffect(verticalRotation(for: 2, seconds: seconds), axis: (x: 0, y: 1, z: 0), anchor: .center, anchorZ: 0, perspective: 0)
                Circle()
                    .fill(.primary)
                    .frame(width: 2.8, height: 2.8)
            }
            .frame(width: 18, height: 18, alignment: .center)
            .drawingGroup()
        }
        .accessibilityHidden(true)
    }

    private func ring(diameter: CGFloat, width: CGFloat, opacity: Double) -> some View {
        Circle()
            .trim(from: 0.07, to: 0.76)
            .stroke(style: StrokeStyle(lineWidth: width, lineCap: .round))
            .opacity(opacity)
            .frame(width: diameter, height: diameter)
            .rotationEffect(.degrees(42))
    }

    private func rotation(for index: Int, seconds: Double) -> Angle {
        guard motion == .hearing else { return .zero }
        let speeds = [58.0, -76.0, 104.0]
        return .degrees(seconds * speeds[index])
    }

    private func verticalRotation(for index: Int, seconds: Double) -> Angle {
        guard motion == .operating else { return .zero }
        let speeds = [104.0, -132.0, 164.0]
        return .degrees(seconds * speeds[index] + Double(index) * 38)
    }
}

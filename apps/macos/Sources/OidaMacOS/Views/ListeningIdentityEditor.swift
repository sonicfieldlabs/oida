import SwiftUI

struct ListeningDocument: Decodable {
    let text: String
    let sha256: String
    let document_sha256: String
    let max_characters: Int
    let truncated: Bool
    let path: String

    func edit(_ draft: String) throws -> ListeningEdit {
        guard !truncated, draft.unicodeScalars.count <= max_characters,
              [sha256, document_sha256].allSatisfy({ $0.utf8.count == 64 && $0.allSatisfy(\.isHexDigit) }) else {
            throw DaemonClientError.refused("Reload the full document before editing.")
        }
        return ListeningEdit(text: draft, expected_sha256: sha256, expected_document_sha256: document_sha256)
    }
}

struct ListeningEdit: Encodable {
    let text: String
    let expected_sha256: String
    let expected_document_sha256: String
}

/// Bearer-protected owners cannot be opened in an unauthenticated browser.
/// Keep both revisions and the draft here, outside page scripts and URLs.
struct ListeningIdentityEditor: View {
    @EnvironmentObject private var store: ShellStore
    @ViewState private var document: ListeningDocument?
    @ViewState private var draft = ""
    @ViewState private var busy = false
    @ViewState private var status = ""
    @ViewState private var confirmReload = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("LISTENING.md").font(.headline)
            Text("Global listening perspective · \(store.ownerLabel ?? "Oída")").foregroundStyle(.secondary)
            TextEditor(text: $draft)
                .font(.system(.body, design: .monospaced))
                .disabled(busy || document?.truncated != false)
                .frame(height: 230)
                .border(.secondary.opacity(0.4))
            if let document {
                Text("\(draft.unicodeScalars.count) / \(document.max_characters) · Revision \(document.sha256.prefix(12))")
                    .font(.caption)
                if document.truncated {
                    Text("Read-only preview. Edit the full file at \(document.path)").textSelection(.enabled)
                }
            }
            if !status.isEmpty { Text(status).font(.callout) }
            HStack {
                Button("Reload") {
                    if let document, draft != document.text { confirmReload = true }
                    else { Task { await update() } }
                }
                .confirmationDialog("Discard this draft and reload?", isPresented: $confirmReload) {
                    Button("Discard and reload", role: .destructive) { Task { await update() } }
                }
                Spacer()
                Button("Save") { Task { await update(save: true) } }
                    .disabled(document?.truncated != false || draft == document?.text
                              || draft.unicodeScalars.count > (document?.max_characters ?? 0))
            }
            .disabled(busy)
        }
        .padding(18)
        .frame(width: 440)
        .task { if document == nil { await update() } }
    }

    private func update(save: Bool = false) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        do {
            let edit = try save ? document?.edit(draft) : nil
            let current = try await store.listeningDocument(edit)
            document = current
            draft = current.text
            status = save ? "Saved" : ""
        } catch DaemonClientError.requestFailed(409, _) {
            status = "The document changed. Copy your draft before reloading."
        } catch {
            status = error.localizedDescription
        }
    }
}

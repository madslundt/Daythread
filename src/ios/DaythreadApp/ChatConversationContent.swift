import SwiftUI
import OmiCore
import MarkdownUI

/// Shared by live drafts and saved answers so formatting stays consistent as a reply streams in.
struct ChatMarkdownText: View {
    let content: String

    var body: some View {
        Markdown(content)
            .markdownTextStyle(\.text) {
                FontSize(17)
                ForegroundColor(.primary)
                BackgroundColor(.clear)
            }
            .markdownTextStyle(\.link) {
                ForegroundColor(Theme.accent)
            }
            .markdownBlockStyle(\.paragraph) { configuration in
                configuration.label
                    .fixedSize(horizontal: false, vertical: true)
                    .relativeLineSpacing(.em(0.235))
                    .markdownMargin(top: 0, bottom: 12)
            }
            .markdownBlockStyle(\.table) { configuration in
                ScrollView(.horizontal) {
                    configuration.label
                }
                .markdownTableBorderStyle(.init(color: .secondary.opacity(0.25)))
                .markdownMargin(top: 0, bottom: 12)
            }
            .markdownTheme(.gitHub)
            .textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct ChatBottomPreference: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
}

struct ChatQuestionBubble: View {
    let text: String
    var body: some View {
        HStack {
            Spacer(minLength: 32)
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 0) {
                    Text(L10n.text("You")).font(.caption.weight(.semibold)).foregroundStyle(Theme.accent)
                    Spacer(minLength: 8)
                    ChatMessageTextActions(content: text, markdown: false)
                }
                Text(text).textSelection(.enabled)
            }.padding(16).background(Theme.accent.opacity(0.09), in: RoundedRectangle(cornerRadius: 22))
        }.frame(maxWidth: .infinity, alignment: .trailing)
    }
}

struct ChatMessageView: View {
    let message: JSONValue
    var cached = false
    @Environment(\.timeZone) private var timeZone
    @State private var citationToken = UUID()
    @State private var selectedSourceID: String?
    @State private var relatedExpanded = false
    @State private var evidenceExpanded = false

    var body: some View {
        if message["role"].text == "user" {
            ChatQuestionBubble(text: message["content"].text)
        } else {
            let content = message["content"].text
            let citations = ChatRecordingCitations(answer: content, sources: message["sources"].array, token: citationToken)
            let cited = citations.groups.filter(\.cited)
            let related = citations.groups.filter { !$0.cited }
            let stale = message["stale"] == .bool(true)
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Label("Daythread", systemImage: "sparkle").font(.caption.weight(.semibold)).foregroundStyle(Theme.accent)
                    Spacer()
                    ChatMessageTextActions(content: content)
                    ShareLink(item: content) {
                        Image(systemName: "square.and.arrow.up").frame(width: 44, height: 44)
                    }.accessibilityLabel(L10n.text("Share answer"))
                }
                if stale {
                    Label(L10n.text("Historical answer: transcript evidence changed. Ask again for a current answer."), systemImage: "clock.arrow.circlepath")
                        .font(.caption).foregroundStyle(.secondary)
                }
                ChatMarkdownText(content: citations.markdown)
                    .environment(\.openURL, OpenURLAction { url in
                        guard url.scheme == ChatRecordingCitations.scheme else { return .systemAction }
                        guard let id = citations.links[url] else { return .discarded }
                        selectedSourceID = id
                        return .handled
                    })
                if !message["retrieval_details"]["notice"].text.isEmpty {
                    Text(L10n.key(message["retrieval_details"]["notice"].text)).font(.caption).foregroundStyle(.secondary)
                }
                if !cited.isEmpty {
                    Text(L10n.text("Cited sources")).font(.subheadline.weight(.semibold))
                        .accessibilityAddTraits(.isHeader)
                    sourceCards(cited)
                }
                if !related.isEmpty {
                    DisclosureGroup(L10n.text("Related sources") + " (\(related.count))", isExpanded: $relatedExpanded) {
                        if relatedExpanded { sourceCards(related) }
                    }
                }
                DisclosureGroup(isExpanded: $evidenceExpanded) {
                    if evidenceExpanded {
                        EvidenceFeedbackView(outputID: message["id"].text, evidence: message["evidence"], outputText: content)
                            .padding(.top, 8)
                    }
                } label: {
                    Text(L10n.text("Evidence & feedback")).font(.caption)
                }.tint(.secondary)
            }
            .padding(16).background(Theme.surface, in: RoundedRectangle(cornerRadius: 22))
            .sheet(item: Binding<ChatRecordingSelection?>(get: {
                guard let id = selectedSourceID,
                      let group = citations.groups.first(where: { $0.entries.contains { $0.id == id } }) else { return nil }
                return ChatRecordingSelection(group: group, sourceID: id)
            }, set: { selectedSourceID = $0?.sourceID })) { selection in
                ChatRecordingInspector(selection: selection, historical: stale, cached: cached)
            }
        }
    }

    private func sourceCards(_ groups: [ChatRecordingGroup]) -> some View {
        ForEach(groups) { group in
            let source = group.primary
            Button { selectedSourceID = source.id } label: {
                HStack(alignment: .top, spacing: 12) {
                    Text("\(group.number)").font(.caption.monospacedDigit().weight(.semibold))
                        .frame(width: 26, height: 26).background(Theme.accent.opacity(0.10), in: Circle())
                        .foregroundStyle(Theme.accent).accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(source.title).font(.subheadline.weight(.medium)).foregroundStyle(.primary)
                        if let started = source.started {
                            Text(DiaryCalendar(timeZone: timeZone).label(started, template: "d MMM yyyy HHmm"))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        let preview = source.excerpts.first?.text ?? source.text
                        if !preview.isEmpty {
                            Text(preview).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                    Image(systemName: "chevron.right").font(.caption.weight(.semibold))
                        .foregroundStyle(.tertiary).accessibilityHidden(true)
                }.multilineTextAlignment(.leading).padding(10)
                    .background(Theme.canvas, in: RoundedRectangle(cornerRadius: 12))
            }
            .buttonStyle(.plain)
            .accessibilityLabel(L10n.text("Source \(group.number)") + ", " + source.title)
        }
    }
}

struct ChatWelcomeView: View {
    let choose: (String) -> Void
    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Image(systemName: "bubble.left.and.text.bubble.right")
                .font(.system(size: 30, weight: .light)).foregroundStyle(Theme.accent)
                .frame(width: 64, height: 64).background(Theme.accent.opacity(0.08), in: RoundedRectangle(cornerRadius: 20))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 10) {
                Text(L10n.text("Ask your days.")).font(.largeTitle.weight(.bold))
                Text(L10n.text("Explore a conversation, decision, or commitment. Answers link back to your recorded evidence."))
                    .font(.subheadline).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            VStack(spacing: 10) {
                ForEach([L10n.text("What did we decide?"), L10n.text("What did I say I would follow up on?")], id: \.self) { suggestion in
                    Button { choose(suggestion) } label: {
                        HStack(spacing: 12) {
                            Text(suggestion).multilineTextAlignment(.leading).foregroundStyle(.primary)
                            Spacer(minLength: 0)
                            Image(systemName: "arrow.up.left").foregroundStyle(Theme.accent).accessibilityHidden(true)
                        }.padding(16).frame(maxWidth: .infinity, minHeight: 52)
                            .background(Theme.surface, in: RoundedRectangle(cornerRadius: 16))
                    }.buttonStyle(.plain)
                }
            }
        }.padding(.vertical, 24)
    }
}

struct ChatHistoryView: View {
    let sessions: [JSONValue]
    let selectedID: String?
    let loading: Bool
    let error: String?
    let refresh: () async -> Void
    let select: (String) -> Void
    let remove: (String) async -> Void
    @Environment(\.dismiss) private var dismiss
    @Environment(\.locale) private var locale
    @Environment(\.timeZone) private var timeZone
    @State private var query = ""
    @State private var deletingIDs: Set<String> = []

    private var matches: [JSONValue] {
        let text = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return sessions.filter { text.isEmpty || title($0).localizedStandardContains(text) }
            .sorted { (date($0) ?? .distantPast) > (date($1) ?? .distantPast) }
    }

    private func title(_ session: JSONValue) -> String {
        let question = session["messages"].array.first { $0["role"].text == "user" }?["content"].text
            ?? session["pending_job"]["parameters"]["question"].text
        return ChatHistoryPresentation.title(session["title"].text, firstQuestion: question)
    }

    private func date(_ session: JSONValue) -> Date? {
        AppModel.date(session["updated_at"].text) ?? AppModel.date(session["created_at"].text)
    }

    private func delete(_ id: String) {
        guard deletingIDs.insert(id).inserted else { return }
        Task {
            await remove(id)
            deletingIDs.remove(id)
        }
    }

    var body: some View {
        NavigationStack {
            List {
                if let error { ErrorNote(message: error) }
                if matches.isEmpty {
                    ContentUnavailableView(query.isEmpty ? L10n.text("No conversations yet") : L10n.text("No matching conversations"), systemImage: "bubble.left.and.bubble.right")
                        .listRowBackground(Color.clear)
                }
                ForEach(matches, id: \.self["id"].text) { session in
                    Button { select(session["id"].text) } label: {
                        HStack(spacing: 12) {
                            VStack(alignment: .leading, spacing: 5) {
                                Text(title(session))
                                    .font(.body.weight(.medium)).foregroundStyle(.primary).lineLimit(2)
                                if let date = date(session) {
                                    TimelineView(.periodic(from: .now, by: 30)) { context in
                                        Text(ChatHistoryPresentation.timestamp(date, relativeTo: context.date, locale: locale, timeZone: timeZone))
                                            .font(.caption).foregroundStyle(.secondary)
                                            .accessibilityLabel(date.formatted(.dateTime.year().month().day().hour().minute().locale(locale)))
                                    }
                                }
                            }
                            Spacer(minLength: 0)
                            if deletingIDs.contains(session["id"].text) {
                                ProgressView()
                            } else if session["id"].text == selectedID {
                                Image(systemName: "checkmark.circle.fill").foregroundStyle(Theme.accent)
                            }
                        }.padding(.vertical, 6).contentShape(Rectangle())
                    }.buttonStyle(.plain).disabled(loading || deletingIDs.contains(session["id"].text))
                        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
                            Button(role: .destructive) { delete(session["id"].text) } label: {
                                Label(L10n.text("Delete conversation"), systemImage: "trash")
                            }.disabled(deletingIDs.contains(session["id"].text))
                        }
                        .contextMenu {
                            Button(role: .destructive) { delete(session["id"].text) } label: {
                                Label(L10n.text("Delete conversation"), systemImage: "trash")
                            }.disabled(deletingIDs.contains(session["id"].text))
                        }
                }
            }.omiScreen().navigationTitle(L10n.text("Conversation history")).navigationBarTitleDisplayMode(.inline)
                .refreshable { await refresh() }
                .searchable(text: $query, prompt: L10n.text("Search conversations"))
                .toolbar { ToolbarItem(placement: .confirmationAction) { Button(L10n.text("Done")) { dismiss() } } }
        }.presentationDragIndicator(.visible)
    }
}

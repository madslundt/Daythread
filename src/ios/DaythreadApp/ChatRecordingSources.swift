import SwiftUI
import OmiCore

struct ChatRecordingExcerpt {
    let offsets: Range<Int>
    let text: String
    let timing: RecordingSkipInterval?
}

struct ChatRecordingSource: Identifiable {
    let id: String
    let source: JSONValue
    let started: Date?
    let ended: Date?
    let excerpts: [ChatRecordingExcerpt]

    init?(source: JSONValue) {
        guard let id = UUID(uuidString: source["id"].text)?.uuidString.lowercased() else { return nil }
        self.id = id
        self.source = source
        let started = AppModel.date(source["started_at"].text)
        let ended = AppModel.date(source["ended_at"].text)
        self.started = started
        self.ended = ended
        excerpts = Self.excerpts(source, duration: ended?.timeIntervalSince(started ?? .distantFuture) ?? 0)
    }

    var title: String { source["title"].text.isEmpty ? L10n.text("Recording") : source["title"].text }
    var text: String { source["text"].text }
    var duration: TimeInterval { ended?.timeIntervalSince(started ?? .distantFuture) ?? 0 }
    var canPlay: Bool { source["audio_available"] != .bool(false) && source["audio_availability"].text != "missing" }
    var audioPath: String {
        if source["reference_type"].text == "recording_transcription" {
            let recordingID = UUID(uuidString: source["recording_id"].text)?.uuidString.lowercased() ?? id
            return "v1/recordings/\(recordingID)/audio"
        }
        return "v1/audio/\(id)"
    }

    var recordingKey: String {
        let metadataID = source["source_metadata"]["recording_id"].text
        let recordingID = metadataID.isEmpty ? source["recording_id"].text : metadataID
        let basis = source["timestamp_basis"].text
        guard duration > 0, !recordingID.isEmpty, basis.isEmpty || basis == "capture" else { return "source:" + id }
        return "recording:" + recordingID
    }

    var windows: [ClosedRange<Date>] {
        guard let started, let ended, ended > started else { return [] }
        let timings = excerpts.compactMap(\.timing)
        if timings.isEmpty || timings.count != excerpts.count { return [started...ended] }
        return timings.map { started.addingTimeInterval($0.start)...started.addingTimeInterval($0.end) }
    }

    private static func excerpts(_ source: JSONValue, duration: TimeInterval) -> [ChatRecordingExcerpt] {
        let matches = source["matches"].array
        guard !matches.isEmpty else { return [] }
        let scalars = Array(source["text"].text.unicodeScalars)
        func text(_ range: Range<Int>) -> String { String(String.UnicodeScalarView(scalars[range])) }
        func offsets(_ value: JSONValue) -> Range<Int>? {
            guard case .number(let first) = value["start_offset"], case .number(let last) = value["end_offset"],
                  let from = Int(exactly: first), let to = Int(exactly: last), from >= 0, from < to, to <= scalars.count else { return nil }
            return from..<to
        }

        let turns = source["transcript_turns"].array
        func timing(_ span: Range<Int>) -> RecordingSkipInterval? {
            var cursor = span.lowerBound
            var start: Double?
            var end: Double = 0
            for turn in turns {
                guard let range = offsets(turn), range.overlaps(span) else { continue }
                guard start == nil || range.lowerBound >= cursor,
                      range.lowerBound <= cursor || text(cursor..<range.lowerBound).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                      case .number(let from) = turn["start"], case .number(let to) = turn["end"],
                      from.isFinite, to.isFinite, from >= end, to > from, to <= duration else { return nil }
                start = start ?? from
                end = to
                cursor = range.upperBound
            }
            guard let start,
                  cursor >= span.upperBound || text(cursor..<span.upperBound).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
            return RecordingSkipInterval(start: start, end: end)
        }

        let verified = matches.compactMap { match -> ChatRecordingExcerpt? in
            guard let span = offsets(match), !match["text"].text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  scalars[span].elementsEqual(match["text"].text.unicodeScalars) else { return nil }
            return .init(offsets: span, text: text(span), timing: timing(span))
        }.sorted { ($0.offsets.lowerBound, $0.offsets.upperBound) < ($1.offsets.lowerBound, $1.offsets.upperBound) }
        var merged: [ChatRecordingExcerpt] = []
        for excerpt in verified {
            if let last = merged.last {
                let overlaps = excerpt.offsets.lowerBound <= last.offsets.upperBound
                let nearby = last.timing.flatMap { previous in
                    excerpt.timing.map { $0.start >= previous.start && $0.start <= previous.end + 5 }
                } ?? false
                if overlaps || nearby {
                    let span = last.offsets.lowerBound..<max(last.offsets.upperBound, excerpt.offsets.upperBound)
                    let bounded = timing(span)
                    if overlaps || bounded != nil {
                        merged[merged.count - 1] = .init(offsets: span, text: text(span), timing: bounded)
                        continue
                    }
                }
            }
            merged.append(excerpt)
        }
        return merged
    }
}

struct ChatRecordingGroup: Identifiable {
    let number: Int
    let entries: [ChatRecordingSource]
    let cited: Bool
    let primary: ChatRecordingSource
    var id: String { entries[0].id }
}

struct ChatRecordingCitations {
    let markdown: String
    let groups: [ChatRecordingGroup]
    let links: [URL: String]

    private static let citations = try! NSRegularExpression(
        pattern: #"(?<!\\)\[([ \t]*[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}(?:[ \t]*,[ \t]*[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})*[ \t]*)\]"#,
        options: .caseInsensitive
    )
    static let scheme = "daythread-citation"

    init(answer: String, sources: [JSONValue], token: UUID) {
        var known = Set<String>()
        let entries = sources.compactMap(ChatRecordingSource.init).filter { known.insert($0.id).inserted }
        let matches = Self.matches(in: answer, known: known)
        var order: [String: Int] = [:]
        for id in matches.flatMap(\.ids) where order[id] == nil { order[id] = order.count }

        // Only parts of the same captured recording can share a citation number.
        var related: [[Int]] = []
        let windows = entries.map(\.windows)
        for (index, entry) in entries.enumerated() {
            var joined = [index]
            related.removeAll { group in
                let near = group.contains { other in
                    entry.recordingKey == entries[other].recordingKey && windows[index].contains { a in
                        windows[other].contains { b in
                            a.lowerBound.timeIntervalSince(b.upperBound) <= 15 && b.lowerBound.timeIntervalSince(a.upperBound) <= 15
                        }
                    }
                }
                if near { joined.append(contentsOf: group) }
                return near
            }
            related.append(joined)
        }
        let ranked = related.map { group in
            (indices: group.sorted(), rank: group.compactMap { order[entries[$0].id] }.min())
        }.sorted { ($0.rank ?? Int.max, $0.indices[0]) < ($1.rank ?? Int.max, $1.indices[0]) }
        groups = ranked.enumerated().map { index, group in
            let parts = group.indices.map { entries[$0] }.sorted {
                ($0.started ?? .distantFuture, $0.id) < ($1.started ?? .distantFuture, $1.id)
            }
            let primary = parts.min { (order[$0.id] ?? Int.max) < (order[$1.id] ?? Int.max) } ?? parts[0]
            return ChatRecordingGroup(number: index + 1, entries: parts, cited: group.rank != nil, primary: primary)
        }
        var numbers: [String: Int] = [:]
        for group in groups { for entry in group.entries { numbers[entry.id] = group.number } }
        var formatted = answer
        var links: [URL: String] = [:]
        for match in matches.reversed() {
            var shown = Set<Int>()
            let labels = match.ids.compactMap { id -> String? in
                guard let number = numbers[id], shown.insert(number).inserted,
                      let url = URL(string: "\(Self.scheme)://\(token.uuidString)/\(id)") else { return nil }
                links[url] = id
                return "[\(number)](\(url.absoluteString))"
            }
            if let range = Range(match.range, in: formatted), !labels.isEmpty {
                formatted.replaceSubrange(range, with: labels.joined(separator: " "))
            }
        }
        self.markdown = formatted
        self.links = links
    }

    private static func matches(in answer: String, known: Set<String>) -> [(range: NSRange, ids: [String])] {
        guard !known.isEmpty, answer.contains("["),
              let parsed = try? AttributedString(markdown: answer, options: .init(interpretedSyntax: .full, appliesSourcePositionAttributes: true)) else { return [] }
        let text = answer as NSString
        let utf8 = answer.utf8
        // Markdown source columns count UTF-8 bytes and the last column is inclusive.
        var lineStarts = [utf8.startIndex]
        for index in utf8.indices {
            let next = utf8.index(after: index)
            if utf8[index] == 10 || (utf8[index] == 13 && (next == utf8.endIndex || utf8[next] != 10)) {
                lineStarts.append(next)
            }
        }
        return parsed.runs.flatMap { run -> [(range: NSRange, ids: [String])] in
            guard run.link == nil, run.imageURL == nil, run.inlinePresentationIntent?.contains(.code) != true,
                  run.presentationIntent?.components.contains(where: {
                      if case .codeBlock = $0.kind { return true }
                      return false
                  }) != true,
                  let position = run.markdownSourcePosition,
                  position.startLine > 0, position.endLine <= lineStarts.count, position.endLine >= position.startLine,
                  position.startColumn > 0, position.endColumn > 0,
                  let start = utf8.index(lineStarts[position.startLine - 1], offsetBy: position.startColumn - 1, limitedBy: utf8.endIndex),
                  let end = utf8.index(lineStarts[position.endLine - 1], offsetBy: position.endColumn, limitedBy: utf8.endIndex),
                  let first = String.Index(start, within: answer), let last = String.Index(end, within: answer),
                  first < last else { return [] }
            let range = NSRange(first..<last, in: answer)
            let prose = String(parsed[run.range].characters)
            return citations.matches(in: answer, options: [.withTransparentBounds], range: range).compactMap { match in
                let ids = text.substring(with: match.range(at: 1)).split(separator: ",").map {
                    $0.trimmingCharacters(in: .whitespaces).lowercased()
                }
                guard ids.allSatisfy(known.contains), prose.contains(text.substring(with: match.range)) else { return nil }
                return (match.range, ids)
            }
        }.sorted { $0.range.location < $1.range.location }
    }
}

struct ChatRecordingSelection: Identifiable {
    let group: ChatRecordingGroup
    let sourceID: String
    var id: String { sourceID }
}

struct ChatRecordingInspector: View {
    let selection: ChatRecordingSelection
    let historical: Bool
    let cached: Bool
    @Environment(\.dismiss) private var dismiss
    @State private var activeID: String

    init(selection: ChatRecordingSelection, historical: Bool, cached: Bool) {
        self.selection = selection
        self.historical = historical
        self.cached = cached
        _activeID = State(initialValue: selection.sourceID)
    }

    var body: some View {
        let group = selection.group
        let entry = group.entries.first { $0.id == activeID } ?? group.primary
        NavigationStack {
            ChatRecordingContent(group: group, entry: entry, activeID: $activeID, historical: historical, cached: cached)
                .id(entry.id)
                .navigationTitle(entry.title).navigationBarTitleDisplayMode(.inline)
                .toolbar { ToolbarItem(placement: .confirmationAction) { Button(L10n.text("Done")) { dismiss() } } }
        }.presentationDragIndicator(.visible)
    }
}

private struct ChatRecordingContent: View {
    let group: ChatRecordingGroup
    let entry: ChatRecordingSource
    @Binding var activeID: String
    let historical: Bool
    let cached: Bool
    @Environment(AppModel.self) private var model
    @State private var excerptIndex = 0
    @State private var showingFull = false
    @State private var playback = RecordingPlayback()
    @State private var audioRequest: UUID?
    private var canPlay: Bool { !historical && !cached && entry.canPlay }
    private var excerpt: ChatRecordingExcerpt? { entry.excerpts.indices.contains(excerptIndex) ? entry.excerpts[excerptIndex] : nil }
    private var fullVisible: Bool { showingFull || excerpt == nil }

    var body: some View {
        List {
            if historical {
                Text(L10n.text("Saved transcript only. Playback is turned off because the evidence has changed."))
                    .font(.caption).foregroundStyle(.secondary)
            } else if cached {
                Text(L10n.text("Saved conversation on this iPhone; source availability and corrections may have changed"))
                    .font(.caption).foregroundStyle(.secondary)
            }
            if group.entries.count > 1 {
                Picker(L10n.text("Recording part"), selection: $activeID) {
                    ForEach(Array(group.entries.enumerated()), id: \.element.id) { index, part in
                        Text(L10n.text("Part \(index + 1)") + " · " + part.title).tag(part.id)
                    }
                }
            }
            if let excerpt {
                Section(L10n.text("Matching transcript excerpt")) {
                    if entry.excerpts.count > 1 {
                        Picker(L10n.text("Transcript excerpts"), selection: $excerptIndex) {
                            ForEach(entry.excerpts.indices, id: \.self) { index in Text(L10n.text("Excerpt \(index + 1)")).tag(index) }
                        }
                    }
                    Text(excerpt.text).textSelection(.enabled)
                    if canPlay, !fullVisible, let timing = excerpt.timing {
                        Button {
                            if playback.ready { playback.togglePreview(timing) }
                            else { audioRequest = UUID() }
                        } label: {
                            Label(playback.isPreviewPlaying(timing) ? L10n.text("Pause playback") : L10n.text("Audio around this excerpt"),
                                  systemImage: playback.isPreviewPlaying(timing) ? "pause.fill" : "play.fill")
                        }.disabled(playback.loading)
                    }
                }
            }
            Section {
                if excerpt == nil {
                    fullRecording
                } else {
                    DisclosureGroup(canPlay ? L10n.text("Full transcript and audio") : L10n.text("Full transcript"), isExpanded: $showingFull) {
                        if showingFull { fullRecording }
                    }
                }
                if canPlay && playback.loading { ProgressView(L10n.text("Loading audio…")) }
                if canPlay && !fullVisible { ErrorNote(message: playback.error) }
                if !entry.canPlay {
                    Text(L10n.text("Original audio is unavailable.")).font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .omiScreen()
        .task(id: audioRequest) {
            guard let request = audioRequest, canPlay else { return }
            let excerptIndex = excerptIndex
            let clip = fullVisible ? nil : excerpt?.timing
            await playback.load(sourceID: entry.id, durationHint: entry.duration, model: model, audioPath: entry.audioPath)
            guard !Task.isCancelled, audioRequest == request, canPlay, playback.ready else { return }
            if let clip, !fullVisible, self.excerptIndex == excerptIndex { playback.togglePreview(clip) }
            else if clip == nil, fullVisible { playback.playFrom(0) }
        }
        .onChange(of: excerptIndex) { _, _ in playback.endPreview() }
        .onChange(of: showingFull) { _, _ in playback.endPreview(); playback.pauseForPreview() }
        .onChange(of: canPlay) { _, allowed in if !allowed { audioRequest = nil; playback.close() } }
        .onDisappear { playback.close() }
    }

    @ViewBuilder private var fullRecording: some View {
        if canPlay {
            if playback.ready {
                RecordingAudioPlayer(playback: playback, retry: { audioRequest = UUID() })
            } else {
                Button(L10n.text("Play full recording part"), systemImage: "play.fill") { audioRequest = UUID() }
                    .disabled(playback.loading)
                ErrorNote(message: playback.error)
            }
        }
        Text(entry.text.isEmpty ? L10n.text("No transcript text") : entry.text).textSelection(.enabled)
    }
}

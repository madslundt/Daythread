import SwiftUI
import OmiCore

struct TimelineRecordingGroups: View {
    let groups: [JSONValue]
    let day: String
    var query = ""
    var zoneID = ""
    var tagID = ""
    var archive = false
    var timeline: JSONValue = .null
    var onCorrect: (() -> Void)? = nil
    var onSelect: ((JSONValue) -> Void)? = nil

    @Environment(\.locale) private var interfaceLocale
    var body: some View {
        let _ = interfaceLocale
        ForEach(Array(groups.enumerated()), id: \.element["id"].text) { _, group in
            if !group["recording_id"].text.isEmpty {
                MergedRecordingView(group: group, day: day, archive: archive, onCorrect: onCorrect)
            } else if group["recording_count"].integer == 1 && group["parallel_tracks"] != .bool(true) {
                SourceList(sources: sourcesWithHints(group["sources"].array, timeline: timeline), showsDate: false, onCorrect: onCorrect, onSelect: onSelect)
            } else {
                TimelineRecordingSession(group: group, day: day, query: query, zoneID: zoneID, tagID: tagID,
                    archive: archive, timeline: timeline, onCorrect: onCorrect, onSelect: onSelect)
            }
        }
    }
}

private struct TimelineRecordingSession: View {
    let group: JSONValue
    let day: String
    var query = ""
    var zoneID = ""
    var tagID = ""
    var archive = false
    var timeline: JSONValue = .null
    var onCorrect: (() -> Void)? = nil
    var onSelect: ((JSONValue) -> Void)? = nil
    @Environment(AppModel.self) private var model
    @Environment(\.scenePhase) private var scenePhase
    @State private var expanded = false
    @State private var toolsExpanded = false
    @State private var requestID = UUID()
    @State private var sources: [JSONValue] = []
    @State private var chapters: [JSONValue] = []
    @State private var recording: JSONValue = .null
    @State private var total = 0
    @State private var busy = false
    @State private var error: String?

    private var groupQuery: [String: String] {
        var fields = ["day": day, "q": query]
        if !zoneID.isEmpty { fields["zone_id"] = zoneID }
        if !tagID.isEmpty { fields["tag_id"] = tagID }
        if archive { fields["archive"] = "true" }
        return fields
    }

    @Environment(\.locale) private var interfaceLocale
    var body: some View {
        let _ = interfaceLocale
        DisclosureGroup(isExpanded: $expanded) {
            NavigationLink(L10n.text("Conversation tags")) {
                ConversationTagsView(groupID: group["id"].text, day: day, onChanged: onCorrect)
            }
            if expanded && recording != .null {
                MergedRecordingContentView(recording: recording,
                    resourceBase: "v1/recording-groups/\(group["id"].text)",
                    audioQuery: groupQuery.merging(["version": recording["audio_version"].text]) { _, new in new },
                    onRetry: { Task { await load(reset: true) } })
            } else if !chapters.isEmpty {
                ForEach(Array(chapters.enumerated()), id: \.element["id"].text) { _, chapter in
                    NavigationLink {
                        RecordingTopicView(chapter: chapter, onCorrect: onCorrect)
                    } label: { Text(chapter["title"].text) }
                }
            }
            if busy { ProgressView(L10n.text("Loading recordings…")) }
            ErrorNote(message: error)
            DisclosureGroup(L10n.text("Full recording & tools"), isExpanded: $toolsExpanded) {
                if toolsExpanded {
                    SourceList(
                        sources: sourcesWithHints(sources, timeline: timeline), showsDate: false,
                        onCorrect: { Task { await load(reset: true) }; onCorrect?() },
                        onSelect: onSelect
                    )
                    if error != nil || sources.count < total {
                        Button(error == nil ? L10n.text("Load more recordings") : L10n.text("Retry recordings")) {
                            Task { await load(reset: false) }
                        }.disabled(busy)
                    }
                }
            }
        } label: {
            VStack(alignment: .leading, spacing: 5) {
                Text(group["title"].text).font(.body.weight(.medium)).foregroundStyle(.primary)
                let topicCount = group["topic_count"].integer
                Text(topicCount > 0
                     ? "\(time(group["started_at"].text))–\(time(group["ended_at"].text)) · " + L10n.text("\(topicCount) topics")
                     : "\(time(group["started_at"].text))–\(time(group["ended_at"].text)) · " + L10n.text("Recording"))
                    .font(.caption).foregroundStyle(.secondary)
                if group["estimated_times"] == .bool(true) {
                    Text(L10n.text("Estimated times")).font(.caption).foregroundStyle(.secondary)
                }
            }.padding(.vertical, 5)
        }
        .task(id: "\(day).\(query).\(zoneID).\(tagID).\(archive).\(expanded).\(model.archiveIdentity).\(model.archiveRevision).\(model.speakerRevision).\(group["recording_count"].integer)") {
            if expanded { await load(reset: true) }
        }
        .task(id: "\(day).\(query).\(zoneID).\(tagID).\(expanded).\(model.archiveIdentity).\(scenePhase).poll") {
            guard expanded, scenePhase == .active else { return }
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(15)) } catch { return }
                if !busy { await load(reset: true) }
            }
        }
        .onDisappear { requestID = UUID() }
    }

    private func time(_ value: String) -> String {
        AppModel.date(value).map { DiaryCalendar(timeZone: TimeZone(identifier: model.serverTimeZoneIdentifier ?? "") ?? .current).label($0, template: "HHmm") } ?? value
    }

    private func load(reset: Bool) async {
        guard reset || !busy else { return }
        let token = UUID(); requestID = token
        busy = true; error = nil
        defer { if requestID == token { busy = false } }
        do {
            let client = try model.client(), count = reset ? max(30, sources.count) : 30
            let firstOffset = reset ? 0 : sources.count
            var incoming: [JSONValue] = [], result: JSONValue = .null
            for offset in stride(from: 0, to: count, by: 200) {
                let page = ["limit": "\(min(200, count - offset))", "offset": "\(firstOffset + offset)"]
                result = try await client.request("v1/recording-groups/\(group["id"].text)/sources",
                    query: groupQuery.merging(page) { _, new in new })
                guard !Task.isCancelled, requestID == token else { return }
                incoming += result["items"].array
                if firstOffset + incoming.count >= result["total"].integer || result["items"].array.isEmpty { break }
            }
            var known = Set(reset ? [] : sources.map { $0["id"].text })
            sources = (reset ? [] : sources) + incoming.filter { known.insert($0["id"].text).inserted }
            total = result["total"].integer
            chapters = result["chapters"].array
            recording = result["recording"]
        } catch { if !Task.isCancelled, requestID == token { self.error = L10n.error(error) } }
    }
}

private struct RecordingTopicView: View {
    let chapter: JSONValue
    let onCorrect: (() -> Void)?
    @State private var selected = 0
    @State private var playback = RecordingPlayback()
    @State private var resumePlayback = false
    private var parts: [JSONValue] { chapter["parts"].array }
    private var index: Int { min(selected, max(0, parts.count - 1)) }

    private func select(_ value: Int) {
        resumePlayback = playback.playing
        selected = value
        playback.setSkipIntervals([])
    }

    var body: some View {
        List {
            if !parts.isEmpty {
                if parts.count > 1 {
                    HStack {
                        Button(L10n.text("Previous")) { select(index - 1) }.disabled(index == 0)
                        Spacer()
                        Text("\(index + 1) / \(parts.count)").font(.caption.monospacedDigit())
                        Spacer()
                        Button(L10n.text("Next")) { select(index + 1) }.disabled(index == parts.count - 1)
                    }.buttonStyle(.borderless)
                }
                RecordingChapterPassage(chapterID: chapter["id"].text, part: parts[index],
                    onCorrect: onCorrect, playback: playback, resumePlayback: resumePlayback)
                    .id(parts[index]["source_id"].text + String(parts[index]["start_offset"].integer))
            }
        }.omiScreen().navigationTitle(chapter["title"].text)
            .onDisappear { playback.close() }
    }
}

private struct RecordingChapterPassage: View {
    let chapterID: String
    let part: JSONValue
    let onCorrect: (() -> Void)?
    let playback: RecordingPlayback
    let resumePlayback: Bool
    @Environment(AppModel.self) private var model
    @State private var source: JSONValue = .null
    @State private var selected: SourceSelection?
    @State private var error: String?
    @State private var refresh = UUID()
    @State private var loading = true
    @State private var speakerFilters = RecordingSpeakerFilters()
    private var identity: String {
        model.archiveIdentity + model.archiveRevision + part["source_id"].text
        + part["transcript_version"].text + String(part["start_offset"].integer) + refresh.uuidString
    }
    private var section: JSONValue? {
        guard source["transcript_version"] == part["transcript_version"] else { return nil }
        return source["sections"].array.first {
            let id = $0["chapter_id"].text.isEmpty ? source["id"].text + ":" + String($0["start_offset"].integer) : $0["chapter_id"].text
            return id == chapterID && $0["start_offset"] == part["start_offset"] && $0["end_offset"] == part["end_offset"]
        }
    }
    private var startAt: TimeInterval? {
        guard let section, case .number(let seconds) = section["start_seconds"] else { return nil }
        return seconds
    }

    var body: some View {
        let canPlay = section != nil && source["audio_available"] != .bool(false) && source["audio_availability"].text != "missing"
        let speakerReading = RecordingSpeakerReading(turns: source["transcript_turns"].array,
            scope: part["source_id"].text + ":" + part["transcript_version"].text, filters: speakerFilters, canPlay: canPlay)
        VStack(alignment: .leading, spacing: 12) {
            if loading { ProgressView(L10n.text("Loading recordings…")) }
            else if let section {
                if canPlay {
                    RecordingAudioPlayer(playback: playback, retry: { refresh = UUID() })
                }
                TopicReadingView {
                    RecordingSummaryText(text: section["summary"].text,
                        base: "v1/transcripts/\(source["id"].text)", revision: source["summary_revision"].text,
                        startOffset: section["start_offset"].integer, endOffset: section["end_offset"].integer)
                } transcript: {
                    SourceTranscriptView(source: source, editing: false,
                        startOffset: section["start_offset"].integer, endOffset: section["end_offset"].integer,
                        speakerReading: speakerReading, previewPlayback: canPlay ? playback : nil)
                }
                Button { selected = SourceSelection(source: source) } label: {
                    Label(L10n.text("Full recording & tools"), systemImage: "waveform")
                }.buttonStyle(.borderless)
            } else if error == nil {
                Text(L10n.text("Recorded evidence changed or expired; reload and review it"))
                    .font(.caption).foregroundStyle(.secondary)
            }
            ErrorNote(message: error)
            if !loading && (error != nil || section == nil) {
                Button(L10n.text("Retry recordings")) { refresh = UUID(); onCorrect?() }
            }
        }
        .sheet(item: $selected) { selection in
            SourceDetail(source: selection.source, onCorrect: { refresh = UUID(); onCorrect?() }, startAt: startAt)
        }
        .onChange(of: speakerReading.intervals, initial: true) { _, intervals in playback.setSkipIntervals(intervals) }
        .onChange(of: model.speakerRevision) { _, _ in
            Task { @MainActor in
                let requested = identity, revision = model.speakerRevision
                let id = part["source_id"].text
                if let result = try? await model.client().request("v1/transcripts/\(id)"),
                   requested == identity, revision == model.speakerRevision,
                   result["source_version"] == source["source_version"] {
                    source = result
                }
            }
        }
        .task(id: identity) {
            let requested = identity
            loading = true; source = .null; error = nil
            defer { if requested == identity { loading = false } }
            do {
                let result = try await model.client().request("v1/transcripts/\(part["source_id"].text)")
                guard !Task.isCancelled, requested == identity else { return }
                source = result
                if section != nil && result["audio_available"] != .bool(false)
                    && result["audio_availability"].text != "missing" {
                    let start = AppModel.date(result["started_at"].text)
                    let end = AppModel.date(result["ended_at"].text)
                    await playback.load(sourceID: part["source_id"].text,
                        durationHint: start.flatMap { start in end.map { $0.timeIntervalSince(start) } } ?? 0,
                        model: model)
                    guard !Task.isCancelled, requested == identity else { return }
                    if let startAt { playback.seek(to: startAt) }
                    if resumePlayback { playback.togglePlayback() }
                }
            } catch {
                guard !Task.isCancelled, requested == identity else { return }
                self.error = L10n.error(error)
            }
        }
    }
}

@MainActor private func sourcesWithHints(_ sources: [JSONValue], timeline: JSONValue) -> [JSONValue] {
    sources.map { source in
        guard case .object(var values) = source,
              let start = AppModel.date(source["started_at"].text),
              let end = AppModel.date(source["ended_at"].text) else { return source }
        @MainActor func overlaps(_ hint: JSONValue) -> Bool {
            guard let lower = AppModel.date(hint["context_start"].text),
                  let upper = AppModel.date(hint["context_end"].text) else { return false }
            return start < upper && end > lower
        }
        if timeline["markers"].array.contains(where: overlaps) { values["important"] = .bool(true) }
        if case .array(let meetings) = timeline["meetings"] {
            values["meeting_hint_ids"] = .array(meetings.filter { meeting in
                if case .array(let members) = meeting["source_ids"] {
                    return members.contains { $0.text == source["id"].text }
                }
                return overlaps(meeting)
            }.map { $0["id"] })
        }
        return .object(values)
    }
}

import SwiftUI
import OmiCore

struct MergedRecordingView: View {
    let group: JSONValue
    let day: String
    var archive = false
    var onCorrect: (() -> Void)?
    @Environment(AppModel.self) private var model
    @Environment(\.scenePhase) private var scenePhase
    @State private var expanded = false
    @State private var recording: JSONValue = .null
    @State private var error: String?
    @State private var refresh = UUID()
    @State private var requestID = UUID()

    private var recordingID: String { group["recording_id"].text }
    private var identity: String {
        recordingID + model.archiveIdentity + model.archiveRevision + refresh.uuidString
    }
    private func time(_ value: String) -> String {
        AppModel.date(value).map {
            DiaryCalendar(timeZone: TimeZone(identifier: model.serverTimeZoneIdentifier ?? "") ?? .current)
                .label($0, template: "HHmm")
        } ?? value
    }

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            NavigationLink(L10n.text("Conversation tags")) {
                ConversationTagsView(groupID: group["id"].text, day: day, onChanged: onCorrect)
            }
            ErrorNote(message: error)
            if recording == .null {
                if error == nil { ProgressView(L10n.text("Loading recordings…")) }
                else { Button(L10n.text("Try again")) { refresh = UUID() } }
            } else if expanded {
                MergedRecordingContentView(recording: recording,
                    resourceBase: "v1/recordings/\(recordingID)",
                    onRetry: { refresh = UUID() })
            }
        } label: {
            VStack(alignment: .leading, spacing: 5) {
                Text(group["title"].text).font(.body.weight(.medium)).foregroundStyle(.primary)
                Text("\(time(group["started_at"].text))–\(time(group["ended_at"].text)) · "
                     + (group["topic_count"].integer > 0
                        ? L10n.text("\(group["topic_count"].integer) topics") : L10n.text("Recording")))
                    .font(.caption).foregroundStyle(.secondary)
            }.padding(.vertical, 5)
        }
        .task(id: "\(identity).\(expanded).\(scenePhase).\(model.speakerRevision)") {
            guard expanded, scenePhase == .active else { return }
            await load()
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(15)) } catch { return }
                await load()
            }
        }
        .onChange(of: identity) { _, _ in recording = .null }
        .onDisappear { requestID = UUID() }
    }

    private func load() async {
        let requested = identity, token = UUID()
        requestID = token
        do {
            let result = try await model.client().request("v1/recordings/\(recordingID)", query: archive ? ["archive": "true"] : [:])
            guard !Task.isCancelled, requested == identity, requestID == token else { return }
            recording = result; error = nil
        } catch {
            guard !Task.isCancelled, requested == identity, requestID == token else { return }
            self.error = L10n.error(error)
        }
    }
}

/// Shared by finished file uploads and nearby live Omi chunks.
struct MergedRecordingContentView: View {
    let recording: JSONValue
    let resourceBase: String
    var audioQuery: [String: String] = [:]
    var onRetry: () -> Void
    @Environment(AppModel.self) private var model
    @State private var playback = RecordingPlayback()
    @State private var speakerFilters = RecordingSpeakerFilters()
    @State private var selectedTopic: Int?
    @State private var refresh = UUID()
    @State private var selectionBusy = false
    @State private var selectionError: String?
    @State private var selectionOperation: Task<Void, Never>?
    @State private var showingTranscript = false
    @State private var originalsOpen = false

    private var topics: [RecordingTopics.Topic] {
        RecordingTopics.group(recording["sections"].array.map(\.recordingTopicSection))
    }
    private var transcriptSelection: RecordingTranscriptSelection? {
        guard let data = try? JSONEncoder().encode(recording["transcript_selection"]) else { return nil }
        return try? JSONDecoder().decode(RecordingTranscriptSelection.self, from: data)
    }
    private var selectedTranscript: String? {
        guard transcriptSelection?.state == .selected else { return nil }
        return transcriptSelection?.transcript?.text
    }
    private var speakerUtterances: [RecordingSpeakerUtterance]? {
        guard let text = selectedTranscript,
              let evidence = transcriptSelection?.transcript?.speakerEvidence else { return nil }
        return evidence.exactUtterances(for: text)
    }

    private var originalReading: RecordingSpeakerReading {
        speakerReading(recording["transcript_turns"].array, scope: "original:" + recording["transcript_version"].text)
    }
    private var selectedScope: String { "selected:" + (transcriptSelection?.resultVersion ?? "") }
    private var selectedReading: RecordingSpeakerReading { speakerReading(selectedTurns, scope: selectedScope) }

    private func speakerReading(_ turns: [JSONValue], scope: String) -> RecordingSpeakerReading {
        RecordingSpeakerReading(turns: turns, scope: recording["id"].text + ":" + scope,
            filters: speakerFilters, canPlay: recording["audio_available"] == .bool(true),
            canSkip: recording["mixed_audio"] != .bool(true) && recording["audio_availability"].text != "partial")
    }

    private var audioPath: String { resourceBase + "/audio" }

    private var playbackIdentity: String {
        model.archiveIdentity + model.archiveRevision + audioPath
        + audioQuery.keys.sorted().map { "\($0)=\(audioQuery[$0] ?? "")" }.joined(separator: "&")
        + (recording["audio_version"].text.isEmpty ? recording["transcript_version"].text : recording["audio_version"].text)
        + String(recording["audio_available"] == .bool(true))
        + refresh.uuidString
    }
    private var durationHint: TimeInterval {
        if case .number(let seconds) = recording["duration_seconds"] { seconds } else { 0 }
    }
    private func time(_ value: String) -> String {
        AppModel.date(value).map {
            DiaryCalendar(timeZone: TimeZone(identifier: model.serverTimeZoneIdentifier ?? "") ?? .current)
                .label($0, template: "HHmmss")
        } ?? value
    }

    private var seek: ((Double) -> Void)? {
        guard recording["audio_available"] == .bool(true) else { return nil }
        return { playback.seek(to: $0) }
    }

    private func chooseTranscript(_ resultVersion: String?) {
        guard let selection = transcriptSelection, !selectionBusy else { return }
        let address = model.archiveIdentity
        let recordingID = recording["id"].text
        let client: BackendClient
        do { client = try model.client().snapshot() }
        catch { selectionError = L10n.error(error); return }
        let request = RecordingTranscriptSelectionRequest(
            expectedVersion: selection.selectionVersion, resultVersion: resultVersion,
        )
        selectionBusy = true; selectionError = nil
        selectionOperation = Task {
            defer { selectionBusy = false; selectionOperation = nil }
            do {
                let body = try request.jsonObject()
                guard !Task.isCancelled, model.archiveIdentity == address else { return }
                _ = try await client.request(
                    "v1/recordings/\(recordingID)/transcript-selection",
                    method: "PUT", body: body,
                )
                guard !Task.isCancelled, model.archiveIdentity == address else { return }
                onRetry()
            } catch {
                guard !Task.isCancelled, model.archiveIdentity == address else { return }
                selectionError = L10n.error(error)
            }
        }
    }

    var body: some View {
        let topics = topics
        let topicIsOpen = topics.contains { $0.occurrences.contains { $0.id == selectedTopic } }
        VStack(alignment: .leading, spacing: 12) {
            if recording["audio_available"] == .bool(true) {
                RecordingAudioPlayer(playback: playback, retry: { refresh = UUID(); onRetry() })
                if recording["audio_availability"].text == "partial" {
                    Text(L10n.text("Recording audio is incomplete")).font(.caption).foregroundStyle(.secondary)
                }
            } else if recording["state"].text == "done" {
                Text(recording["audio_availability"].text == "transcript_only"
                     ? L10n.text("Imported transcript only; original audio is unavailable.")
                     : recording["audio_availability"].text == "missing"
                     ? L10n.text("The archive expects audio, but the file is missing.")
                     : L10n.text("Audio expired under retention; transcript remains available."))
                    .font(.caption).foregroundStyle(.secondary)
            }
            RecordingReadingPicker(showingTranscript: $showingTranscript)
            if !showingTranscript && !recording["recording_summary"].text.isEmpty {
                Text(L10n.text("Recording summary")).font(.headline).accessibilityAddTraits(.isHeader)
                RecordingSummaryText(text: recording["recording_summary"].text, base: resourceBase,
                    revision: recording["summary_revision"].text, query: audioQuery)
                if selectedTranscript != nil {
                    Text(L10n.text("Based on the original part transcripts.")).font(.caption).foregroundStyle(.secondary)
                }
            } else if !showingTranscript && topics.isEmpty && (selectedTranscript != nil || recording["text"] != .null) {
                Text(L10n.text("No summary in this version.")).font(.caption).foregroundStyle(.secondary)
            }
            if showingTranscript && topicIsOpen {
                Button(L10n.text("Full transcript")) { selectedTopic = nil }.buttonStyle(.borderless)
            }
            if !topics.isEmpty { topicList(topics) }
            if showingTranscript && !topicIsOpen {
                fullTranscript
            } else if selectedTranscript == nil && recording["text"] == .null {
                transcriptUnavailable
            }
            if recording["text"] != .null && recording["state"].text == "processing" {
                Text(L10n.text("Processing audio")).font(.caption).foregroundStyle(.secondary)
            }
            if !recording["interruptions"].array.isEmpty {
                DisclosureGroup(L10n.text("Playback joins available audio; gaps and overlaps are marked here.")) {
                    ForEach(Array(recording["interruptions"].array.enumerated()), id: \.offset) { _, boundary in
                        Text("\(time(boundary["previous_end"].text)) → \(time(boundary["next_start"].text))")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .task(id: playbackIdentity) {
            guard recording["audio_available"] == .bool(true) else { playback.close(); return }
            await playback.load(sourceID: recording["id"].text,
                durationHint: durationHint,
                model: model, audioPath: audioPath, audioQuery: audioQuery)
        }
        .onChange(of: selectedTranscript != nil && speakerFilters.scope == recording["id"].text + ":" + selectedScope
            ? selectedReading.intervals : originalReading.intervals, initial: true) { _, intervals in playback.setSkipIntervals(intervals) }
        .onDisappear { playback.close(); selectionOperation?.cancel() }
    }

    @ViewBuilder private var fullTranscript: some View {
        if let text = selectedTranscript {
                HStack {
                    Text(L10n.text("Using selected full-recording transcript"))
                        .font(.caption).foregroundStyle(.secondary)
                    Spacer(minLength: 8)
                    Button(L10n.text("Use original part transcripts")) {
                        chooseTranscript(nil)
                    }.disabled(selectionBusy)
                }
                if selectionBusy { ProgressView() }
                if let selectionError { ErrorNote(message: selectionError) }
                Text(L10n.text("Full transcript")).font(.headline).accessibilityAddTraits(.isHeader)
                RecordingTranscriptTurns(text: text, turns: selectedTurns, onSeek: seek, speakerReading: selectedReading,
                    previewPlayback: seek == nil ? nil : playback)
                if case .string(let original) = recording["text"] {
                    DisclosureGroup(L10n.text("Original part transcripts"), isExpanded: $originalsOpen) {
                        if originalsOpen {
                            RecordingTranscriptTurns(text: original, turns: recording["transcript_turns"].array,
                                onSeek: seek, speakerReading: originalReading, previewPlayback: seek == nil ? nil : playback)
                        }
                    }
                }
            } else {
                if transcriptSelection?.state == .stale {
                    Text(L10n.text("The selected transcript is out of date. Showing the original part transcripts."))
                        .font(.caption).foregroundStyle(.secondary)
                }
                if recording["recording_transcription"]["state"].text == "ready",
                   !recording["recording_transcription"]["version"].text.isEmpty {
                    HStack {
                        Text(L10n.text("A full-recording transcript is ready"))
                            .font(.caption).foregroundStyle(.secondary)
                        Spacer(minLength: 8)
                        Button(L10n.text("Use full-recording transcript")) {
                            chooseTranscript(recording["recording_transcription"]["version"].text)
                        }.disabled(selectionBusy)
                    }
                }
                if selectionBusy { ProgressView() }
                if let selectionError { ErrorNote(message: selectionError) }
                if case .string(let text) = recording["text"] {
                    Text(L10n.text("Full transcript")).font(.headline).accessibilityAddTraits(.isHeader)
                    if recording["has_untimed_speech"] == .bool(true) {
                        Text(L10n.text("Some passages have no timestamps. Their place in the conversation is approximate."))
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    RecordingTranscriptTurns(text: text, turns: recording["transcript_turns"].array,
                        onSeek: seek, speakerReading: originalReading, previewPlayback: seek == nil ? nil : playback)
                } else {
                    transcriptUnavailable
                }
            }
    }

    private var transcriptUnavailable: some View {
        Text(recording["state"].text == "expired"
             ? L10n.text("Transcript expired under your retention policy.") : L10n.text("Processing audio"))
            .font(.caption).foregroundStyle(.secondary)
    }

    private func topicList(_ topics: [RecordingTopics.Topic]) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(selectedTranscript == nil ? L10n.text("Topics") : L10n.text("Chapters in the original transcript"))
                .font(.headline).accessibilityAddTraits(.isHeader)
            RecordingTopicList(topics: topics, selectedOffset: $selectedTopic,
                play: seek == nil ? nil : { playback.playFrom($0) }) { occurrence in
                if showingTranscript {
                    topicTranscript(occurrence)
                } else {
                    RecordingSummaryText(text: occurrence.summary, base: resourceBase,
                        revision: recording["summary_revision"].text, query: audioQuery,
                        startOffset: occurrence.startOffset, endOffset: occurrence.endOffset)
                }
            }
        }
    }

    @ViewBuilder private func topicTranscript(_ occurrence: RecordingTopics.Occurrence) -> some View {
        let text = recording["text"].text
        let turns = recording["transcript_turns"].array
        let scalars = text.unicodeScalars
        let start = occurrence.startOffset, end = occurrence.endOffset
        if start >= 0, end > start, end <= scalars.count {
            RecordingTranscriptTurns(text: String(String.UnicodeScalarView(scalars.dropFirst(start).prefix(end - start))),
                turns: RecordingTranscriptTurns.passageTurns(text: text, turns: turns, start: start, end: end),
                onSeek: seek, speakerReading: originalReading, allTurns: turns, previewPlayback: seek == nil ? nil : playback)
        }
    }

    private var selectedTurns: [JSONValue] {
        (speakerUtterances ?? []).map { turn in
            let edit: JSONValue = turn.speakerEdit.map {
                .object(["kind": .string($0.kind), "scope_id": .string($0.scopeID),
                         "id": .string($0.id), "version": .string($0.version)])
            } ?? .null
            return .object(["text": .string(turn.text), "attribution": .string(turn.attribution),
                     "speaker_name": turn.speakerName.map(JSONValue.string) ?? .null,
                     "speaker_name_is_custom": .bool(turn.speakerNameIsCustom == true),
                     "speaker_label": turn.speakerLabel.map(JSONValue.string) ?? .null,
                     "speaker_id": turn.speakerID.map(JSONValue.string) ?? .null,
                     "speaker_edit": edit,
                     "start_offset": .number(Double(turn.startOffset)), "end_offset": .number(Double(turn.endOffset)),
                     "start": turn.start.map(JSONValue.number) ?? .null, "end": turn.end.map(JSONValue.number) ?? .null])
        }
    }
}

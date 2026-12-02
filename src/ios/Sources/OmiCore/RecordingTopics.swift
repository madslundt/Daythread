import Foundation

public enum RecordingTopics {
    public struct Section {
        public let title: String
        public let startOffset: Int
        public let endOffset: Int
        public let startSeconds: Double?
        public let startEstimated: Bool
        public let summary: String

        public init(title: String, startOffset: Int, endOffset: Int, startSeconds: Double? = nil,
                    startEstimated: Bool = false, summary: String = "") {
            self.title = title
            self.startOffset = startOffset
            self.endOffset = endOffset
            self.startSeconds = startSeconds
            self.startEstimated = startEstimated
            self.summary = summary
        }
    }

    public struct Occurrence: Identifiable {
        fileprivate let first: Section
        fileprivate var continuations: [Section] = []

        public var id: Int { startOffset }
        public var startOffset: Int { first.startOffset }
        public var endOffset: Int { continuations.last?.endOffset ?? first.endOffset }
        public var startSeconds: Double? { first.startSeconds }
        public var startEstimated: Bool { first.startEstimated }
        public var summary: String {
            var seen = Set<String>()
            return ([first] + continuations)
                .map { $0.summary.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty && seen.insert($0).inserted }
                .joined(separator: "\n\n")
        }
    }

    public struct Topic: Identifiable {
        public enum ID: Hashable {
            case title(String)
            case untitled(Int)
        }

        public let id: ID
        public let title: String
        public fileprivate(set) var occurrences: [Occurrence]
    }

    /// Group within a single recording. Only touching sections form one transcript passage.
    public static func group(_ sections: [Section]) -> [Topic] {
        var topics: [Topic] = []
        var positions: [Topic.ID: Int] = [:]
        var previous: (id: Topic.ID, endOffset: Int)?
        for (offset, section) in sections.enumerated() {
            let key = section.title.precomposedStringWithCompatibilityMapping
                .split(whereSeparator: \.isWhitespace).joined(separator: " ").lowercased()
            let id: Topic.ID = key.isEmpty ? .untitled(offset) : .title(key)
            if let index = positions[id] {
                if previous?.id == id && previous?.endOffset == section.startOffset {
                    let last = topics[index].occurrences.count - 1
                    topics[index].occurrences[last].continuations.append(section)
                } else {
                    topics[index].occurrences.append(Occurrence(first: section))
                }
            } else {
                positions[id] = topics.count
                topics.append(Topic(id: id, title: section.title, occurrences: [Occurrence(first: section)]))
            }
            previous = (id, section.endOffset)
        }
        return topics
    }
}

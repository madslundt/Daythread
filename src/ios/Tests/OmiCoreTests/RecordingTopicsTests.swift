import XCTest
@testable import OmiCore

final class RecordingTopicsTests: XCTestCase {
    func testRepeatedTitleHasOneRowWithContiguousAndReturningPassages() throws {
        let title = "Project Availability Timelines and File ID Process"
        let topics = RecordingTopics.group([
            .init(title: title, startOffset: 0, endOffset: 5, startSeconds: 0, startEstimated: true, summary: "First note"),
            .init(title: title, startOffset: 5, endOffset: 10, startSeconds: 3, summary: " First note "),
            .init(title: title, startOffset: 10, endOffset: 15, summary: "Second note"),
            .init(title: "Budget", startOffset: 15, endOffset: 20),
            .init(title: title, startOffset: 20, endOffset: 25, startSeconds: 9, summary: "Follow-up"),
        ])

        XCTAssertEqual(topics.map(\.title), [title, "Budget"])
        let occurrences = try XCTUnwrap(topics.first).occurrences
        XCTAssertEqual(occurrences.map(\.startOffset), [0, 20])
        XCTAssertEqual(occurrences.map(\.endOffset), [15, 25])
        XCTAssertEqual(occurrences.map(\.startSeconds), [0, 9])
        XCTAssertEqual(occurrences.map(\.startEstimated), [true, false])
        XCTAssertEqual(occurrences.map(\.summary), ["First note\n\nSecond note", "Follow-up"])
    }

    func testMatchingTitlesAcrossAGapKeepTheirOwnPassages() throws {
        let topics = RecordingTopics.group([
            .init(title: " Ｆile IDs ", startOffset: 0, endOffset: 5),
            .init(title: "file\tids", startOffset: 10, endOffset: 15),
            .init(title: "C++", startOffset: 15, endOffset: 20),
            .init(title: "C#", startOffset: 20, endOffset: 25),
            .init(title: "", startOffset: 25, endOffset: 30),
            .init(title: "", startOffset: 30, endOffset: 35),
        ])

        XCTAssertEqual(topics.map(\.title), [" Ｆile IDs ", "C++", "C#", "", ""])
        let occurrences = try XCTUnwrap(topics.first).occurrences
        XCTAssertEqual(occurrences.map(\.startOffset), [0, 10])
        XCTAssertEqual(occurrences.map(\.endOffset), [5, 15])
    }
}

import XCTest
import SwiftUI
import Network
import OmiCore
@testable import Daythread

@MainActor
final class DayRefreshTests: XCTestCase {
    func testCalendarPrioritizesSummaryMarkers() throws {
        let diary = DiaryCalendar(timeZone: try XCTUnwrap(TimeZone(identifier: "Europe/Copenhagen")))
        let month = "2024-02"
        let response: JSONValue = .object(["month": .string(month), "days": .array([
            .object(["day": .string("2024-02-01"), "has_recordings": .bool(true), "has_summary": .bool(false)]),
            .object(["day": .string("2024-02-02"), "has_summary": .bool(true)]),
            .object(["day": .string("2024-02-03"), "has_recordings": .bool(false), "has_summary": .bool(false)]),
            .object(["day": .string("2024-02-29"), "has_recordings": .bool(true), "has_summary": .bool(true)]),
            .object(["day": .string("2024-02-30"), "has_recordings": .bool(true)]),
            .object(["day": .string("2024-03-01"), "has_recordings": .bool(true)]),
        ])])
        XCTAssertEqual(try CalendarDay.month(response, requestedMonth: month, diary: diary), [
            "2024-02-01": .recordings,
            "2024-02-02": .summary,
            "2024-02-29": .summary,
        ])
        XCTAssertThrowsError(try CalendarDay.month(response, requestedMonth: "2024-03", diary: diary))
    }

    func testAudioResponseValidationReadsOnlyAnErrorBody() throws {
        let url = URL(string: "http://127.0.0.1:9")!
        let client = try BackendClient(address: url.absoluteString)
        let success = try XCTUnwrap(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
        var reads = 0
        func errorBody() -> Data { reads += 1; return Data() }
        try client.validateResponse(success, data: errorBody())
        XCTAssertEqual(reads, 0)
        let failure = try XCTUnwrap(HTTPURLResponse(url: url, statusCode: 404, httpVersion: nil, headerFields: nil))
        XCTAssertThrowsError(try client.validateResponse(failure, data: errorBody()))
        XCTAssertEqual(reads, 1)
    }
    func testDownloadedAudioIsRemovedAfterTheLastOwnerReleasesIt() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data([1]).write(to: url)
        var download: DownloadedAudio? = DownloadedAudio(url: url)
        var playback = download
        download = nil
        XCTAssertEqual(playback?.url, url)
        XCTAssertTrue(FileManager.default.fileExists(atPath: url.path))
        playback = nil
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path))
    }

    func testEmptyActionPointsDoNotInsertRowsDuringBackgroundRefresh() async throws {
        let defaults = UserDefaults.standard
        let keys = ["backendURL", "backendEndpoints.v1", "selectedProfileID", "capturePaused"]
        let saved = keys.map { defaults.object(forKey: $0) }
        let server = try DayRefreshServer()
        server.start()
        try await waitUntil { server.port != nil }
        defaults.set("http://127.0.0.1:\(try XCTUnwrap(server.port))", forKey: "backendURL")
        defaults.removeObject(forKey: "backendEndpoints.v1")
        defaults.set("default", forKey: "selectedProfileID")
        defaults.set(true, forKey: "capturePaused")
        defer {
            server.stop()
            for (key, value) in zip(keys, saved) {
                if let value { defaults.set(value, forKey: key) }
                else { defaults.removeObject(forKey: key) }
            }
        }

        let model = AppModel()
        let controller = UIHostingController(rootView: List {
            DayAtGlanceSections(day: "2026-11-02", compact: true)
        }.environment(model).environment(\.scenePhase, .active))
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 402, height: 874))
        window.rootViewController = controller
        window.isHidden = false
        defer { window.isHidden = true; window.rootViewController = nil }
        controller.view.layoutIfNeeded()

        try await waitUntil { server.inboxRequests >= 2 }
        controller.view.layoutIfNeeded()
        let list = try XCTUnwrap(findCollection(in: controller.view))
        let loadingRows = rowCount(list)
        try await Task.sleep(for: .seconds(1))
        controller.view.layoutIfNeeded()
        list.layoutIfNeeded()
        let initialRows = rowCount(list)
        let initialHeight = list.contentSize.height
        let initialRequests = server.inboxRequests
        XCTAssertGreaterThan(initialRows, 0)
        XCTAssertEqual(loadingRows, initialRows + 1, "The initial load should still show its loading row")

        // Exercise the real 15-second polling task with identical empty responses.
        try await waitUntil(timeout: 20) { server.inboxRequests >= initialRequests + 2 }
        try await Task.sleep(for: .milliseconds(200))
        controller.view.layoutIfNeeded()
        list.layoutIfNeeded()
        XCTAssertEqual(rowCount(list), initialRows, "Polling an already loaded empty day must not insert a loading row")
        XCTAssertEqual(list.contentSize.height, initialHeight, accuracy: 1, "Background refresh must not shift the day list")
    }

    private func rowCount(_ list: UICollectionView) -> Int {
        (0..<list.numberOfSections).reduce(0) { $0 + list.numberOfItems(inSection: $1) }
    }

    private func findCollection(in view: UIView) -> UICollectionView? {
        if let list = view as? UICollectionView { return list }
        return view.subviews.lazy.compactMap { self.findCollection(in: $0) }.first
    }

    private func waitUntil(timeout: TimeInterval = 5, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition(), Date() < deadline { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertTrue(condition(), "Timed out waiting for day refresh")
        if !condition() { throw TestFailure.timedOut }
    }

    private enum TestFailure: Error { case timedOut }
}

private final class DayRefreshServer {
    private let listener: NWListener
    private let queue = DispatchQueue(label: "day-refresh-test")
    private let lock = NSLock()
    private var requests = 0
    var inboxRequests: Int { lock.withLock { requests } }
    var port: UInt16? { listener.port.flatMap { $0.rawValue == 0 ? nil : $0.rawValue } }
    init() throws { listener = try NWListener(using: .tcp, on: .any) }
    func start() {
        listener.newConnectionHandler = { [weak self] connection in
            guard let self else { return }
            connection.start(queue: self.queue)
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, _, _ in
                let request = String(data: data ?? Data(), encoding: .utf8) ?? ""
                let inbox = request.hasPrefix("GET /v1/inbox?")
                if inbox { self.lock.withLock { self.requests += 1 } }
                let body = inbox
                    ? #"{"items":[],"total":0,"pending":0,"coverage":{"jobs":{},"unscanned_sources":0},"recent_jobs":[]}"#
                    : #"{"items":[],"total":0}"#
                let response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n" + body
                self.queue.asyncAfter(deadline: .now() + 0.7) {
                    connection.send(content: Data(response.utf8), completion: .contentProcessed { _ in connection.cancel() })
                }
            }
        }
        listener.start(queue: queue)
    }
    func stop() { listener.cancel() }
}

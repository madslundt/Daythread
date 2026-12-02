import SwiftUI
import OmiCore

/// The date control for Today. Expanding it keeps date selection in context with the day view.
struct DayCalendarPicker: View {
    @Environment(AppModel.self) private var model
    @Environment(\.scenePhase) private var scenePhase
    @Binding var selectedDate: Date?
    @State private var expanded = false
    @State private var month = Date()
    @State private var days: [String: CalendarDay] = [:]
    @State private var loadedScope: [String]?
    @State private var loading = false
    @State private var error: String?
    @State private var requestID = UUID()
    @State private var retry = UUID()

    private var diary: DiaryCalendar { DiaryCalendar(timeZone: TimeZone(identifier: model.serverTimeZoneIdentifier ?? "") ?? .current) }
    private var visibleDate: Date { selectedDate ?? model.now }
    private var monthKey: String { diary.monthKey(month) }
    private var scope: [String] { [model.archiveIdentity, model.archiveRevision, diary.calendar.timeZone.identifier, monthKey] }
    private var currentDays: [String: CalendarDay] { loadedScope == scope ? days : [:] }

    @Environment(\.locale) private var interfaceLocale
    var body: some View {
        let _ = interfaceLocale
        VStack(spacing: 10) {
            Button {
                withAnimation(.easeInOut(duration: 0.2)) {
                    if !expanded { month = diary.monthStart(visibleDate) }
                    expanded.toggle()
                }
            } label: {
                HStack(spacing: 10) {
                    Image(systemName: "calendar").foregroundStyle(Theme.accent)
                    Text(diary.label(visibleDate, template: "EEEE d MMMM")).font(.subheadline.weight(.medium))
                    Spacer()
                    Image(systemName: expanded ? "chevron.up" : "chevron.down").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("day.datePicker")
            .accessibilityHint(L10n.text("Tap to choose a date"))
            .accessibilityValue(expanded ? L10n.text("Expanded") : L10n.text("Collapsed"))

            if expanded {
                MonthCalendar(diary: diary, month: $month, day: visibleDate, today: model.now, days: currentDays) { date in
                    selectedDate = diary.dayKey(date) == diary.dayKey(model.now) ? nil : date
                    withAnimation(.easeInOut(duration: 0.2)) { expanded = false }
                }
                HStack(alignment: .top, spacing: 8) {
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 12) { legend }
                        VStack(alignment: .leading, spacing: 6) { legend }
                    }
                    Spacer()
                    if selectedDate != nil {
                        Button(L10n.text("Today")) { selectedDate = nil; month = diary.monthStart(model.now) }
                            .font(.caption.weight(.medium)).buttonStyle(.borderless).accessibilityIdentifier("day.goToToday")
                    }
                }
                ErrorNote(message: error)
                if error != nil {
                    Button(L10n.text("Retry calendar")) { retry = UUID() }.font(.caption).buttonStyle(.borderless)
                } else if loading && loadedScope != scope {
                    ProgressView(L10n.text("Checking archive…")).font(.caption)
                } else if loadedScope == scope && currentDays.isEmpty {
                    Text(L10n.text("No recordings or recaps this month.")).font(.caption).foregroundStyle(.secondary)
                }
                Text(L10n.text("Dates in \(diary.calendar.timeZone.identifier)")).font(.caption2).foregroundStyle(.tertiary)
            }
        }
        .task(id: expanded && scenePhase == .active ? scope + [retry.uuidString] : []) {
            guard expanded, scenePhase == .active else { return }
            while !Task.isCancelled {
                await loadCalendar()
                do { try await Task.sleep(for: .seconds(30)) } catch { return }
            }
        }
        .onChange(of: selectedDate) { _, value in
            guard let value else { return }
            month = diary.monthStart(value)
        }
        .onChange(of: model.serverTimeZoneIdentifier) { _, _ in
            month = diary.monthStart(visibleDate)
        }
    }

    @ViewBuilder private var legend: some View {
        Label { Text(CalendarDay.recordings.title) } icon: { CalendarDay.recordings.dot }
            .font(.caption).foregroundStyle(.secondary)
        Label { Text(CalendarDay.summary.title) } icon: { CalendarDay.summary.dot }
            .font(.caption).foregroundStyle(.secondary)
    }

    private func loadCalendar() async {
        let requestedScope = scope
        let requestedMonth = monthKey
        let token = UUID()
        requestID = token
        loading = true
        error = nil
        defer { if requestID == token { loading = false } }
        do {
            let response = try await model.client().request("v1/calendar", query: ["month": requestedMonth, "archive": "true"])
            guard !Task.isCancelled, requestID == token, scope == requestedScope else { return }
            days = try CalendarDay.month(response, requestedMonth: requestedMonth, diary: diary)
            loadedScope = requestedScope
        } catch {
            if !Task.isCancelled, requestID == token, scope == requestedScope { self.error = L10n.error(error) }
        }
    }
}

enum CalendarDay: Equatable {
    case recordings, summary

    var title: String {
        self == .summary ? L10n.text("Saved summary") : L10n.text("Recordings")
    }

    var accessibilitySuffix: String {
        self == .summary ? L10n.text(", saved summary") : L10n.text(", recordings available")
    }

    var dot: some View {
        Circle().fill(self == .summary ? Theme.accent : Theme.sage)
            .frame(width: 6, height: 6).accessibilityHidden(true)
    }

    static func month(_ response: JSONValue, requestedMonth: String, diary: DiaryCalendar) throws -> [String: Self] {
        guard response["month"].text == requestedMonth, case .array(let values) = response["days"] else {
            throw BackendFailure(message: L10n.text("The calendar response was invalid."))
        }
        return values.reduce(into: [:]) { days, value in
            let day = value["day"].text
            guard day.hasPrefix(requestedMonth + "-"), diary.date(for: day) != nil else { return }
            if value["has_summary"] == .bool(true) { days[day] = .summary }
            else if value["has_recordings"] == .bool(true), days[day] != .summary { days[day] = .recordings }
        }
    }
}

private struct MonthCalendar: View {
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    let diary: DiaryCalendar
    @Binding var month: Date
    let day: Date
    let today: Date
    let days: [String: CalendarDay]
    let select: (Date) -> Void
    private let columns = Array(repeating: GridItem(.flexible(), spacing: 2), count: 7)
    private var todayKey: String { diary.dayKey(today) }

    @Environment(\.locale) private var interfaceLocale
    var body: some View {
        let _ = interfaceLocale
        VStack(spacing: 12) {
            HStack {
                Button { month = diary.month(month, offset: -1) } label: { Image(systemName: "chevron.left").frame(minWidth: 44, minHeight: 44) }
                    .accessibilityLabel(L10n.text("Previous month"))
                Spacer(minLength: 0)
                Text(diary.label(month, template: "MMMM yyyy")).font(.subheadline.weight(.medium))
                Spacer(minLength: 0)
                Button { month = diary.month(month, offset: 1) } label: { Image(systemName: "chevron.right").frame(minWidth: 44, minHeight: 44) }
                    .disabled(diary.monthKey(month) >= diary.monthKey(today)).accessibilityLabel(L10n.text("Next month"))
            }.buttonStyle(.borderless)
            if dynamicTypeSize >= .xxLarge {
                ForEach(diary.cells(in: month).compactMap { $0 }, id: \.self) { date in accessibleDay(date) }
            } else {
                LazyVGrid(columns: columns, spacing: 4) {
                    ForEach(Array(diary.weekdaySymbols.enumerated()), id: \.offset) { _, symbol in
                        Text(symbol).font(.caption.weight(.semibold)).foregroundStyle(.secondary).frame(maxWidth: .infinity).accessibilityHidden(true)
                    }
                    ForEach(Array(diary.cells(in: month).enumerated()), id: \.offset) { _, date in
                        if let date { cell(date) } else { Color.clear.frame(height: 44).accessibilityHidden(true) }
                    }
                }
            }
        }.padding(.vertical, 4)
    }

    private func cell(_ date: Date) -> some View {
        let key = diary.dayKey(date)
        let selected = key == diary.dayKey(day)
        let future = key > todayKey
        return Button { select(date) } label: {
            VStack(spacing: 4) {
                Text("\(diary.calendar.component(.day, from: date))").font(.body.monospacedDigit())
                    .fontWeight(selected || key == todayKey ? .bold : .regular)
                Color.clear.frame(width: 6, height: 6)
                    .overlay { if let entry = days[key] { entry.dot } }
                    .accessibilityHidden(true)
            }
            .frame(maxWidth: .infinity, minHeight: 44)
            .foregroundStyle(future ? Color.secondary.opacity(0.45) : Color.primary)
            .background(selected ? Theme.accent.opacity(0.14) : Color.clear, in: RoundedRectangle(cornerRadius: 10))
            .overlay { if key == todayKey || selected { RoundedRectangle(cornerRadius: 10).strokeBorder(Theme.accent, lineWidth: 1) } }
            .contentShape(Rectangle())
        }.buttonStyle(.plain).disabled(future)
            .accessibilityLabel(dayLabel(date, key: key))
            .accessibilityIdentifier("calendar.day.\(key)")
            .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private func accessibleDay(_ date: Date) -> some View {
        let key = diary.dayKey(date)
        return Button { select(date) } label: {
            VStack(alignment: .leading, spacing: 4) {
                Text(diary.label(date, template: "EEEE d MMMM"))
                if let entry = days[key] {
                    Label { Text(entry.title) } icon: { entry.dot }.font(.caption)
                }
            }.frame(maxWidth: .infinity, minHeight: 44, alignment: .leading).padding(8)
                .background(key == diary.dayKey(day) ? Theme.accent.opacity(0.12) : Color.clear, in: RoundedRectangle(cornerRadius: 10))
        }.buttonStyle(.plain).disabled(key > todayKey)
            .accessibilityLabel(dayLabel(date, key: key))
            .accessibilityIdentifier("calendar.day.\(key)")
            .accessibilityAddTraits(key == diary.dayKey(day) ? .isSelected : [])
    }

    private func dayLabel(_ date: Date, key: String) -> String {
        diary.label(date, template: "EEEE d MMMM yyyy")
            + (key == todayKey ? L10n.text(", today") : "")
            + (days[key]?.accessibilitySuffix ?? "")
    }
}

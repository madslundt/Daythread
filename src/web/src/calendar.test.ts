import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { MonthCalendar } from "./Calendar";
import { monthDays, monthLabel, shiftMonth } from "./calendarDates";

vi.mock("./useResource", () => ({
  useResource: () => ({
    data: {
      month: "2026-10",
      days: [
        { day: "2026-10-01", has_recordings: true, has_summary: false },
        { day: "2026-10-02", has_recordings: true, has_summary: true },
        { day: "2026-10-03", has_summary: true },
      ],
    },
    loading: false,
    refresh: () => {},
  }),
}));

describe("month calendar", () => {
  it("uses a single summary dot when a day also has recordings", () => {
    const html = renderToStaticMarkup(createElement(MonthCalendar, {
      day: "2026-10-02", today: "2026-10-04", onDay: () => {},
    }));
    const buttonFor = (day: string) => {
      const button = html.match(new RegExp(`<button[^>]+data-day="${day}"[^>]*>.*?</button>`))?.[0];
      expect(button).toBeDefined();
      return button!;
    };
    const recordings = buttonFor("2026-10-01");
    expect(recordings).toContain('class="recording-dot"');
    expect(recordings).toContain(", recordings available");
    expect(recordings).not.toContain('class="summary-dot"');
    for (const day of ["2026-10-02", "2026-10-03"]) {
      const summary = buttonFor(day);
      expect(summary).toContain('class="summary-dot"');
      expect(summary).toContain(", summary available");
      expect(summary).not.toContain('class="recording-dot"');
      expect(summary).not.toContain(", recordings available");
    }
    expect(buttonFor("2026-10-04")).not.toMatch(/(?:recording|summary)-dot/);
  });

  it("aligns the first day to a Monday-first week and pads complete weeks", () => {
    const days = monthDays("2026-10");
    expect(days.slice(0, 4)).toEqual([null, null, null, "2026-10-01"]);
    expect(days[33]).toBe("2026-10-31");
    expect(days[34]).toBeNull();
    expect(days.length).toBe(35);
    expect(monthDays("2026-02").length).toBe(35);
    expect(monthDays("2026-03").length).toBe(42);
  });
  it("includes leap days only in leap years", () => {
    expect(monthDays("2024-02").filter(Boolean)).toHaveLength(29);
    expect(monthDays("2026-02").filter(Boolean)).toHaveLength(28);
    expect(monthDays("2100-02").filter(Boolean)).toHaveLength(28);
    expect(monthDays("2000-02").filter(Boolean)).toHaveLength(29);
  });
  it("moves between months without overflowing from the selected day", () => {
    expect(shiftMonth("2026-12", 1)).toBe("2027-01");
    expect(shiftMonth("2026-01", -1)).toBe("2025-12");
    expect(shiftMonth("2024-01", 1)).toBe("2024-02");
    expect(shiftMonth("0001-02", -1)).toBe("0001-01");
  });
  it("keeps civil dates and headings consistent across DST months", () => {
    expect(monthDays("2026-03").filter(Boolean)).toHaveLength(31);
    expect(monthDays("2026-10").filter(Boolean)).toHaveLength(31);
    expect(monthLabel("2026-10")).toBe("October 2026");
  });
});

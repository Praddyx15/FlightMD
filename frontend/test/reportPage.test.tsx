import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { ReportView } from "@/components/report/ReportView";
import { setUnits } from "@/lib/units";
import { renderWithIntl } from "./intl";
import { finding, report, vtolResult } from "./fixtures";

// both need WebGL or a real layout, and neither is looked at here
vi.mock("@/components/report/PathPlotter", () => ({ default: () => null }));
vi.mock("@/components/report/ChartsSection", () => ({ ChartsSection: () => null }));

const sag = finding({ id: "sag", severity: "critical", title: "Cell voltage collapsed", technical_summary: "2.9 V per cell" });
const held = {
  schema_version: "1.8", overall_score: 59, score_label: "Warning", letter_grade: "E",
  findings: [finding({ id: "w", title: "GPS dropouts" }), sag],
  score_hold: {
    ceiling: 59, score_before: 91.34, finding_id: "sag", finding_kind: "battery.sag", severity: "critical" as const,
    reason: 'Held at 59 by the critical finding "Cell voltage collapsed".',
  },
};

beforeEach(() => {
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  Element.prototype.scrollIntoView = vi.fn();
});

describe("why the score is held", () => {
  // covers: HLR-WEB-004, HLR-RPT-033
  it("names the finding next to the score and opens it", async () => {
    renderWithIntl(<ReportView report={report(held)} />);
    const link = screen.getByRole("link", { name: "Cell voltage collapsed" });
    expect(link.closest("p")).toHaveTextContent("Score held at 59 by Cell voltage collapsed. The checks alone average 91.3.");
    expect(link).toHaveAttribute("href", "#finding-sag");

    // a filter that hides the finding must not leave the link dead
    fireEvent.click(screen.getByRole("button", { name: /^Warning/ }));
    expect(document.getElementById("finding-sag")).toBeNull();
    fireEvent.click(link);
    expect(document.getElementById("finding-sag")).toHaveClass("ring-2");
  });

  // covers: HLR-WEB-004
  it("gives the report's own reason when the finding is not in it", () => {
    renderWithIntl(<ReportView report={report({ ...held, findings: [] })} />);
    expect(screen.getByText(held.score_hold.reason)).toBeInTheDocument();
  });

  // covers: HLR-WEB-004, HLR-WEB-029
  it.each([["1.8", { score_hold: null, schema_version: "1.8" }], ["1.7", {}]])(
    "says nothing on a %s report whose score is not held", (_, over) => {
      renderWithIntl(<ReportView report={report({ findings: [sag], ...over })} />);
      expect(screen.getByRole("heading", { level: 1, name: "flight.tlog" })).toBeInTheDocument();
      expect(screen.queryByText(/held/i)).toBeNull();
      expect(screen.queryByRole("heading", { name: /VTOL/ })).toBeNull();
    });
});

describe("VTOL results", () => {
  const show = (over = {}) => {
    renderWithIntl(<ReportView report={report({ schema_version: "1.8", analyser_results: [vtolResult(over)] })} />);
    return within(screen.getByRole("region", { name: /^VTOL flight/ }));
  };
  const rows = (table: HTMLElement) =>
    within(table).getAllByRole("row").slice(1).map((r) => Array.from(r.children).map((c) => c.textContent));

  // covers: HLR-WEB-029
  it("shows the transitions, the lift motors, the battery in hover and what is missing", () => {
    const vtol = show();
    expect(vtol.getByRole("heading", { level: 2 })).toHaveTextContent("VTOL flight · standard VTOL");
    expect(rows(vtol.getByRole("table", { name: "Transitions" }))).toEqual([
      ["To forward 1:05", "Completed", "8.4 s", "3.2 m", "17.9 m/s"],
      ["To hover 4:10", "Completed", "6.2 s", "—", "—"],
      ["To forward 5:00", "Failed", "10 s", "12 m", "9 m/s"],
    ]);
    expect(rows(vtol.getByRole("table", { name: "Lift motors in hover" }))).toEqual([
      ["5", "54 %", "71 %", "29 %", "0 s"],
      ["6", "62 %", "100 %", "0 %", "2.5 s"],
    ]);
    expect(vtol.getByText("Hover current").nextSibling).toHaveTextContent("41.3 A");
    expect(vtol.getByText("Hover sag per cell").nextSibling).toHaveTextContent("0.12 V");
    expect(vtol.getByText("Height lost in transitions: no height estimate in this log.")).toBeInTheDocument();
  });

  // covers: HLR-WEB-029, HLR-WEB-021
  it("uses the chosen units", () => {
    setUnits("aviation");
    const first = rows(show().getByRole("table", { name: "Transitions" }))[0];
    setUnits("metric");
    expect(first.slice(3)).toEqual(["10.5 ft", "34.8 kt"]);
  });

  // covers: HLR-WEB-029
  it("leaves out what the log does not have", () => {
    const vtol = show({ kind: null, transitions: [], motors: [], hover_current_a: null, hover_sag_per_cell_v: null, not_available: [] });
    expect(vtol.getByText("Hover").nextSibling).toHaveTextContent("92 s");
    expect(vtol.queryByRole("table")).toBeNull();
    expect(vtol.queryByText("Hover current")).toBeNull();
    expect(vtol.queryByText("What this log can't tell")).toBeNull();
  });
});

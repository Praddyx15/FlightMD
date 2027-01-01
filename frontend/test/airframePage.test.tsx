import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import AirframeTrendsPage from "@/app/airframe/[label]/page";
import { renderWithIntl } from "./intl";

vi.mock("next/navigation", () => ({ useParams: () => ({ label: "Quad%201" }), useRouter: () => ({ push: vi.fn() }) }));

// recharts needs a real layout; the points it is given are what matters here
vi.mock("@/components/charts/TrendLineChart", () => ({
  TrendLineChart: ({ title, points, mark }: {
    title: string; points: { x: number; label: string }[]; mark?: { x: number; label: string };
  }) => (
    <div data-testid={title} data-mark={mark && `${mark.label} at ${mark.x + 1}`}>
      {points.map((p) => `${p.x + 1}:${p.label}`).join(" ")}
    </div>
  ),
}));

const flight = (id: string, schema?: string | null) => ({
  report_id: id, ...(schema === undefined ? {} : { schema_version: schema }), file_name: `${id}.ulg`, created_at: 1_760_000_000, overall_score: 80, letter_grade: "B",
  module_scores: { gps: 90 }, key_metrics: {},
});
const config = {
  airframe_label: "Quad 1", checklist_items: [], maintenance_log: [], maintenance_interval_hours: null, alert_rules: [],
  webhook_url: null, total_flight_hours: 1, hours_since_maintenance: 1, maintenance_due: false, flight_count: 3,
};
const trends = (ids: string[], total: number, more?: boolean) => ({
  airframe_label: "Quad 1", flight_count: total, flights: ids.map((id) => flight(id)), ...(more === undefined ? {} : { has_more: more }),
});

const urls: string[] = [];
function serve(answer: (query: URLSearchParams) => Response, changes: (query: URLSearchParams) => Response = () => Response.json([])) {
  vi.stubGlobal("fetch", async (input: string) => {
    const url = new URL(input);
    if (url.pathname.endsWith("/config")) return Response.json(config);
    if (url.pathname.endsWith("/changes")) return changes(url.searchParams);
    urls.push(url.pathname + url.search);
    return answer(url.searchParams);
  });
}

beforeEach(() => {
  urls.length = 0;
});

describe("airframe page history", () => {
  // covers: HLR-WEB-016, LLR-WEB-005
  it("loads the newest flights first and older ones on request", async () => {
    serve((q) => Response.json(q.get("before") ? trends(["a"], 3, false) : trends(["b", "c"], 3, true)));
    renderWithIntl(<AirframeTrendsPage />);

    expect((await screen.findByTestId("Overall score")).textContent).toBe("2:b.ulg 3:c.ulg");
    expect(screen.getByText("Showing the newest 2 of 3 flights.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load older flights" }));
    expect(await screen.findByText("a.ulg")).toBeInTheDocument();
    expect(screen.getByTestId("Overall score").textContent).toBe("1:a.ulg 2:b.ulg 3:c.ulg");
    expect(screen.queryByRole("button", { name: "Load older flights" })).toBeNull();
    expect(urls).toEqual(["/trends/Quad%201?limit=100", "/trends/Quad%201?limit=100&before=b"]);
  });

  // covers: HLR-WEB-016
  it("keeps what is shown when older flights cannot be loaded", async () => {
    serve((q) => (q.get("before") ? Response.json({ detail: "Try later." }, { status: 500 }) : Response.json(trends(["b"], 2, true))));
    renderWithIntl(<AirframeTrendsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Load older flights" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try later.");
    expect(screen.getByTestId("Overall score").textContent).toBe("2:b.ulg");
  });

  // covers: HLR-WEB-016
  it("shows everything an API without paging sends", async () => {
    serve(() => Response.json(trends(["a", "b"], 2)));
    renderWithIntl(<AirframeTrendsPage />);
    expect((await screen.findByTestId("Overall score")).textContent).toBe("1:a.ulg 2:b.ulg");
    expect(screen.queryByRole("button", { name: "Load older flights" })).toBeNull();
  });
});

describe("applied changes", () => {
  const change = (id: string) => ({
    id, report_id: "a", changes: [{ name: `GAIN_${id}`, from_value: 1, to_value: 2 }], applied_by: "user", created_at: 1_760_000_000,
    verify: { status: "pending", next_report_id: null, findings_resolved: [], findings_new: [], metric_deltas: {} },
  });
  const flights = () => Response.json(trends(["a"], 1, false));

  // covers: HLR-WEB-020, LLR-WEB-005
  it("loads the newest first and older ones on request", async () => {
    const queries: string[] = [];
    serve(flights, (q) => {
      queries.push(q.toString());
      return Response.json(q.get("before") ? { changes: [change("c")], has_more: false } : { changes: [change("a"), change("b")], has_more: true });
    });
    renderWithIntl(<AirframeTrendsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Load older changes" }));
    expect(await screen.findByText("GAIN_c")).toBeInTheDocument();
    expect(screen.getAllByText(/^GAIN_/).map((e) => e.textContent)).toEqual(["GAIN_a", "GAIN_b", "GAIN_c"]);
    expect(screen.queryByRole("button", { name: "Load older changes" })).toBeNull();
    expect(queries).toEqual(["limit=20", "limit=20&before=b"]);
  });

  // covers: HLR-WEB-020
  it("keeps what is shown when older ones cannot be loaded", async () => {
    serve(flights, (q) => (q.get("before")
      ? Response.json({ detail: "Try later." }, { status: 500 })
      : Response.json({ changes: [change("a")], has_more: true })));
    renderWithIntl(<AirframeTrendsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Load older changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try later.");
    expect(screen.getByText("GAIN_a")).toBeInTheDocument();
  });

  // covers: HLR-WEB-020, LLR-WEB-005
  it("takes the plain list of an API without paging", async () => {
    serve(flights, () => Response.json([change("a")]));
    renderWithIntl(<AirframeTrendsPage />);
    expect(await screen.findByText("GAIN_a")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load older changes" })).toBeNull();
  });
});

describe("airframe page score rule", () => {
  const scored = (...schemas: (string | null | undefined)[]) => ({
    airframe_label: "Quad 1", flight_count: schemas.length + 2, has_more: true,
    flights: schemas.map((s, i) => flight(`f${i}`, s)),
  });

  // covers: HLR-WEB-016, LLR-WEB-064
  it("marks the first flight whose score its findings could hold down", async () => {
    serve(() => Response.json(scored(null, "1.7", "1.8", "1.10")));
    renderWithIntl(<AirframeTrendsPage />);
    expect(await screen.findByTestId("Overall score")).toHaveAttribute("data-mark", "new scoring at 5");
    expect(screen.getByText(/From flight #5 on, a warning or critical finding holds the score down/)).toBeInTheDocument();
    // what a module scores did not change
    expect(screen.getByTestId("GPS Quality")).not.toHaveAttribute("data-mark");
  });

  // covers: HLR-WEB-016, LLR-WEB-064
  it.each([
    ["only new reports", ["1.8", "1.8"]],
    ["only old reports", ["1.6", "1.7"]],
    ["a server that does not say", [undefined, undefined]],
  ])("says nothing with %s", async (_, schemas) => {
    serve(() => Response.json(scored(...schemas)));
    renderWithIntl(<AirframeTrendsPage />);
    expect(await screen.findByTestId("Overall score")).not.toHaveAttribute("data-mark");
    expect(screen.queryByText(/holds the score down/)).toBeNull();
  });
});

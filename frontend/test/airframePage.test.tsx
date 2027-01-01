import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import AirframeTrendsPage from "@/app/airframe/[label]/page";
import { renderWithIntl } from "./intl";

vi.mock("next/navigation", () => ({ useParams: () => ({ label: "Quad%201" }), useRouter: () => ({ push: vi.fn() }) }));

// recharts needs a real layout; the points it is given are what matters here
vi.mock("@/components/charts/TrendLineChart", () => ({
  TrendLineChart: ({ title, points }: { title: string; points: { x: number; label: string }[] }) => (
    <div data-testid={title}>{points.map((p) => `${p.x + 1}:${p.label}`).join(" ")}</div>
  ),
}));

const flight = (id: string) => ({
  report_id: id, file_name: `${id}.ulg`, created_at: 1_760_000_000, overall_score: 80, letter_grade: "B",
  module_scores: { gps: 90 }, key_metrics: {},
});
const config = {
  airframe_label: "Quad 1", checklist_items: [], maintenance_log: [], maintenance_interval_hours: null, alert_rules: [],
  webhook_url: null, total_flight_hours: 1, hours_since_maintenance: 1, maintenance_due: false, flight_count: 3,
};
const trends = (ids: string[], total: number, more?: boolean) => ({
  airframe_label: "Quad 1", flight_count: total, flights: ids.map(flight), ...(more === undefined ? {} : { has_more: more }),
});

const urls: string[] = [];
function serve(answer: (query: URLSearchParams) => Response) {
  vi.stubGlobal("fetch", async (input: string) => {
    const url = new URL(input);
    if (url.pathname.endsWith("/config")) return Response.json(config);
    if (url.pathname.endsWith("/changes")) return Response.json([]);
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

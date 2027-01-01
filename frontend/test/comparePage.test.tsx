import { expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import ComparePage from "@/app/compare/page";
import { renderWithIntl } from "./intl";
import { report } from "./fixtures";

// one object each, as in Next: a new one per render would load the flights again and again
const nav = vi.hoisted(() => ({ router: { replace: vi.fn() }, query: new URLSearchParams("a=a&b=b") }));
vi.mock("next/navigation", () => ({ useRouter: () => nav.router, useSearchParams: () => nav.query }));

const side = (id: string, score: number) => ({
  report_id: id, file_name: `${id}.ulg`, overall_score: score, letter_grade: "B", score_label: "Good",
});
const diff = {
  a: side("a", 94), b: side("b", 59), overall_score_delta: -35, module_score_deltas: {}, key_metric_deltas: {},
  findings_diff: { resolved: [], new: [], persisting_categories: [] },
};

// covers: HLR-WEB-015, LLR-WEB-064
it.each([["1.7", "1.8", true], ["1.8", "1.9", false], ["1.5", "1.7", false]])(
  "compares a %s report with a %s one", async (a, b, note) => {
    vi.stubGlobal("fetch", async (input: string) => {
      const path = new URL(input).pathname;
      if (path === "/diff") return Response.json(diff);
      return Response.json(report({ schema_version: path.endsWith("/a") ? a : b }));
    });
    renderWithIntl(<ComparePage />);
    expect(await screen.findByText("a.ulg")).toBeInTheDocument();
    expect(screen.queryByText(/from before findings could hold the overall score down/) !== null).toBe(note);
  });

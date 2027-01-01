import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const SAMPLE = path.resolve(__dirname, "../../tests/sample_logs/sample_flawed.ulg");

// what makes a phone scroll sideways: layout wider than the window
async function expectFitsPhone(page: Page) {
  const size = page.viewportSize();
  for (const width of [375, 360]) {
    await page.setViewportSize({ width, height: 800 });
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth), `at ${width} px`).toBe(width);
  }
  if (size) await page.setViewportSize(size);
}

test.use({ permissions: ["clipboard-read", "clipboard-write"] });

// covers: HLR-WEB-001, HLR-WEB-002, HLR-WEB-003, HLR-WEB-004, HLR-WEB-006, HLR-WEB-009, HLR-WEB-030
test("upload a log, read the report, copy the parameter changes", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Find out why your drone flew badly");
  await expectFitsPhone(page);

  await page.getByLabel("Flight log file").setInputFiles(SAMPLE);

  await page.waitForURL(/\/report\/[^/]+$/);
  // the analysis takes a while; the report header carries the file name
  await expect(page.getByRole("heading", { level: 1, name: "sample_flawed.ulg" })).toBeVisible({ timeout: 90_000 });
  await expect(page.getByRole("heading", { name: /^Findings/ })).toBeVisible();

  // the sample is flawed, so a finding holds its score; the link opens that finding
  const held = page.getByText(/^Score held at \d+ by/);
  await expect(held).toBeVisible();
  await held.getByRole("link").click();
  await expect(page.locator("[id^=finding-]:focus")).toBeInViewport();

  const params = page.locator("#params");
  await expect(params).toBeVisible();
  await params.getByRole("button", { name: "Mission Planner", exact: true }).click();
  await params.getByRole("button", { name: "Copy all" }).click();
  await expect(params.getByRole("button", { name: "Copied" })).toBeVisible();

  const text = await page.evaluate(() => navigator.clipboard.readText());
  const lines = text.replace(/\r\n/g, "\n").trim().split("\n");
  expect(lines[0]).toBe("# FlightMD suggested changes");
  expect(lines.length).toBeGreaterThan(1);
  for (const line of lines.slice(1)) expect(line).toMatch(/^[A-Z0-9_]+,-?\d+(\.\d+)?$/);

  await expectFitsPhone(page);
});

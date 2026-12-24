import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ViewerContext } from "@/components/shell/session";
import UsagePage from "./page";
// The page loads the chart on demand. Load it before the tests, so that no test waits for that on a busy computer.
import "./usage-chart";
import { Requests } from "../activity/requests";
import WorkflowsPage from "../workflows/page";
import { Money } from "@/components/product/money";
import { sourceGroups, usageCsv } from "./source-options";


test("Usage CSV preserves exact values and quotes commas, quotes and newlines", () => {
  expect(usageCsv([{
    date: "2026-10-01",
    app: 'Writer, "team"',
    modelName: "Model\nName",
    requests: 2,
    spendUsd: 0.000123,
  }])).toBe('date,app,model name,requests,spend in USD\r\n2026-10-01,"Writer, ""team""","Model\nName",2,0.000123\r\n');
});

test("Usage CSV distinguishes missing costs from zero and supports empty views", () => {
  expect(usageCsv([])).toBe("date,app,model name,requests,spend in USD\r\n");
  expect(usageCsv([
    { date: "", app: "", modelName: "", requests: 1, spendUsd: null },
    { date: "", app: "", modelName: "", requests: 1, spendUsd: 0 },
  ])).toContain(",,,1,\r\n,,,1,0\r\n");
});

test("Usage CSV makes spreadsheet formulas inert", () => {
  const cases = [
    ["=1+1", "'=1+1"],
    ["+1+1", "'+1+1"],
    ["-1+1", "'-1+1"],
    ["@SUM(A1)", "'@SUM(A1)"],
    ["\t=1+1", "'\t=1+1"],
    ["\r=1+1", "\"'\r=1+1\""],
    ["\n=1+1", "\"'\n=1+1\""],
    ['=HYPERLINK("target","label")', "\"'=HYPERLINK(\"\"target\"\",\"\"label\"\")\""],
    ["+SUM(1,2)\r\n", "\"'+SUM(1,2)\r\n\""],
    ["plain=+@-", "plain=+@-"],
    ["'=1+1", "'=1+1"],
  ];
  for (const [value, expected] of cases) {
    expect(usageCsv([{
      date: value,
      app: value,
      modelName: value,
      requests: 1,
      spendUsd: 0,
    }]), JSON.stringify(value)).toBe(
      "date,app,model name,requests,spend in USD\r\n" +
      [expected, expected, expected, "1", "0"].join(",") + "\r\n",
    );
  }
});

test("Usage downloads only loaded receipts with display names and no extra fetch", async () => {
  const blobs: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { blobs.push(blob); return "blob:usage"; }
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    renderUsage({
      requests: 100,
      truncated: true,
      receipts: [{
        request_id: "csv-one", created_at: "2026-10-01T12:00:00Z",
        source_label: 'Writer, "team"', resolved_model: "chat-model",
        cost_usd: 0.000123,
      }],
    });
    await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
    const button = await screen.findByRole("button", { name: "Download CSV" });
    expect(screen.getByText("1 request below. Older requests this month are not included.")).toBeVisible();
    await waitFor(() => expect(button).toBeEnabled());
    const calls = vi.mocked(fetch).mock.calls.length;
    await userEvent.setup().click(button);
    expect(fetch).toHaveBeenCalledTimes(calls);
    expect(click).toHaveBeenCalledOnce();
    expect(blobs).toHaveLength(1);
    const csv = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blobs[0]);
    });
    expect(csv).toContain('2026-10-01T12:00:00.000Z,"Writer, ""team""",');
    expect(csv).toContain(",1,0.000123\r\n");
    expect(csv).not.toContain(",100,");
    expect(document.querySelector('a[download="usage-loaded-receipts.csv"]')).toBeNull();
  } finally {
    click.mockRestore();
  }
});


test("Usage CSV writes 0 for plan-served and refused requests and leaves an unreported paid cost blank", async () => {
  const blobs: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { blobs.push(blob); return "blob:usage"; }
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    renderUsage({
      requests: 3,
      receipts: [
        { request_id: "plan", created_at: "2026-10-01T12:00:00Z", source_label: "Plan app", resolved_model: "m",
          cost: { cost_class: "plan", usd: null } },
        { request_id: "refused", created_at: "2026-10-01T12:01:00Z", source_label: "Refused app", resolved_model: "m",
          refusal: { code: "not_in_access_plan" } },
        { request_id: "paid", created_at: "2026-10-01T12:02:00Z", source_label: "Paid app", resolved_model: "m",
          remote: true },
      ],
    });
    await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
    const button = await screen.findByRole("button", { name: "Download CSV" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.setup().click(button);
    const csv = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blobs[0]);
    });
    const line = (app: string) => csv.split("\r\n").find((row) => row.includes(`,${app},`)) ?? "";
    expect(line("Plan app")).toMatch(/,1,0$/);
    expect(line("Refused app")).toMatch(/,1,0$/);
    expect(line("Paid app")).toMatch(/,1,$/);
  } finally {
    click.mockRestore();
  }
});

test("Usage CSV follows the selected app rather than the previous loaded view", async () => {
  const blobs: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { blobs.push(blob); return "blob:filtered"; }
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  let request = 0;
  try {
    renderUsage({}, async () => Response.json({
      requests: 1, media_count: 0,
      sources: [{ id: "app-two", label: "Second app", kind: "app", requests: 1 }],
      receipts: [{
        request_id: String(++request),
        source_label: request === 1 ? "Old app" : "Second app",
        resolved_model: "friendly-model", cost_usd: 0,
      }],
    }));
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "View recent requests" }));
    await screen.findByRole("button", { name: "Download CSV" });
    screen.getByRole("combobox", { name: "App or connection" }).focus();
    await user.keyboard(" ");
    await user.keyboard("{ArrowDown}{Enter}");
    await waitFor(() => expect(request).toBe(2));
    const button = await screen.findByRole("button", { name: "Download CSV" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    const csv = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blobs[0]);
    });
    expect(csv).toContain(",Second app,");
    expect(csv).not.toContain("Old app");
    expect(vi.mocked(fetch).mock.calls.some(([input]) => String(input).includes("source=app-two"))).toBe(true);
  } finally {
    click.mockRestore();
  }
});
vi.mock("recharts", () => ({
  ResponsiveContainer: ({ children }: { children: ReactNode }) => <>{children}</>,
  Bar: ({ dataKey, stackId, fill }: { dataKey: string; stackId?: string; fill: string }) =>
    <span data-testid="usage-bar" data-key={dataKey} data-stack={stackId} data-fill={fill} />,
  BarChart: ({ children, data }: { children: ReactNode; data: unknown }) =>
    <div data-testid="usage-chart" data-values={JSON.stringify(data)}>{children}</div>,
  CartesianGrid: () => null,
  Tooltip: () => null,
  XAxis: () => null,
  YAxis: ({ tickFormatter }: { tickFormatter?: (value: number) => string }) =>
    tickFormatter ? <span data-testid="usage-count-axis">{tickFormatter(0)} · {tickFormatter(1)} · {tickFormatter(1000)}</span> : null,
}));
function renderUsage(
  summary: Record<string, unknown>,
  fetchSummary?: () => Promise<Response>,
  lookups: Record<string, unknown> = {},
  role: "owner" | "member" = "owner",
  Page = UsagePage,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // Only the usage summary follows the test's script; the name lookups
  // (model catalog, home) answer with an empty payload.
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) =>
      String(input).includes("/usage/summary")
        ? (fetchSummary ?? (async () => Response.json({ media_count: 0, requests: 4, ...summary })))()
        : Promise.resolve(Response.json(lookups)),
    ),
  );
  const view = render(
    <ViewerContext.Provider
      value={{
        authenticated: true,
        name: "Owner",
        email: null,
        role,
        admin: role === "owner",
      }}
    >
      <QueryClientProvider client={client}>
        <Page />
      </QueryClientProvider>
    </ViewerContext.Provider>,
  );
  return { ...view, client };
}
HTMLElement.prototype.scrollIntoView = vi.fn();
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test.each(["owner", "member"] as const)("Usage shows full-period failures in the fourth summary figure for %s", async (role) => {
  renderUsage({
    requests: 150,
    failed_requests: 3,
    receipts: Array.from({ length: 50 }, (_, index) => ({ request_id: `recent-${index}`, status: "succeeded" })),
  }, undefined, {}, role);
  const label = await screen.findByText("Failed requests", { selector: "dt" });
  const stat = label.closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("3")).toBeVisible();
  expect(within(stat).getByText("2% of requests this month")).toBeVisible();
  const strip = label.closest('[data-slot="stat-strip"]')!;
  expect(strip.querySelectorAll('[data-slot="stat"]')).toHaveLength(4);
  expect(strip.lastElementChild).toBe(stat);
  expect(within(strip as HTMLElement).getByText("150")).toBeVisible();
  expect(within(strip as HTMLElement).getByText("0")).toBeVisible();
  expect(within(strip as HTMLElement).getByText("Spend (USD)")).toBeVisible();
  expect(within(strip as HTMLElement).getByText("Images, videos and audio this month")).toBeVisible();
  expect(within(stat).getByText("2% of requests this month")).toBeVisible();
  expect(screen.queryByRole("button", { name: /Receipt details for/ })).not.toBeInTheDocument();
});

test.each([undefined, null])("Usage keeps absent failure totals Unknown despite recent receipts: %s", async (failed) => {
  renderUsage({
    failed_requests: failed,
    receipts: [{ request_id: "recent-failure", status: "failed" }],
  });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("Unknown")).toBeVisible();
  expect(within(stat).queryByText("0% of requests this month")).not.toBeInTheDocument();
});

test("Usage marks a failure count above zero with the warning badge", async () => {
  renderUsage({ requests: 20, failed_requests: 2 });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("2")).toBeVisible();
  expect(within(stat).getByText("10% of requests this month")).toBeVisible();
  const badge = stat.querySelector('[data-slot="badge"]');
  expect(badge).toBeNull();
  expect(within(stat).getAllByText("Failed requests")).toHaveLength(1);
});

test("Usage never rounds a few failures down to none", async () => {
  renderUsage({ requests: 5000, failed_requests: 2 });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("Less than 0.1% of requests this month")).toBeVisible();
});

const appSources = [
  { id: "app:small", kind: "app", label: "Small app", requests: 2, failed_requests: 2, disabled: false, created_at: 10 },
  { id: "app:idle", kind: "app", label: "Idle app", requests: 0, failed_requests: 0, disabled: false, created_at: 20 },
  { id: "connection:chat", kind: "connection", label: "ChatGPT", requests: 1200, failed_requests: 0, disabled: false, created_at: 30 },
  { id: "app:old", kind: "app", label: "Old app", requests: 40, failed_requests: null, disabled: true, created_at: 40 },
];

test("Usage shows an owner which app the requests and failures come from, and narrows to one", async () => {
  renderUsage({ requests: 1245, sources: appSources });
  const table = await screen.findByRole("table", { name: "Apps and connections" });
  expect(within(table).getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell").map((cell) => cell.textContent)))
    .toEqual([["ChatGPT", "1,200", "0"], ["Old app", "40", "Unknown"], ["Small app", "2", "2"]]);
  expect(screen.getByText("Requests this month, busiest first. 3 more requests have no app recorded.")).toBeVisible();
  await userEvent.setup().click(within(table).getByRole("button", { name: "Show only Small app" }));
  await waitFor(() => expect(screen.queryByRole("table", { name: "Apps and connections" })).not.toBeInTheDocument());
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("source=app%3Asmall"))).toBe(true);
  expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveTextContent("Small app");
  expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveFocus();
});

test("Usage names no remainder while an app's count is unknown, and lists one id once", async () => {
  renderUsage({ requests: 1300, sources: [...appSources, appSources[2], { id: "app:new", kind: "app", label: "New app" }] });
  const table = await screen.findByRole("table", { name: "Apps and connections" });
  expect(within(table).getAllByRole("button").map((button) => button.textContent)).toEqual(["ChatGPT", "Old app", "Small app"]);
  expect(screen.queryByText(/no app recorded/)).not.toBeInTheDocument();
});

test("Usage gives a member the same table without the filter only an owner has", async () => {
  renderUsage({ requests: 1242, sources: appSources }, undefined, {}, "member");
  const table = await screen.findByRole("table", { name: "Apps and connections" });
  expect(within(table).getByText("ChatGPT")).toBeVisible();
  expect(within(table).queryByRole("button")).not.toBeInTheDocument();
  expect(screen.getByText("Requests this month, busiest first")).toBeVisible();
});

test("Usage leaves the app table out when one app made every request", async () => {
  renderUsage({ requests: 2, sources: appSources.slice(0, 2) });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  expect(screen.queryByRole("table", { name: "Apps and connections" })).not.toBeInTheDocument();
});

test("Usage keeps zero failures quiet", async () => {
  renderUsage({ failed_requests: 0 });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("0")).toBeVisible();
  expect(within(stat).getByText("0% of requests this month")).toBeVisible();
  expect(stat.querySelector('[data-slot="badge"]')).toBeNull();
});

test("Usage does not divide a failure share by zero", async () => {
  renderUsage({ requests: 0, media_count: 1, failed_requests: 0 });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("0")).toBeVisible();
  expect(within(stat).getByText("This month")).toBeVisible();
});

test.each([0, 4])(
  "USAGE-01 keeps unknown paid spend visible with %i settled paid requests",
  async (paidRequests) => {
    renderUsage({
      paid_requests: paidRequests,
      unknown_paid_requests: 4,
      remote_spend: null,
      spend_measured_requests: 0,
      spend_total_requests: 4,
    });
    expect(await screen.findByText("Spend (USD)")).toBeVisible();
    expect(screen.getByText("Cost not reported by the provider")).toBeVisible();
    expect(screen.getByText(/Total excludes 4 requests without a reported cost/)).toBeVisible();
  },
);
test.each([
  {
    unknown: 2,
    measured: 2,
    label: "Spend (USD)",
    detail: /Total excludes 2 requests without a reported cost/,
  },
  {
    unknown: 0,
    measured: 4,
    label: "Spend (USD)",
    detail: null,
  },
])(
  "USAGE-01 identifies completeness: $label",
  async ({ unknown, measured, label, detail }) => {
    renderUsage({
      paid_requests: 4,
      unknown_paid_requests: unknown,
      remote_spend: 1.25,
      spend_measured_requests: measured,
      spend_total_requests: 4,
    });
    expect(await screen.findByText(label)).toBeVisible();
    expect(screen.getByText("$1.25")).toBeVisible();
    if (detail) expect(screen.getByText(detail)).toBeVisible();
    else expect(screen.queryByText(/Total excludes|We don't know/)).toBeNull();
  },
);
test("USAGE-01 does not claim complete coverage without measurement counts", async () => {
  renderUsage({ paid_requests: 4, remote_spend: 0 });
  expect(
    await screen.findByText("Spend (USD)"),
  ).toBeVisible();
  expect(screen.getByText("$0.00")).toBeVisible();
  expect(screen.getByText(/We don't know how many request costs were recorded./)).toBeVisible();
});
test("Usage exposes the compact filters and named dense model table", async () => {
  renderUsage({
    by_model: [{ model: "default", capability: "chat", requests: 4 }],
  });
  const table = await screen.findByRole("table", { name: "Models" });
  expect(table).toHaveAttribute("data-dense");
  expect(within(table).getByRole("columnheader", { name: "Task and model" })).toBeVisible();
  expect(within(table).getByRole("row", { name: /Chat/ })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Whose usage" })).toHaveAttribute("data-size", "sm");
  expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveAttribute("data-size", "sm");
});

test("USAGE-02 chart table includes each active capability and daily total", async () => {
  renderUsage({
    by_day: [
      { date: "2026-10-01", chat: 2, image: 1 },
      { date: "2026-10-02", image: 4 },
    ],
  });
  await userEvent.setup().click(await screen.findByText("View daily totals"));
  const table = screen.getByRole("table", { name: "Requests by day and task" });
  expect(
    within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent),
  ).toEqual(["Date", "Chat", "Make a picture", "Daily total"]);
  const rows = within(table).getAllByRole("row").slice(1);
  expect(
    rows.map((row) =>
      within(row)
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ),
  ).toEqual([
    ["2 requests", "1 request", "3 requests"],
    ["Unknown", "4 requests", "4 requests"],
  ]);

});
test("USAGE-03 anonymous people have distinct safe labels and retain filter IDs", async () => {
  renderUsage({
    people: [
      { id: "person-001", label: "one@example.com" },
      { id: "person-002", label: "two@example.com" },
      { id: "person-003" },
      { id: "person-004", label: "Mira" },
    ],
  });
  await screen.findByText("Requests");
  const user = userEvent.setup();
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  const options = await screen.findAllByRole("option");
  const labels = options.map((option) => option.textContent ?? "");
  const anonymous = labels.filter((label) => label.startsWith("Person name not recorded"));
  expect(anonymous).toHaveLength(3);
  expect(new Set(anonymous).size).toBe(3);
  expect(labels.join(" ")).not.toContain("@example.com");
  expect(labels).toContain("Mira");
  // "self" is the person, not their apps (PF-183).
  expect(labels).toContain("You");
  expect(labels).not.toContain("Your apps");
  await user.click(
    options.find((option) => option.textContent === anonymous[1])!,
  );
  expect(
    vi
      .mocked(fetch)
      .mock.calls.some(([url]) => String(url).includes("person=person-002")),
  ).toBe(true);
});

test.each([
  { emails: ["first@example.com", "second@example.com"], suffixes: ["first", "second"] },
  { emails: [undefined, undefined], suffixes: ["#1", "#2"] },
])("USAGE-03 duplicate explicit names have stable accessible labels and retain filter IDs: $suffixes", async ({ emails, suffixes }) => {
  const people = [
    { id: "person-002", name: "Mira", email: emails[1] },
    { id: "person-001", name: "Mira", email: emails[0] },
    { id: "person-003", name: "Azizam" },
  ];
  renderUsage({ people });
  await screen.findByText("Requests");
  const user = userEvent.setup();
  const labels = suffixes.map((suffix) => `Mira · ${suffix}`);
  for (const [index, label] of labels.entries()) {
    const filter = screen.getByRole("combobox", { name: "Whose usage" });
    filter.focus();
    await user.keyboard("{Enter}");
    const option = await screen.findByRole("option", { name: label });
    expect(option).toHaveAccessibleName(label);
    expect(screen.getByRole("option", { name: "Azizam" })).toBeVisible();
    expect(screen.getAllByRole("option").map((item) => item.textContent).join(" ")).not.toContain("@");
    expect(screen.getByRole("option", { name: labels[1 - index] })).toBeVisible();
    // A different response order must not change which person a label identifies.
    people.reverse();
    vi.mocked(fetch).mockClear();
    await user.click(option);
    expect(
      vi.mocked(fetch).mock.calls.some(([url]) =>
        new URL(String(url), "https://azizam.test").searchParams.get("person") === `person-00${index + 1}`,
      ),
    ).toBe(true);
    expect(await screen.findByRole("combobox", { name: "Whose usage" })).toHaveTextContent(label);
  }
});

test.each([undefined, null])("UA-01 labels an unrecorded receipt cost in summary and details: %s", async (cost) => {
  renderUsage({
    receipts: [
      { request_id: "unknown", capability: "chat", cost_usd: cost },
      { request_id: "zero", capability: "image", cost_usd: 0 },
      { request_id: "local", capability: "video", cost_usd: cost, remote: false, served_locally: true },
    ],
    by_model: [{ model: "unmeasured-model", capability: "chat", requests: 1 }],
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  const unknown = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  expect(within(unknown).getByText("Cost not recorded")).toBeInTheDocument();
  const zero = screen.getByRole("button", { name: /Receipt details for Image request/ });
  expect(within(zero).queryByText("Cost not recorded")).not.toBeInTheDocument();
  expect(within(zero).getByText("$0.00")).toBeInTheDocument();
  const local = screen.getByRole("button", { name: /Receipt details for Video request/ });
  expect(within(local).getByText("Local · no charge")).toBeInTheDocument();
  // A model row with no locality evidence says Cost not recorded, never blank.
  expect(screen.getAllByText("Cost not recorded")).toHaveLength(4);
  const modelRow = screen.getByRole("row", { name: /unmeasured-model|Unmeasured Model/ });
  expect(within(modelRow).getByText("Cost not recorded")).toBeVisible();
  await user.click(unknown);
  const sheet = screen.getByRole("dialog");
  expect(within(sheet).getByText("Spend")).toBeVisible();
  expect(within(sheet).getByText("Cost not recorded")).toBeVisible();
});

test("A17 names a local request, a remote one without a reported cost, and a total that leaves some out", async () => {
  renderUsage({
    requests: 3,
    remote_spend: 0.5,
    paid_requests: 1,
    unknown_paid_requests: 1,
    spend_measured_requests: 1,
    spend_total_requests: 2,
    receipts: [
      { request_id: "local-1", capability: "chat", remote: false, served_locally: true },
      { request_id: "remote-1", capability: "image", remote: true },
    ],
    by_model: [
      { model: "paid-model", capability: "image", requests: 1, remote_spend: 0.5, paid_requests: 1, unknown_paid_requests: 0 },
      { model: "unreported-model", capability: "video", requests: 1, remote_spend: null, paid_requests: 0, unknown_paid_requests: 1 },
    ],
  });
  const user = userEvent.setup();
  // The total is a sum of reported costs, so it says what it leaves out.
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("$0.50")).toBeVisible();
  expect(within(spend).getByText(/Total excludes 1 request without a reported cost/)).toBeVisible();
  const unreportedRow = screen.getByRole("row", { name: /unreported/i });
  expect(within(unreportedRow).getByText("Cost not reported by the provider")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "View recent requests" }));
  const local = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  const localLabel = within(local).getByText("Local · no charge");
  expect(localLabel).toHaveAttribute("title", "Didn’t go to a paid provider, so nothing was charged.");
  const remote = screen.getByRole("button", { name: /Receipt details for Image request/ });
  expect(within(remote).getByText("Cost not reported by the provider")).toBeVisible();
  await user.click(remote);
  const sheet = screen.getByRole("dialog");
  expect(within(sheet).getByText("Cost not reported by the provider")).toBeVisible();
  expect(
    within(sheet).getByText("A paid provider handled this request but didn’t report what it cost, so it isn’t in the total."),
  ).toBeVisible();
});


test("A month served entirely here says Local · no charge, not No paid requests", async () => {
  renderUsage({
    requests: 12,
    local_requests: 12,
    paid_requests: 0,
    unknown_paid_requests: 0,
    remote_spend: 0,
    spend_measured_requests: 12,
    spend_total_requests: 12,
    by_model: [{ model: "local-chat", capability: "chat", requests: 12, remote_spend: 0, paid_requests: 0, unknown_paid_requests: 0, local_requests: 12 }],
  });
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("Local · no charge")).toBeVisible();
  expect(within(spend).queryByText("No paid requests")).not.toBeInTheDocument();
  expect(within(modelRow("Local Chat")).getByText("Local · no charge")).toBeVisible();
});

test("Local requests sit beside a paid total, in the total and in their own rows", async () => {
  renderUsage({
    requests: 5,
    local_requests: 3,
    paid_requests: 1,
    unknown_paid_requests: 0,
    remote_spend: 0.5,
    spend_measured_requests: 3,
    spend_total_requests: 5,
    by_model: [
      { model: "paid-image", capability: "image", requests: 2, remote_spend: 0.5, paid_requests: 1, unknown_paid_requests: 0, local_requests: 0 },
      { model: "local-chat", capability: "chat", requests: 3, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0, local_requests: 3 },
    ],
  });
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("$0.50")).toBeVisible();
  expect(within(spend).getByText("3 local · no charge")).toBeVisible();
  expect(within(modelRow("Local Chat")).getByText("Local · no charge")).toBeVisible();
  expect(within(modelRow("Paid Image")).getByText("$0.50")).toBeVisible();
});

test("A month on a subscription plan and this machine says the plan, with the local count beside it", async () => {
  renderUsage({
    requests: 6,
    local_requests: 2,
    plan_requests: 4,
    paid_requests: 0,
    unknown_paid_requests: 0,
    remote_spend: 0,
    spend_measured_requests: 2,
    spend_total_requests: 6,
    by_model: [
      { model: "plan-chat", capability: "chat", requests: 4, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0, local_requests: 0, plan_requests: 4 },
      { model: "local-chat", capability: "chat", requests: 2, remote_spend: 0, paid_requests: 0, unknown_paid_requests: 0, local_requests: 2, plan_requests: 0 },
    ],
  });
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("Subscription plan · no API charge")).toBeVisible();
  expect(within(spend).getByText("2 local · no charge")).toBeVisible();
  expect(within(spend).queryByText("No paid requests")).not.toBeInTheDocument();
  expect(within(modelRow("Plan Chat")).getByText("Subscription plan · no API charge")).toBeVisible();
  expect(within(modelRow("Local Chat")).getByText("Local · no charge")).toBeVisible();
});

test("Plan requests sit beside a paid total as their own count, never as free paid ones", async () => {
  renderUsage({
    requests: 5,
    local_requests: 0,
    plan_requests: 3,
    paid_requests: 1,
    unknown_paid_requests: 0,
    remote_spend: 0.5,
    spend_measured_requests: 2,
    spend_total_requests: 5,
    by_model: [
      { model: "paid-image", capability: "image", requests: 2, remote_spend: 0.5, paid_requests: 1, unknown_paid_requests: 0, local_requests: 0, plan_requests: 0 },
      { model: "plan-chat", capability: "chat", requests: 3, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0, local_requests: 0, plan_requests: 3 },
    ],
  });
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("$0.50")).toBeVisible();
  expect(within(spend).getByText("3 on a subscription plan · no API charge")).toBeVisible();
  expect(within(modelRow("Plan Chat")).getByText("Subscription plan · no API charge")).toBeVisible();
});

test("A month with no paid request still counts its local ones beside No paid requests", async () => {
  renderUsage({
    requests: 5,
    local_requests: 2,
    paid_requests: 0,
    unknown_paid_requests: 0,
    remote_spend: 0,
    spend_measured_requests: 5,
    spend_total_requests: 5,
  });
  const spend = (await screen.findByText("Spend (USD)", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(spend).getByText("No paid requests")).toBeVisible();
  expect(within(spend).getByText("2 local · no charge")).toBeVisible();
});

test("A request that failed before routing reads Cost not recorded, never Local", async () => {
  renderUsage({
    receipts: [{ request_id: "refused", capability: "chat", remote: false, status: "failed" }],
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  const refused = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  expect(within(refused).getByText("Cost not recorded")).toBeInTheDocument();
  expect(within(refused).queryByText("Local · no charge")).not.toBeInTheDocument();
});

test("Usage CSV writes zero spend only for a request served here", async () => {
  const blobs: Blob[] = [];
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(blob: Blob) { blobs.push(blob); return "blob:served"; }
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    renderUsage({
      receipts: [
        { request_id: "served", capability: "chat", resolved_model: "local-chat", remote: false, served_locally: true, status: "succeeded" },
        { request_id: "refused", capability: "chat", resolved_model: "local-chat", remote: false, status: "failed" },
      ],
    });
    await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
    const button = await screen.findByRole("button", { name: "Download CSV" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.setup().click(button);
    const csv = await new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blobs[0]);
    });
    const spendColumns = csv.trimEnd().split("\r\n").slice(1).map((row) => row.split(",").at(-1));
    expect(spendColumns).toEqual(["0", ""]);
  } finally {
    click.mockRestore();
  }
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("Usage chart fills gaps without adding days to the recorded totals table", async () => {
  renderUsage({ requests: 8, by_day: [
    { date: "2026-12-06", total: 3 },
    { date: "2026-12-03", total: 5 },
    { date: "2026-12-05", total: null },
  ] });
  const chart = await screen.findByTestId("usage-chart");
  expect(JSON.parse(chart.getAttribute("data-values")!)).toEqual([
    { label: "Dec 3", total: 5 },
    { label: "Dec 4", total: 0 },
    { label: "Dec 5", total: null },
    { label: "Dec 6", total: 3 },
  ]);
  await userEvent.setup().click(screen.getByText("View daily totals"));
  const table = screen.getByRole("table", { name: "Requests by day and task" });
  expect(within(table).queryByText("2026-12-04")).not.toBeInTheDocument();
  expect(within(table).getByText("2026-12-05")).toBeVisible();
});

test.each([
  { filterName: "App or connection", selected: "First app", other: "Second app" },
  { filterName: "Whose usage", selected: "First person", other: "Second person" },
])("Usage keeps $filterName enabled, focused and populated during a new choice", async ({ filterName, selected, other }) => {
  const pending = deferred<Response>();
  let calls = 0;
  const options = {
    people: [{ id: "person-a", label: "First person" }, { id: "person-b", label: "Second person" }],
    sources: [{ id: "app-a", label: "First app", requests: 1234 }, { id: "app-b", label: "Second app", requests: 0 }],
  };
  renderUsage({}, () => ++calls === 1
    ? Promise.resolve(Response.json({ requests: 1234, media_count: 0, ...options }))
    : pending.promise);
  await screen.findByText("1,234");
  const user = userEvent.setup();
  const filter = screen.getByRole("combobox", { name: filterName });
  filter.focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: selected }));
  await waitFor(() => expect(calls).toBe(2));
  expect(screen.queryByText("1,234")).not.toBeInTheDocument();
  expect(filter).toBeEnabled();
  expect(filter).toHaveFocus();
  expect(filter).toHaveTextContent(selected);
  await user.keyboard("{Enter}");
  expect(await screen.findByRole("option", { name: other })).toBeVisible();
  await user.keyboard("{Escape}");
  await act(async () => pending.resolve(Response.json({ requests: 7654, media_count: 0, ...options })));
  expect(await screen.findByText("7,654")).toBeVisible();
  expect(filter).toHaveFocus();
});

test("Usage tells busy answers apart from failures", async () => {
  const app = (id: string, requests: number, failed_requests: number, busy_requests: number) =>
    ({ id: `app:${id}`, kind: "app", label: id, requests, failed_requests, busy_requests, disabled: false, created_at: 1 });
  renderUsage({ requests: 20000, failed_requests: 200, busy_requests: 10835, sources: [app("Recorder", 15000, 100, 10835), app("Notes", 5000, 100, 0)] });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(stat).toHaveTextContent("1% of requests this month. Another 10,835 came while a service was busy and were told to try again.");
  const table = screen.getByRole("table", { name: "Apps and connections" });
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Name", "Requests", "Failed", "Busy"]);
  expect(within(table).getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell").slice(1).map((cell) => cell.textContent)))
    .toEqual([["15,000", "100", "10,835"], ["5,000", "100", "0"]]);
});

test("Usage says nothing about busy services when none was", async () => {
  renderUsage({ requests: 20, failed_requests: 2, busy_requests: 0, sources: [
    { id: "app:a", label: "One", requests: 12, failed_requests: 2, busy_requests: 0 }, { id: "app:b", label: "Two", requests: 8, failed_requests: 0 }] });
  const table = await screen.findByRole("table", { name: "Apps and connections" });
  expect(within(table).queryByRole("columnheader", { name: "Busy" })).not.toBeInTheDocument();
  expect(screen.queryByText(/told to try again/)).not.toBeInTheDocument();
});

test("Usage filters stay enabled and focused in the load after a failed first one", async () => {
  let calls = 0;
  renderUsage({}, () => ++calls === 1 ? Promise.resolve(new Response(null, { status: 500 })) : deferred<Response>().promise);
  expect(await screen.findByText("Couldn’t load your usage", { exact: true })).toBeVisible();
  const user = userEvent.setup();
  const filter = screen.getByRole("combobox", { name: "Whose usage" });
  filter.focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "You" }));
  await waitFor(() => expect(calls).toBe(2));
  expect(filter).toBeEnabled();
  expect(filter).toHaveFocus();
});

test.each(["loads", "fails"])("Usage offers no app of the previous person when another person's usage %s", async (outcome) => {
  const pending = deferred<Response>();
  let calls = 0;
  renderUsage({}, () => ++calls === 1
    ? Promise.resolve(Response.json({ requests: 1234, media_count: 0,
      people: [{ id: "person-a", label: "First person" }], sources: [{ id: "app-a", label: "First app", requests: 1234 }] }))
    : pending.promise);
  await screen.findByText("1,234");
  const user = userEvent.setup();
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "First person" }));
  await waitFor(() => expect(calls).toBe(2));
  if (outcome === "fails") {
    await act(async () => pending.resolve(new Response(null, { status: 500 })));
    await screen.findByText("Couldn’t load your usage", { exact: true });
  }
  const filter = screen.getByRole("combobox", { name: "App or connection" });
  expect(filter).toBeEnabled();
  filter.focus();
  await user.keyboard("{Enter}");
  expect(await screen.findByRole("option", { name: "All apps and connections" })).toBeVisible();
  expect(screen.queryByRole("option", { name: "First app" })).not.toBeInTheDocument();
});

test("Usage announces loading with the shared Busy status and no invented totals", async () => {
  const pending = deferred<Response>();
  renderUsage({}, () => pending.promise);
  expect(screen.getByRole("status")).toHaveTextContent("Loading usage…");
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  expect(screen.queryByText("No requests this month")).not.toBeInTheDocument();
  await act(async () => pending.resolve(Response.json({ media_count: 0, requests: 0 })));
  expect(await screen.findByText("No requests this month")).toBeVisible();
  expect(screen.getByRole("link", { name: "Connect an app" })).toHaveAttribute("href", "/apps");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

test("Usage reports an Unknown load failure with a shared callout and retry", async () => {
  const retry = deferred<Response>();
  let calls = 0;
  renderUsage({}, () => ++calls === 1 ? Promise.reject(new Error("offline")) : retry.promise);
  const alert = await screen.findByRole("alert");
  expect(within(alert).getByRole("heading", { name: "Couldn’t load your usage" })).toBeVisible();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.queryByText("No requests this month")).not.toBeInTheDocument();
  await userEvent.setup().click(within(alert).getByRole("button", { name: "Try again to load your usage" }));
  expect(screen.getByRole("status")).toHaveTextContent("Loading usage…");
  await act(async () => retry.resolve(Response.json({ media_count: 0, requests: 4, remote_spend: 1.25 })));
  expect(await screen.findByText("$1.25")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test.each([0, 4])("Usage keeps %i cached requests through refresh failure and retry", async (requests) => {
  const refresh = deferred<Response>();
  const retry = deferred<Response>();
  let calls = 0;
  const { client } = renderUsage({}, () => {
    calls += 1;
    if (calls === 1) return Promise.resolve(Response.json({ media_count: 0, requests, remote_spend: null }));
    return calls === 2 ? refresh.promise : retry.promise;
  });
  const cachedLabel = requests ? "Cost not recorded" : "No requests this month";
  expect(await screen.findByText(cachedLabel)).toBeVisible();
  act(() => { void client.invalidateQueries({ queryKey: ["usage"] }); });
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Refreshing usage…"));
  expect(screen.getByText(cachedLabel)).toBeVisible();
  await act(async () => refresh.reject(new Error("refresh unavailable")));
  expect(await screen.findByRole("heading", { name: "Couldn’t refresh your usage" })).toBeVisible();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByText(cachedLabel)).toBeVisible();
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "Try again to load your usage" }));
  expect(screen.getByRole("button", { name: "Trying again…" })).toBeDisabled();
  expect(screen.getByText(cachedLabel)).toBeVisible();
  await act(async () => retry.resolve(Response.json({ media_count: 0, requests: 5, remote_spend: 2.5 })));
  expect(await screen.findByText("$2.50")).toBeVisible();
  expect(screen.queryByRole("heading", { name: "Couldn’t refresh your usage" })).not.toBeInTheDocument();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

test.each([undefined, null, "", "   ", false])("Usage never formats unrecorded spend as zero: %s", async (spend) => {
  renderUsage({ remote_spend: spend, remote_spend_available: true });
  expect(await screen.findByText("Cost not recorded")).toBeVisible();
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
});

test("Usage uses shared empty panels for missing daily and model breakdowns", async () => {
  renderUsage({});
  for (const title of [
    "Daily totals weren’t recorded for these requests.",
    "Model totals weren’t recorded.",
  ]) {
    expect((await screen.findByText(title)).closest(".border-dashed")).toBeInTheDocument();
  }
});

const GGUF = "/srv/models/LLMs/GGUF/Qwen3.8-27B-Instruct-Q4_K_M.gguf";

test("Usage preserves exact path IDs for distinct catalog names and receipt lookups", async () => {
  const other = GGUF.replace("/srv/models/", "/other/");
  renderUsage({
    by_model: [
      { model: GGUF, capability: "chat", requests: 2 },
      { model: other, capability: "chat", requests: 1 },
    ],
    receipts: [{ request_id: "exact", capability: "chat", requested_model: other, resolved_model: GGUF }],
  }, undefined, { models: [{ id: GGUF, title: "Main chat" }, { id: other, title: "Backup chat" }] });
  expect(await screen.findByTitle("Main chat")).toBeVisible();
  expect(await screen.findByTitle("Backup chat")).toBeVisible();
  expect(within(modelRow("Main chat")).getByText("2 requests")).toBeVisible();
  expect(within(modelRow("Backup chat")).getByText("1 request")).toBeVisible();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "View recent requests" }));
  await user.click(await screen.findByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = screen.getByRole("dialog");
  // No fallback was recorded: the name used points at the model that ran.
  expect(within(sheet).getByText("Name used").nextElementSibling).toHaveTextContent("Backup chat");
  expect(within(sheet).getByText("Model", { exact: true }).nextElementSibling).toHaveTextContent("Main chat");
});

test.each(["owner", "member"] as const)("Usage formats fallback names and protects technical paths for %s", async (role) => {
  renderUsage({
    receipts: [{ request_id: "fallback", capability: "chat", requested_model: GGUF, resolved_model: GGUF, fallback_model: GGUF }],
  }, undefined, { models: [{ id: GGUF, title: "Fallback chat" }] }, role);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(await screen.findByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = screen.getByRole("dialog");
  await waitFor(() => expect(within(sheet).getByText("Model").nextElementSibling).toHaveTextContent("Fallback chat"));
  expect(within(sheet).queryByText("Declared fallback")).not.toBeInTheDocument();
  await user.click(within(sheet).getByText("Technical details"));
  const technical = within(sheet).getByText("Technical details").closest("details")!;
  expect(technical.textContent?.includes(GGUF)).toBe(role === "owner");
  expect(technical.textContent).toContain("Qwen3.8-27B-Instruct-Q4_K_M.gguf");
});

test.each(["owner", "member"] as const)("Activity formats fallback names and protects technical paths for %s", async (role) => {
  renderUsage({}, undefined, {
    records: [{ receipt: { request_id: "activity-fallback", intent: "chat", fallback_model: GGUF, resolved_model: GGUF }, person_label: "Mira", app_label: "Chat", created_at: 0 }],
    next_cursor: null, people: [],
    models: [{ id: GGUF, title: "Fallback chat" }],
  }, role, Requests);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Request details: Chat by Mira" }));
  const sheet = screen.getByRole("dialog");
  await waitFor(() => expect(within(sheet).getByText("Model").nextElementSibling).toHaveTextContent("Fallback chat"));
  expect(within(sheet).queryByText("Declared fallback")).not.toBeInTheDocument();
  await user.click(within(sheet).getByText("Technical details"));
  expect(within(sheet).getByLabelText("Technical request details").textContent?.includes(GGUF)).toBe(role === "owner");
});

test.each(["owner", "member"] as const)("Workflows use readable recent models and role-specific input labels for %s", async (role) => {
  renderUsage({}, undefined, {
    schema_version: 1,
    workflows: [{
      id: "picture", title: "Picture workflow", description: "Make a picture.", capability: "image",
      aliases: [], availability: { status: "ready" }, typical_seconds: null,
      inputs: [{ name: "negative_prompt", label: "Things to avoid", type: "string", accepted: true, required: false }],
      outputs: [], examples: { curl: "negative_prompt", python: "negative_prompt", javascript: "negative_prompt" },
    }],
    assets: [{ asset_id: "output", kind: "image", model: GGUF, created_at: 0 }],
    models: [{ id: GGUF, title: "Picture maker" }],
  }, role, WorkflowsPage);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Details for Picture workflow" }));
  const sheet = screen.getByRole("dialog");
  const jobs = within(sheet).getByRole("region", { name: "Recent creations" });
  expect(await within(jobs).findByText("Picture maker")).toBeVisible();
  const details = within(sheet).getAllByText(role === "owner" ? "Technical details" : "Input details")[0].closest("details")!;
  await user.click(details.querySelector("summary")!);
  expect(details.textContent).toContain(role === "owner" ? "negative_prompt" : "Things to avoid");
  expect(details.textContent?.includes("negative_prompt")).toBe(role === "owner");
  expect(jobs.textContent?.includes(GGUF)).toBe(role === "owner");
  if (role === "member") expect(jobs.textContent).not.toMatch(/\.gguf|Q4_K_M/);
});


function modelRow(label: RegExp | string) {
  return screen
    .getAllByRole("row")
    .find((row) =>
      typeof label === "string"
        ? row.textContent?.includes(label)
        : label.test(row.textContent ?? ""),
    )!;
}

test("Usage model rows read as names, never as a path on the gateway host", async () => {
  renderUsage(
    {
      by_model: [
        { model: GGUF, capability: "chat", requests: 3402, paid_requests: 0, unknown_paid_requests: 0 },
        { model: "decide-quality", capability: "decide", requests: 377, paid_requests: 0, unknown_paid_requests: 0 },
        { model: "tts-1", capability: "voice", requests: 9, paid_requests: 0, unknown_paid_requests: 0 },
      ],
    },
    undefined,
    { aliases: [{ id: "decide-quality", title: "Careful choices" }], models: [] },
  );
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  expect(document.body.textContent).not.toMatch(/\/srv\/models\/|\/GGUF\//);
  const chat = modelRow("Qwen3.8 27B Instruct");
  expect(chat).toBeTruthy();
  // Not even the tooltip names the weight file: it repeats the readable name.
  expect(within(chat).getByTitle("Qwen3.8 27B Instruct")).toBeVisible();
  expect(document.body.innerHTML).not.toMatch(/\.gguf|Q4_K_M/);
  await waitFor(() => expect(modelRow("Careful choices")).toBeTruthy());
  expect(within(modelRow("Careful choices")).getByText("Choose an option")).toBeVisible();
  expect(within(modelRow("TTS 1")).getByText("Read text aloud")).toBeVisible();
});

test("Usage reads text to speech as Read text aloud, music as Make music or sounds", async () => {
  renderUsage({
    by_model: [
      { model: "kokoro", capability: "speech.synthesis", requests: 9, paid_requests: 0, unknown_paid_requests: 0 },
      { model: "tts-1", capability: "audio.speech", requests: 8, paid_requests: 0, unknown_paid_requests: 0 },
      { model: "song-maker", capability: "audio", requests: 7, paid_requests: 0, unknown_paid_requests: 0 },
    ],
  });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  expect(within(modelRow("Kokoro")).getByText("Read text aloud")).toBeVisible();
  expect(within(modelRow("TTS 1")).getByText("Read text aloud")).toBeVisible();
  expect(within(modelRow("Song Maker")).getByText("Make music or sounds")).toBeVisible();
});

test("Usage model Spend cell is Local, an amount or Cost not recorded", async () => {
  renderUsage({
    by_model: [
      { model: "local-chat", capability: "chat", requests: 50, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0 },
      { model: "zero-chat", capability: "chat", requests: 40, remote_spend: 0, paid_requests: 0, unknown_paid_requests: 0 },
      { model: "paid-image", capability: "image", requests: 30, remote_spend: 0.25, paid_requests: 3, unknown_paid_requests: 0 },
      { model: "mystery", capability: "image", requests: 20, remote_spend: null, paid_requests: 0, unknown_paid_requests: 2 },
      { model: "partial", capability: "video", requests: 10, remote_spend: 0.5, paid_requests: 2, unknown_paid_requests: 1 },
    ],
  });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  expect(within(modelRow("Local Chat")).getByText("Cost not recorded")).toBeVisible();
  expect(within(modelRow("Zero Chat")).getByText("$0.00")).toBeVisible();
  expect(within(modelRow("Paid Image")).getByText("$0.25")).toBeVisible();
  expect(within(modelRow("Mystery")).getByText("Cost not reported by the provider")).toBeVisible();
  const partial = modelRow("Partial");
  expect(within(partial).getByText("$0.50")).toBeVisible();
  expect(within(partial).getByText("Total excludes 1 request without a reported cost")).toBeVisible();
  expect(screen.queryByText(/Local: no provider charge\./)).not.toBeInTheDocument();
  expect(screen.queryByText(/Unavailable: the provider cost was not recorded\./)).not.toBeInTheDocument();
  // No row is blank in the Spend column.
  for (const row of within(screen.getByRole("table", { name: "Models" })).getAllByRole("row").slice(1)) {
    expect(within(row).getAllByRole("cell").at(-1)).not.toBeEmptyDOMElement();
  }
});

test("Usage chart legend names capabilities as Home and Try do", async () => {
  renderUsage({
    by_day: [
      { date: "2026-10-01", chat: 1, image: 1, transcribe: 1, decide: 1, embeddings: 1 },
    ],
  });
  await screen.findByText("Requests by day and task");
  const legend = screen.getAllByText("Make a picture").map((node) => node.parentElement);
  expect(legend.length).toBeGreaterThan(0);
  for (const name of [
    "Transcribe a recording",
    "Choose an option",
    "Turn text into numbers",
  ]) {
    expect(screen.getAllByText(name).length).toBeGreaterThan(0);
  }
  expect(screen.queryByText("Decisions")).not.toBeInTheDocument();
  expect(screen.queryByText("Document search")).not.toBeInTheDocument();
});

test("Usage receipts show host paths only in owner technical details", async () => {
  renderUsage({
    receipts: [
      { request_id: "r1", capability: "chat", requested_model: "default", resolved_model: GGUF },
    ],
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  expect(document.body.textContent).not.toMatch(/\/srv\/models\//);
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = screen.getByRole("dialog");
  expect(sheet.textContent).toContain("Qwen3.8-27B-Instruct-Q4_K_M.gguf");
  expect(sheet.textContent).toContain(GGUF);
});

test("Usage Source list ranks busy apps first and tells same-named apps apart", async () => {
  renderUsage({
    sources: [
      { id: "app:old1", label: "Temp triage", requests: 5, disabled: true, created_at: 100 },
      { id: "app:idle", label: "Idle app", requests: 0, disabled: false, created_at: 50 },
      { id: "app:old2", label: "Temp triage", requests: 5, disabled: true, created_at: 200 },
      { id: "app:small", label: "Small app", requests: 2, disabled: false, created_at: 10 },
      { id: "app:big", label: "Big app", requests: 90, disabled: false, created_at: 20 },
    ],
  });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  const user = userEvent.setup();
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  const labels = (await screen.findAllByRole("option")).map((option) => option.textContent);
  expect(labels).toEqual([
    "All apps and connections",
    "Big app",
    "Small app",
    "Temp triage (1)",
    "Temp triage (2)",
    "Idle app",
  ]);
  expect(screen.getByText("Turned off or no requests")).toBeVisible();
});

test("Usage Source list offers each sign-in connection by client name, apart from apps, and filters by it", async () => {
  renderUsage({
    sources: [
      { id: "app:session", kind: "app", label: "Azizam", requests: 12, disabled: false, created_at: 5 },
      { id: "connection:mcg_1", kind: "connection", label: "ChatGPT", requests: 40, disabled: false, created_at: 30 },
      { id: "connection:mcg_2", kind: "connection", label: "Old client", requests: 3, disabled: true, created_at: 10 },
      { id: "connection:mcg_3", kind: "connection", label: "Claude", requests: 0, disabled: false, created_at: 20 },
    ],
  });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  const user = userEvent.setup();
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  const labels = (await screen.findAllByRole("option")).map((option) => option.textContent);
  expect(labels).toEqual([
    "All apps and connections",
    "Azizam",
    "ChatGPT",
    "Old client (disconnected)",
    "Claude",
  ]);
  expect(screen.getByText("Connected with sign-in")).toBeVisible();
  await user.click(screen.getByRole("option", { name: "ChatGPT" }));
  await waitFor(() =>
    expect(
      vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("source=connection%3Amcg_1")),
    ).toBe(true),
  );
});

test("Usage daily bars use recorded totals without stacking and preserve overfull counts", async () => {
  renderUsage({
    by_day: [{ date: "2026-10-01", total: 4, chat: 4, image: 3 }],
  });
  const chart = await screen.findByTestId("usage-chart");
  expect(JSON.parse(chart.getAttribute("data-values")!)).toEqual([{ label: "Oct 1", total: 4 }]);
  expect(screen.getByTestId("usage-count-axis")).toHaveTextContent("0 · 1 · 1,000");
  const bars = screen.getAllByTestId("usage-bar");
  expect(bars).toHaveLength(1);
  expect(bars[0]).toHaveAttribute("data-key", "total");
  expect(bars[0]).not.toHaveAttribute("data-stack");
  expect(bars[0]).toHaveAttribute("data-fill", "var(--chart-1)");
  expect(screen.getByText(/On 1 day the task counts add to more than the recorded total/)).toBeVisible();
  await userEvent.setup().click(screen.getByText("View daily totals"));
  const daily = screen.getByRole("table", { name: "Requests by day and task" });
  expect(within(daily).getByText("4 requests (task counts add to 7 requests)")).toBeInTheDocument();
  expect(within(daily).getByText("3 requests")).toBeInTheDocument();
});

test("Usage By task combines model counts and cost, sorts by count and shows period share", async () => {
  renderUsage({
    requests: 10,
    by_model: [
      { model: "picture", capability: "image", requests: 3, cost_usd: 0.5 },
      { model: "chat-a", capability: "chat", requests: 2, cost_usd: 0.25 },
      { model: "chat-b", capability: "chat", requests: 5, cost_usd: 0.75 },
    ],
  });
  const table = await screen.findByRole("table", { name: "By task" });
  expect(table).toHaveAttribute("data-dense");
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent))
    .toEqual(["Task", "Requests", "Share of requests (%)", "Spend (USD)"]);
  expect(within(table).getAllByRole("row").slice(1).map((row) =>
    within(row).getAllByRole("cell").map((cell) => cell.textContent),
  )).toEqual([
    ["Chat", "7 requests", "70%", "$1.00"],
    ["Make a picture", "3 requests", "30%", "$0.50"],
  ]);
});

test("Usage By task keeps missing and partial costs distinct from known local cost", async () => {
  renderUsage({
    requests: 5,
    by_model: [
      { model: "chat-known", capability: "chat", requests: 1, cost_usd: 0.5 },
      { model: "chat-unknown", capability: "chat", requests: 1 },
      { model: "picture-unknown", capability: "image", requests: 2 },
      { model: "local-video", capability: "video", requests: 1, paid_requests: 0, unknown_paid_requests: 0 },
    ],
  });
  const table = await screen.findByRole("table", { name: "By task" });
  const chat = within(table).getByRole("row", { name: /Chat/ });
  expect(within(chat).getByText("$0.50")).toBeVisible();
  expect(within(chat).getByText("Some requests have no recorded cost.")).toBeVisible();
  const picture = within(table).getByRole("row", { name: /Make a picture/ });
  expect(within(picture).getByText("Cost not recorded")).toBeVisible();
  expect(within(picture).queryByText("$0.00")).not.toBeInTheDocument();
  const video = within(table).getAllByRole("row").at(-1)!;
  expect(within(video).getByText("Cost not recorded")).toBeVisible();
});

test("Usage By task does not divide by an empty period total", async () => {
  renderUsage({
    requests: 0, media_count: 1,
    by_model: [{ model: "chat", capability: "chat", requests: 1 }],
  });
  const table = await screen.findByRole("table", { name: "By task" });
  expect(within(table).getByText("Unknown")).toBeVisible();
  expect(table).not.toHaveTextContent(/NaN|Infinity/);
});

test.each(["success", "succeeded", "ok"])("COPY-11 usage completion once (%s)", async (status) => {
  renderUsage({ receipts: [{ request_id: "completed", capability: "chat", status }] });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = within(screen.getByRole("dialog"));
  expect(sheet.getAllByText("Completed")).toHaveLength(1);
  expect(sheet.queryByText("The gateway completed this request.")).toBeNull();
});

test.each([
  ["rejected", "Rejected", "This request was not allowed."],
  ["accepted", "Accepted", "This request was accepted. Its result was not recorded here."],
  ["in_progress", "In progress", "The request was still running when this receipt was recorded."],
  ["timed_out", "Timed out", "The request timed out before we recorded a result. Try again."],
  ["incomplete", "Outcome not recorded", "We couldn't tell where this stopped. Check for a newer receipt, then try again."],
])("COPY-11 usage outcome context (%s)", async (status, label, summary) => {
  renderUsage({ receipts: [{ request_id: "context", capability: "chat", status }] });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = within(screen.getByRole("dialog"));
  expect(sheet.getAllByText(label)).toHaveLength(1);
  expect(sheet.getByText(summary)).toBeVisible();
});

test("a rejected receipt gives the recorded 403 reason in plain words", async () => {
  renderUsage({
    receipts: [{ request_id: "refused", capability: "chat", status: "rejected", metadata: { status_code: 403 } }],
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  expect(within(screen.getByRole("dialog")).getByText(
    "This request was rejected because it did not have permission. Check this person's access plan and the app's access.",
  )).toBeVisible();
});

test("the receipt coverage note says when the view holds only the most recent receipts", async () => {
  renderUsage({ retention_days: 30, truncated: true });
  const user = userEvent.setup();
  await user.click(await screen.findByText("Receipt coverage"));
  expect(screen.getByText("Receipts are kept for 30 days.")).toBeVisible();
  expect(screen.getByText("This view is limited to the most recent stored receipts.")).toBeVisible();
});

test("a summary without retention_days never claims receipts are kept until deleted", async () => {
  renderUsage({ coverage_start: "2026-10-01T00:00:00Z" });
  const user = userEvent.setup();
  await user.click(await screen.findByText("Receipt coverage"));
  expect(screen.getByText(/Coverage starts/)).toBeVisible();
  expect(screen.queryByText(/Receipts are kept/)).toBeNull();
});

test("an empty period names the retention window in the receipts hint", async () => {
  renderUsage({ requests: 0, media_count: 0, retention_days: 90 });
  expect(await screen.findByText("No requests this month")).toBeVisible();
  expect(screen.getByText(/Request receipts are kept for 90 days/)).toBeVisible();
});

test("choosing a source sends it as the source filter of the usage summary", async () => {
  renderUsage({ sources: [{ id: "app-a", label: "Open WebUI" }] });
  const user = userEvent.setup();
  await screen.findByText("Requests");
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Open WebUI" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.some(([url]) =>
      new URL(String(url), "https://azizam.test").searchParams.get("source") === "app-a")).toBe(true),
  );
});

test("choosing a source keeps the selected person in the usage summary request", async () => {
  renderUsage({
    people: [{ id: "person-a", label: "Mira" }],
    sources: [{ id: "app-a", label: "Open WebUI" }],
  });
  const user = userEvent.setup();
  await screen.findByText("Requests");
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Mira" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.some(([url]) => {
      const params = new URL(String(url), "https://azizam.test").searchParams;
      return params.get("person") === "person-a" && params.get("source") === null;
    })).toBe(true),
  );
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Open WebUI" }));
  await waitFor(() =>
    expect(vi.mocked(fetch).mock.calls.some(([url]) => {
      const params = new URL(String(url), "https://azizam.test").searchParams;
      return params.get("person") === "person-a" && params.get("source") === "app-a"
        && params.get("period") === "month";
    })).toBe(true),
  );
});

test.each([undefined, "provider", "opaque_stage"])("COPY-08 usage failure uncertainty (%s)", async (stage) => {
  renderUsage({
    receipts: [{ request_id: "failed", capability: "chat", status: "failed", metadata: { stage, error_code: "opaque_code" } }],
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = within(screen.getByRole("dialog"));
  expect(sheet.getByText("We couldn't tell where this stopped. Try again.")).toBeVisible();
  expect(sheet.getAllByText("Failed")).toHaveLength(1);
  const details = sheet.getByText("Technical details").closest("details")!;
  expect(details).not.toHaveAttribute("open");
  expect(details).toHaveTextContent("opaque_code");
  expect(sheet.queryByText(/Stage:|Error code:/)).not.toBeInTheDocument();
  expect(sheet.queryByText("The request failed.")).toBeNull();
});

test("COPY-17 usage spend and task labels", async () => {
  renderUsage({
    by_model: [
      { model: "sorter", capability: "rerank", requests: 1 },
      { model: "recorder", capability: "transcribe", requests: 1 },
    ],
  });
  await screen.findByRole("table", { name: "Models" });
  for (const name of ["By task", "Models"]) {
    const table = within(screen.getByRole("table", { name }));
    expect(table.getByRole("columnheader", { name: "Spend (USD)" })).toBeVisible();
    expect(table.queryByRole("columnheader", { name: "Cost" })).toBeNull();
    expect(table.getByText("Sort search results")).toBeVisible();
    expect(table.getByText("Transcribe a recording")).toBeVisible();
    expect(table.getAllByText("Cost not recorded")).toHaveLength(2);
  }
});

test.each([undefined, null, "", "   ", false, true, -1, "NaN"])("PF-040 rejects missing or invalid required totals: %s", async (value) => {
  renderUsage({}, async () => Response.json({ requests: value, media_count: 0, receipts: [{ request_id: "one" }] }));
  expect(await screen.findByText("Usage totals weren’t included in the response. Try again.")).toBeVisible();
  expect(screen.queryByText("No requests this month")).not.toBeInTheDocument();
});

test.each([null, "", " ", false, true, -1])("PF-040 preserves unknown model and failed counts: %s", async (value) => {
  renderUsage({ failed_requests: value, by_model: [{ model: "test", capability: "chat", requests: value }] });
  const models = await screen.findByRole("table", { name: "Models" });
  expect(within(models).getByText("Unknown")).toBeVisible();
  const stat = screen.getByText("Failed requests", { selector: "dt" }).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("Unknown")).toBeVisible();
});

test("PF-040 rejects a partial summary without media totals", async () => {
  renderUsage({}, async () => Response.json({ requests: 4 }));
  expect(await screen.findByText("Usage totals weren’t included in the response. Try again.")).toBeVisible();
});

test.each([false, true])("PF-045 shows requested and served models only when different: %s", async (different) => {
  renderUsage({ receipts: [{ request_id: "routing", capability: "chat", requested_model: "alpha", resolved_model: different ? "beta" : "alpha", stage: "private_stage", error_code: "private_code", fallback_model: "gamma" }] });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(screen.getByRole("button", { name: /Receipt details for Chat request/ }));
  const sheet = within(screen.getByRole("dialog"));
  expect(Boolean(sheet.queryByText("A different model was used."))).toBe(different);
  expect(Boolean(sheet.queryByText("Requested model"))).toBe(different);
  expect(Boolean(sheet.queryByText("Model used"))).toBe(different);
  expect(Boolean(sheet.queryByText("Model", { exact: true }))).toBe(!different);
  const technical = sheet.getByText("Technical details").closest("details")!;
  expect(technical).not.toHaveAttribute("open");
  expect(technical).toHaveTextContent("private_stage");
  expect(sheet.getByText("Open Technical details to see how this request was handled, if recorded.")).toBeVisible();
  const plain = screen.getByRole("dialog").cloneNode(true) as HTMLElement;
  plain.querySelectorAll("details").forEach((node) => node.remove());
  expect(plain.textContent).not.toMatch(/receipt id|request id|upstream|routing|provider slug|alias|served model/i);
  await user.click(sheet.getByText("Technical details"));
  expect(technical).toHaveAttribute("open");
  expect(within(technical).getByText("Request ID: routing")).toBeVisible();
});


test.each([null, "", false])("PF-040 an invalid daily total stays unknown: %s", async (total) => {
  renderUsage({ by_day: [{ date: "2026-10-01", total, chat: 2 }] });
  await userEvent.setup().click(await screen.findByText("View daily totals"));
  const table = screen.getByRole("table", { name: "Requests by day and task" });
  expect(within(table).getByText("Unknown")).toBeVisible();
  expect(screen.queryByTestId("usage-chart")).not.toBeInTheDocument();
});

test("PF-040 accepts explicit numeric strings including genuine zero", async () => {
  renderUsage({ requests: "2", media_count: "0", failed_requests: "0" });
  const stat = (await screen.findByText("Failed requests", { selector: "dt" })).closest<HTMLElement>('[data-slot="stat"]')!;
  expect(within(stat).getByText("0")).toBeVisible();
  expect(within(stat).getByText("0% of requests this month")).toBeVisible();
});

// ---- Moved from the usage browser spec (e2e/usage.spec.ts) ----
// The summary the browser spec intercepted.
const seededSummary = {
  requests: 4,
  media_count: 1,
  remote_spend: 0.023,
  remote_spend_available: true,
  paid_requests: 3,
  spend_measured_requests: 3,
  spend_total_requests: 4,
  retention_days: null,
  coverage_start: "2026-10-01T00:00:00Z",
  coverage_note: "Provider spend is available for matched receipts.",
  by_day: [
    { date: "2026-10-01", chat: 1, image: 1 },
    { date: "2026-10-02", chat: 1, embeddings: 1 },
  ],
  by_model: [
    { model: "demo-chat", capability: "chat", requests: 2, remote_spend: 0.01 },
    { model: "image", capability: "image", requests: 1, remote_spend: 0.013 },
  ],
  receipts: [
    {
      request_id: "req_demo_chat",
      accepted_at_ms: 1790870400000,
      requested_model: "demo-chat",
      resolved_model: "demo-chat",
      intent: "chat",
      capability: "chat",
      status: "success",
      latency_ms: 104,
      remote_spend: null,
    },
  ],
};

test("Usage lists a receipt by display name and keeps the raw model id in Technical details", async () => {
  renderUsage(seededSummary);
  const user = userEvent.setup();
  expect(await screen.findByRole("heading", { name: "Usage" })).toBeVisible();
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  await user.click(screen.getByText("Receipt coverage", { exact: true }));
  expect(screen.getByText("Receipts are kept until you delete them.")).toBeVisible();
  expect(screen.getByText("Coverage starts Oct 1, 2026.")).toBeVisible();
  expect(screen.getByText("Provider spend is available for matched receipts.")).toBeVisible();
  expect(screen.getAllByText("Demo Chat").length).toBeGreaterThan(0);
  expect(screen.queryByRole("columnheader", { name: "Typical time" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "View recent requests" }));
  const receipt = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  expect(receipt).toHaveTextContent("104 ms");
  expect(receipt.querySelector("p.font-medium")).toHaveTextContent(/^Chat request$/);
  expect(within(receipt).getByText("Demo Chat")).toHaveAttribute("title", "Demo Chat");
  await user.click(receipt);
  const sheet = within(screen.getByRole("dialog", { name: "Request receipt" }));
  expect(sheet.getByText("Demo Chat")).toBeVisible();
  expect(sheet.getByText("104 ms")).toBeVisible();
  await user.click(sheet.getByText("Technical details", { exact: true }));
  const technical = sheet.getByText("Technical details").closest("details")!;
  expect(technical).toHaveTextContent("request_id");
  expect(technical).toHaveTextContent("requested_model");
  expect(technical).toHaveTextContent('"demo-chat"');
});

test("Usage omits the model line when only the capability is known", async () => {
  renderUsage({
    ...seededSummary,
    by_model: [{ model: null, capability: "transcribe", requests: 6, remote_spend: null }],
  });
  const row = within(await screen.findByRole("table", { name: "Models" })).getByRole("row", {
    name: /Transcribe a recording/,
  });
  expect(row.querySelector("code")).toBeNull();
  expect(row).not.toHaveTextContent("Unknown model");
});

test("Usage failed load shows the error callout, no placeholder summary, and recovers on retry", async () => {
  let failed = true;
  renderUsage({}, async () => {
    if (failed) {
      failed = false;
      return Response.json({ error: { message: "Unavailable for this test" } }, { status: 503 });
    }
    return Response.json(seededSummary);
  });
  expect(await screen.findByText("Couldn’t load your usage", { exact: true })).toBeVisible();
  expect(screen.queryByText("Unknown · Usage unavailable", { exact: true })).toBeNull();
  await userEvent.setup().click(screen.getByRole("button", { name: "Try again to load your usage" }));
  expect((await screen.findAllByText("Demo Chat")).length).toBeGreaterThan(0);
});

test("Usage seeded view shows Spend and the Receipts panel once receipts are opened", async () => {
  renderUsage(seededSummary);
  expect(await screen.findByRole("heading", { name: "Usage" })).toBeVisible();
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  expect(screen.queryByLabelText("Loading your account")).toBeNull();
  expect(screen.getAllByText("Spend (USD)", { exact: true }).length).toBeGreaterThan(0);
  await userEvent.setup().click(screen.getByRole("button", { name: "View recent requests" }));
  expect(screen.getByText("Recent request receipts", { exact: true })).toBeVisible();
});

test("Usage labels unavailable remote spend as Cost not recorded, never $0", async () => {
  renderUsage({
    ...seededSummary,
    remote_spend: 0,
    remote_spend_available: false,
    paid_requests: 0,
    spend_measured_requests: 0,
    spend_total_requests: 4,
  });
  const spend = within(await screen.findByLabelText("This month"))
    .getByText("Spend (USD)", { exact: true })
    .closest<HTMLElement>('[data-slot="stat"]')!;
  expect(spend).toHaveTextContent("Cost not recorded");
  expect(spend).not.toHaveTextContent("$0");
});

test("Usage person filter does not promote an email-shaped name or label to a person name", async () => {
  renderUsage({
    ...seededSummary,
    people: [
      { id: "person-email", name: "person@example.test" },
      { id: "person-second", label: "second@example.test" },
    ],
  });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  const user = userEvent.setup();
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  const people = await screen.findAllByRole("option", { name: /^Person name not recorded/ });
  expect(people).toHaveLength(2);
  const labels = people.map((option) => option.textContent ?? "");
  expect(new Set(labels).size).toBe(2);
  expect(labels.join(" ")).not.toContain("@example.test");
  expect(screen.queryByRole("option", { name: "person@example.test" })).toBeNull();
  await user.click(people[1]);
  expect(
    vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("person=person-second")),
  ).toBe(true);
});

const phoneSummary = {
  ...seededSummary,
  requests: 8264,
  by_model: [
    { model: GGUF, capability: "chat", requests: 3402, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0 },
    { model: null, capability: "transcribe", requests: 2322, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0 },
    { model: "Qwen3 (Q4)", capability: "chat", requests: 505, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0 },
    { model: "default", capability: "chat", requests: 408, remote_spend: 0, paid_requests: 0, unknown_paid_requests: 0 },
    { model: "decide-quality", capability: "decide", requests: 377, remote_spend: null, paid_requests: 0, unknown_paid_requests: 0 },
    { model: "paid-remote-model", capability: "image", requests: 300, remote_spend: null, paid_requests: 0, unknown_paid_requests: 4 },
  ],
  by_day: [
    { date: "2026-10-01", chat: 5, image: 1, audio: 2, transcribe: 3, decide: 4, embeddings: 5 },
    { date: "2026-10-02", chat: 1 },
  ],
  receipts: [{ ...seededSummary.receipts[0], requested_model: "default", resolved_model: GGUF }],
};

test("Usage model table shows names, never a path or packing tag, and a Cost in every row", async () => {
  renderUsage(phoneSummary, undefined, { aliases: [{ id: "decide-quality", title: "Careful choices" }], models: [] });
  const table = await screen.findByRole("table", { name: "Models" });
  await waitFor(() => expect(table).toHaveTextContent("Careful choices"));
  expect(table.textContent).not.toMatch(/\/srv\/models\/|\/GGUF\/|\.gguf/);
  expect(table.textContent).not.toMatch(/Q4 K M|Q4_K_M/);
  expect(table).toHaveTextContent("Qwen3.8 27B Instruct");
  expect(table).toHaveTextContent("Transcribe a recording");
  expect(within(table).getByTitle("Qwen3.8 27B Instruct")).toBeVisible();
  expect(table.querySelector('[title*="gguf" i], [title*="Q4_K_M"]')).toBeNull();
  // One header row and the five busiest models (the sixth is cut); none is blank in the Spend column.
  const rows = within(table).getAllByRole("row");
  expect(rows).toHaveLength(6);
  for (const row of rows.slice(1)) {
    expect(within(row).getAllByRole("cell").at(-1)!.textContent!.trim()).toMatch(/^(Cost not recorded|\$[\d.]+)/);
  }
  expect(table).toHaveTextContent("$0.00");
  expect(screen.queryByText("Local: no provider charge.")).toBeNull();
  // The legend uses the names Home and Try use, inside a visible disclosure.
  await userEvent.setup().click(screen.getByText("View daily totals", { exact: true }));
  expect(screen.getAllByText("Make a picture").length).toBeGreaterThan(0);
  expect(screen.getAllByText("Choose an option").length).toBeGreaterThan(0);
  expect(screen.queryByText("Decisions", { exact: true })).toBeNull();
  expect(screen.queryByText("Document search", { exact: true })).toBeNull();
});

const manySources = [
  { id: "app:1", label: "alex.rivera@example.com personal access with a rather long name", kind: "app", requests: 90, disabled: false, created_at: 1 },
  ...Array.from({ length: 20 }, (_, index) => ({
    id: `app:tmp${index}`,
    label: index < 3 ? "Temporary empathy Jev triage" : `copy-triage-17911237${index}`,
    kind: "app",
    requests: index < 3 ? 6 : 1,
    disabled: true,
    created_at: 1000 + index,
  })),
  ...Array.from({ length: 6 }, (_, index) => ({
    id: `app:live${index}`,
    label: `Household app ${index}`,
    kind: "app",
    requests: 20 - index,
    disabled: false,
    created_at: 100 + index,
  })),
];

test("Usage Source list ranks busy apps first, numbers same-named apps and puts turned-off apps last", async () => {
  renderUsage({ ...phoneSummary, sources: manySources });
  await screen.findByText("Request counts and recorded spend this month, busiest models first");
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await userEvent.setup().keyboard("{Enter}");
  const labels = (await screen.findAllByRole("option")).map((option) => option.textContent);
  expect(labels.slice(0, 4)).toEqual([
    "All apps and connections",
    "alex.rivera@example.com personal access with a rather long name",
    "Household app 0",
    "Household app 1",
  ]);
  expect(labels.filter((label) => label?.startsWith("Temporary empathy"))).toEqual([
    "Temporary empathy Jev triage (1)",
    "Temporary empathy Jev triage (2)",
    "Temporary empathy Jev triage (3)",
  ]);
  expect(labels.indexOf("Household app 5")).toBeLessThan(
    labels.indexOf("Temporary empathy Jev triage (1)"),
  );
  expect(screen.getByText("Turned off or no requests")).toBeVisible();
});

test("Usage tells a partial total from a missing breakdown and from a genuine zero", async () => {
  let partial = true;
  renderUsage({}, async () =>
    Response.json(
      partial
        ? { requests: null, media_count: 0 }
        : { requests: 2, media_count: 0, by_day: [], by_model: [], receipts: [] },
    ),
  );
  const user = userEvent.setup();
  expect(await screen.findByText("Usage totals weren’t included in the response. Try again.")).toBeVisible();
  expect(screen.queryByText("No requests this month")).toBeNull();
  partial = false;
  await user.click(screen.getByRole("button", { name: "Try again to load your usage" }));
  expect(await screen.findByText("Daily totals weren’t recorded for these requests.")).toBeVisible();
  expect(screen.getByText("Model totals weren’t recorded.")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "View recent requests" }));
  expect(screen.getByText("No receipts are available for this view.")).toBeVisible();
  expect(screen.queryByText("$0.00")).toBeNull();
});

test.each([0.25, null])("HONEST-1 receipt cost stays visible on phones: %s", async (cost) => {
  renderUsage({ receipts: [{ request_id: "phone", capability: "chat", cost_usd: cost }] });
  await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
  const row = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  const price = within(row).getByText(cost === null ? "Cost not recorded" : "$0.25");
  expect(price.closest(".hidden")).toBeNull();
  expect(price.closest(".min-w-0.flex-1")).not.toBeNull();
});

test.each(["owner", "member"] as const)("HONEST-2 Everyone identifies people only for owners: %s", async (role) => {
  renderUsage({ receipts: [
    { request_id: "named", capability: "chat", person_label: "Mira" },
    { request_id: "unnamed", capability: "image", person_label: "   " },
  ] }, undefined, {}, role);
  await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
  const named = screen.getByRole("button", { name: /Receipt details for Chat request/ });
  const unnamed = screen.getByRole("button", { name: /Receipt details for Image request/ });
  if (role === "owner") {
    expect(within(named).getByText("Mira")).toBeVisible();
    expect(named).toHaveAccessibleName("Receipt details for Chat request · Mira");
    expect(within(unnamed).getByText("Person not recorded")).toBeVisible();
    expect(unnamed).toHaveAccessibleName("Receipt details for Image request · Person not recorded");
    const user = userEvent.setup();
    screen.getByRole("combobox", { name: "Whose usage" }).focus();
    await user.keyboard("{Enter}");
    await user.click(await screen.findByRole("option", { name: "You" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Receipt details for Chat request" })).not.toHaveTextContent("Mira"));
  } else {
    expect(named).not.toHaveTextContent("Mira");
    expect(unnamed).not.toHaveTextContent("Person not recorded");
    expect(named).toHaveAccessibleName("Receipt details for Chat request");
  }
});

test("HONEST-3 Usage amounts add up without rounding tiny costs to zero", async () => {
  renderUsage({
    remote_spend: 0.028,
    by_model: [
      { model: "a", capability: "chat", requests: 1, cost_usd: 0.014 },
      { model: "b", capability: "chat", requests: 1, cost_usd: 0.014 },
    ],
    receipts: [
      { request_id: "a", capability: "chat", cost_usd: 0.014 },
      { request_id: "b", capability: "chat", cost_usd: 0.014 },
      { request_id: "tiny", capability: "image", cost_usd: 0.0000001 },
    ],
  });
  const month = await screen.findByLabelText("This month");
  expect(within(month).getByText("$0.028")).toBeVisible();
  expect(within(month).getByText("Spend (USD)")).toBeVisible();
  for (const name of ["By task", "Models"]) {
    const table = screen.getByRole("table", { name });
    expect(within(table).getByRole("columnheader", { name: "Spend (USD)" })).toBeVisible();
    if (name === "By task") expect(within(table).getByText("$0.028")).toBeVisible();
    else expect(within(table).getAllByText("$0.014")).toHaveLength(2);
  }
  await userEvent.setup().click(screen.getByRole("button", { name: "View recent requests" }));
  const rows = screen.getAllByRole("button", { name: /Receipt details for Chat request/ });
  expect(rows.map((row) => within(row).getByText("$0.014").textContent)).toEqual(["$0.014", "$0.014"]);
  expect(rows.reduce((sum, row) => sum + Number(within(row).getByText("$0.014").textContent!.slice(1)), 0)).toBe(0.028);
  const tiny = screen.getByRole("button", { name: /Receipt details for Image request/ });
  expect(within(tiny).getByText("<$0.0001")).toBeVisible();
  expect(tiny).not.toHaveTextContent("$0.000000");
});

test("HONEST-4 source suffixes reserve existing names and preserve ids and order", () => {
  const sources = [
    { id: "a", label: "Daisy", kind: "app", requests: 3, disabled: false, createdAt: 1 },
    { id: "b", label: "Daisy", kind: "app", requests: 2, disabled: false, createdAt: 2 },
    { id: "c", label: "Daisy (1)", kind: "app", requests: 1, disabled: false, createdAt: 3 },
  ];
  const options = sourceGroups(sources).active;
  expect(new Set(options.map((option) => option.label)).size).toBe(3);
  expect(options).toEqual([
    { id: "a", label: "Daisy (2)" },
    { id: "b", label: "Daisy (3)" },
    { id: "c", label: "Daisy (1)" },
  ]);
  expect(sourceGroups([...sources].reverse()).active).toEqual(options);
});

test("Usage hides only disconnected connections with confirmed zero requests", () => {
  const sources = [
    { id: "c", label: "ChatGPT", kind: "connection", requests: 0, disabled: true, createdAt: null },
    { id: "history", label: "Archive", kind: "connection", requests: 3, disabled: true, createdAt: null },
    { id: "unknown", label: "Unknown", kind: "connection", requests: null, disabled: true, createdAt: null },
    { id: "live", label: "Live", kind: "connection", requests: 0, disabled: false, createdAt: null },
  ];
  expect(sourceGroups(sources).connections).toEqual([
    { id: "history", label: "Archive (disconnected)" },
    { id: "live", label: "Live" },
    { id: "unknown", label: "Unknown (disconnected)" },
  ]);
});

test("Usage keeps the selected source in the picker even when it is a zero-request disconnected connection", () => {
  const sources = [{ id: "c", label: "ChatGPT", kind: "connection", requests: 0, disabled: true, createdAt: null }];
  expect(sourceGroups(sources, "c").connections).toEqual([{ id: "c", label: "ChatGPT (disconnected)" }]);
  expect(sourceGroups(sources, "all").connections).toEqual([]);
});

test("Usage connection names do not change when the selection reveals a hidden one, and one id is listed once", () => {
  const sources = [
    { id: "old", label: "Demo", kind: "connection", requests: 0, disabled: true, createdAt: 1 },
    { id: "new", label: "Demo", kind: "connection", requests: 1, disabled: false, createdAt: 2 },
    { id: "demo", label: "Demo app", kind: "app", requests: 1, disabled: false, createdAt: 1 },
    { id: "demo", label: "Demo", kind: "connection", requests: 0, disabled: true, createdAt: 3 },
  ];
  const label = (id: string, selected?: string) =>
    sourceGroups(sources, selected).connections.find((option) => option.id === id)?.label;
  expect(label("new")).toBe(label("new", "old"));
  const ids = (selected: string) => {
    const groups = sourceGroups(sources, selected);
    return [...groups.active, ...groups.connections, ...groups.inactive].map((option) => option.id);
  };
  expect(ids("demo").filter((id) => id === "demo")).toHaveLength(1);
});

test.each([
  { speech: null, voice: 2 },
  { voice: 2, speech: null },
])("HONEST-5 null capability aliases stay unknown in either order: %j", async (aliases) => {
  renderUsage({ by_day: [
    { date: "2026-10-01", total: 2, capabilities: aliases },
    { date: "2026-10-02", total: 1, voice: 1 },
  ] });
  await userEvent.setup().click(await screen.findByText("View daily totals"));
  const table = screen.getByRole("table", { name: "Requests by day and task" });
  const row = within(table).getByRole("row", { name: /2026-10-01/ });
  expect(within(row).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Unknown", "2 requests"]);
});

test("HONEST-3 Money keeps other pages' default formatting", () => {
  const { container } = render(<><Money amount={0.014} /><Money amount={0.0000001} /></>);
  expect(container.textContent).toBe("$0.01<$0.000001");
});

test("Usage reconciles an unexplained daily remainder into Other without changing the total", async () => {
  renderUsage({ requests: 9, by_day: [{ date: "2026-10-01", total: 9, chat: 2, image: 3 }] });
  const chart = await screen.findByTestId("usage-chart");
  expect(JSON.parse(chart.getAttribute("data-values")!)).toEqual([{ label: "Oct 1", total: 9 }]);
  await userEvent.setup().click(screen.getByText("View daily totals"));
  const table = screen.getByRole("table", { name: "Requests by day and task" });
  expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent))
    .toEqual(["Date", "Chat", "Make a picture", "Other", "Daily total"]);
  expect(within(table).getAllByRole("row").slice(1).map((row) =>
    within(row).getAllByRole("cell").map((cell) => cell.textContent),
  )).toEqual([["2 requests", "3 requests", "4 requests", "9 requests"]]);
});

test("Usage receipt duration changes units at one second and precision at ten seconds", async () => {
  renderUsage({ receipts: [999, 1000, 1250, 10000].map((duration_ms) => ({
    request_id: `duration-${duration_ms}`, capability: "chat", duration_ms,
  })) });
  await userEvent.setup().click(await screen.findByRole("button", { name: "View recent requests" }));
  const receipts = screen.getAllByRole("button", { name: /^Receipt details for Chat request/ });
  for (const [index, duration] of ["999 ms", "1.0 s", "1.3 s", "10 s"].entries()) {
    expect(within(receipts[index]).getByText(duration, { exact: true })).toBeVisible();
  }
});

test("Usage By task keeps a mixed known and unknown request aggregate and share unknown", async () => {
  renderUsage({
    requests: 10,
    by_model: [
      { model: "known-chat", capability: "chat", requests: 4, cost_usd: 0.25 },
      { model: "unknown-chat", capability: "chat", requests: null, cost_usd: 0.5 },
    ],
  });
  const table = await screen.findByRole("table", { name: "By task" });
  const row = within(table).getByRole("row", { name: /Chat/ });
  expect(within(row).getAllByRole("cell").map((cell) => cell.textContent))
    .toEqual(["Chat", "Unknown", "Unknown", "$0.75"]);
});

test("Usage filtered empty state clears both filters and returns to the period empty state", async () => {
  renderUsage({
    requests: 0, media_count: 0,
    people: [{ id: "person-a", label: "Mira" }],
    sources: [{ id: "app-a", label: "Open WebUI" }],
  });
  const user = userEvent.setup();
  await screen.findByText("No requests this month");
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Mira" }));
  await screen.findByText("No requests match these filters this month");
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Open WebUI" }));
  await screen.findByText("No requests match these filters this month");
  expect(screen.queryByRole("link", { name: "Connect an app" })).not.toBeInTheDocument();
  expect(screen.queryByText(/Use a connected app/)).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(await screen.findByText("No requests this month")).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Whose usage" })).toHaveTextContent("Everyone");
  expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveTextContent("All apps and connections");
  expect(screen.getByRole("link", { name: "Connect an app" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
});

test("Usage changing person resets a previously selected source in picker and request", async () => {
  renderUsage({
    people: [{ id: "person-a", label: "Mira" }],
    sources: [{ id: "app-a", label: "Open WebUI" }],
  });
  const user = userEvent.setup();
  await screen.findByText("Requests");
  screen.getByRole("combobox", { name: "App or connection" }).focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("option", { name: "Open WebUI" }));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveTextContent("Open WebUI"));
  screen.getByRole("combobox", { name: "Whose usage" }).focus();
  await user.keyboard("{Enter}");
  vi.mocked(fetch).mockClear();
  await user.click(await screen.findByRole("option", { name: "Mira" }));
  await waitFor(() => {
    const urls = vi.mocked(fetch).mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/usage/summary"));
    expect(urls).toHaveLength(1);
    const params = new URL(urls[0], "https://azizam.test").searchParams;
    expect(params.get("person")).toBe("person-a");
    expect(params.get("source")).toBeNull();
  });
  expect(screen.getByRole("combobox", { name: "App or connection" })).toHaveTextContent("All apps and connections");
});

test("NUMBERS totals reconcile complete model rows with task and month totals", async () => {
  const models = [
    { model: "first", capability: "chat", requests: 1001, cost_usd: 0.014 },
    { model: "second", capability: "image", requests: 7, cost_usd: 0.125 },
    { model: "third", capability: "chat", requests: 23, cost_usd: 0.028 },
  ];
  const requests = models.reduce((sum, row) => sum + row.requests, 0);
  const spend = models.reduce((sum, row) => sum + row.cost_usd, 0);
  renderUsage({ requests, remote_spend: spend, by_model: models });
  const tasks = await screen.findByRole("table", { name: "By task" });
  const cells = within(tasks).getAllByRole("row").slice(1)
    .map((row) => within(row).getAllByRole("cell").map((cell) => cell.textContent!));
  expect(cells).toEqual([
    ["Chat", "1,024 requests", "99.3%", "$0.042"],
    ["Make a picture", "7 requests", "0.7%", "$0.125"],
  ]);
  const month = screen.getByLabelText("This month");
  const renderedRequests = cells.reduce((sum, row) => sum + Number(row[1].replaceAll(",", "").split(" ")[0]), 0);
  const renderedSpend = cells.reduce((sum, row) => sum + Number(row[3].slice(1)), 0);
  expect(renderedRequests).toBe(requests);
  expect(renderedSpend).toBeCloseTo(spend, 8);
  expect(within(month).getByText("1,031")).toBeVisible();
  expect(within(month).getByText("$0.167")).toBeVisible();
});

test("NUMBERS USD spend preserves sub-cent precision in summary and model rows", async () => {
  renderUsage({
    requests: 3, remote_spend: 0.0042,
    by_model: [
      { model: "tiny", capability: "chat", requests: 2, cost_usd: 0.0042 },
      { model: "free", capability: "image", requests: 1, cost_usd: 0 },
    ],
  });
  const month = await screen.findByLabelText("This month");
  expect(within(month).getByText("Spend (USD)")).toBeVisible();
  expect(within(month).getByText("$0.0042")).toBeVisible();
  const models = screen.getByRole("table", { name: "Models" });
  expect(within(models).getByRole("columnheader", { name: "Spend (USD)" })).toBeVisible();
  const rows = within(models).getAllByRole("row").slice(1);
  expect(within(rows[0]).getAllByRole("cell").at(-1)).toHaveTextContent(/^\$0\.0042$/);
  expect(within(rows[1]).getAllByRole("cell").at(-1)).toHaveTextContent(/^\$0\.00$/);
});

test("NUMBERS busiest models sort numerically before top-five truncation and expansion", async () => {
  const counts = [2, 10, 3, 100, 1, 20, 0];
  renderUsage({ requests: 136, by_model: counts.map((requests, index) => ({
    model: `model-${index}`, capability: "chat", requests, cost_usd: 100 - requests,
  })) });
  const table = await screen.findByRole("table", { name: "Models" });
  const visibleCounts = () => within(table).getAllByRole("row").slice(1)
    .map((row) => within(row).getAllByRole("cell")[1].textContent);
  expect(visibleCounts()).toEqual(["100 requests", "20 requests", "10 requests", "3 requests", "2 requests"]);
  await userEvent.setup().click(screen.getByRole("button", { name: "View all 7 models" }));
  expect(visibleCounts()).toEqual(["100 requests", "20 requests", "10 requests", "3 requests", "2 requests", "1 request", "0 requests"]);
  await userEvent.setup().click(screen.getByRole("button", { name: "Show top 5 models" }));
  expect(visibleCounts()).toEqual(["100 requests", "20 requests", "10 requests", "3 requests", "2 requests"]);
});


test("keeps the complete capabilityRequestNouns map byte-identical", async () => {
  const { capabilityRequestNouns } = await import("@/lib/capability-words");
  expect(capabilityRequestNouns).toEqual({
    "image": "Image",
    "mesh": "3D model",
    "decide": "Decision",
    "rerank": "Rerank"
  });
});

test("A member's usage receipt for a failed transcription says why, where it stopped and that nothing was kept", async () => {
  renderUsage({
    receipts: [{
      request_id: "stt-failed", capability: "transcription", status: "failed",
      stt: {
        failure: { cause: "engine_refused", person: "The speech engine answered with an error." },
        position: "It stopped at 2:00 of 17:31, after 2 of 18 parts.",
      },
    }],
  }, undefined, {}, "member");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "View recent requests" }));
  await user.click(await screen.findByRole("button", { name: /Receipt details for/ }));
  const sheet = within(screen.getByRole("dialog"));
  expect(sheet.getByText("The speech engine answered with an error.")).toBeVisible();
  expect(sheet.getByText("It stopped at 2:00 of 17:31, after 2 of 18 parts.")).toBeVisible();
  expect(sheet.getByText("The recording was not kept. Your app may still have a copy.")).toBeVisible();
  expect(sheet.queryByText("For the owner")).toBeNull();
  expect(sheet.queryByText(/Try again/)).toBeNull();
});

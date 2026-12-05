import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";
import App from "@/App";
import type { AiMetrics } from "@/api/metrics";
import { useAuthStore } from "@/stores/auth";
import { METRICS } from "@/test/msw/handlers";
import { setupMswServer } from "@/test/msw/lifecycle";
import { server } from "@/test/msw/server";

setupMswServer();

function renderAt(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  useAuthStore.getState().logout();
});

describe("MetricsPage", () => {
  it("is public and shows the headline numbers", async () => {
    renderAt("/metrics");
    expect(
      await screen.findByRole("heading", { level: 1, name: "Live AI metrics" }),
    ).toBeInTheDocument();
    const stats = await screen.findByText("Generations");
    const grid = stats.closest("dl")!;
    expect(within(grid).getByText("42")).toBeInTheDocument();
    expect(within(grid).getByText("1.8 s")).toBeInTheDocument(); // median time to first text
    expect(within(grid).getByText("$0.021")).toBeInTheDocument();
    expect(within(grid).getByText("7.5%")).toBeInTheDocument();
  });

  it("breaks the numbers down by type", async () => {
    renderAt("/metrics");
    const row = (await screen.findByRole("rowheader", { name: "Document" })).closest("tr")!;
    expect(within(row).getByText("5 of 6")).toBeInTheDocument();
    expect(within(row).getByText("2.4 s median, 3.9 s p90")).toBeInTheDocument();
    expect(within(row).getByText("$0.041")).toBeInTheDocument();
  });

  it("says so when there are no generations yet", async () => {
    const empty: AiMetrics = {
      ...METRICS,
      generations: 0,
      outcomes: { complete: 0, off_brief: 0, declined: 0, unavailable: 0, error: 0, left: 0 },
      refusal_rate: null,
    };
    server.use(http.get("*/api/metrics", () => HttpResponse.json<AiMetrics>(empty)));
    renderAt("/metrics");
    expect(await screen.findByText(/No live generations in this window yet/)).toBeInTheDocument();
    expect(screen.queryByText("Refusal rate")).not.toBeInTheDocument();
  });

  it("offers a retry when the metrics fail to load", async () => {
    server.use(http.get("*/api/metrics", () => HttpResponse.json({}, { status: 500 })));
    renderAt("/metrics");
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the metrics.");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("is linked from the start page footer", async () => {
    renderAt("/");
    expect(await screen.findByRole("link", { name: "Live AI metrics" })).toHaveAttribute(
      "href",
      "/metrics",
    );
  });
});

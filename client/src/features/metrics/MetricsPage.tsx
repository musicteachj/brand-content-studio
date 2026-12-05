import { Link } from "react-router-dom";
import { useAiMetrics, type AiMetrics, type LatencyStats } from "@/api/metrics";
import { Brand } from "@/components/Brand";
import { Button } from "@/components/ui/button";

const TYPE_LABELS: Record<keyof AiMetrics["by_type"], string> = {
  post_pack: "LinkedIn post",
  text: "Text post",
  card: "Image card",
  document: "Document",
};

function seconds(ms: number | null): string {
  return ms === null ? "n/a" : `${(ms / 1000).toFixed(1)} s`;
}

function usd(value: number | null): string {
  if (value === null) return "n/a";
  return value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(3)}`;
}

function percent(value: number | null): string {
  return value === null ? "n/a" : `${(value * 100).toFixed(1)}%`;
}

function latency(stats: LatencyStats): string {
  return `${seconds(stats.p50_ms)} median, ${seconds(stats.p90_ms)} p90`;
}

function Stat({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return (
    <div className="rounded-lg border border-border bg-card p-5">
      <dt className="text-sm text-muted-foreground">{label}</dt>
      <dd className="mt-2 text-2xl font-semibold tracking-heading text-foreground">{value}</dd>
      {detail && <dd className="mt-1 text-sm text-muted-foreground">{detail}</dd>}
    </div>
  );
}

/** Public at `/metrics`: 30-day aggregates of live generation (no sign-in). The server
 *  keeps one anonymous event per generation (type, outcome, timings, model cost) and only
 *  ever returns aggregates. */
export function MetricsPage() {
  const { data, isLoading, isError, refetch } = useAiMetrics();

  return (
    <div className="min-h-screen bg-background text-foreground">
      <header className="mx-auto flex w-full max-w-6xl items-center px-6 py-6 sm:px-10">
        <Link
          to="/"
          aria-label="Folio home"
          className="rounded-md focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Brand />
        </Link>
      </header>

      <main className="mx-auto w-full max-w-4xl px-6 pb-20 pt-8 sm:px-10 lg:pt-12">
        <p className="eyebrow text-[11px]">Folio</p>
        <h1 className="mt-4 text-[clamp(2rem,4vw,3rem)] font-semibold leading-[1.1] tracking-display text-foreground">
          Live AI metrics
        </h1>
        <p className="mt-6 text-lg leading-relaxed text-muted-foreground">
          How live generation has performed over the last {data?.window_days ?? 30} days, measured
          on the server. Each generation leaves one anonymous record (its type, outcome, timings,
          and model cost); nothing about who asked or what they asked for.
        </p>

        {isLoading && (
          <p className="mt-10 text-muted-foreground" role="status">
            Loading metrics
          </p>
        )}

        {isError && (
          <div role="alert" className="mt-10 text-sm text-destructive">
            <p>Couldn&apos;t load the metrics.</p>
            <Button className="mt-3" size="sm" variant="secondary" onClick={() => refetch()}>
              Try again
            </Button>
          </div>
        )}

        {data && data.generations === 0 && (
          <p className="mt-10 text-foreground">
            No live generations in this window yet. The{" "}
            <Link to="/examples" className="underline underline-offset-4">
              ready-made examples
            </Link>{" "}
            show what Folio makes.
          </p>
        )}

        {data && data.generations > 0 && (
          <>
            <dl className="mt-10 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              <Stat
                label="Generations"
                value={String(data.generations)}
                detail={`${data.outcomes.complete} completed`}
              />
              <Stat
                label="Time to first text"
                value={seconds(data.time_to_first_text.p50_ms)}
                detail={`median; p90 ${seconds(data.time_to_first_text.p90_ms)}`}
              />
              <Stat
                label="Model cost per generation"
                value={usd(data.median_cost_usd)}
                detail={`median; ${usd(data.total_cost_usd)} in total`}
              />
              <Stat
                label="Refusal rate"
                value={percent(data.refusal_rate)}
                detail="off-topic or harmful briefs set aside"
              />
            </dl>

            <section aria-labelledby="by-type" className="mt-12 border-t border-border pt-8">
              <h2 id="by-type" className="text-lg font-semibold tracking-heading text-foreground">
                By type
              </h2>
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="text-muted-foreground">
                    <tr>
                      <th scope="col" className="py-2 pr-4 font-medium">
                        Type
                      </th>
                      <th scope="col" className="py-2 pr-4 font-medium">
                        Completed
                      </th>
                      <th scope="col" className="py-2 pr-4 font-medium">
                        Time to first text
                      </th>
                      <th scope="col" className="py-2 font-medium">
                        Median cost
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {(Object.keys(TYPE_LABELS) as (keyof AiMetrics["by_type"])[]).map((kind) => {
                      const row = data.by_type[kind];
                      return (
                        <tr key={kind} className="border-t border-border">
                          <th scope="row" className="py-2 pr-4 font-medium text-foreground">
                            {TYPE_LABELS[kind]}
                          </th>
                          <td className="py-2 pr-4">
                            {row.completed} of {row.generations}
                          </td>
                          <td className="py-2 pr-4">{latency(row.time_to_first_text)}</td>
                          <td className="py-2">{usd(row.median_cost_usd)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>

            <section aria-labelledby="outcomes" className="mt-10 border-t border-border pt-8">
              <h2 id="outcomes" className="text-lg font-semibold tracking-heading text-foreground">
                Outcomes
              </h2>
              <p className="mt-3 leading-relaxed text-foreground">
                {data.outcomes.complete} completed, {data.outcomes.off_brief} set aside as off-topic
                or harmful, {data.outcomes.declined} declined by the model,{" "}
                {data.outcomes.unavailable} while the AI provider was unavailable,{" "}
                {data.outcomes.error} errors, and {data.outcomes.left} that ended early (the visitor
                left, or the server restarted during a deploy). Total time per completed generation:{" "}
                {latency(data.total_time)}.
              </p>
              <p className="mt-4 text-sm text-muted-foreground">
                Times run from when the server starts work on a request (after its sign-in checks),
                so they include finding the brand material. Costs are the Claude calls, from the
                app&apos;s spend ledger (the brief&apos;s embedding, a tiny fraction of a cent,
                isn&apos;t included); a generation cut short counts at its reserved cost, since the
                provider may have billed it.
              </p>
            </section>
          </>
        )}
      </main>
    </div>
  );
}

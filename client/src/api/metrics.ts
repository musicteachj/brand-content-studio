import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";

export interface LatencyStats {
  p50_ms: number | null;
  p90_ms: number | null;
}

export interface TypeStats {
  generations: number;
  completed: number;
  time_to_first_text: LatencyStats;
  median_cost_usd: number | null;
}

export type GenerationOutcome =
  | "complete"
  | "off_brief"
  | "declined"
  | "unavailable"
  | "error"
  | "left";

/** GET /api/metrics: public, aggregate only, cached by the server for 60 s. */
export interface AiMetrics {
  window_days: number;
  since: string;
  generations: number;
  outcomes: Record<GenerationOutcome, number>;
  refusal_rate: number | null;
  time_to_first_text: LatencyStats;
  total_time: LatencyStats;
  median_cost_usd: number | null;
  total_cost_usd: number;
  by_type: Record<"text" | "card" | "post_pack" | "document", TypeStats>;
}

export function useAiMetrics() {
  return useQuery({
    queryKey: ["ai-metrics"],
    queryFn: async () => (await api.get<AiMetrics>("/metrics")).data,
    staleTime: 60_000,
  });
}

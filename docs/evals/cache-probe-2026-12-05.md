# Prompt caching probe, 2026-12-05

Model `claude-sonnet-5-5`, text-post prompts over the Verdure demo corpus. The same three
in-scope briefs ran without caching, then with the system prompt (rules, voice, and the
pinned voice and pillars) as a cached prefix. Times are measured from the client.

| Arm | Brief | Time to first text | Input | Cache write | Cache read | Output | Cost |
|---|---|---|---|---|---|---|---|
| uncached | 1 | 1255 ms | 4430 | 0 | 0 | 180 | $0.0107 |
| uncached | 2 | 1045 ms | 4432 | 0 | 0 | 216 | $0.0110 |
| uncached | 3 | 760 ms | 4423 | 0 | 0 | 181 | $0.0107 |
| cached | 1 | 652 ms | 1067 | 3363 | 0 | 187 | $0.0124 |
| cached | 2 | 720 ms | 1069 | 0 | 3363 | 222 | $0.0047 |
| cached | 3 | 2720 ms | 1060 | 0 | 3363 | 397 | $0.0064 |

- **uncached:** input-side cost $0.0266, total $0.0323, median time to first text 1045 ms
- **cached:** input-side cost $0.0155, total $0.0235, median time to first text 720 ms

# Provider cooldown

From `hindsight-api-slim`, run the provider tests with the project's frozen environment. The tests use synthetic providers and a controlled monotonic clock. They need no provider credentials or running server.

```sh
uv run --frozen pytest -n 0 -v tests/test_multi_llm_provider.py
```

Check that `test_brief_recoveries_cannot_overflow_the_cooldown` reaches the 1-hour cap across 2,048 brief recoveries without an overflow. After the provider stays healthy for the full cooldown, the next delay must fall back to 60 seconds with jitter disabled. The same suite checks that a burst of concurrent failures counts once and an explicit provider reset time still takes precedence.

See [service hardening](service-hardening.md#hindsight-012-named-retry-pauses-outrank-the-failover-chains-cooldown-order) for the maintained behavior and wider recovery checks.

# Codex conversation after compaction

Run this from the repository root with the standalone Python integration. The tests use synthetic rollouts and capture the Stop hook's HTTP request on loopback. They need no credentials or running Hindsight service.

```sh
uv run --no-project --with pytest --with tiktoken==0.12.0 pytest hindsight-integrations/codex/tests/test_source_timestamps.py -q
```

Check both text and tool-inclusive output. The same user turns, repeated replies, tool results and source times must survive on either side of compaction. Only the generated summary should disappear. A truncated rollout, another turn, a tool call or an unmatched response ID must leave the reply intact.

For an offline check without a listener, work from `hindsight-integrations/codex`. Call `read_transcript` in `scripts/lib/content.py` on a temporary rollout. Try cutting the last line inside a multibyte character and adding a null text block to an earlier line. The other text must survive. Run `scripts/retain.py` in process with a temporary home, a synthetic configuration and an in-memory client in place of the HTTP client. Inspect the retained content and document ID. A successful process exit alone does not prove retention.

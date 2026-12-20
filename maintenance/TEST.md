# Provider cooldown

From `hindsight-api-slim`, run the provider tests with the project's frozen environment. The tests use synthetic providers and a controlled monotonic clock. They need no provider credentials or running server.

```sh
uv run --frozen pytest -n 0 -v tests/test_multi_llm_provider.py
```

Check that `test_brief_recoveries_cannot_overflow_the_cooldown` reaches the 1-hour cap across 2,048 brief recoveries without an overflow. After the provider stays healthy for the full cooldown, the next delay must fall back to 60 seconds with jitter disabled. The same suite checks that a burst of concurrent failures counts once and an explicit provider reset time still takes precedence.

See [service hardening](service-hardening.md#hindsight-012-named-retry-pauses-outrank-the-failover-chains-cooldown-order) for the maintained behavior and wider recovery checks.

"""Multi-LLM routing: failover, (weighted) round-robin and metadata across N providers.

``MultiLLMProvider`` wraps an ordered list of :class:`LLMProvider` members and a
:class:`~hindsight_api.config.LLMStrategyConfig`, exposing the same public surface
as a single ``LLMProvider`` so it drops into every existing call path (including
``with_config()`` / ``ConfiguredLLMProvider``).

Member 0 is the **primary** (the operation's unindexed/base LLM); members 1..N are
the indexed extras (``HINDSIGHT_API_<OP>LLM_<n>_*``). Each member keeps its own
internal retry budget, so we only advance to the next member after a member has
exhausted its retries and raised.

Strategies:
- ``failover``: try members in declared order ``[0..N]``.
- ``round-robin``: rotate the starting member per request (optionally weighted),
  then fall through the remaining members on error.
- ``metadata``: retain only. Each retained item picks its member from its own
  ``metadata`` (see ``member_for_metadata``); an item matching no route uses the
  primary. Selection happens per item at fact-extraction time, so nothing about
  it is stored and no other operation is affected — see ``config.py`` and the
  configuration docs for what this does and does not promise.

A member that fails (after its own retries) is cooled down: for
``strategy.cooldown_seconds`` (plus up to a quarter more, at random) it moves to the
back of the order, so later requests stop paying for its errors and timeouts. When
the cooldown ends, one request probes the member while the rest keep it last, so an
overloaded provider sees one try rather than every request queued behind the
cooldown. Failing again doubles the cooldown (capped at an hour). A success ends
it, but the doubling only resets once the member has stayed healthy for as long as
its last cooldown: a provider that answers once and then sheds load again backs
off further instead of starting over. A cooling member is only deprioritized,
never removed, so a request still reaches it when every other member fails too. A pause
the member itself named (a Retry-After, or "try again in Ns") outranks that cooldown:
the member is not tried at all, even as last resort, until the pause ends.

Batch retain runs on the **first batch-capable member** in declared order (see
``batch_provider_impl``), which need not be the primary; once selected, the whole
batch lifecycle stays on that member and does not fail over. Every other direct
``_provider_impl`` access still resolves to the primary via attribute passthrough
— failover/round-robin apply to the interactive ``call`` / ``call_with_tools``
paths.
"""

import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..config import LLM_STRATEGY_FAILOVER, LLM_STRATEGY_METADATA, LLMStrategyConfig
from .llm_interface import ProviderRateLimitResetError
from .llm_wrapper import LLMProvider, OutputTooLongError

if TYPE_CHECKING:
    from .llm_interface import LLMInterface
    from .llm_wrapper import ConfiguredLLMProvider, LLMToolCallResult

logger = logging.getLogger(__name__)

# A fixed cap rather than per-member reset schedules: hourly probing finds a
# daily quota back soon enough; schedule-aware routing is a router's job (LiteLLM).
_MAX_COOLDOWN_SECONDS = 3600


def _jitter() -> float:
    """Stretch factor for a cooldown, so members and processes don't re-probe in step."""
    return random.uniform(1.0, 1.25)


def _should_failover(exc: BaseException) -> bool:
    """Whether ``exc`` from one member should trigger a try on the next member.

    Generic ``Exception`` instances (network errors, provider 5xx, timeouts after
    a member's own retries) fail over. ``OutputTooLongError`` is propagated — a
    different provider won't fit an over-length output either. ``CancelledError``,
    ``KeyboardInterrupt`` and ``SystemExit`` are ``BaseException`` (not
    ``Exception``) and therefore propagate unchanged.
    """
    if isinstance(exc, OutputTooLongError):
        return False
    return isinstance(exc, Exception)


def _metadata_matches(actual: Any, expected: str) -> bool:
    """Whether a retain item's metadata value matches a route's value.

    Retain metadata is free-form JSON while a route value is always a string, so
    compare on the string form. A list/tuple/set value matches when any of its
    entries does, which is what makes ``{"labels": ["pii", "eu"]}`` routable.
    """
    if isinstance(actual, (list, tuple, set, frozenset)):
        return any(_metadata_matches(entry, expected) for entry in actual)
    if actual is None or isinstance(actual, dict):
        return False
    if isinstance(actual, bool):
        # str(True) is "True"; JSON booleans should match "true"/"false".
        return str(actual).lower() == expected.lower()
    return str(actual) == expected


class _WeightedRoundRobin:
    """Smooth weighted round-robin scheduler (nginx SWRR).

    Produces a starting member index per request such that, over time, member
    ``i`` is chosen in proportion to ``weights[i]`` while keeping selections
    interleaved rather than bursty. Uniform weights degrade to plain round-robin.
    The tiny selection critical section is mutex-guarded so concurrent callers
    don't corrupt the running totals (they may still interleave, which only
    affects distribution, never correctness).
    """

    def __init__(self, weights: list[int]) -> None:
        self._weights = list(weights)
        self._current = [0] * len(weights)
        self._total = sum(weights)
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            best = 0
            for i, w in enumerate(self._weights):
                self._current[i] += w
                if self._current[i] > self._current[best]:
                    best = i
            self._current[best] -= self._total
            return best


class MultiLLMProvider:
    """Route LLM calls across multiple members per the configured strategy."""

    def __init__(self, members: list[LLMProvider], strategy: LLMStrategyConfig) -> None:
        if not members:
            raise ValueError("MultiLLMProvider requires at least one member")
        self._members = members
        self._strategy = strategy

        weights = strategy.weights or [1] * len(members)
        if len(weights) != len(members):
            raise ValueError(
                f"LLM strategy 'weights' has {len(weights)} entries but the chain has "
                f"{len(members)} members (primary + indexed); they must match."
            )
        self._scheduler = _WeightedRoundRobin(weights)
        self._failures: dict[int, int] = {}
        self._cooldown_until: dict[int, float] = {}
        self._last_cooldown: dict[int, float] = {}
        # A pause the member itself named (a Retry-After or "try again in Ns"), which outranks
        # the failure cooldown: the member must not be tried again before it says it can serve.
        self._retry_after_until: dict[int, float] = {}
        self._recovered_at: dict[int, float] = {}
        # Members whose cooldown ended and which one request is now probing.
        self._probing: set[int] = set()

        if strategy.mode == LLM_STRATEGY_METADATA:
            for route in strategy.routes or []:
                if route.member >= len(members):
                    raise ValueError(
                        f"LLM metadata route {route.key}={route.value!r} selects member {route.member}, "
                        f"but the chain has members 0..{len(members) - 1}."
                    )

    # ── routing ────────────────────────────────────────────────────────────────

    def _member_order(self) -> list[int]:
        """Indices to try, in order, for one request."""
        n = len(self._members)
        if self._strategy.mode == LLM_STRATEGY_METADATA:
            # A metadata member is chosen per item by the retain path, which then
            # calls that member directly. Anything reaching the chain itself has
            # no item to route on, so it stays on the primary and does not fail
            # over into another member's lane.
            return [0]
        if self._strategy.mode == LLM_STRATEGY_FAILOVER:
            order = list(range(n))
        else:
            start = self._scheduler.next()
            order = [(start + i) % n for i in range(n)]
        # Healthy members first, then cooling ones, then one already being probed
        # (stable sort keeps the relative order within each group).
        return sorted(order, key=self._deferred)

    def _unavailable_until(self, idx: int) -> float:
        """When ``idx`` may be tried again: the later of its failure cooldown and its own pause."""
        return max(self._cooldown_until.get(idx, 0.0), self._retry_after_until.get(idx, 0.0))

    def _deferred(self, idx: int) -> int:
        """How far back ``idx`` goes in the order for a new request: 0 healthy, 1 cooling, 2 probing."""
        # Cooldown over, last outcome a failure: one request probes, the rest wait on it,
        # even behind a member that is still cooling, so the probe is not piled onto.
        if idx in self._probing:
            return 2
        return 1 if self._unavailable_until(idx) > time.monotonic() else 0

    def _claim_probe(self, idx: int) -> bool:
        """Whether this request is the one to probe ``idx`` after its cooldown.

        Only an expired cooldown has a probe to claim. A last-resort try of a member
        still cooling is not the probe, so it must not hold the slot and push the
        member behind the others once its cooldown does end.
        """
        until = self._unavailable_until(idx)
        # No pause recorded, or one still running: nothing to probe.
        if until == 0.0 or until > time.monotonic() or idx in self._probing:
            return False
        self._probing.add(idx)
        return True

    def _cool_down(self, idx: int, exc: BaseException | None = None) -> float:
        """Record a failure of member ``idx``; return its cooldown in seconds."""
        # A pause the member itself named (a Retry-After, or "try again in 327s") outranks the
        # failure cooldown and is recorded even when no cooldown is configured: the member must
        # not be offered more work before it says it can serve (#6656).
        if isinstance(exc, ProviderRateLimitResetError):
            named = time.monotonic() + max(0.0, (exc.retry_at - datetime.now(UTC)).total_seconds())
            self._retry_after_until[idx] = max(self._retry_after_until.get(idx, 0.0), named)
        base = self._strategy.cooldown_seconds
        if not base or len(self._members) == 1:
            return 0.0
        now = time.monotonic()
        # Already cooling: concurrent in-flight calls (or a last-resort try) failing
        # together are one outage, not several, so only a failure after the
        # cooldown ended doubles it. Otherwise a burst would jump straight to the cap.
        if self._unavailable_until(idx) > now:
            return self._unavailable_until(idx) - now
        recovered_at = self._recovered_at.pop(idx, None)
        if recovered_at is not None and now - recovered_at >= self._last_cooldown.get(idx, 0.0):
            self._failures.pop(idx, None)
        failures = self._failures[idx] = self._failures.get(idx, 0) + 1
        # Brief recoveries can keep the streak alive indefinitely. The base is
        # a positive integer and jitter only stretches it, so saturate before
        # building a huge integer or converting it to a float.
        exponent = min(failures - 1, _MAX_COOLDOWN_SECONDS.bit_length())
        seconds = min(base * 2**exponent, _MAX_COOLDOWN_SECONDS)
        delay = min(seconds * _jitter(), _MAX_COOLDOWN_SECONDS)
        self._cooldown_until[idx] = now + delay
        self._last_cooldown[idx] = delay
        return delay

    def _recover(self, idx: int) -> bool:
        """Record a success of member ``idx``; whether it ended a cooldown."""
        # A call dispatched before another request recorded a named pause can still succeed:
        # that success must not cancel a pause which has not ended.
        if self._retry_after_until.get(idx, 0.0) > time.monotonic():
            return False
        cooling = self._cooldown_until.pop(idx, None)
        paused = self._retry_after_until.pop(idx, None)
        if cooling is None and paused is None:
            return False
        self._recovered_at[idx] = time.monotonic()
        return True

    def member_for_metadata(self, metadata: dict[str, Any] | None) -> LLMProvider | None:
        """The member selected by a retained item's metadata, or ``None``.

        ``None`` means "nothing to re-bind": either the chain is not in metadata
        mode, or no route matched and the caller's existing primary binding is
        already the right one. The first matching route in declared order wins,
        so overlapping routes are resolved by configuration order rather than
        rejected — one item is one prompt, so there is never more than one item
        to satisfy.
        """
        if self._strategy.mode != LLM_STRATEGY_METADATA or not metadata:
            return None
        for route in self._strategy.routes or []:
            if _metadata_matches(metadata.get(route.key), route.value):
                return self._members[route.member]
        return None

    async def _dispatch(
        self, method_name: str, accept_reply: Callable[[Any], bool] | None = None, **kwargs: Any
    ) -> Any:
        order = self._member_order()
        probes: set[int] = set()
        try:
            return await self._try_members(method_name, accept_reply, order, probes, **kwargs)
        finally:
            self._probing -= probes

    async def _try_members(
        self,
        method_name: str,
        accept_reply: Callable[[Any], bool] | None,
        order: list[int],
        probes: set[int],
        **kwargs: Any,
    ) -> Any:
        failures: list[BaseException] = []
        rejected: Any = None
        paused_until: list[float] = []
        for position, idx in enumerate(order):
            member = self._members[idx]
            # A member that named its own pause is not tried at all, not even as last resort:
            # sorting it last still sends it the work the chain has left, which is how an
            # explicitly overloaded route keeps being asked to serve (#6656).
            named_until = self._retry_after_until.get(idx, 0.0)
            if named_until > time.monotonic():
                paused_until.append(named_until)
                logger.warning(
                    "LLM member %d (%s/%s) asked to be retried later; skipping it for %.0fs more on %s",
                    idx,
                    member.provider,
                    member.model,
                    named_until - time.monotonic(),
                    method_name,
                )
                continue
            if self._claim_probe(idx):
                probes.add(idx)
            try:
                result = await getattr(member, method_name)(**kwargs)
                if accept_reply is not None and not accept_reply(result):
                    # A reply the caller cannot use is this member failing this input,
                    # not the member being down: try the next member, but don't cool this
                    # one down. Gemma 4 on vLLM, decoding retain unconstrained, sometimes
                    # answers with the JSON schema from its prompt instead of the facts;
                    # that is a normal reply to the transport, so without this the chain
                    # never reaches its fallback and the whole document fails to retain.
                    remaining = len(order) - position - 1
                    logger.warning(
                        "LLM member %d (%s/%s) gave an unusable reply on %s%s",
                        idx,
                        member.provider,
                        member.model,
                        method_name,
                        f"; trying next member ({remaining} left)" if remaining else "; no members left",
                    )
                    rejected = result
                    continue
            except BaseException as e:  # noqa: BLE001 - re-raised unless it should fail over
                if not _should_failover(e):
                    raise
                failures.append(e)
                remaining = len(order) - position - 1
                cooldown = self._cool_down(idx, e)
                logger.warning(
                    "LLM member %d (%s/%s) failed on %s: %s%s%s",
                    idx,
                    member.provider,
                    member.model,
                    method_name,
                    e,
                    f"; trying it last for {cooldown:.0f}s" if cooldown else "",
                    f"; trying next member ({remaining} left)" if remaining else "; no members left",
                )
                continue
            if self._recover(idx):
                logger.info("LLM member %d (%s/%s) recovered", idx, member.provider, member.model)
            return result
        # Every member rejected or failed. A rejected reply goes back to the caller, whose
        # own handling of an unusable reply applies, as it would without a chain.
        if rejected is not None:
            return rejected
        # A member that failed without a named pause may work on the next plain retry, so
        # its error wins. When every member is paused until a time it named, raise the
        # earliest: the caller parks the operation until then, and one member can serve
        # again at that point. Try order must not decide how long we wait (#7102).
        resets = [e for e in failures if isinstance(e, ProviderRateLimitResetError)]
        if len(resets) < len(failures):
            raise next(e for e in reversed(failures) if not isinstance(e, ProviderRateLimitResetError))
        # Every member is inside a pause it named, whether skipped now or failing now with a
        # reset: park the caller until the earliest one ends rather than dropping the work or
        # asking an overloaded route to serve.
        earliest = min(resets, key=lambda e: e.retry_at) if resets else None
        if paused_until:
            skipped_at = datetime.now(UTC) + timedelta(seconds=min(paused_until) - time.monotonic())
            if earliest is None or skipped_at < earliest.retry_at:
                raise ProviderRateLimitResetError(
                    retry_at=skipped_at,
                    message="every LLM member is inside a pause it named",
                )
        if earliest is not None:
            raise earliest
        raise AssertionError("unreachable: no member failed, was rejected or was paused")

    async def call(
        self, messages: list[dict[str, Any]], accept_reply: Callable[[Any], bool] | None = None, **kwargs: Any
    ) -> Any:
        """Call the members in order. ``accept_reply`` lets the caller reject a reply that
        parsed but is unusable, which then counts as that member failing the input."""
        return await self._dispatch("call", accept_reply=accept_reply, messages=messages, **kwargs)

    async def call_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        accept_reply: Callable[[Any], bool] | None = None,
        **kwargs: Any,
    ) -> "LLMToolCallResult":
        # A 200 with neither a tool call nor text gives the caller nothing to act on
        # (Gemini sometimes does this, #6936): try the next member, as for any
        # unusable reply. Text alone is kept: the caller may answer from it, or read a
        # call the model wrote out as text (#6520). ``accept_reply`` adds the caller's
        # own test on top, as ``call`` takes it (#7313).
        def usable(result: Any) -> bool:
            if not (result.tool_calls or (result.content or "").strip()):
                return False
            return accept_reply is None or accept_reply(result)

        return await self._dispatch(
            "call_with_tools",
            accept_reply=usable,
            messages=messages,
            tools=tools,
            **kwargs,
        )

    # ── lifecycle ────────────────────────────────────────────────────────────────

    async def verify_connection(self) -> None:
        """Strictly verify the primary; soft-verify the rest (warn, don't fail).

        A failover member being unreachable at startup must not block the server —
        it may come back before it's needed. The primary is the steady-state path,
        so its failure is still surfaced (the caller already wraps this in a
        warn-only try/except at startup).
        """
        await self._members[0].verify_connection()
        for member in self._members[1:]:
            try:
                await member.verify_connection()
            except Exception as e:  # noqa: BLE001 - soft verification
                logger.warning(
                    "Failover LLM member %s/%s failed connection verification: %s. "
                    "It will be tried at request time if the primary fails.",
                    member.provider,
                    member.model,
                    e,
                )

    def supports_vision(self) -> bool | None:
        """Whether EVERY member can accept images — the opposite of batch routing.

        Batch capacity may live on one member because the batch path picks that
        member deliberately. Vision cannot: any call may fail over to any member,
        so a chain is only safe for images if none of its members would drop
        them. One ``False`` makes the chain False; otherwise an unknown member
        makes the whole chain unknown.
        """
        answers = [member.supports_vision() for member in self._members]
        if any(answer is False for answer in answers):
            return False
        if any(answer is None for answer in answers):
            return None
        return True

    # ── batch routing ───────────────────────────────────────────────────────────

    async def supports_batch_api(self) -> bool:
        """Whether ANY member supports the batch API.

        The single-provider path delegates to the primary, but in a multi-LLM
        chain batch capacity may live on a secondary member (e.g. an ``openai`` /
        ``groq`` fallback behind a non-batch primary). Mirroring the failover
        semantics, the batch path can proceed as long as one member can serve it.
        """
        return (await self.batch_provider_impl()) is not None

    async def batch_provider_impl(self, account_key: str | None = None) -> "LLMInterface | None":
        """The implementation serving batch, or ``None`` when no member can.

        Selection is deterministic by declared member order (primary first), so a
        fresh batch goes to the first batch-capable member — the whole batch
        lifecycle (submit → poll → retrieve) must target a single provider
        account, and it does not fail over: a batch already submitted to one
        account cannot be polled from another.

        Declared order is *not* enough to resume one, though. The chain can be
        reordered or extended across a restart, and two members of the same
        provider on different accounts look identical by provider name, so
        "first capable member" can resolve to an account that never saw the
        batch (#3671). A resume therefore passes the ``account_key`` recorded at
        submit time and gets back the member that owns the batch, or ``None`` —
        never a lookalike.
        """
        for member in self._members:
            impl = await member.batch_provider_impl(account_key)
            if impl is not None:
                return impl
        return None

    async def cleanup(self) -> None:
        for member in self._members:
            await member.cleanup()

    def with_config(
        self,
        config: Any,
        *,
        bank_id: str | None = None,
        operation: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> "ConfiguredLLMProvider":
        """Mirror ``LLMProvider.with_config`` so the strategy runs inside the
        per-operation configured wrapper (gemini-safety + trace contextvars wrap
        every member call)."""
        from .llm_trace import operation_trace_context
        from .llm_wrapper import ConfiguredLLMProvider

        trace_ctx = operation_trace_context(bank_id, operation, metadata)
        return ConfiguredLLMProvider(self, config.llm_gemini_safety_settings, trace_ctx)

    # ── attribute passthrough ────────────────────────────────────────────────────

    @property
    def members(self) -> list[LLMProvider]:
        return self._members

    @property
    def strategy(self) -> LLMStrategyConfig:
        return self._strategy

    def __getattr__(self, name: str) -> Any:
        # Anything not defined here (provider, model, api_key, base_url,
        # _provider_impl, mock helpers, ...) delegates to the primary member so
        # existing call sites keep working unchanged. The batch helpers above are
        # defined precisely because the primary is the wrong answer for them.
        return getattr(object.__getattribute__(self, "_members")[0], name)

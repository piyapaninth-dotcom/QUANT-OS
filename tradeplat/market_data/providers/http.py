"""A deliberately small HTTP transport for PUBLIC exchange data (Milestone 2.2).

What it can do: HTTPS GET requests, to one allowlisted host, on allowlisted paths, with a fixed set of harmless
headers. What it cannot do, by construction: any other HTTP method, any other path or host, redirects, credentials
(there is no way to pass a header or an authentication parameter), unbounded waiting, or unbounded retrying.

Safety rules, all bounded and all testable with injected clock / sleep / random:
  * Weight budget: a sliding 60 s window of request weights (default 1,200 of the exchange's 6,000 per minute, since
    the IP may be shared). The exchange's own used-weight header, when larger, wins.
  * Retries: only for timeouts, connection errors, HTTP 500/502/503/504 and HTTP 429, at most `max_retries` times,
    exponential backoff with bounded jitter, inside a total deadline.
  * HTTP 429: wait for `Retry-After` if it is small enough, otherwise raise `RateLimited` immediately.
  * HTTP 418 (IP ban): never retried. Every later call fails at once, without touching the network, until the ban
    time has passed. HTTP 451 (location refused): raised, never retried, never bypassed.
  * JSON numbers with a decimal point or exponent are refused: prices arrive as strings and must never become floats.
    This is the default `body_decoder`; a caller that replaces it affects HTTP 200 bodies only, never error bodies.
  * The response size limit is enforced while the body is being read.
No automatic failover to another host: a host is chosen by the caller and stays chosen.
"""
import json
import logging
import random
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx

from tradeplat.core.logging import redact
from tradeplat.market_data._network_binding_seal import CapabilityBindingSeal
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderError,
    ProviderGateUnavailable,
    ProviderUnavailable,
    RateLimited,
    RequestGate,
    RestrictionKind,
    RetryAfter,
    RetryAfterKind,
    UnsupportedSymbol,
    classify_retry_after,
)

log = logging.getLogger(__name__)

WeightFn = Callable[[Mapping[str, str]], int]

RETRY_STATUSES = frozenset({500, 502, 503, 504})
# Parameters that only authenticated or private requests use. Refusing them is defence in depth: no allowlisted
# public endpoint takes them, so a request carrying one is a bug.
FORBIDDEN_PARAMS = frozenset({"signature", "timestamp", "recvwindow", "apikey", "api_key", "listenkey",
                              "x_cg_demo_api_key", "x_cg_pro_api_key"})
INVALID_SYMBOL_CODE = -1121
_USED_WEIGHT_HEADER = "x-mbx-used-weight-1m"
_MAX_ITERATIONS = 1_000  # a hard stop for the wait loop, whatever a broken clock does


@dataclass(frozen=True)
class HttpPolicy:
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 10.0
    max_retries: int = 3  # retries after the first attempt
    backoff_base_s: float = 0.5
    backoff_cap_s: float = 8.0
    jitter: float = 0.2  # +/- fraction of the delay
    deadline_s: float = 30.0  # total time for one call, waits included
    default_cooldown_s: float = 60.0  # reported with a 429 that carries no Retry-After (a 429 is never retried in-call)
    default_ban_s: float = 120.0  # used when a 418 carries no Retry-After at all
    # Interim values (D-020 names the same numbers): a Retry-After that IS present but is not a positive whole number
    # ("0", a date, text, several values) is an explicit restriction we cannot read, so it must not be shortened to the
    # plain default. shortcut: in memory only and no HTTP-date parsing, replaced by provider_state (D-020, S2-S8).
    unreadable_ban_s: float = 3600.0  # a 418 whose Retry-After is present but unreadable
    unreadable_cooldown_s: float = 900.0  # a 429 whose Retry-After is present but unreadable
    max_body_bytes: int = 2_000_000
    weight_budget_per_min: int = 1_200
    window_s: float = 60.0
    max_budget_wait_s: float = 30.0

    def __post_init__(self) -> None:
        positive = (self.connect_timeout_s, self.read_timeout_s, self.backoff_base_s, self.backoff_cap_s,
                    self.deadline_s, self.default_cooldown_s, self.default_ban_s, self.unreadable_ban_s,
                    self.unreadable_cooldown_s, self.max_body_bytes, self.weight_budget_per_min, self.window_s,
                    self.max_budget_wait_s)
        if min(positive) <= 0 or self.max_retries < 0 or not 0 <= self.jitter < 1:
            raise ValueError("HttpPolicy values must be positive (retries >= 0, 0 <= jitter < 1)")


@dataclass(frozen=True)
class JsonResponse:
    data: Any
    status: int
    used_weight_1m: int | None  # the exchange's own count, when it reports one
    elapsed_s: float


def validate_base_url(base_url: str, allowed_hosts: frozenset[str]) -> str:
    """HTTPS, an allowlisted host, nothing else (no credentials, port, path, query or fragment)."""
    parts = urlsplit(base_url)
    if (parts.scheme != "https" or parts.hostname not in allowed_hosts or parts.username or parts.password
            or parts.port is not None or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError(f"base URL is not an allowed https host: {base_url!r} (allowed: {sorted(allowed_hosts)})")
    return f"https://{parts.hostname}"


def _refuse_float(text: str) -> Any:
    raise ValueError(f"JSON number with a decimal point or exponent ({text}): prices must be strings")


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"JSON constant {name} is not allowed")


def parse_json(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"), parse_float=_refuse_float, parse_constant=_refuse_constant)


def _header_int(headers: httpx.Headers, name: str) -> int | None:
    value = headers.get(name)
    return int(value) if value is not None and re.fullmatch(r"[0-9]{1,9}", value.strip()) else None


class WeightBudget:
    """Sliding-window request-weight budget. `acquire` waits (bounded) or raises `RateLimited`."""

    def __init__(self, budget: int, window_s: float, max_wait_s: float, clock: Callable[[], float],
                 sleep: Callable[[float], None]) -> None:
        self._budget, self._window, self._max_wait = budget, window_s, max_wait_s
        self._clock, self._sleep = clock, sleep
        self._entries: deque[tuple[float, int, int]] = deque()  # (time, weight, sequence number)
        self._seq = 0  # numbers every reservation; timestamps cannot tell two requests in one clock tick apart
        self._server_used = 0
        self._server_at = float("-inf")
        self._server_seq = 0  # the exchange's count covers reservations up to and including this number

    def observe(self, used_weight: int) -> None:
        """The exchange told us how much of the window it has counted."""
        self._server_used, self._server_at, self._server_seq = used_weight, self._clock(), self._seq

    def _usage_at(self, at: float) -> int:
        """What would count against the budget at time `at`, given only reservations that have not expired by then."""
        live = [(w, n) for t, w, n in self._entries if at - t < self._window]
        local = sum(w for w, _ in live)
        if at - self._server_at >= self._window:  # the exchange's snapshot has aged out of its window
            return local
        # The exchange's count covers what we sent up to its reply; anything we sent after that (for example a request
        # that timed out and never returned a count) has to be added on top, or the budget could be overspent.
        sent_since = sum(w for w, n in live if n > self._server_seq)
        return max(local, self._server_used + sent_since)

    def _used(self, now: float) -> int:
        while self._entries and now - self._entries[0][0] >= self._window:
            self._entries.popleft()
        return self._usage_at(now)

    def _wait_needed(self, now: float, weight: int) -> float:
        """Seconds until `weight` fits, using the same rule as `_used`. Usage only ever falls as time passes (an entry
        expires, or the server snapshot ages out), so the answer is the first such moment at which it fits."""
        moments = {t + self._window for t, _, _ in self._entries}
        if now - self._server_at < self._window:
            moments.add(self._server_at + self._window)
        for moment in sorted(m for m in moments if m > now):
            if self._usage_at(moment) + weight <= self._budget:
                return max(0.001, moment - now)
        return self._window  # unreachable while weight <= budget; a safe bound if it ever happens

    def acquire(self, weight: int, endpoint: str, max_wait_s: float | None = None) -> None:
        if weight <= 0 or weight > self._budget:
            raise ValueError(f"request weight {weight} cannot fit a budget of {self._budget}")
        max_wait = self._max_wait if max_wait_s is None else min(self._max_wait, max_wait_s)
        waited = 0.0
        for _ in range(_MAX_ITERATIONS):
            now = self._clock()
            if self._used(now) + weight <= self._budget:
                self._seq += 1
                self._entries.append((now, weight, self._seq))
                return
            wait = self._wait_needed(now, weight)
            if waited + wait > max_wait:
                raise RateLimited(f"local weight budget of {self._budget}/min is used up", retry_after_s=wait,
                                  endpoint=endpoint)
            self._sleep(wait)
            waited += wait
        raise RateLimited("local weight budget never freed up", retry_after_s=self._window, endpoint=endpoint)


class _SendHistory:
    """What the attempts of ONE get_json call have established. Local to the call; it is never stored on the Transport.

    `uncertain`: some attempt may have been sent and ended without a reply. `answered`: some attempt read a reply.
    An exception's own `request_sent` describes only the attempt that raised it; `merge` makes it describe the call.
    """
    __slots__ = ("answered", "uncertain")

    def __init__(self) -> None:
        self.uncertain = False
        self.answered = False

    def merge(self, attempt: bool | None) -> bool | None:
        if self.uncertain or attempt is None:
            return None  # uncertainty is never downgraded, and a later reply never erases it
        return True if attempt or self.answered else False  # a reply was read on at least one attempt, or none was sent


class Transport:
    def __init__(
        self,
        base_url: str,
        *,
        allowed_hosts: frozenset[str],
        endpoints: Mapping[str, WeightFn],
        policy: HttpPolicy | None = None,
        http_transport: httpx.BaseTransport | None = None,  # tests pass httpx.MockTransport
        gate: RequestGate | None = None,  # optional for the offline MockTransport; see the real-network rule below
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,  # noqa: S311  (backoff jitter, not security)
        body_decoder: Callable[[bytes], Any] = parse_json,  # HTTP 200 only; must raise ValueError on a bad body
        _binding_seal: CapabilityBindingSeal | None = None,  # private (C8f-C-B): checked below, lifts nothing
    ) -> None:
        self.base_url = validate_base_url(base_url, allowed_hosts)  # a bad URL is reported first
        if not isinstance(http_transport, httpx.MockTransport):
            # A seal does NOT change this (C8f-C-B): a real transport is refused with or without a seal.
            # D-020: no gate that exists today can be proven to be the real one (a test double has the same three
            # methods), so a transport that can reach the network is refused, gate or not, until the PostgreSQL gate
            # and its trust rule exist (S6). shortcut: a MockTransport subclass is trusted test code, not a sandbox.
            raise ProviderGateUnavailable("real-network transports are disabled until the PostgreSQL gate exists",
                                          request_sent=False)
        if _binding_seal is not None:  # only after the mock-only refusal above: a seal never changes that rule
            self._check_binding_seal(_binding_seal, gate, endpoints, policy)
        if gate is not None and not isinstance(gate, RequestGate):
            raise TypeError("gate must provide check, record and finish")
        if not callable(body_decoder):
            raise TypeError("body_decoder must be a function that takes the response bytes")
        self._body_decoder = body_decoder
        self._gate = gate
        self._gate_broken = False  # set when the gate could not save a restriction: no more requests
        self._endpoints = dict(endpoints)
        self.policy = policy or HttpPolicy()
        self._clock, self._sleep, self._rng = clock, sleep, rng
        self._budget = WeightBudget(self.policy.weight_budget_per_min, self.policy.window_s,
                                    self.policy.max_budget_wait_s, clock, sleep)
        self._banned_until = float("-inf")
        self._client = httpx.Client(
            base_url=self.base_url,
            transport=http_transport,
            timeout=httpx.Timeout(connect=self.policy.connect_timeout_s, read=self.policy.read_timeout_s,
                                  write=self.policy.connect_timeout_s, pool=self.policy.connect_timeout_s),
            follow_redirects=False,
            trust_env=False,  # never pick up proxy settings from the environment
            verify=True,
            headers={"Accept": "application/json", "User-Agent": "quant-os-market-data/1"},
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        )

    def _check_binding_seal(self, seal: object, gate: object, endpoints: Mapping[str, WeightFn],
                         policy: HttpPolicy | None) -> None:
        """Exact agreement between a minted seal and what this transport is being built with. Fixed text only."""
        try:  # a malformed seal or a gate whose accessors misbehave gets the same fixed refusal, never a raw error
            ok = (type(seal) is CapabilityBindingSeal and gate is seal.gate  # the very gate it was minted for
                  and urlsplit(self.base_url).hostname == seal.host
                  and tuple(sorted(endpoints)) == seal.endpoints and policy == seal.http_policy
                  and getattr(gate, "capability", None) == seal.capability  # read-only identity accessors
                  and getattr(gate, "policy_hash", None) == seal.policy_hash)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            raise ProviderGateUnavailable("the binding seal does not match this client", request_sent=False)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Transport:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()

    # --- the one public call ---

    def get_json(self, path: str, params: Mapping[str, str | int] | None = None) -> JsonResponse:
        history = _SendHistory()  # per call, never per Transport: request_sent must describe the WHOLE call
        try:
            return self._get_json(path, params, history)
        except ProviderError as exc:  # only provider failures: a programming error or BaseException passes untouched
            exc.request_sent = history.merge(exc.request_sent)  # in place: same object, type, message, cause, traceback
            raise

    def _get_json(self, path: str, params: Mapping[str, str | int] | None, history: _SendHistory) -> JsonResponse:
        query = {k: str(v) for k, v in (params or {}).items()}
        weight = self._weight(path, query)
        started = self._clock()
        deadline_at = started + self.policy.deadline_s
        attempt = 0
        failure, delay = "no attempt made", 0.0
        sent: bool | None = False  # False: nothing sent yet; None: a request may be out; True: a reply was read
        while True:
            if self._clock() >= deadline_at:  # before anything is reserved or sent
                self._give_up(f"{failure}, deadline of {self.policy.deadline_s:g}s reached", path, attempt, sent)
            attempt += 1
            self._refuse_while_banned(path)  # re-checked on every attempt, never only at the start
            self._check_gate(path)  # on every attempt too: a retry is a new request
            try:
                self._budget.acquire(weight, path, max_wait_s=max(0.0, deadline_at - self._clock()))
            except RateLimited as exc:  # our own budget, raised before THIS attempt sends
                exc.request_sent = False  # this attempt sent nothing; get_json merges the earlier attempts into it
                raise
            sent_at = self._clock()
            sent = None  # from here a request may be out, even if we never read an answer
            try:
                status, headers, body = self._fetch(path, query, deadline_at)
            except httpx.DecodingError as exc:
                raise MalformedResponse("response body could not be decoded", endpoint=path,
                                        request_sent=True) from exc  # a reply was being read
            except httpx.TransportError as exc:
                failure = type(exc).__name__
                history.uncertain = True  # a timeout or cut connection never proves that nothing was sent
            else:
                sent = True
                history.answered = True
                used = _header_int(headers, _USED_WEIGHT_HEADER)
                if used is not None:
                    self._budget.observe(used)
                if status == 200:
                    return JsonResponse(self._decode(body, path), status, used, self._clock() - sent_at)
                retry_after = classify_retry_after(headers.get("retry-after"))  # the same rule the policy uses
                if status == 418:
                    if retry_after.kind is RetryAfterKind.VALID:
                        ban = float(retry_after.seconds or 0)
                    else:
                        ban = (self.policy.default_ban_s if retry_after.kind is RetryAfterKind.ABSENT
                               else self.policy.unreadable_ban_s)
                    self._banned_until = self._clock() + ban  # local protection, kept next to the gate's
                    self._record(RestrictionKind.BAN, 418, retry_after, path)
                    raise ProviderBanned("HTTP 418: this IP is banned", retry_after_s=ban, endpoint=path,
                                         request_sent=True)
                if status == 451:
                    self._record(RestrictionKind.GEO, 451, retry_after, path)
                    raise GeoRestricted("HTTP 451: the exchange refuses requests from this location", endpoint=path,
                                        request_sent=True)
                if status == 429:  # never retried in this call: the caller decides after the cooldown
                    if retry_after.kind is RetryAfterKind.VALID:
                        wait = float(retry_after.seconds or 0)
                    else:
                        wait = (self.policy.default_cooldown_s if retry_after.kind is RetryAfterKind.ABSENT
                                else self.policy.unreadable_cooldown_s)
                    self._record(RestrictionKind.RATE_LIMIT, 429, retry_after, path)
                    raise RateLimited("HTTP 429: rate limited", retry_after_s=wait, endpoint=path, request_sent=True)
                if status in RETRY_STATUSES:
                    failure = f"HTTP {status}"
                else:
                    raise self._client_error(status, body, path)
            # A retryable failure: decide whether we may try again.
            delay = self._backoff(attempt)
            if (self._clock() - started) + delay >= self.policy.deadline_s:  # the deadline is reported first
                self._give_up(f"{failure}, deadline of {self.policy.deadline_s:g}s reached", path, attempt, sent)
            if attempt > self.policy.max_retries:
                self._give_up(failure, path, attempt, sent)
            log.warning("GET %s attempt %d failed (%s); retrying in %.1fs", path, attempt, failure, delay)
            self._sleep(delay)

    # --- internals ---

    def _weight(self, path: str, query: Mapping[str, str]) -> int:
        weigh = self._endpoints.get(path)
        if weigh is None:
            raise ValueError(f"path {path!r} is not an allowed public endpoint")
        if forbidden := sorted(k for k in query if k.lower() in FORBIDDEN_PARAMS):
            raise ValueError(f"parameters {forbidden} are never sent: this client is public-data only")
        return weigh(query)

    def _refuse_while_banned(self, path: str) -> None:
        remaining = self._banned_until - self._clock()
        if remaining > 0:
            raise ProviderBanned("still inside an IP ban: no request was sent", retry_after_s=remaining, endpoint=path,
                                 request_sent=False)

    def _check_gate(self, path: str) -> None:
        """Ask the gate before every attempt. Any refusal or failure means no request, and is classed as not sent."""
        if self._gate is None:
            return
        if self._gate_broken:
            raise ProviderGateUnavailable("an earlier restriction could not be saved: no more requests",
                                          request_sent=False, endpoint=path)
        try:
            self._gate.check(path)
        except ProviderError as exc:
            exc.request_sent = False  # raised before any send, whatever the gate said
            raise
        except Exception as exc:  # noqa: BLE001  (an unexpected gate failure must also fail closed)
            raise ProviderGateUnavailable(f"the request gate failed ({type(exc).__name__})", request_sent=False,
                                          endpoint=path) from exc

    def _record(self, kind: RestrictionKind, http_status: int, retry_after: RetryAfter, path: str) -> None:
        """Tell the gate about a restriction BEFORE the error is raised. If it cannot be saved, stop all requests."""
        if self._gate is None:
            return
        try:
            self._gate.record(kind, http_status, retry_after)
        except Exception as exc:  # noqa: BLE001
            self._gate_broken = True
            raise ProviderGateUnavailable(f"a restriction could not be saved ({type(exc).__name__})",
                                          request_sent=True, endpoint=path) from exc

    def _fetch(self, path: str, query: Mapping[str, str], deadline_at: float) -> tuple[int, httpx.Headers, bytes]:
        limit = self.policy.max_body_bytes
        left = deadline_at - self._clock()
        if left <= 0:  # the deadline has been reached BEFORE this send. This is also the best-effort send-by guard
            # (D-020): the gate's marker lives deadline_s + 30 s, so a permission whose call deadline has passed on this
            # object's monotonic clock is never used. Not perfect fencing: a suspended process, a clock that stops
            # while suspended, or a gate built with a different deadline_s defeats it.
            raise ProviderUnavailable(f"deadline of {self.policy.deadline_s:g}s reached", endpoint=path,
                                      request_sent=False)
        p = self.policy  # no single step may outlast what is left of the call's total time
        timeout = httpx.Timeout(connect=min(p.connect_timeout_s, left), read=min(p.read_timeout_s, left),
                                write=min(p.connect_timeout_s, left), pool=min(p.connect_timeout_s, left))
        with self._client.stream("GET", path, params=dict(query), timeout=timeout) as response:
            declared = response.headers.get("content-length", "")
            # ASCII digits only, else ignored: the streamed count below is the real limit. The length test comes first
            # because int() refuses very long digit strings.
            digits = declared.lstrip("0") or "0"
            if re.fullmatch(r"[0-9]+", declared) and (len(digits) > len(str(limit)) or int(digits) > limit):
                raise MalformedResponse(f"response declares {digits[:20]} bytes (limit {limit})", endpoint=path,
                                        request_sent=True)
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():  # decoded bytes: a compression bomb is stopped here too
                total += len(chunk)
                if total > limit:
                    raise MalformedResponse(f"response is larger than {limit} bytes", endpoint=path, request_sent=True)
                chunks.append(chunk)
                if self._clock() >= deadline_at:  # a slow trickle of bytes must not outlast the deadline either
                    raise ProviderUnavailable(f"deadline of {self.policy.deadline_s:g}s reached", endpoint=path)
            if self._clock() >= deadline_at:  # also catches an empty body that took too long
                raise ProviderUnavailable(f"deadline of {self.policy.deadline_s:g}s reached", endpoint=path)
            return response.status_code, response.headers, b"".join(chunks)

    def _decode(self, body: bytes, path: str) -> Any:
        try:
            return self._body_decoder(body)
        except (ValueError, RecursionError) as exc:  # includes JSON errors, bad UTF-8 and refused floats
            raise MalformedResponse(f"not valid JSON of the documented kind ({type(exc).__name__}: {exc})"[:200],
                                    endpoint=path, request_sent=True) from exc

    def _backoff(self, attempt: int) -> float:
        delay = float(min(self.policy.backoff_cap_s, self.policy.backoff_base_s * 2.0 ** (attempt - 1)))
        return delay * (1 + self.policy.jitter * (2 * self._rng() - 1))

    @staticmethod
    def _client_error(status: int, body: bytes, path: str) -> ProviderError:
        code: object = None
        message = ""
        try:
            payload = parse_json(body)
            if isinstance(payload, dict):
                code, message = payload.get("code"), str(payload.get("msg", ""))
        except (ValueError, RecursionError):
            pass
        if code == INVALID_SYMBOL_CODE:
            return UnsupportedSymbol("the exchange does not know this symbol", endpoint=path, request_sent=True)
        return ProviderError(f"HTTP {status}, exchange code {code}: {redact(message)[:120]}", endpoint=path,
                             request_sent=True)

    @staticmethod
    def _give_up(failure: str, path: str, attempt: int, sent: bool | None) -> NoReturn:
        raise ProviderUnavailable(f"gave up after {attempt} attempt(s): {failure}", endpoint=path, request_sent=sent)

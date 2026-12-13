"""The GET-only transport: retries, backoff, Retry-After, bans, budget, size limits and the allowlists.

No real network anywhere: replies come from a scripted httpx.MockTransport and time is a fake clock, so every wait
and deadline is exact.
"""
import httpx
import pytest

from tests.binance_helpers import FakeTime, build, ok, status
from tradeplat.market_data.providers.base import (
    GeoRestricted,
    MalformedResponse,
    ProviderBanned,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    UnsupportedSymbol,
)
from tradeplat.market_data.providers.binance import endpoints
from tradeplat.market_data.providers.binance.adapter import make_transport
from tradeplat.market_data.providers.http import HttpPolicy, WeightBudget, parse_json, validate_base_url

TIME = endpoints.TIME


def get(transport, path=TIME, params=None):
    return transport.get_json(path, params)


# --- success, JSON strictness ---

def test_success_returns_data_status_and_the_exchanges_used_weight():
    transport, server, _ = build([ok({"serverTime": 5}, {"X-MBX-USED-WEIGHT-1M": "7"})])
    reply = get(transport)
    assert (reply.data, reply.status, reply.used_weight_1m) == ({"serverTime": 5}, 200, 7)
    assert len(server.requests) == 1


@pytest.mark.parametrize("body", [b'{"a": 1.5}', b'{"a": 1e5}', b'[0.1]', b'{"a": NaN}', b'{"a": Infinity}'])
def test_json_floats_and_non_finite_constants_are_refused(body):
    transport, _, _ = build([httpx.Response(200, content=body)])
    with pytest.raises(MalformedResponse):
        get(transport)


@pytest.mark.parametrize("body", [b"", b"not json", b"\xff\xfe", b'{"a": '])
def test_unparseable_bodies_are_malformed_and_never_retried(body):
    transport, server, _ = build([httpx.Response(200, content=body)])
    with pytest.raises(MalformedResponse):
        get(transport)
    assert len(server.requests) == 1


def test_integers_and_strings_pass_untouched():
    assert parse_json(b'{"price": "0.00000001", "n": 12345678901234567890}') == {
        "price": "0.00000001", "n": 12345678901234567890}


# --- the size limit is enforced while reading ---

def test_a_declared_oversize_body_is_refused():
    transport, _, _ = build([httpx.Response(200, content=b"{}", headers={"content-length": "999999999"})],
                            policy=HttpPolicy(max_body_bytes=1000))
    with pytest.raises(MalformedResponse, match="declares"):
        get(transport)


def test_an_undeclared_oversize_body_is_stopped_mid_stream():
    read = []

    def chunks():
        for _ in range(100):
            read.append(1)
            yield b"x" * 100

    transport, _, _ = build([httpx.Response(200, content=chunks())], policy=HttpPolicy(max_body_bytes=1000))
    with pytest.raises(MalformedResponse, match="larger than"):
        get(transport)
    assert len(read) < 100  # it stopped reading, it did not download everything first


# --- retries and backoff ---

def test_a_server_error_is_retried_with_exponential_backoff_then_succeeds():
    transport, server, fake = build([status(503), status(502), status(500), ok({"serverTime": 1})])
    assert get(transport).data == {"serverTime": 1}
    assert fake.sleeps == [0.5, 1.0, 2.0]  # rng 0.5 means no jitter
    assert len(server.requests) == 4


def test_retries_are_bounded():
    transport, server, fake = build([status(503)] * 10)
    with pytest.raises(ProviderUnavailable, match="gave up after 4 attempt"):
        get(transport)
    assert len(server.requests) == 4 and len(fake.sleeps) == 3  # 1 try + 3 retries, never more


def test_max_retries_zero_means_one_attempt():
    transport, server, fake = build([status(503)] * 3, policy=HttpPolicy(max_retries=0))
    with pytest.raises(ProviderUnavailable):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []


@pytest.mark.parametrize(("rng", "factor"), [(0.0, 0.8), (0.999999, 1.2), (0.5, 1.0)])
def test_jitter_stays_inside_its_bounds(rng, factor):
    transport, _, fake = build([status(503), ok({})], rng_value=rng)
    get(transport)
    assert fake.sleeps[0] == pytest.approx(0.5 * factor, rel=1e-5)


def test_the_backoff_is_capped():
    policy = HttpPolicy(max_retries=10, backoff_base_s=4.0, backoff_cap_s=8.0, deadline_s=1000)
    transport, _, fake = build([status(503)] * 5 + [ok({})], policy=policy)
    get(transport)
    assert fake.sleeps == [4.0, 8.0, 8.0, 8.0, 8.0]


@pytest.mark.parametrize("failure", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.ConnectError("c"),
                                     httpx.RemoteProtocolError("p")])
def test_timeouts_and_connection_errors_are_retried(failure):
    transport, server, _ = build([failure, ok({"serverTime": 1})])
    assert get(transport).data == {"serverTime": 1}
    assert len(server.requests) == 2


def test_persistent_network_failure_ends_as_provider_unavailable():
    transport, server, _ = build([httpx.ConnectError("down")] * 10)
    with pytest.raises(ProviderUnavailable, match="ConnectError"):
        get(transport)
    assert len(server.requests) == 4


def test_the_total_deadline_stops_retrying_early():
    transport, server, fake = build([status(503)] * 10, policy=HttpPolicy(deadline_s=1.2))
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert fake.sleeps == [0.5] and len(server.requests) == 2  # the next 1.0 s wait would pass 1.2 s


# --- 429, 418, 451 and other statuses ---

@pytest.mark.parametrize("headers,expected", [({"Retry-After": "3"}, 3), ({"Retry-After": "600"}, 600), ({}, 60.0)],
                         ids=["small", "huge", "absent"])
def test_429_is_never_retried_in_the_same_call(headers, expected):
    transport, server, fake = build([status(429, headers=headers), ok({"serverTime": 1})])
    with pytest.raises(RateLimited) as caught:
        get(transport)
    assert caught.value.retry_after_s == expected and fake.sleeps == [] and len(server.requests) == 1
    assert caught.value.request_sent is True  # a reply was read


def test_418_is_never_retried_and_blocks_later_calls_without_any_request():
    transport, server, fake = build([status(418, headers={"Retry-After": "120"}), ok({"serverTime": 1})])
    with pytest.raises(ProviderBanned) as first:
        get(transport)
    assert first.value.retry_after_s == 120 and len(server.requests) == 1 and fake.sleeps == []
    fake.now += 30
    with pytest.raises(ProviderBanned) as again:
        get(transport)
    assert again.value.retry_after_s == pytest.approx(90) and len(server.requests) == 1  # no network use
    fake.now += 91  # the ban has passed
    assert get(transport).data == {"serverTime": 1} and len(server.requests) == 2


def test_418_without_retry_after_uses_the_default_ban_length():
    transport, _, _ = build([status(418)])
    with pytest.raises(ProviderBanned) as caught:
        get(transport)
    assert caught.value.retry_after_s == HttpPolicy().default_ban_s


def test_418_with_retry_after_zero_is_still_a_real_ban():
    # "Retry-After: 0" must never mean "no ban": a zero-second ban would let the very next call hit the exchange.
    transport, server, fake = build([status(418, headers={"Retry-After": "0"}), ok({"serverTime": 1})])
    with pytest.raises(ProviderBanned) as first:
        get(transport)
    assert first.value.retry_after_s > 0 and len(server.requests) == 1 and fake.sleeps == []
    with pytest.raises(ProviderBanned):
        get(transport)  # refused at once, without touching the network
    assert len(server.requests) == 1


def test_429_with_retry_after_zero_is_never_retried_in_the_same_call():
    # "Retry-After: 0" must never mean "retry now": that would send up to four requests back to back.
    transport, server, fake = build([status(429, headers={"Retry-After": "0"}), ok({"serverTime": 1})])
    with pytest.raises(RateLimited) as caught:
        get(transport)
    assert caught.value.retry_after_s > 0 and len(server.requests) == 1 and fake.sleeps == []


UNREADABLE = ["0", "00", "Wed, 21 Oct 2026 07:28:00 GMT", "soon", "-5", "1.5", "1234567890", "5, 10", ""]


@pytest.mark.parametrize("value", UNREADABLE)
def test_418_with_an_unreadable_retry_after_uses_the_long_interim_ban(value):
    transport, server, fake = build([status(418, headers={"Retry-After": value}), ok({})])
    with pytest.raises(ProviderBanned) as caught:
        get(transport)
    assert caught.value.retry_after_s == HttpPolicy().unreadable_ban_s == 3600.0
    fake.now += 3599
    with pytest.raises(ProviderBanned):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []  # the long ban held, nothing was sent or slept


@pytest.mark.parametrize("value", UNREADABLE)
def test_429_with_an_unreadable_retry_after_is_raised_at_once_not_retried(value):
    transport, server, fake = build([status(429, headers={"Retry-After": value}), ok({})])
    with pytest.raises(RateLimited) as caught:
        get(transport)
    assert caught.value.retry_after_s == HttpPolicy().unreadable_cooldown_s == 900.0
    assert len(server.requests) == 1 and fake.sleeps == []


def test_a_positive_whole_number_retry_after_keeps_its_old_meaning():
    transport, server, fake = build([status(418, headers={"Retry-After": "5"})])
    with pytest.raises(ProviderBanned) as caught:
        get(transport)
    assert caught.value.retry_after_s == 5  # honoured as sent, even below the default ban
    transport, server, fake = build([status(429, headers={"Retry-After": "1"}), ok({"serverTime": 1})])
    with pytest.raises(RateLimited) as limited:
        get(transport)
    assert limited.value.retry_after_s == 1 and fake.sleeps == [] and len(server.requests) == 1


def test_the_interim_unreadable_waits_must_be_positive():
    for field in ("unreadable_ban_s", "unreadable_cooldown_s"):
        with pytest.raises(ValueError):
            HttpPolicy(**{field: 0})


def test_451_is_raised_once_and_never_retried_or_bypassed():
    transport, server, fake = build([status(451), ok({})])
    with pytest.raises(GeoRestricted):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []
    assert server.requests[0].url.host == "data-api.binance.vision"  # and no other host was ever tried


def test_invalid_symbol_reply_becomes_unsupported_symbol():
    transport, server, _ = build([status(400, {"code": -1121, "msg": "Invalid symbol."})])
    with pytest.raises(UnsupportedSymbol):
        get(transport)
    assert len(server.requests) == 1


@pytest.mark.parametrize("code", [400, 401, 403, 404, 405, 409, 501])
def test_other_client_errors_are_not_retried(code):
    transport, server, _ = build([status(code, {"code": -1100, "msg": "bad apiKey=abc123 request"})])
    with pytest.raises(ProviderError) as caught:
        get(transport)
    assert len(server.requests) == 1 and "abc123" not in str(caught.value)  # the exchange's text is redacted


def test_redirects_are_not_followed():
    transport, server, _ = build([status(302, headers={"Location": "https://evil.example/"}), ok({})])
    with pytest.raises(ProviderError, match="HTTP 302"):
        get(transport)
    assert len(server.requests) == 1  # the Location was never requested


# --- the weight budget ---

def test_the_budget_waits_for_the_window_instead_of_overspending():
    policy = HttpPolicy(weight_budget_per_min=3, max_budget_wait_s=100, deadline_s=1000)
    transport, server, fake = build([ok({})] * 4, policy=policy)
    for _ in range(3):  # time weighs 1 each: 3 fit
        get(transport)
        fake.now += 1
    assert fake.sleeps == []
    get(transport)  # the 4th must wait until the first one (sent 3 s ago) leaves the 60 s window
    assert fake.sleeps == [pytest.approx(57.0)]
    assert len(server.requests) == 4


def test_a_wait_longer_than_the_cap_raises_rate_limited_without_sleeping():
    transport, server, fake = build([ok({})] * 2, policy=HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=5))
    get(transport)
    with pytest.raises(RateLimited, match="weight budget"):
        get(transport)
    assert fake.sleeps == [] and len(server.requests) == 1


def test_the_exchanges_own_used_weight_counts_even_when_ours_is_lower():
    transport, server, fake = build([ok({}, {"X-MBX-USED-WEIGHT-1M": "1199"}), ok({})],
                                    policy=HttpPolicy(weight_budget_per_min=1200))
    get(transport)  # we spent 1; the exchange says 1199 are used (another program shares the IP)
    get(transport)  # 1199 + 1 = 1200 still fits...
    assert fake.sleeps == []
    transport, server, fake = build([ok({}, {"X-MBX-USED-WEIGHT-1M": "1200"}), ok({})],
                                    policy=HttpPolicy(weight_budget_per_min=1200, max_budget_wait_s=100,
                                                      deadline_s=1000))
    get(transport)
    get(transport)  # ...but 1200 + 1 does not: it waits for the exchange's window
    assert fake.sleeps and fake.sleeps[0] == pytest.approx(60.0)


def test_every_attempt_is_charged_including_retries():
    transport, server, fake = build([status(503), status(503), ok({}), ok({})],
                                    policy=HttpPolicy(weight_budget_per_min=3))
    get(transport)  # 3 attempts, weight 1 each: exactly the budget, so only backoff sleeps happen
    assert fake.sleeps == [0.5, 1.0]
    with pytest.raises(RateLimited, match="weight budget"):  # a 4th request has no budget left
        get(transport)
    assert len(server.requests) == 3


def test_weight_budget_rejects_impossible_weights():
    fake = FakeTime()
    budget = WeightBudget(10, 60, 5, fake.clock, fake.sleep)
    for bad in (0, -1, 11):
        with pytest.raises(ValueError):
            budget.acquire(bad, "x")


def test_the_budget_wait_loop_cannot_spin_forever_on_a_frozen_clock():
    budget = WeightBudget(1, 60, 1000, lambda: 5.0, lambda s: None)  # the clock never moves
    budget.acquire(1, "x")
    with pytest.raises(RateLimited):
        budget.acquire(1, "x")


# --- allowlists: hosts, paths, parameters ---

@pytest.mark.parametrize("url", ["https://data-api.binance.vision", "https://api.binance.com",
                                 "https://api.binance.com/"])
def test_allowed_base_urls(url):
    assert validate_base_url(url, endpoints.ALLOWED_HOSTS).startswith("https://")


@pytest.mark.parametrize("url", [
    "http://api.binance.com", "https://api.binance.com:8443", "https://api.binance.com/api/v3",
    "https://user:pw@api.binance.com", "https://api.binance.com?x=1", "https://api.binance.com#f",
    "https://api1.binance.com", "https://api.binance.com.evil.example", "https://evil.example",
    "https://data-api.binance.vision.evil.example", "ftp://api.binance.com", "api.binance.com", ""])
def test_everything_else_is_refused(url):
    with pytest.raises(ValueError):
        make_transport(url)


@pytest.mark.parametrize("path", ["/api/v3/order", "/api/v3/account", "/api/v3/myTrades", "/sapi/v1/capital/config",
                                  "/fapi/v1/klines", "/api/v3/depth", "/api/v3/ping", "api/v3/time", "/api/v3/time/",
                                  "https://evil.example/api/v3/time", "/api/v3/../v3/order", ""])
def test_only_the_four_public_paths_can_be_requested(path):
    transport, server, _ = build([ok({})])
    with pytest.raises(ValueError, match="not an allowed public endpoint"):
        transport.get_json(path)
    assert server.requests == []


@pytest.mark.parametrize("name", ["signature", "timestamp", "recvWindow", "apiKey", "API_KEY", "listenKey"])
def test_authentication_style_parameters_are_never_sent(name):
    transport, server, _ = build([ok({})])
    with pytest.raises(ValueError, match="public-data only"):
        transport.get_json(TIME, {name: "x"})
    assert server.requests == []


def test_every_request_is_a_plain_get_with_only_harmless_headers():
    transport, server, _ = build([ok({"serverTime": 1}), ok([])])
    get(transport)
    get(transport, endpoints.KLINES, {"symbol": "BTCUSDT", "interval": "1h", "startTime": 0, "endTime": 3_600_000,
                                      "limit": 1000})
    for request in server.requests:
        assert request.method == "GET" and request.url.scheme == "https"
        assert request.url.host == "data-api.binance.vision"
        assert request.content == b""
        names = {k.lower() for k in request.headers}
        assert not names & {"authorization", "x-mbx-apikey", "cookie", "proxy-authorization"}
    assert server.requests[1].url.params["symbol"] == "BTCUSDT"  # parameters travel as parameters


def test_parameter_values_cannot_inject_into_the_url():
    transport, server, _ = build([ok([])])
    get(transport, endpoints.KLINES, {"symbol": "BTCUSDT&x=1/../order", "interval": "1h", "startTime": 0,
                                      "endTime": 1, "limit": 1000})
    request = server.requests[0]
    assert request.url.path == "/api/v3/klines" and request.url.params["symbol"] == "BTCUSDT&x=1/../order"


def test_the_client_is_locked_down():
    transport, _, _ = build([])
    client = transport._client
    assert client.follow_redirects is False
    assert client._trust_env is False  # proxy settings from the environment are never picked up


@pytest.mark.parametrize("bad", [dict(connect_timeout_s=0), dict(max_retries=-1), dict(jitter=1.0),
                                 dict(weight_budget_per_min=0), dict(max_body_bytes=0)])
def test_policy_rejects_nonsense(bad):
    with pytest.raises(ValueError):
        HttpPolicy(**bad)


def test_open_ended_or_fetch_everything_requests_are_refused_before_any_traffic():
    transport, server, _ = build([ok({})] * 8)
    too_many = '["' + '","'.join(f"AB{i:02d}USDT" for i in range(21)) + '"]'
    bad_requests = [
        (endpoints.EXCHANGE_INFO, None),  # no symbols: would fetch everything
        (endpoints.EXCHANGE_INFO, {"symbols": "[]"}),
        (endpoints.EXCHANGE_INFO, {"symbols": too_many}),
        (endpoints.TICKER_24H, None),
        (endpoints.TICKER_24H, {"symbols": too_many}),
        (endpoints.KLINES, {"symbol": "BTCUSDT", "interval": "1h", "limit": 1000}),  # no time range
        (endpoints.KLINES, {"symbol": "BTCUSDT", "interval": "1h", "startTime": 0, "endTime": 1}),  # no limit
    ]
    for path, params in bad_requests:
        with pytest.raises(ValueError):
            transport.get_json(path, params)
    assert server.requests == []


def test_the_documented_weights_are_what_gets_charged():
    two = '["BTCUSDT","ETHUSDT"]'
    weights = {
        (endpoints.TIME, None): 1,
        (endpoints.EXCHANGE_INFO, (("symbols", two),)): 20,
        (endpoints.TICKER_24H, (("symbols", two),)): 2,
        (endpoints.KLINES, (("symbol", "BTCUSDT"), ("interval", "1h"), ("startTime", 0), ("endTime", 1),
                            ("limit", 1000))): 2,
    }
    for (path, params), expected in weights.items():
        transport, server, _ = build([ok({"serverTime": 1} if path == endpoints.TIME else [])],
                                     policy=HttpPolicy(weight_budget_per_min=1000))
        transport.get_json(path, dict(params) if params else None)
        assert transport._budget._used(transport._clock()) == expected


# --- reliability review: deadline, ban re-check, budget under-counting ---

def test_a_budget_wait_cannot_run_past_the_total_deadline():
    # the budget alone would allow a 40 s wait, but the call only has 30 s in total
    policy = HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=100, deadline_s=30)
    transport, server, fake = build([ok({})] * 2, policy=policy)
    get(transport)
    fake.now += 20  # 40 s until the window frees up, 30 s total allowed
    with pytest.raises(RateLimited):
        get(transport)
    assert len(server.requests) == 1 and fake.sleeps == []


def test_retries_plus_waits_can_never_exceed_the_deadline():
    policy = HttpPolicy(max_retries=50, backoff_base_s=4.0, backoff_cap_s=8.0, deadline_s=30, jitter=0.0)
    transport, server, fake = build([status(503)] * 60, policy=policy, rng_value=0.5)
    start = fake.now
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert fake.now - start <= 30 and sum(fake.sleeps) <= 30


def test_each_request_gets_only_the_time_that_is_left_for_its_timeouts():
    policy = HttpPolicy(deadline_s=12, connect_timeout_s=5, read_timeout_s=10)
    transport, server, _ = build([status(503)] * 4, policy=policy)
    with pytest.raises(ProviderUnavailable):
        get(transport)
    seen = [r.extensions["timeout"] for r in server.requests]
    assert seen[0]["read"] == 10 and seen[0]["connect"] == 5  # plenty of time left: the normal timeouts
    assert all(t["read"] <= 12 and t["connect"] <= 5 for t in seen)
    assert seen[-1]["read"] < 10  # later attempts are squeezed by the time already used


def test_a_slow_body_is_cut_off_at_the_deadline():
    fake_box = {}

    def slow():
        for _ in range(100):
            fake_box["fake"].now += 1.0  # each chunk takes a second to arrive
            yield b" "

    transport, server, fake = build([httpx.Response(200, content=slow())], policy=HttpPolicy(deadline_s=5))
    fake_box["fake"] = fake
    start = fake.now
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert fake.now - start <= 7  # stopped after about 5 s, not after 100


def test_the_ban_is_checked_on_every_attempt_not_only_at_the_start():
    transport, server, fake = build([status(503), ok({})])
    transport._banned_until = fake.now + 0.1  # a ban is in force: no request may be made at all
    first = transport._refuse_while_banned
    calls = []

    def spy(path):
        calls.append(path)
        first(path)

    transport._refuse_while_banned = spy
    with pytest.raises(ProviderBanned):
        get(transport)
    assert len(calls) == 1 and server.requests == []
    transport._banned_until = float("-inf")
    calls.clear()
    get(transport)  # 503 then success: the check ran for both attempts
    assert len(calls) == 2


def test_requests_sent_after_the_exchanges_last_count_are_added_on_top_of_it():
    # the exchange says 1190 used; then one request times out (no count comes back); then we try again
    policy = HttpPolicy(weight_budget_per_min=1200, max_budget_wait_s=1, deadline_s=100)
    transport, server, fake = build([ok({}, {"X-MBX-USED-WEIGHT-1M": "1190"}), httpx.ReadTimeout("t"), ok({})],
                                    policy=policy)
    get(transport)  # 1190 reported (this response counted our request)
    fake.now += 1
    transport._budget.acquire(1, TIME)  # an unreported request goes out: 1190 + 1 = 1191 used
    fake.now += 1
    transport._budget.acquire(9, TIME)  # 1200: exactly full
    with pytest.raises(RateLimited):
        transport._budget.acquire(1, TIME)  # old logic (max of the two numbers) would have allowed this one


def test_the_exchanges_count_stops_mattering_after_its_window():
    transport, _, fake = build([ok({}, {"X-MBX-USED-WEIGHT-1M": "1200"}), ok({})],
                               policy=HttpPolicy(weight_budget_per_min=1200, deadline_s=1000))
    get(transport)
    fake.now += 61
    get(transport)
    assert fake.sleeps == []


# --- deadline boundaries, retry-exhaustion ordering, budget snapshot boundary ---

def test_a_response_that_finishes_exactly_at_the_deadline_is_refused():
    box = {}

    def body():
        box["fake"].now += 5.0  # the single chunk arrives exactly when the 5 s deadline ends
        yield b"{}"

    transport, server, fake = build([httpx.Response(200, content=body())], policy=HttpPolicy(deadline_s=5))
    box["fake"] = fake
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert len(server.requests) == 1 and len(transport._budget._entries) == 1


def test_an_empty_response_that_finishes_after_the_deadline_is_refused():
    box = {}

    def empty_body():
        box["fake"].now += 6.0  # time passes while reading, but no chunk is ever produced
        return
        yield b""  # pragma: no cover  (makes this a generator)

    transport, server, fake = build([httpx.Response(200, content=empty_body())], policy=HttpPolicy(deadline_s=5))
    box["fake"] = fake
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert len(server.requests) == 1


def test_a_retry_sleep_that_would_land_exactly_on_the_deadline_is_not_taken():
    policy = HttpPolicy(deadline_s=0.5, jitter=0.0, backoff_base_s=0.5)  # the first backoff is exactly 0.5 s
    transport, server, fake = build([status(503), ok({})], policy=policy)
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert fake.sleeps == [] and len(server.requests) == 1 and len(transport._budget._entries) == 1


def test_a_sleep_that_ends_exactly_on_the_deadline_sends_nothing_and_reserves_nothing():
    policy = HttpPolicy(deadline_s=10, jitter=0.0, backoff_base_s=1.0)
    transport, server, fake = build([status(503), ok({})], policy=policy)
    real_sleep = fake.sleep
    fake.sleep = lambda s: real_sleep(9.0 + s)  # the sleep returns late, exactly at the 10 s deadline
    transport._sleep = fake.sleep
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert len(server.requests) == 1  # no second request
    assert len(transport._budget._entries) == 1  # and no second budget reservation


def test_an_attempt_that_starts_after_the_deadline_never_reserves_weight_or_sends():
    policy = HttpPolicy(deadline_s=10, jitter=0.0, backoff_base_s=1.0)
    transport, server, fake = build([status(503), ok({})], policy=policy)
    real_sleep = fake.sleep
    transport._sleep = lambda s: real_sleep(s + 20.0)  # oversleeps well past the deadline
    with pytest.raises(ProviderUnavailable, match="deadline"):
        get(transport)
    assert len(server.requests) == 1 and len(transport._budget._entries) == 1


def test_when_the_deadline_and_the_retry_count_are_both_exhausted_the_deadline_is_the_reason():
    policy = HttpPolicy(max_retries=0, deadline_s=0.4, jitter=0.0, backoff_base_s=0.5)
    transport, server, _ = build([status(503)], policy=policy)
    with pytest.raises(ProviderUnavailable) as caught:
        get(transport)
    assert "deadline of 0.4s reached" in str(caught.value)
    # with time to spare, the retry count is still what stops it
    transport, _, _ = build([status(503)], policy=HttpPolicy(max_retries=0))
    with pytest.raises(ProviderUnavailable) as caught:
        get(transport)
    assert "deadline" not in str(caught.value) and "gave up after 1 attempt" in str(caught.value)


def test_a_request_recorded_at_the_same_instant_as_the_servers_count_is_not_mistaken_for_part_of_it():
    fake = FakeTime()
    budget = WeightBudget(1200, 60, 0.5, fake.clock, fake.sleep)  # the clock never moves in this test
    budget.acquire(1, "x")  # request A
    budget.observe(1190)  # the exchange's reply to A says 1190 are used (A included)
    budget.acquire(9, "x")  # request B at the very same instant: NOT in the 1190
    assert budget._used(fake.clock()) == 1199  # 1190 + B, A not counted twice
    with pytest.raises(RateLimited):
        budget.acquire(5, "x")  # 1199 + 5 > 1200
    budget.acquire(1, "x")  # 1199 + 1 = 1200 fits exactly


def test_a_request_already_in_the_servers_count_is_not_counted_twice():
    fake = FakeTime()
    budget = WeightBudget(1200, 60, 0.5, fake.clock, fake.sleep)
    budget.acquire(1, "x")
    budget.observe(1199)  # includes our request
    budget.acquire(1, "x")  # 1199 + 1 = 1200: fits only if A was not counted again
    assert budget._used(fake.clock()) == 1200


# --- the wait must follow the same rule as the usage count (server snapshot + later reservations) ---

def budget10():
    """A budget of 10 per 60 s that may wait up to 100 s, on a clock we move by hand."""
    fake = FakeTime()
    return WeightBudget(10, 60, 100, fake.clock, fake.sleep), fake, fake.now


def test_a_wait_does_not_stop_at_the_expiry_of_a_reservation_the_servers_count_already_covers():
    budget, fake, t0 = budget10()
    budget.acquire(2, "x")  # A, before the snapshot; would expire at t0+60
    fake.now = t0 + 10
    budget.observe(8)  # the exchange's count (covers A); fresh until t0+70
    fake.now = t0 + 20
    budget.acquire(2, "x")  # B, after the snapshot; expires at t0+80
    assert budget._used(fake.now) == 10  # 8 + 2
    budget.acquire(1, "x")
    # A's expiry (t0+60) frees nothing, because the server's 8 is still counted. The first moment 1 more fits is the
    # end of the snapshot window, t0+70. Waiting for A first and then for B (t0+80) would be 40 + 20 seconds.
    assert fake.sleeps == [50.0] and fake.now == t0 + 70
    assert budget._used(fake.now) == 3  # snapshot stale: B (2) + the new request (1)


def test_the_server_baseline_stays_occupied_until_its_own_window_ends():
    budget, fake, t0 = budget10()
    budget.acquire(6, "x")  # C, pre-snapshot, expires t0+60
    fake.now = t0 + 30
    budget.observe(6)  # fresh until t0+90
    fake.now = t0 + 40
    budget.acquire(4, "x")  # D, post-snapshot, expires t0+100
    budget.acquire(3, "x")
    assert fake.sleeps == [50.0] and fake.now == t0 + 90  # not 20 + 40: C leaving at t0+60 changes nothing
    assert budget._used(fake.now) == 7  # D (4) + the new request (3)


def test_the_budget_frees_up_when_the_post_snapshot_reservation_expires():
    budget, fake, t0 = budget10()
    budget.acquire(2, "x")  # A
    budget.observe(2)  # snapshot at t0, covers A, stale from t0+60
    fake.now = t0 + 10
    budget.acquire(8, "x")  # B, after the snapshot, expires t0+70
    budget.acquire(5, "x")  # at t0+60 the snapshot is stale but B (8) still blocks; B's expiry decides
    assert fake.sleeps == [60.0] and fake.now == t0 + 70
    assert budget._used(fake.now) == 5


def test_a_stale_server_snapshot_leaves_the_local_window_in_charge():
    budget, fake, t0 = budget10()
    budget.acquire(6, "x")  # A, expires t0+60
    fake.now = t0 + 1
    budget.observe(5)  # stale from t0+61
    fake.now = t0 + 30
    budget.acquire(4, "x")  # B, expires t0+90
    fake.now = t0 + 65  # A has expired and the snapshot is stale
    budget.acquire(7, "x")  # only B (4) counts: 4 + 7 > 10, so wait for B
    assert fake.sleeps == [25.0] and fake.now == t0 + 90


def test_after_the_wait_the_budget_fills_exactly_to_its_limit_and_no_further():
    budget, fake, t0 = budget10()
    budget.acquire(2, "x")
    fake.now = t0 + 10
    budget.observe(8)
    fake.now = t0 + 20
    budget.acquire(2, "x")
    budget.acquire(1, "x")  # waits until t0+70 (see the first test)
    budget.acquire(7, "x")  # 2 + 1 + 7 = 10: exactly the budget, allowed with no further wait
    assert fake.sleeps == [50.0] and budget._used(fake.now) == 10
    with pytest.raises(RateLimited):
        budget.acquire(1, "x", max_wait_s=0)  # one more unit does not fit


def test_a_high_server_count_with_little_local_use_waits_for_the_snapshot_window():
    budget, fake, t0 = budget10()
    budget.acquire(1, "x")
    budget.observe(9)  # the other programs on this IP use 8 of the 10
    fake.now = t0 + 5
    budget.acquire(3, "x")  # local use is only 1, but the exchange's 9 + 3 > 10
    assert fake.sleeps == [55.0] and fake.now == t0 + 60


# --- the used-weight header is read as ASCII digits only (not Unicode digits) ---

USED = "X-MBX-USED-WEIGHT-1M"


def raw_weight(value):
    """A reply whose header value is sent as UTF-8 bytes, as a real server could (a dict would need ASCII)."""
    return httpx.Response(200, content=b"{}", headers=[(USED.encode(), value.encode("utf-8"))])
UNICODE_WEIGHTS = ["\u0661\u0662", "\u06f1\u06f2", "\uff11\uff12", "1\u0662", "\u06623", "\u0660"]


@pytest.mark.parametrize("value", UNICODE_WEIGHTS)
def test_unicode_digits_in_the_used_weight_header_are_ignored(value):
    transport, _, _ = build([raw_weight(value)])
    assert get(transport).used_weight_1m is None


def test_a_unicode_used_weight_cannot_move_the_local_budget():
    # Arabic-Indic 1200 would read as 1200 and make the NEXT request wait for the exchange window
    transport, _, fake = build([raw_weight("\u0661\u0662\u0660\u0660"), ok({})],
                               policy=HttpPolicy(weight_budget_per_min=1200))
    get(transport)
    get(transport)
    assert fake.sleeps == []


@pytest.mark.parametrize("value,expected", [("7", 7), ("0", 0), ("0007", 7), ("123456789", 123456789), (" 7 ", 7)])
def test_ascii_used_weight_values_still_parse(value, expected):
    transport, _, _ = build([ok({}, {USED: value})])
    assert get(transport).used_weight_1m == expected


@pytest.mark.parametrize("value", ["", "-1", "+1", "1.5", "1e3", "1 2", "1234567890", "x", "0x10"])
def test_other_used_weight_values_are_still_ignored(value):
    transport, _, _ = build([ok({}, {USED: value})])
    assert get(transport).used_weight_1m is None


def test_retry_after_classification_was_already_ascii_only():
    from tradeplat.market_data.providers.base import RetryAfterKind, classify_retry_after
    for value in UNICODE_WEIGHTS:
        assert classify_retry_after(value).kind is RetryAfterKind.UNREADABLE
    assert classify_retry_after("30").seconds == 30


# --- send-state metadata (M2-C8f-C-C-B0): request_sent says only what the transport can establish ---

def sent_flag(transport, **kw):
    with pytest.raises(ProviderError) as caught:
        get(transport, **kw)
    return caught.value.request_sent


def test_a_reply_that_cannot_be_decoded_is_marked_as_received():
    broken = httpx.Response(200, content=iter([b"not gzip at all"]), headers={"content-encoding": "gzip"})
    transport, _, _ = build([broken])
    with pytest.raises(MalformedResponse, match="could not be decoded") as caught:
        get(transport)
    assert caught.value.request_sent is True


def test_an_oversize_declared_or_streamed_or_invalid_body_is_marked_as_received():
    declared = httpx.Response(200, content=b"{}", headers={"content-length": "999999999"})
    streamed = httpx.Response(200, content=iter([b"x" * 500] * 10))  # no content-length: stopped mid-stream
    invalid = httpx.Response(200, content=b"not json")
    for reply in (declared, streamed, invalid):
        transport, server, _ = build([reply], policy=HttpPolicy(max_body_bytes=1000))
        assert sent_flag(transport) is True
        assert len(server.requests) == 1  # and still never retried


def test_a_local_budget_refusal_before_any_send_is_marked_unsent():
    transport, server, fake = build([ok({})] * 2, policy=HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=5))
    get(transport)
    with pytest.raises(RateLimited, match="weight budget") as caught:
        get(transport)
    assert caught.value.request_sent is False and caught.value.proven_unsent
    assert fake.sleeps == [] and len(server.requests) == 1


def test_a_budget_deadline_refusal_before_any_send_is_marked_unsent():
    policy = HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=100, deadline_s=2.0)
    transport, server, _ = build([ok({})] * 2, policy=policy)
    get(transport)
    assert sent_flag(transport) is False  # the wait would pass the deadline, so it is refused before sending
    assert len(server.requests) == 1


def test_a_budget_refusal_after_an_uncertain_earlier_attempt_is_not_claimed_unsent():
    policy = HttpPolicy(weight_budget_per_min=1, max_budget_wait_s=0.1, deadline_s=1000, backoff_base_s=0.01,
                        max_retries=3)
    transport, server, _ = build([httpx.ReadTimeout("t"), ok({})], policy=policy)
    with pytest.raises(RateLimited) as caught:  # the retry cannot be afforded; the first attempt may be out
        get(transport)
    assert caught.value.request_sent is None and not caught.value.proven_unsent
    assert len(server.requests) == 1


def test_connection_failures_and_timeouts_stay_uncertain():
    for failure in (httpx.ConnectError("c"), httpx.ReadTimeout("t"), httpx.RemoteProtocolError("p")):
        transport, _, _ = build([failure] * 10)
        assert sent_flag(transport) is None


def test_metadata_changes_leave_messages_and_behavior_unchanged():
    transport, server, _ = build([httpx.Response(200, content=b"not json")])
    with pytest.raises(MalformedResponse) as caught:
        get(transport)
    assert str(caught.value).startswith(f"{TIME}: not valid JSON of the documented kind (")
    assert caught.value.__cause__ is not None and len(server.requests) == 1
    assert "http" not in str(caught.value).lower().replace("json", "")

"""Provider request budgets: rate limits, retries and rejected keys (R18)."""

import asyncio
import email.utils
import os
import tempfile
import unittest
from unittest import mock

import httpx

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="amm-provider-"))
os.environ.setdefault("AMM_UPDATE_CHECK", "0")

import app.main as main
from app.api.stashdb import GraphQLError, StashDBClient, _classify_error as _classify_stashdb
from app.api.tpdb import API_BASE, TPDBClient
from app.core import provider_budget
from app.core.provider_budget import CredentialsRejected, ProviderBudget
from tests.settled_client import SettledClient

START = 1000.0
CLEAN_ANSWER_SECONDS = 0.08
FAILING_ANSWER_SECONDS = 0.06    # 2 × 0.06 falls inside the clean miss's second wait
SCENE = {"id": "1", "title": "Good Scene", "date": "2020-01-01", "site": {"name": "Studio"}, "performers": []}


class FakeTime:
    """A clock that moves only when someone sleeps."""

    def __init__(self):
        self.now = START
        self.slept = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class HeldTime(FakeTime):
    """A clock whose sleepers wait until the test releases them."""

    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()
        self.sleepers = 0

    async def sleep(self, seconds):
        self.slept.append(seconds)
        until = self.now + seconds
        self.sleepers += 1
        await self.release.wait()
        self.now = max(self.now, until)

    async def sleeping(self, count):
        while self.sleepers < count:
            await asyncio.sleep(0)


def budget(time: FakeTime, limit: int = provider_budget.DEFAULT_LIMIT) -> ProviderBudget:
    return ProviderBudget(limit, clock=time.clock, wall_clock=time.clock, sleep=time.sleep)


def answers(*responses):
    """A send() that returns (or raises) each of `responses` in turn, counting calls."""
    queue = list(responses)
    calls = []

    async def send():
        calls.append(True)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return send, calls


def run(coroutine):
    return asyncio.run(coroutine)


class BudgetTest(unittest.TestCase):
    def test_a_429_waits_its_retry_after_then_sends_again(self):
        time = FakeTime()
        send, calls = answers(httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200))
        self.assertEqual(run(budget(time).request(send)).status_code, 200)
        self.assertEqual((len(calls), time.slept), (2, [7.0]))

    def test_an_http_date_retry_after_is_understood(self):
        time = FakeTime()
        when = email.utils.formatdate(START + 12, usegmt=True)
        send, calls = answers(httpx.Response(429, headers={"Retry-After": when}), httpx.Response(200))
        run(budget(time).request(send))
        self.assertEqual(time.slept, [12.0])

    def test_a_retry_after_beyond_the_bound_is_not_waited_for(self):
        time = FakeTime()
        send, calls = answers(httpx.Response(429, headers={"Retry-After": "3600"}))
        response = run(budget(time).request(send))
        self.assertEqual((response.status_code, len(calls), time.slept), (429, 1, []))

    def test_a_rate_limit_pauses_every_request_to_that_provider_and_no_other(self):
        time = HeldTime()
        limited, other = budget(time), budget(time)
        sent_at = {}

        def recording(name):
            async def send():
                sent_at[name] = time.now
                return httpx.Response(200)
            return send

        async def scenario():
            first, _ = answers(httpx.Response(429, headers={"Retry-After": "5"}), httpx.Response(200))
            pausing = asyncio.create_task(limited.request(first))
            await time.sleeping(1)
            self.assertEqual(limited.status(), {"state": provider_budget.STATE_WAITING, "wait_seconds": 5})
            same = asyncio.create_task(limited.request(recording("same provider")))
            await other.request(recording("other provider"))
            await time.sleeping(2)
            self.assertNotIn("same provider", sent_at, "the same provider is held while paused")
            time.release.set()
            await asyncio.gather(pausing, same)

        run(scenario())
        self.assertEqual(sent_at["other provider"], START, "another provider is not held back")
        self.assertEqual(sent_at["same provider"], START + 5, "the same provider goes once the pause is over")

    def test_server_errors_and_dropped_connections_are_retried_a_bounded_number_of_times(self):
        time = FakeTime()
        send, calls = answers(httpx.Response(503), httpx.Response(502), httpx.Response(500))
        self.assertEqual(run(budget(time).request(send)).status_code, 500)
        self.assertEqual((len(calls), time.slept), (provider_budget.MAX_ATTEMPTS, list(provider_budget.BACKOFF_SECONDS)))

        time = FakeTime()
        dropped = httpx.ConnectError("refused")
        send, calls = answers(dropped, dropped, httpx.Response(200))
        self.assertEqual(run(budget(time).request(send)).status_code, 200)
        send, calls = answers(dropped, dropped, dropped)
        with self.assertRaises(httpx.ConnectError):
            run(budget(FakeTime()).request(send))
        self.assertEqual(len(calls), provider_budget.MAX_ATTEMPTS)

    def test_a_rejected_key_is_sent_once_and_never_again(self):
        time = FakeTime()
        provider = budget(time)
        send, calls = answers(httpx.Response(401))
        self.assertEqual(run(provider.request(send)).status_code, 401)
        with self.assertRaises(CredentialsRejected):
            run(provider.request(send))
        self.assertEqual((len(calls), time.slept), (1, []))
        self.assertEqual(provider.status()["state"], provider_budget.STATE_KEY_REJECTED)

    def test_other_client_errors_are_final(self):
        send, calls = answers(httpx.Response(404))
        self.assertEqual(run(budget(FakeTime()).request(send)).status_code, 404)
        self.assertEqual(len(calls), 1)

    def test_the_limit_caps_requests_in_flight(self):
        provider = budget(FakeTime(), limit=2)
        flight = {"now": 0, "most": 0}

        async def send():
            flight["now"] += 1
            flight["most"] = max(flight["most"], flight["now"])
            await asyncio.sleep(0.01)
            flight["now"] -= 1
            return httpx.Response(200)

        async def many():
            await asyncio.gather(*[provider.request(send) for _ in range(6)])

        run(many())
        self.assertEqual(flight["most"], 2)


def tpdb_client(handler, time: FakeTime) -> TPDBClient:
    client = TPDBClient(api_key="test-key")
    client._client = httpx.AsyncClient(base_url=API_BASE, transport=httpx.MockTransport(handler))
    client.budget = budget(time)
    return client


def files(*titles):
    return [{"path": f"/nowhere/{title}.mp4", "filename": f"{title}.mp4", "scene_title": title} for title in titles]


class MatchingTest(unittest.TestCase):
    """The real match endpoint against a mocked ThePornDB."""

    def setUp(self):
        self.client = SettledClient(main.app)
        self.requests = []
        self.busy = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("parse") or request.url.params.get("q") or ""
        self.requests.append(query)
        if "Busy" in query and self.busy:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"data": [SCENE] if "Good" in query or "Busy" in query else []})

    def match(self, provider, batch):
        with mock.patch.object(main, "tpdb", provider):
            response = self.client.post("/api/match", json={"files": batch, "datasource": "tpdb"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["matches"]

    def test_a_rate_limited_file_says_so_and_retrying_it_alone_matches_it(self):
        time = FakeTime()
        provider = tpdb_client(self.handler, time)
        first = self.match(provider, files("Good Scene", "Busy Scene"))
        self.assertEqual(first[0]["match"]["title"], "Good Scene")
        self.assertEqual((first[1]["match"], first[1]["lookup_error"]), (None, provider_budget.ERROR_RATE_LIMIT))
        self.assertEqual(time.slept, [], "a two-minute Retry-After is beyond the bound: nothing waits")

        self.busy = False
        self.requests.clear()
        retried = self.match(provider, files("Busy Scene"))
        self.assertEqual(retried[0]["match"]["title"], "Good Scene")
        self.assertTrue(self.requests and all("Busy" in query for query in self.requests),
                        "only the failed file is asked for again")

    def test_a_rejected_key_stops_after_its_first_request(self):
        sent = []

        def refuse(request):
            sent.append(request)
            return httpx.Response(401)

        results = self.match(tpdb_client(refuse, FakeTime()), files("A", "B", "C", "D"))
        self.assertEqual([result["lookup_error"] for result in results], [provider_budget.ERROR_AUTH] * 4)
        self.assertEqual(len(sent), 1, "one refusal, then nothing more is sent")

    def test_concurrent_files_keep_their_own_errors(self):
        async def slow_misses(request):
            # Each file asks twice. The failing files' second answer arrives while
            # the clean miss is still waiting for its own second answer.
            query = request.url.params.get("parse") or request.url.params.get("q") or ""
            await asyncio.sleep(CLEAN_ANSWER_SECONDS if "Nothing" in query else FAILING_ANSWER_SECONDS)
            return self.handler(request)

        results = self.match(tpdb_client(slow_misses, FakeTime()), files("Busy One", "Nothing Here", "Busy Two"))
        self.assertEqual([result.get("lookup_error") for result in results],
                         [provider_budget.ERROR_RATE_LIMIT, None, provider_budget.ERROR_RATE_LIMIT],
                         "a plain miss is not labelled with another file's rate limit")

    def test_logs_carry_no_query(self):
        with mock.patch("builtins.print") as printed:
            self.match(tpdb_client(self.handler, FakeTime()), files("Busy Private Name"))
        logged = " ".join(str(call.args) for call in printed.call_args_list)
        self.assertIn("HTTP 429", logged)
        self.assertNotIn("Private", logged)


class StashDBKeyTest(unittest.TestCase):
    def test_a_graphql_not_authorized_answer_counts_as_a_rejected_key(self):
        sent = []

        def refuse(request):
            sent.append(request)
            return httpx.Response(200, json={"errors": [{"message": "Not authorized"}]})

        client = StashDBClient(api_key="test-key")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
        client.budget = budget(FakeTime())

        async def twice():
            first = (await client.search_scene("Anything"), client.last_error)
            second = (await client.search_scene("Anything"), client.last_error)
            return first, second

        self.assertEqual(run(twice()), (([], provider_budget.ERROR_AUTH), ([], provider_budget.ERROR_AUTH)))
        self.assertEqual(len(sent), 1)
        self.assertEqual(client.budget.status()["state"], provider_budget.STATE_KEY_REJECTED)


class StatusAndSettingsTest(unittest.TestCase):
    def test_the_status_and_each_providers_limit_are_reported(self):
        client = SettledClient(main.app)
        status = client.get("/api/provider-status").json()
        self.assertEqual(set(status), {"tpdb", "stashdb"})
        with mock.patch.object(main, "_load_settings", return_value={"provider_concurrency": {"tpdb": 99, "stashdb": 2}}):
            self.assertEqual(main._provider_limits(), {"tpdb": provider_budget.LIMIT_MAX, "stashdb": 2})
        with mock.patch.object(main, "_load_settings", return_value={"provider_concurrency": {"tpdb": "3"}}):
            self.assertEqual(main._provider_limits(), {"tpdb": provider_budget.DEFAULT_LIMIT,
                                                       "stashdb": provider_budget.DEFAULT_LIMIT})

    def test_saving_settings_keeps_a_client_whose_key_did_not_change(self):
        store = {"tpdb_api_key": "key-one"}

        def saved_key(environment_name, settings_name):
            return (store[settings_name], "settings") if store.get(settings_name) else (None, None)

        def save(settings):
            store.clear()
            store.update(settings)

        kept = TPDBClient(api_key="key-one")
        kept.budget.reject_credentials()
        client = SettledClient(main.app)
        with mock.patch.object(main, "_effective_key", side_effect=saved_key), \
                mock.patch.object(main, "_load_settings", side_effect=lambda: dict(store)), \
                mock.patch.object(main, "_save_settings", side_effect=save), \
                mock.patch.object(main, "tpdb", kept), mock.patch.object(main, "stashdb", None):
            answer = client.post("/api/settings", json={"provider_concurrency": {"tpdb": 2, "imdb": 9}}).json()
            self.assertIs(main.tpdb, kept, "the same client, so a pause the provider asked for still holds")
            self.assertEqual(kept.budget.status()["state"], provider_budget.STATE_READY, "a rejected key is tried again")
            self.assertEqual(answer["provider_concurrency"], {"tpdb": 2, "stashdb": provider_budget.DEFAULT_LIMIT})
            self.assertEqual(store["provider_concurrency"], {"tpdb": 2, "stashdb": provider_budget.DEFAULT_LIMIT},
                             "an unknown provider is ignored")

            client.post("/api/settings", json={"tpdb_api_key": "key-two"})
            self.assertIsNot(main.tpdb, kept, "a changed key makes a new client")
            self.assertEqual(main.tpdb.api_key, "key-two")


class MergingTest(unittest.TestCase):
    def test_identical_requests_in_flight_are_sent_once(self):
        provider = budget(FakeTime())
        sent = []

        async def send():
            sent.append(True)
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"n": len(sent)})

        async def scenario():
            same = await asyncio.gather(provider.request(send, key="a"), provider.request(send, key="a"))
            other = await provider.request(send, key="b")
            again = await provider.request(send, key="a")
            return same, other, again

        same, other, again = run(scenario())
        self.assertIs(same[0], same[1])
        self.assertEqual(len(sent), 3, "one for both 'a's, one for 'b', and 'a' again once the first had finished")

    def test_one_caller_cancelling_does_not_cancel_the_other(self):
        provider = budget(FakeTime())

        async def send():
            await asyncio.sleep(0.02)
            return httpx.Response(200)

        async def scenario():
            first = asyncio.create_task(provider.request(send, key="a"))
            second = asyncio.create_task(provider.request(send, key="a"))
            await asyncio.sleep(0)
            first.cancel()
            return (await second).status_code, first

        status, first = run(scenario())
        self.assertEqual(status, 200)
        self.assertTrue(first.cancelled())

    def test_two_files_with_the_same_search_ask_once(self):
        asked = []

        async def slow(request):
            asked.append(str(request.url))
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={"data": [SCENE]})

        client = SettledClient(main.app)
        twins = [{"path": f"/nowhere/{name}.mp4", "filename": "Good Scene.mp4", "scene_title": "Good Scene"}
                 for name in ("copy one", "copy two")]
        with mock.patch.object(main, "tpdb", tpdb_client(slow, FakeTime())):
            results = client.post("/api/match", json={"files": twins, "datasource": "tpdb"}).json()["matches"]
        self.assertEqual([result["match"]["title"] for result in results], ["Good Scene", "Good Scene"])
        self.assertEqual(len(asked), len(set(asked)), "each distinct request went out once")


class KindTest(unittest.TestCase):
    def test_a_refused_request_is_not_called_a_network_error(self):
        refused = httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://example.invalid"),
                                        response=httpx.Response(422))
        self.assertEqual(provider_budget.error_kind(refused), provider_budget.ERROR_REJECTED)
        self.assertEqual(provider_budget.error_kind(httpx.ConnectError("x")), provider_budget.ERROR_NETWORK)
        self.assertEqual(_classify_stashdb(GraphQLError("StashDB GraphQL error: bad query")), provider_budget.ERROR_REJECTED)
        self.assertEqual(_classify_stashdb(GraphQLError("Not authorized")), provider_budget.ERROR_AUTH)


if __name__ == "__main__":
    unittest.main()

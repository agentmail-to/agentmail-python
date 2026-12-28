from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agentmail import AgentMail, AsyncAgentMail
from agentmail.core import http_client as http
from agentmail.core.api_error import ApiError


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize(
    "headers,delay",
    [
        ({"Retry-After": "1"}, 1.1),
        ({"Retry-After-Ms": "4500"}, 4.95),
        ({"Retry-After": "2", "Retry-After-Ms": "100"}, 2.2),
        ({"Retry-After": "60"}, 60),
        ({"Retry-After": "120"}, None),
        ({"Retry-After-Ms": "60001"}, None),
        ({"X-RateLimit-Reset": "1700000090"}, None),
        ({"Retry-After": "Tue, 14 Nov 2023 22:13:25 GMT"}, 5.5),
        ({"Retry-After-Ms": "bad", "Retry-After": "bad"}, 1),
    ],
)
async def test_rate_limit(async_mode, headers, delay):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers=headers, json={"message": "wait"})
        return httpx.Response(200, json={"count": 0, "inboxes": []})

    transport = httpx.MockTransport(handler)

    async def run():
        if async_mode:
            async with httpx.AsyncClient(transport=transport) as client:
                return await AsyncAgentMail(api_key="fixture", httpx_client=client).inboxes.list()
        with httpx.Client(transport=transport) as sync:
            return AgentMail(api_key="fixture", httpx_client=sync).inboxes.list()

    with (
        patch.object(http.time, "time", return_value=1700000000),
        patch.object(http, "random", return_value=0.5),
        patch.object(http.time, "sleep") as sleep,
        patch.object(http.asyncio, "sleep", new_callable=AsyncMock) as asleep,
    ):
        if delay is None:
            with pytest.raises(ApiError) as exc:
                await run()
            assert exc.value.status_code == 429
            assert exc.value.body == {"message": "wait"}
            for key, value in headers.items():
                assert exc.value.headers[key.lower()] == value
            assert len(calls) == 1
            sleep.assert_not_called()
            asleep.assert_not_called()
        else:
            assert (await run()).count == 0
            assert len(calls) == 2
            if async_mode:
                asleep.assert_awaited_once_with(pytest.approx(delay))
            else:
                sleep.assert_called_once_with(pytest.approx(delay))


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_retry_budget(limit):
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "1"}, json={}))
    with httpx.Client(transport=transport) as client, patch.object(http.time, "sleep") as sleep:
        with pytest.raises(ApiError):
            AgentMail(api_key="fixture", httpx_client=client).inboxes.list(request_options={"max_retries": limit})
        assert sleep.call_count == limit


def test_other_retry_status_unchanged():
    response = httpx.Response(503, headers={"Retry-After": "2"})
    assert http._retry_timeout(response, 0) == 2

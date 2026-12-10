"""Exercise retry decisions through real SDK clients and in-memory HTTP transports."""

import inspect
import uuid
from typing import Any

import httpx
import pytest

from agentmail import AgentMail, AsyncAgentMail
from agentmail.core.api_error import ApiError
from agentmail.environment import AgentMailEnvironment

ENV = AgentMailEnvironment(http="https://offline.invalid", websockets="wss://offline.invalid")
SENT = {"message_id": "mock-message", "thread_id": "mock-thread"}
OPERATIONS = ["send", "reply", "reply_all", "forward", "draft"]


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agentmail.core.http_client._retry_timeout", lambda **kwargs: 0)


class Recorder:
    def __init__(self, status: int, persistent: bool = False) -> None:
        self.status = status
        self.persistent = persistent
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.persistent or len(self.requests) == 1:
            return httpx.Response(self.status, json={"message": "ambiguous response"})
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "inboxes": []})
        return httpx.Response(200, json=SENT)


async def invoke(client: Any, operation: str = "send", **kwargs: Any) -> Any:
    if operation == "draft":
        result = client.inboxes.drafts.send("inbox", "draft", **kwargs)
    elif operation == "read":
        result = client.inboxes.list(**kwargs)
    else:
        args = ["inbox"] if operation == "send" else ["inbox", "original-message"]
        result = getattr(client.inboxes.messages, operation)(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


def make_client(is_async: bool, recorder: Any, **kwargs: Any) -> tuple[Any, Any]:
    http_kwargs = kwargs.pop("http_kwargs", {})
    if is_async:
        async_http = httpx.AsyncClient(transport=httpx.MockTransport(recorder), **http_kwargs)
        return AsyncAgentMail(api_key="offline-test", environment=ENV, httpx_client=async_http, **kwargs), async_http
    http = httpx.Client(transport=httpx.MockTransport(recorder), **http_kwargs)
    return AgentMail(api_key="offline-test", environment=ENV, httpx_client=http, **kwargs), http


async def close(http: Any) -> None:
    if isinstance(http, httpx.AsyncClient):
        await http.aclose()
    else:
        http.close()


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("status", [408, 409, 500, 502, 503, 504])
async def test_unkeyed_send_stops_after_ambiguous_response(is_async: bool, operation: str, status: int) -> None:
    recorder = Recorder(status)
    client, http = make_client(is_async, recorder)
    try:
        with pytest.raises(ApiError) as error:
            await invoke(client, operation)
        assert error.value.status_code == status
        assert len(recorder.requests) == 1
        assert recorder.requests[0].headers.get("idempotency-key") is None
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("source", ["argument", "additional", "client-lower", "argument-over-httpx"])
async def test_keyed_send_retries_with_one_effective_key(is_async: bool, operation: str, source: str) -> None:
    recorder = Recorder(502)
    client_kwargs: dict[str, Any] = {}
    call_kwargs: dict[str, Any] = {}
    if source == "argument":
        call_kwargs["idempotency_key"] = "effective-key"
    elif source == "additional":
        call_kwargs["request_options"] = {"additional_headers": {"iDeMpOtEnCy-KeY": "effective-key"}}
    elif source == "client-lower":
        client_kwargs["headers"] = {"idempotency-key": "effective-key"}
    else:
        # httpx drops its own default key when the SDK passes one, so only the SDK key is sent.
        client_kwargs["http_kwargs"] = {"headers": {"idempotency-key": "httpx-key"}}
        call_kwargs["idempotency_key"] = "effective-key"
    client, http = make_client(is_async, recorder, **client_kwargs)
    try:
        result = await invoke(client, operation, **call_kwargs)
        assert result.message_id == "mock-message"
        assert [r.headers.get_list("idempotency-key") for r in recorder.requests] == [
            ["effective-key"],
            ["effective-key"],
        ]
    finally:
        await close(http)


CONFLICTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "client-title": ({"headers": {"Idempotency-Key": "client-key"}}, {}),
    "client-and-argument": ({"headers": {"IDEMPOTENCY-KEY": "client-key"}}, {"idempotency_key": "argument-key"}),
    "override": (
        {"headers": {"IDEMPOTENCY-KEY": "client-key"}},
        {"idempotency_key": "argument-key", "request_options": {"additional_headers": {"idempotency-key": "e"}}},
    ),
    **{
        f"removed-{casing}": (
            {"headers": {"idempotency-key": "client-key"}},
            {"idempotency_key": "argument-key", "request_options": {"additional_headers": {casing: None}}},
        )
        for casing in ["Idempotency-Key", "idempotency-key", "IDEMPOTENCY-KEY"]
    },
}


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("case", list(CONFLICTS))
async def test_send_repeats_only_with_one_identical_transmitted_key(is_async: bool, operation: str, case: str) -> None:
    # Whatever the header merge transmits, a send is repeated only when every attempt
    # carried exactly one identical, non-empty Idempotency-Key.
    client_kwargs, call_kwargs = CONFLICTS[case]
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, **client_kwargs)
    try:
        try:
            await invoke(client, operation, **call_kwargs)
        except ApiError as error:
            assert error.status_code == 502
        sent = [r.headers.get_list("idempotency-key") for r in recorder.requests]
        if len(sent) > 1:
            assert len(sent[0]) == 1 and sent[0][0].strip() and all(keys == sent[0] for keys in sent), sent
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_multiple_transmitted_keys_do_not_enable_retry(is_async: bool) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, headers={"IDEMPOTENCY-KEY": "client-key"})
    try:
        with pytest.raises(ApiError):
            await invoke(client, idempotency_key="argument-key")
        assert len(recorder.requests) == 1
        assert len(recorder.requests[0].headers.get_list("idempotency-key")) == 2
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "call_kwargs,attempts",
    [
        ({}, 1),
        ({"idempotency_key": "k-1"}, 3),
        # additional_headers values are typed Any; the fallback must not crash where main raised ApiError.
        ({"request_options": {"additional_headers": {"Idempotency-Key": 7}}}, 3),
        ({"idempotency_key": "k-1", "request_options": {"additional_headers": {"X-Count": 3}}}, 3),
    ],
    ids=["unkeyed", "keyed", "non-str-key", "non-str-other-header"],
)
async def test_response_without_request_uses_computed_headers(
    is_async: bool, call_kwargs: dict[str, Any], attempts: int
) -> None:
    # A mocked httpx_client.request may return a Response with no request attached.
    calls: list[Any] = []

    def bare(*args: Any, **kwargs: Any) -> httpx.Response:
        calls.append(kwargs.get("headers"))
        return httpx.Response(502, json={"message": "ambiguous response"})

    async def async_bare(*args: Any, **kwargs: Any) -> httpx.Response:
        return bare(*args, **kwargs)

    client, http = make_client(is_async, Recorder(502))
    client._client_wrapper.httpx_client.httpx_client.request = async_bare if is_async else bare
    try:
        with pytest.raises(ApiError):
            await invoke(client, **call_kwargs)
        assert len(calls) == attempts
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_key_set_only_on_httpx_client_does_not_enable_retry(is_async: bool, operation: str) -> None:
    # Was "retries": the SDK did not set this key, so it cannot vouch that a retry would carry it unchanged.
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, http_kwargs={"headers": {"idempotency-key": "httpx-key"}})
    try:
        with pytest.raises(ApiError) as error:
            await invoke(client, operation)
        assert error.value.status_code == 502
        assert [r.headers.get_list("idempotency-key") for r in recorder.requests] == [["httpx-key"]]
    finally:
        await close(http)


def request_hook(is_async: bool, hook: Any) -> dict[str, Any]:
    async def async_hook(request: httpx.Request) -> None:
        hook(request)

    return {"event_hooks": {"request": [async_hook if is_async else hook]}}


def strip_key(request: httpx.Request) -> None:
    request.headers.pop("idempotency-key", None)


def mint_key_if_absent(request: httpx.Request) -> None:
    if "idempotency-key" not in request.headers:
        request.headers["Idempotency-Key"] = str(uuid.uuid4())


def mint_key_always(request: httpx.Request) -> None:
    request.headers["Idempotency-Key"] = str(uuid.uuid4())


def constant_key_if_absent(request: httpx.Request) -> None:
    request.headers.setdefault("Idempotency-Key", "hook-constant")


def add_trace_header(request: httpx.Request) -> None:
    request.headers["X-Trace"] = "trace-1"


def resend_key_under_upper_name(request: httpx.Request) -> None:
    request.headers["IDEMPOTENCY-KEY"] = request.headers.pop("idempotency-key")


def add_second_key(request: httpx.Request) -> None:
    request.headers = httpx.Headers([*request.headers.multi_items(), ("Idempotency-Key", "second-key")])


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_request_hook_removing_key_prevents_retry(is_async: bool) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, http_kwargs=request_hook(is_async, strip_key))
    try:
        with pytest.raises(ApiError):
            await invoke(client, idempotency_key="removed-by-hook")
        assert [r.headers.get("idempotency-key") for r in recorder.requests] == [None]
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("hook", [mint_key_if_absent, mint_key_always, constant_key_if_absent])
async def test_key_added_by_request_hook_does_not_enable_retry(is_async: bool, operation: str, hook: Any) -> None:
    # A hook runs again on a retry and may put a different key on it (the minting hooks would).
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, http_kwargs=request_hook(is_async, hook))
    try:
        with pytest.raises(ApiError) as error:
            await invoke(client, operation)
        assert error.value.status_code == 502
        assert len(recorder.requests) == 1
        assert len(recorder.requests[0].headers.get_list("idempotency-key")) == 1  # the hook ran
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("hook,sent", [(mint_key_always, 1), (add_second_key, 2)], ids=["replace", "add-second"])
async def test_request_hook_changing_sdk_key_does_not_enable_retry(
    is_async: bool, operation: str, hook: Any, sent: int
) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, http_kwargs=request_hook(is_async, hook))
    try:
        with pytest.raises(ApiError) as error:
            await invoke(client, operation, idempotency_key="sdk-key")
        assert error.value.status_code == 502
        assert len(recorder.requests) == 1
        keys = recorder.requests[0].headers.get_list("idempotency-key")
        assert len(keys) == sent and keys != ["sdk-key"]
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("hook", [add_trace_header, resend_key_under_upper_name])
async def test_sdk_key_unchanged_by_request_hook_is_retried(is_async: bool, operation: str, hook: Any) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder, http_kwargs=request_hook(is_async, hook))
    try:
        result = await invoke(client, operation, idempotency_key="sdk-key")
        assert result.message_id == "mock-message"
        assert [r.headers.get_list("idempotency-key") for r in recorder.requests] == [["sdk-key"], ["sdk-key"]]
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_retries_stop_at_the_first_attempt_whose_wire_key_differs(is_async: bool) -> None:
    # Known limit: a hook that changes the key only on a later attempt is seen after that attempt is sent.
    recorder = Recorder(502, persistent=True)

    def replace_key_after_first(request: httpx.Request) -> None:
        if recorder.requests:
            request.headers["Idempotency-Key"] = "hook-key"

    client, http = make_client(is_async, recorder, http_kwargs=request_hook(is_async, replace_key_after_first))
    try:
        with pytest.raises(ApiError):
            await invoke(client, idempotency_key="sdk-key")
        assert [r.headers.get_list("idempotency-key") for r in recorder.requests] == [["sdk-key"], ["hook-key"]]
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("key", ["", " "])
async def test_empty_key_does_not_enable_retry(is_async: bool, key: str) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder)
    try:
        with pytest.raises(ApiError):
            await invoke(client, idempotency_key=key)
        assert len(recorder.requests) == 1
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("operation,status,key", [("send", 429, None), ("send", 502, "key"), ("read", 503, None)])
@pytest.mark.parametrize("max_retries", [0, 1, 2])
async def test_retry_limits_are_preserved(
    is_async: bool, operation: str, status: int, key: Any, max_retries: int
) -> None:
    recorder = Recorder(status, persistent=True)
    client, http = make_client(is_async, recorder)
    kwargs = {} if operation == "read" else {"idempotency_key": key}
    try:
        with pytest.raises(ApiError) as error:
            await invoke(client, operation, **kwargs, request_options={"max_retries": max_retries})
        assert error.value.status_code == status
        assert len(recorder.requests) == max_retries + 1
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "method,headers", [("POST", {}), ("DELETE", {"Idempotency-Key": None}), ("GET", {"Idempotency-Key": None})]
)
async def test_other_operations_keep_existing_retry_policy(
    is_async: bool, method: str, headers: dict[str, Any]
) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder)
    try:
        response = client._client_wrapper.httpx_client.request(
            base_url=ENV.http, path="/other", method=method, headers=headers
        )
        if inspect.isawaitable(response):
            response = await response
        assert response.status_code == 200
        assert len(recorder.requests) == 2
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_transport_exception_is_not_retried(is_async: bool) -> None:
    requests = []

    def timeout(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout("offline timeout", request=request)

    client, http = make_client(is_async, timeout)
    try:
        with pytest.raises(httpx.ReadTimeout):
            await invoke(client)
        assert len(requests) == 1
    finally:
        await close(http)


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_argument_key_removed_by_override_stays_unkeyed(is_async: bool) -> None:
    recorder = Recorder(502)
    client, http = make_client(is_async, recorder)
    try:
        with pytest.raises(ApiError) as error:
            await invoke(
                client,
                idempotency_key="argument-key",
                request_options={"additional_headers": {"Idempotency-Key": None}},
            )
        assert error.value.status_code == 502
        assert [r.headers.get("idempotency-key") for r in recorder.requests] == [None]
    finally:
        await close(http)

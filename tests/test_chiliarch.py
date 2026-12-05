from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from muli.integrations.chiliarch import (
    ChiliarchAuthError,
    ChiliarchBridge,
    ChiliarchConfig,
    ChiliarchProtocolError,
    Envelope,
    _SSEDecoder,
    build_message_envelope,
    build_request_envelope,
)


class EventStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, remain_open: bool = True) -> None:
        self.chunks = chunks
        self.remain_open = remain_open
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        if self.remain_open:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def config(**changes: Any) -> ChiliarchConfig:
    return replace(
        ChiliarchConfig(
            base_url="https://chiliarch.example/platform",
            credential="test-credential",
            machine="test-machine",
            reconnect_initial_seconds=0.001,
            reconnect_max_seconds=0.002,
        ),
        **changes,
    )


def event_bytes(envelope: Envelope) -> bytes:
    return (
        "event: message\nid: " + envelope.id + "\ndata: " + json.dumps(envelope.to_dict()) + "\n\n"
    ).encode()


def receipt(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    ack = None
    if body["type"] != "ack":
        ack = Envelope(type="ack", payload={"message_id": body["id"]}).to_dict()
    return httpx.Response(200, json={"ack": ack, "duplicate": False})


async def unused_callback(_: Envelope) -> None:
    raise AssertionError("不应接收到业务消息")


async def test_introduction_is_sent_on_each_reconnect_without_changing_pair_protocol() -> None:
    opened: list[asyncio.Event] = []
    introductions: list[str] = []
    bridge: ChiliarchBridge

    class Stream(httpx.AsyncByteStream):
        def __init__(self, release: asyncio.Event) -> None:
            self.release = release

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b": connected\n\n"
            await self.release.wait()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            opened.append(asyncio.Event())
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Stream(opened[-1])
            )
        body = json.loads(request.content)
        introductions.append(body["payload"]["metadata"]["introduction"])
        if len(introductions) == 1:
            opened[0].set()
        else:
            bridge.stop()
        return receipt(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        bridge = ChiliarchBridge(
            config(introduction="我是沐璃，用户的私人数字助手。", heartbeat_seconds=60),
            unused_callback,
            client=client,
        )
        await asyncio.wait_for(bridge.run(), 2)
    assert len(opened) == 2
    assert introductions == [bridge.config.introduction, bridge.config.introduction]


def test_introduction_is_bounded_plain_text() -> None:
    with pytest.raises(ValueError, match="introduction"):
        config(introduction="x" * 4001)
    with pytest.raises(ValueError, match="introduction"):
        config(introduction={"message": "不是文本"})


@pytest.mark.parametrize("pairing", [True, False])
async def test_control_response_size_is_bounded_and_stream_is_closed(pairing: bool) -> None:
    stream = EventStream([b" " * 1024, b" "], remain_open=False)

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        bridge = ChiliarchBridge(config(max_message_bytes=1024), unused_callback, client=client)
        with pytest.raises(ChiliarchProtocolError, match="响应超过"):
            if pairing:
                await bridge.pair("once")
            else:
                await bridge.send(Envelope(type="heartbeat", payload={"status": "ready"}))
    assert stream.closed


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/test",
        "https://user:password@example.com",
        "https://example.com/?token=x",
        "https://example.com/#x",
        "https://example.com:bad",
        "https://exa mple.com",
    ],
)
def test_rejects_ambiguous_or_credentialled_base_urls(url: str) -> None:
    with pytest.raises(ValueError):
        config(base_url=url)


def test_pairing_preserves_prefix_and_requires_explicit_credential_storage() -> None:
    async def scenario() -> None:
        requests: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "agent_id": "agent-1",
                    "credential": "fresh-credential",
                    "protocol_version": "1.0",
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(credential=""), unused_callback, client=client)
            paired = await bridge.pair("one-time-code")
            assert paired.agent_id == "agent-1"
            assert paired.credential == bridge.config.credential == "fresh-credential"
            assert "fresh-credential" not in repr(paired)
            assert "fresh-credential" not in repr(bridge.config)
            assert not client.is_closed
        assert requests[0].url.path == "/platform/api/agent/pair"
        assert "Authorization" not in requests[0].headers
        assert json.loads(requests[0].content) == {
            "code": "one-time-code",
            "name": "MuLi",
            "machine": "test-machine",
            "capabilities": [],
        }

    asyncio.run(scenario())


def test_persist_before_ack_and_deduplicate_redelivery(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = sqlite3.connect(tmp_path / "inbox.db")
        database.execute("CREATE TABLE inbox(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        event = Envelope(type="agent.message", payload={"message": "任务完成", "metadata": {}})
        stream = EventStream([event_bytes(event), event_bytes(event)])
        acknowledgements: list[str] = []
        callbacks: list[str] = []
        bridge: ChiliarchBridge

        async def persist(envelope: Envelope) -> None:
            with database:
                database.execute(
                    "INSERT OR IGNORE INTO inbox VALUES (?, ?)",
                    (envelope.id, json.dumps(envelope.to_dict())),
                )
            callbacks.append(envelope.id)

        def handle(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer test-credential"
            if request.method == "GET":
                assert request.url.path == "/platform/api/agent/events"
                assert "last-event-id" not in request.headers
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=stream
                )
            body = json.loads(request.content)
            if body["type"] == "ack":
                message_id = body["payload"]["message_id"]
                assert (
                    database.execute(
                        "SELECT count(*) FROM inbox WHERE id = ?", (message_id,)
                    ).fetchone()[0]
                    == 1
                )
                acknowledgements.append(message_id)
                if len(acknowledgements) == 2:
                    bridge.stop()
            return receipt(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(), persist, client=client)
            await asyncio.wait_for(bridge.run(), 1)
            assert not client.is_closed
        assert acknowledgements == callbacks == [event.id, event.id]
        assert database.execute("SELECT count(*) FROM inbox").fetchone()[0] == 1
        assert stream.closed
        assert bridge.status == "stopped"
        database.close()

    asyncio.run(scenario())


def test_failed_persistence_is_not_acked_and_is_retried() -> None:
    async def scenario() -> None:
        event = Envelope(type="agent.message", payload={"message": "保存后确认"})
        attempts = 0
        connections = 0
        ack_count = 0
        bridge: ChiliarchBridge

        async def persist(_: Envelope) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("disk temporarily unavailable")

        def handle(request: httpx.Request) -> httpx.Response:
            nonlocal connections, ack_count
            if request.method == "GET":
                connections += 1
                assert ack_count == 0
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=EventStream([event_bytes(event)]),
                )
            if json.loads(request.content)["type"] == "ack":
                assert attempts == 2
                ack_count += 1
                bridge.stop()
            return receipt(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(), persist, client=client)
            await asyncio.wait_for(bridge.run(), 1)
        assert attempts == connections == 2
        assert ack_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [401, 403, 404, 409, 413, 422, 302])
def test_permanent_http_errors_do_not_retry_or_forward_credentials(status: int) -> None:
    async def scenario() -> None:
        streams = 0

        def handle(request: httpx.Request) -> httpx.Response:
            nonlocal streams
            assert request.url.host == "chiliarch.example"
            if request.method == "GET":
                streams += 1
                return httpx.Response(status, headers={"Location": "https://other.example/"})
            return receipt(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), follow_redirects=True
        ) as client:
            bridge = ChiliarchBridge(config(), unused_callback, client=client)
            with pytest.raises(ChiliarchProtocolError):
                await asyncio.wait_for(bridge.run(), 1)
        assert streams == 1
        assert bridge.status == "error"
        assert "test-credential" not in (bridge.last_error or "")

    asyncio.run(scenario())


def test_revocation_without_data_stops_the_stream() -> None:
    async def scenario() -> None:
        stream = EventStream([b"event: revoked\n\n"])

        def handle(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=stream
                )
            return receipt(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(), unused_callback, client=client)
            with pytest.raises(ChiliarchProtocolError, match="吊销"):
                await asyncio.wait_for(bridge.run(), 1)
        assert stream.closed

    asyncio.run(scenario())


def test_stop_cancels_idle_connection_promptly() -> None:
    async def scenario() -> None:
        connected = asyncio.Event()
        stream = EventStream([b": connected\n\n"])

        def handle(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                connected.set()
                return httpx.Response(
                    200, headers={"Content-Type": "text/event-stream"}, stream=stream
                )
            return receipt(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(), unused_callback, client=client)
            running = asyncio.create_task(bridge.run())
            await asyncio.wait_for(connected.wait(), 1)
            bridge.stop()
            await asyncio.wait_for(running, 0.5)
        assert stream.closed
        assert bridge.status == "stopped"

    asyncio.run(scenario())


def test_sse_decoder_handles_utf8_boundaries_multiline_and_all_newlines() -> None:
    payload = "\ufeff:连接\r\nevent: message\rdata: 第一行\r\ndata: 第二行\n\n".encode()
    decoder = _SSEDecoder(1024)
    frames = []
    for byte in payload:
        frames.extend(decoder.feed(bytes([byte])))
    assert [(frame.event, frame.data) for frame in frames] == [("message", "第一行\n第二行")]


def test_sse_decoder_limits_unterminated_lines() -> None:
    decoder = _SSEDecoder(1024)
    decoder.feed(b"data: " + b"x" * 1000)
    with pytest.raises(ChiliarchProtocolError, match="max_message_bytes"):
        decoder.feed(b"x" * 100)


def test_send_preserves_identity_and_rejects_unmatched_ack() -> None:
    async def scenario() -> None:
        sent: list[dict[str, Any]] = []
        envelope = Envelope(
            type="agent.request",
            payload={
                "request_id": "request-1",
                "operation": "list_agents",
                "arguments": {},
            },
        )

        def handle(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "ack": Envelope(type="ack", payload={"message_id": "other"}).to_dict(),
                    "duplicate": False,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            bridge = ChiliarchBridge(config(), unused_callback, client=client)
            with pytest.raises(ChiliarchProtocolError, match="不匹配"):
                await bridge.send(envelope)
            assert sent == [envelope.to_dict()]

    asyncio.run(scenario())


def test_envelope_rejects_unknown_protocol_and_naive_time() -> None:
    with pytest.raises(ChiliarchProtocolError, match="1.0"):
        Envelope(type="agent.message", payload={}, protocol_version="2.0")
    with pytest.raises(ChiliarchProtocolError, match="时区"):
        Envelope(type="agent.message", payload={}, timestamp="2026-01-01T00:00:00")


def test_outbound_envelope_builders_validate_and_bound_payloads() -> None:
    contact_msg = build_message_envelope(
        "你好总管",
        correlation_id="in-1",
        task_id="task-1",
        metadata={"topic": "sync"},
    )
    assert contact_msg.type == "agent.contact"
    assert contact_msg.correlation_id == "in-1"
    assert contact_msg.payload == {
        "message": "你好总管",
        "metadata": {"topic": "sync", "task_id": "task-1"},
    }

    peer_msg = build_message_envelope(
        "收到",
        recipient="udf",
        task_id="task-9",
        recipient_task_id="task-10",
        reply_to="peer-msg-0",
        wake=True,
        request_id="req-peer-1",
    )
    assert peer_msg.type == "agent.request"
    assert peer_msg.payload["request_id"] == "req-peer-1"
    assert peer_msg.payload["operation"] == "send_peer_message"
    assert peer_msg.payload["arguments"] == {
        "message": "收到",
        "recipient_agent_id": "udf",
        "channel_id": None,
        "task_id": "task-9",
        "recipient_task_id": "task-10",
        "reply_to": "peer-msg-0",
        "wake": True,
    }
    assert peer_msg.payload["metadata"] == {"task_id": "task-9"}

    channel_msg = build_message_envelope(
        "同步频道消息",
        message_type="peer",
        channel="dev",
        reply_to="peer-msg-1",
    )
    assert channel_msg.type == "agent.request"
    assert channel_msg.payload["operation"] == "send_peer_message"
    assert channel_msg.payload["arguments"]["channel_id"] == "dev"
    assert channel_msg.payload["arguments"]["recipient_agent_id"] is None
    assert channel_msg.payload["arguments"]["reply_to"] == "peer-msg-1"

    request_env = build_request_envelope(
        "list_agents",
        arguments={"limit": 10},
        message="查询在线成员",
        request_id="req-1",
    )
    assert request_env.type == "agent.request"
    assert request_env.payload["request_id"] == "req-1"
    assert request_env.payload["operation"] == "list_agents"
    assert request_env.payload["arguments"] == {"limit": 10}

    with pytest.raises(ValueError, match="不能为空"):
        build_message_envelope("   ")
    with pytest.raises(ValueError, match="二选一"):
        build_message_envelope("冲突", recipient="udf", channel="dev")
    with pytest.raises(ValueError, match="wake=true"):
        build_message_envelope("频道不能唤醒", channel="dev", wake=True)
    with pytest.raises(ValueError, match="不支持同伴或频道参数"):
        build_message_envelope("总管", message_type="agent.contact", recipient="udf")
    with pytest.raises(ChiliarchProtocolError, match="max_message_bytes"):
        build_message_envelope("x" * 2048, max_message_bytes=1024)


def test_bridge_distinguishes_401_auth_error_from_other_4xx_protocol_errors() -> None:
    resp_401 = httpx.Response(401, request=httpx.Request("POST", "https://chiliarch.example"))
    with pytest.raises(ChiliarchAuthError) as auth_exc:
        ChiliarchBridge._check(resp_401)
    assert auth_exc.value.status_code == 401

    for code in (403, 422):
        resp = httpx.Response(code, request=httpx.Request("POST", "https://chiliarch.example"))
        with pytest.raises(ChiliarchProtocolError) as proto_exc:
            ChiliarchBridge._check(resp)
        assert not isinstance(proto_exc.value, ChiliarchAuthError)
        assert proto_exc.value.status_code == code

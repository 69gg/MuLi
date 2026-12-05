from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest

from muli.config import ConfigFile
from muli.events import EventBus
from muli.integrations.chiliarch import (
    ChiliarchAuthError,
    ChiliarchBridge,
    ChiliarchConfig,
    ChiliarchProtocolError,
    DeliveryReceipt,
    Envelope,
    PairingResult,
)
from muli.integrations.manager import IntegrationManager
from muli.maintenance import Maintenance
from muli.permissions import Mode
from muli.store import Store, new_id
from muli.tools.files import Files

if TYPE_CHECKING:
    from muli.runtime import Runtime


class FakeRuntime:
    def __init__(self, directory: Path) -> None:
        self.config = ConfigFile(directory / "config.json")
        self.config.update(
            {
                "workspace_roots": [str(directory)],
                "default_mode": "ask",
                "chiliarch": {
                    "enabled": True,
                    "base_url": "https://chiliarch.example",
                    "agent_id": "agent-1",
                    "credential": "secret",
                },
            }
        )
        self.store = Store(directory / "state.db")
        self.bus = EventBus(self.store)
        self.files = Files(self.config.settings, directory / "data")
        self.maintenance = Maintenance()
        self.tasks: dict[str, asyncio.Task[str]] = {}
        self.runs: dict[str, asyncio.Task[str]] = {}
        self.started: list[tuple[str, str, Mode | None]] = []
        self.release = asyncio.Event()
        self.block = False
        self._closing = False
        self.tool_session_id: str | None = None
        self._tool_execution: Any = None
        self.run_ids: dict[str, str] = {}
        self._stopping: dict[str, int] = {}

    def request_context(self, session_id: str) -> Any:
        return None

    def _guard_request(self, request: Any, risk: str | None = None) -> None:
        return None

    def new_session(self, title: str = "新会话", mode: Mode | None = None) -> dict[str, Any]:
        return self.store.put("session", {"id": new_id(), "title": title, "mode": mode})

    async def start(
        self, session_id: str, content: str, mode: Mode | None = None
    ) -> dict[str, Any]:
        self.started.append((session_id, content, mode))

        async def run() -> str:
            if self.block:
                await self.release.wait()
            return "verified result"

        self.tasks[session_id] = asyncio.create_task(run())
        run_id = new_id()
        self.runs[run_id] = self.tasks[session_id]
        return {"session_id": session_id, "run_id": run_id}

    async def wait(self, run_id: str) -> str:
        return await self.runs[run_id]

    async def stop(self, session_id: str) -> None:
        task = self.tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


class FakeBridge(ChiliarchBridge):
    def __init__(
        self, config: ChiliarchConfig, callback: Callable[[Envelope], Awaitable[None]]
    ) -> None:
        super().__init__(
            replace(config, reconnect_initial_seconds=0.001, reconnect_max_seconds=0.002), callback
        )
        self.sent: list[Envelope] = []
        self.fail_next_send = False

    async def run(self) -> None:
        self.status = "connected"
        await self._stop_event.wait()
        self.status = "stopped"

    async def send(self, envelope: Envelope) -> DeliveryReceipt:
        self.sent.append(envelope)
        if self.fail_next_send:
            self.fail_next_send = False
            raise httpx.ConnectError("disconnected")
        return DeliveryReceipt(Envelope(type="ack", payload={"message_id": envelope.id}), False)


def setup(directory: Path) -> tuple[FakeRuntime, IntegrationManager]:
    runtime = FakeRuntime(directory)
    return runtime, IntegrationManager(cast("Runtime", runtime), bridge_factory=FakeBridge)


async def until(predicate: Callable[[], bool]) -> None:
    async def wait() -> None:
        while not predicate():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(wait(), 1)


def dispatch(identifier: str, **payload: Any) -> Envelope:
    return Envelope(
        type="task.dispatch",
        payload={"task_id": identifier, "instruction": "整理一条资料", "parameters": {}, **payload},
    )


@pytest.mark.parametrize("introduction", ["", "  ", "我是沐璃，负责整理资料。"])
def test_introduction_uses_persona_without_model_calls(tmp_path: Path, introduction: str) -> None:
    runtime, manager = setup(tmp_path)
    try:
        runtime.config.update(
            {"persona": {"name": "小璃", "user_name": "小明", "introduction": introduction}}
        )
        advertised = manager._config().introduction
        if introduction.strip():
            assert advertised == introduction
        else:
            assert "小璃" in advertised and "小明的私人数字助手" in advertised
        assert "secret" not in advertised and runtime.started == []
    finally:
        runtime.store.close()


def test_dispatch_runs_once_and_reports_ordered_states_with_local_mode(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        await manager.start()
        try:
            first = dispatch("task-1", parameters={"mode": "yolo"})
            await manager._receive(first)
            await manager._receive(first)
            await until(lambda: manager._task("task-1")["state"] == "completed")  # type: ignore[index]
            await manager._receive(dispatch("task-1", parameters={"mode": "yolo"}))
            await until(lambda: manager.status()["outbox"] == 0)
            assert len(runtime.started) == 1
            assert runtime.started[0][2] == "ask"
            bridge = cast(FakeBridge, manager.bridge)
            assert [event.payload["status"] for event in bridge.sent] == [
                "accepted",
                "running",
                "completed",
            ]
            assert bridge.sent[-1].payload["result"]["content"] == "verified result"
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_conflicting_task_rolls_back_message_and_notification(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        runtime.block = True
        await manager.start()
        try:
            await manager._receive(dispatch("task-1"))
            try:
                await manager._receive(dispatch("task-1", instruction="different work"))
            except ValueError:
                pass
            else:
                raise AssertionError("task identity conflict was not rejected")
            assert runtime.store.db.execute("SELECT count(*) FROM inbox").fetchone()[0] == 1
            assert len(runtime.store.list("notification")) == 0
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_cancel_before_dispatch_prevents_execution(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        await manager.start()
        try:
            await manager._receive(
                Envelope(type="task.cancel", payload={"task_id": "task-1", "reason": "stop"})
            )
            await manager._receive(dispatch("task-1"))
            await until(lambda: manager.status()["outbox"] == 0)
            assert not runtime.started
            assert manager._task("task-1")["state"] == "cancelled"  # type: ignore[index]
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_running_cancel_reaches_runtime_before_terminal_receipt(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        runtime.block = True
        await manager.start()
        try:
            await manager._receive(dispatch("task-1"))
            await until(lambda: bool(runtime.started))
            session_id = runtime.started[0][0]
            await manager._receive(
                Envelope(type="task.cancel", payload={"task_id": "task-1", "reason": "stop"})
            )
            await until(lambda: manager._task("task-1")["state"] == "cancelled")  # type: ignore[index]
            assert runtime.tasks[session_id].cancelled()
            await until(lambda: manager.status()["outbox"] == 0)
            bridge = cast(FakeBridge, manager.bridge)
            assert bridge.sent[-1].payload["status"] == "cancelled"
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


async def test_repeated_cancel_during_runtime_cleanup_still_commits_terminal_state(
    tmp_path: Path,
) -> None:
    runtime, manager = setup(tmp_path)
    runtime.block = True
    stopping, release = asyncio.Event(), asyncio.Event()
    original_stop = runtime.stop

    async def delayed_stop(session_id: str) -> None:
        stopping.set()
        await release.wait()
        await original_stop(session_id)

    runtime.stop = delayed_stop  # type: ignore[method-assign]
    await manager.start()
    try:
        await manager._receive(dispatch("task-1"))
        await until(lambda: bool(runtime.started))
        await manager._receive(Envelope(type="task.cancel", payload={"task_id": "task-1"}))
        await asyncio.wait_for(stopping.wait(), 1)
        await manager._receive(Envelope(type="task.cancel", payload={"task_id": "task-1"}))
        release.set()
        await until(lambda: manager._task("task-1")["state"] == "cancelled")  # type: ignore[index]
        await until(lambda: manager.status()["running"] == 0)
        assert runtime.tasks[runtime.started[0][0]].cancelled()
    finally:
        release.set()
        await manager.close()
        runtime.store.close()


async def test_pair_failure_is_safe_and_restarts_existing_identity(tmp_path: Path) -> None:
    runtime, manager = setup(tmp_path)

    class RejectedPairBridge(FakeBridge):
        async def pair(self, code: str) -> PairingResult:
            raise ChiliarchProtocolError("internal-secret-error")

    await manager.start()
    manager.bridge_factory = RejectedPairBridge
    try:
        with pytest.raises(ValueError, match="未确认成功") as error:
            await manager.pair("rejected-code")
        assert "internal-secret-error" not in str(error.value)
        assert runtime.config.settings.chiliarch.agent_id == "agent-1"
        assert runtime.config.settings.chiliarch.credential == "secret"
        await until(lambda: manager.status()["connected"])
    finally:
        await manager.close()
        runtime.store.close()


def test_outbox_retries_the_same_persisted_envelope(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        await manager.start()
        try:
            bridge = cast(FakeBridge, manager.bridge)
            bridge.fail_next_send = True
            await manager._receive(
                Envelope(
                    type="repository.command",
                    payload={"command_id": "command-1", "action": "not-supported", "arguments": {}},
                )
            )
            await until(lambda: manager.status()["outbox"] == 0)
            assert len(bridge.sent) == 2
            assert bridge.sent[0].to_dict() == bridge.sent[1].to_dict()
            assert bridge.sent[-1].payload["status"] == "failed"
            assert not runtime.started
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_restart_marks_running_interrupted_without_reexecution(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        with runtime.store.db:
            manager._put(
                runtime.store.db,
                "chiliarch_task",
                {
                    "id": "task-1",
                    "state": "running",
                    "payload": dispatch("task-1").payload,
                    "cancel_requested": False,
                },
            )
        await manager.start()
        try:
            await until(lambda: manager.status()["outbox"] == 0)
            assert manager._task("task-1")["state"] == "interrupted"  # type: ignore[index]
            assert not runtime.started
            assert cast(FakeBridge, manager.bridge).sent[0].payload["status"] == "interrupted"
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_old_identity_tasks_and_receipts_are_isolated_after_repairing(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        envelope = dispatch("task-1")
        runtime.store.ingest(
            envelope.to_dict(),
            namespace=manager._scope,
            apply=lambda db: manager._dispatch(db, envelope),
        )
        runtime.config.update({"chiliarch": {"agent_id": "agent-2", "credential": "new-secret"}})
        await manager.start()
        try:
            await asyncio.sleep(0.01)
            assert not runtime.started
            assert not cast(FakeBridge, manager.bridge).sent
            assert manager.status()["outbox"] == manager.status()["queued"] == 0
            assert (
                runtime.store.db.execute(
                    "SELECT count(*) FROM objects WHERE kind='chiliarch_outbox'"
                ).fetchone()[0]
                == 1
            )
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_peer_wake_is_notification_only_and_expired_or_outside_tasks_fail(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, manager = setup(tmp_path)
        await manager.start()
        try:
            await manager._receive(
                Envelope(
                    type="collaboration.message",
                    payload={"message_id": "peer-1", "message": "do work", "wake": True},
                )
            )
            expired = replace(dispatch("expired"), expires_at="2000-01-01T00:00:00Z")
            await manager._receive(expired)
            await manager._receive(dispatch("outside", workdir=str(tmp_path.parent)))
            await until(
                lambda: all(
                    manager._task(identifier)["state"] == "failed"
                    for identifier in ("expired", "outside")
                )
            )  # type: ignore[index]
            assert not runtime.started
            assert len(runtime.store.list("notification")) == 0
            assert runtime.store.db.execute("SELECT count(*) FROM inbox").fetchone()[0] == 3
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_send_request_resolved_and_bounded_history_lifecycle(tmp_path: Path) -> None:
    from contextlib import ExitStack

    from test_runtime import make_runtime

    from muli.providers import ModelTurn, ToolCall

    async def scenario() -> None:
        turns = [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        "call-contact",
                        "chiliarch_send",
                        '{"message":"向总管同步进展","idempotency_key":"contact-1"}',
                    ),
                    ToolCall(
                        "call-send",
                        "chiliarch_send",
                        '{"message":"你好 udf","recipient":"udf","reply_to":"peer-0","idempotency_key":"msg-1"}',
                    ),
                    ToolCall(
                        "call-send-dup",
                        "chiliarch_send",
                        '{"message":"你好 udf","recipient":"udf","reply_to":"peer-0","idempotency_key":"msg-1"}',
                    ),
                    ToolCall(
                        "call-req",
                        "chiliarch_request",
                        '{"operation":"list_agents","arguments":{"online":true},"message":"检查在线助手","idempotency_key":"req-1"}',
                    ),
                ]
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall("call-status", "chiliarch_status", "{}"),
                    ToolCall("call-hist-out", "chiliarch_history", '{"section":"outgoing"}'),
                    ToolCall("call-hist-req", "chiliarch_history", '{"section":"requests"}'),
                ]
            ),
            ModelTurn(content="已提交消息并查询记录"),
        ]
        runtime, _ = make_runtime(tmp_path, turns)
        runtime.config.update(
            {
                "default_mode": "yolo",
                "chiliarch": {
                    "enabled": True,
                    "base_url": "https://chiliarch.example",
                    "agent_id": "agent-1",
                    "credential": "secret",
                },
            }
        )
        manager = IntegrationManager(runtime, bridge_factory=FakeBridge)
        runtime.add_tool_provider(manager.tools)
        await manager.start()
        try:
            # First run sends contact + peer message (deduplicated) + one request
            result = await runtime.submit("向总管汇报并和 udf 打招呼并查询在线成员", mode="yolo")
            await runtime.wait(result["run_id"])
            bridge = cast(FakeBridge, manager.bridge)
            await until(lambda: manager.status()["outbox"] == 0 and len(bridge.sent) == 3)
            assert [env.type for env in bridge.sent] == [
                "agent.contact",
                "agent.request",
                "agent.request",
            ]
            assert bridge.sent[0].payload == {"message": "向总管同步进展", "metadata": {}}
            assert bridge.sent[1].payload["operation"] == "send_peer_message"
            assert bridge.sent[1].payload["arguments"]["recipient_agent_id"] == "udf"
            assert bridge.sent[1].payload["arguments"]["reply_to"] == "peer-0"
            assert bridge.sent[2].payload["request_id"] == "req-1"

            # Incoming request.resolved updates chiliarch_request without user notification
            await manager._receive(
                Envelope(
                    type="request.resolved",
                    correlation_id=bridge.sent[2].id,
                    payload={
                        "request_id": "req-1",
                        "status": "approved",
                        "result": {"agents": ["udf"]},
                    },
                )
            )
            peer_req_id = bridge.sent[1].payload["request_id"]
            await manager._receive(
                Envelope(
                    type="request.resolved",
                    correlation_id=bridge.sent[1].id,
                    payload={
                        "request_id": peer_req_id,
                        "status": "approved",
                        "result": {"status": "queued"},
                    },
                )
            )
            assert len(runtime.store.list("notification")) == 0
            req_record = runtime.store.get("chiliarch_request", f"{manager._scope}:req-1")
            assert req_record is not None and req_record["state"] == "approved"
            assert req_record["result"] == {"agents": ["udf"]}
            peer_req_record = runtime.store.get(
                "chiliarch_request", f"{manager._scope}:{peer_req_id}"
            )
            assert peer_req_record is not None and peer_req_record["state"] == "approved"

            # Inspect history directly via tool handler under main session fence
            with ExitStack():
                assert manager.status()["pending_requests"] == 0
                hist_tool = runtime.tools["chiliarch_history"]
                assert hist_tool.risk == "read"
                assert runtime.tools["chiliarch_send"].risk == "external"
                assert runtime.tools["chiliarch_request"].risk == "external"

                # Direct call outside active execution must be rejected
                with pytest.raises(PermissionError, match="真实工具执行"):
                    await hist_tool.handler({"section": "all"})

                # Verify stored tool outputs from the run included outgoing and request records
                msgs = runtime.store.messages(runtime.main_session()["id"], limit=50)
                tool_outputs = [m["content"] for m in msgs if m["role"] == "tool"]
                assert any("deduplicated" in out for out in tool_outputs)
                assert any("req-1" in out for out in tool_outputs)
        finally:
            await manager.close()
            await runtime.close()

    asyncio.run(scenario())


def test_chiliarch_history_bounded_read_and_scope_isolation(tmp_path: Path) -> None:
    from muli.integrations.history import ChiliarchHistory

    runtime, manager = setup(tmp_path)
    asyncio.run(manager.start())
    try:
        envelope = Envelope(type="agent.message", payload={"message": "hello-" + ("x" * 200)})
        asyncio.run(manager._receive(envelope))
        other_scope = "f" * 64
        runtime.store.ingest(
            Envelope(id="foreign-1", type="agent.message", payload={"message": "secret"}).to_dict(),
            namespace=other_scope,
            notify_user=False,
        )
        history = ChiliarchHistory(runtime.store, manager._scope)
        page = history.directory(
            section="incoming",
            limit=10,
            max_output_chars=4000,
            max_results=50,
            max_context_chars=16000,
            deadline=1e12,
        )
        assert [item["id"] for item in page["items"]] == [envelope.id]
        assert page["items"][0]["untrusted_external_data"] is True

        first_chunk = history.read(
            "incoming",
            envelope.id,
            length_bytes=40,
            max_output_chars=4000,
            max_context_chars=16000,
            deadline=1e12,
        )
        assert first_chunk["has_more"] is True
        assert "不可信资料" in first_chunk["provenance_notice"]
        second_chunk = history.read(
            "incoming",
            envelope.id,
            offset_bytes=first_chunk["next_offset_bytes"],
            revision=first_chunk["revision"],
            max_output_chars=4000,
            max_context_chars=16000,
            deadline=1e12,
        )
        assert second_chunk["content"]
    finally:
        asyncio.run(manager.close())
        runtime.store.close()


def test_sender_isolates_4xx_protocol_errors_without_killing_bridge(tmp_path: Path) -> None:
    class RejectingBridge(FakeBridge):
        async def send(self, envelope: Envelope) -> DeliveryReceipt:
            self.sent.append(envelope)
            if envelope.id == "bad-422":
                raise ChiliarchProtocolError("chiliarch 请求被拒绝（HTTP 422）", status_code=422)
            if envelope.id == "bad-403":
                raise ChiliarchProtocolError("chiliarch 请求被拒绝（HTTP 403）", status_code=403)
            return DeliveryReceipt(Envelope(type="ack", payload={"message_id": envelope.id}), False)

    async def scenario() -> None:
        runtime = FakeRuntime(tmp_path)
        manager = IntegrationManager(cast("Runtime", runtime), bridge_factory=RejectingBridge)
        bad_422 = Envelope(id="bad-422", type="agent.contact", payload={"message": "坏消息"})
        bad_403 = Envelope(
            id="bad-403",
            type="agent.request",
            payload={
                "request_id": "req-bad-403",
                "operation": "send_peer_message",
                "arguments": {"message": "无权"},
                "message": "",
                "metadata": {},
            },
        )
        good_msg = Envelope(id="good-1", type="agent.contact", payload={"message": "正常消息"})
        corrupt_id = "corrupt-1"
        with runtime.store.db:
            for item in (bad_422, bad_403):
                manager._put(
                    runtime.store.db,
                    "chiliarch_outbound",
                    {
                        "id": item.id,
                        "envelope_id": item.id,
                        "type": item.type,
                        "state": "queued",
                    },
                )
                manager._enqueue(runtime.store.db, item)
            manager._put(
                runtime.store.db,
                "chiliarch_request",
                {
                    "id": "req-bad-403",
                    "operation": "send_peer_message",
                    "state": "queued",
                    "envelope_id": "bad-403",
                },
            )
            manager._put(
                runtime.store.db,
                "chiliarch_outbound",
                {
                    "id": corrupt_id,
                    "envelope_id": corrupt_id,
                    "type": "agent.contact",
                    "state": "queued",
                },
            )
            manager._put(
                runtime.store.db,
                "chiliarch_outbox",
                {"id": corrupt_id, "envelope": {"broken": True}},
            )
            manager._put(
                runtime.store.db,
                "chiliarch_outbound",
                {
                    "id": good_msg.id,
                    "envelope_id": good_msg.id,
                    "type": good_msg.type,
                    "state": "queued",
                },
            )
            manager._enqueue(runtime.store.db, good_msg)

        await manager.start()
        try:
            await until(lambda: manager.status()["outbox"] == 0)
            bridge = cast(RejectingBridge, manager.bridge)
            assert [env.id for env in bridge.sent] == ["bad-422", "bad-403", "good-1"]
            assert manager.status()["connected"] is True
            assert manager.last_error is None
            assert bridge.status == "connected"

            out_422 = runtime.store.get("chiliarch_outbound", f"{manager._scope}:bad-422")
            out_403 = runtime.store.get("chiliarch_outbound", f"{manager._scope}:bad-403")
            out_corrupt = runtime.store.get("chiliarch_outbound", f"{manager._scope}:{corrupt_id}")
            out_good = runtime.store.get("chiliarch_outbound", f"{manager._scope}:good-1")
            req_403 = runtime.store.get("chiliarch_request", f"{manager._scope}:req-bad-403")
            assert out_422 is not None and out_422["state"] == "error"
            assert "422" in str(out_422["error"])
            assert out_403 is not None and out_403["state"] == "error"
            assert req_403 is not None and req_403["state"] == "error"
            assert out_corrupt is not None and out_corrupt["state"] == "error"
            assert out_good is not None and out_good["state"] == "sent"

            # Sender and worker keep working for subsequent tasks and messages
            await manager._receive(dispatch("task-after-4xx"))
            await until(
                lambda: (
                    manager._task("task-after-4xx") is not None
                    and manager._task("task-after-4xx")["state"] == "completed"  # type: ignore[index]
                    and manager.status()["outbox"] == 0
                )
            )
            assert any(
                env.type == "task.status" and env.payload.get("status") == "completed"
                for env in bridge.sent
            )
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())


def test_sender_stops_bridge_on_401_auth_error_and_retains_outbox(tmp_path: Path) -> None:
    class AuthFailBridge(FakeBridge):
        async def send(self, envelope: Envelope) -> DeliveryReceipt:
            self.sent.append(envelope)
            raise ChiliarchAuthError("chiliarch 凭据无效或已吊销（HTTP 401）", status_code=401)

    async def scenario() -> None:
        runtime = FakeRuntime(tmp_path)
        manager = IntegrationManager(cast("Runtime", runtime), bridge_factory=AuthFailBridge)
        msg = Envelope(id="auth-1", type="agent.contact", payload={"message": "等待重配对"})
        with runtime.store.db:
            manager._put(
                runtime.store.db,
                "chiliarch_outbound",
                {"id": msg.id, "envelope_id": msg.id, "type": msg.type, "state": "queued"},
            )
            manager._enqueue(runtime.store.db, msg)
        await manager.start()
        try:
            await until(lambda: manager.last_error is not None)
            bridge = cast(AuthFailBridge, manager.bridge)
            await until(lambda: bridge.status == "stopped")
            assert manager.status()["outbox"] == 1
            out = runtime.store.get("chiliarch_outbound", f"{manager._scope}:auth-1")
            assert out is not None and out["state"] == "error"
            assert "401" in str(out["error"])
        finally:
            await manager.close()
            runtime.store.close()

    asyncio.run(scenario())

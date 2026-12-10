from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from app.run_control import RunControl
from tests._agents_testkit import ScriptedModel, call, make_ctx, say


@pytest.fixture(params=["memory", "postgres"])
def controls(request):
    dsn = ""
    if request.param == "postgres":
        dsn = os.getenv("TEST_RUN_CONTROL_DSN")
        if not dsn:
            pytest.skip("需要隔离 PostgreSQL 实例")
    writer = RunControl(dsn or "")
    reader = RunControl(dsn) if dsn else writer
    writer.ensure_schema()
    thread_id = uuid.uuid4().hex
    yield writer, reader, thread_id
    writer.purge(thread_id)


def test_targeted_inbox_status_and_fifo(controls):
    writer, reader, tid = controls
    writer.begin("first-" + tid, tid)
    rid = "first-" + tid
    other = "other-" + tid
    writer.begin(other, tid)
    assert writer.append_message(rid, "different-thread", {"kind": "steer", "message": "ignored"}) is None
    assert writer.append_message(rid, tid, {"kind": "steer", "message": "改查二季度"}) == 1
    assert reader.messages(other, tid) == []
    assert reader.messages(rid, tid)[0]["message"] == "改查二季度"
    assert writer.append_message(rid, tid, {"kind": "after_turn", "message": "写周报"}) == 2
    assert writer.append_message(rid, tid, {"kind": "after_turn", "message": "检查周报"}) == 3
    reader.mark_applied(rid, tid, 1)
    writer.finish(rid, retain=True, status="completed")
    assert reader.request_stop(tid, run_id=rid) is None
    assert reader.progress(rid, tid)["status"] == "completed"
    assert reader.claim_continuation(rid, tid, "skip-" + tid, queued_seq=3) is None
    assert reader.claim_continuation(rid, tid, "child-" + tid, queued_seq=2)["message"] == "写周报"
    assert writer.claim_continuation(rid, tid, "again-" + tid, queued_seq=2) is None
    assert writer.claim_continuation(rid, tid, "skip-" + tid, queued_seq=3) is None
    reader.begin("child-" + tid, tid)
    reader.finish("child-" + tid, retain=True, status="completed")
    assert writer.claim_continuation(rid, tid, "last-" + tid, queued_seq=3)["message"] == "检查周报"


def test_checkpoint_atomically_claimed_after_write_reconciled(controls):
    from concurrent.futures import ThreadPoolExecutor

    writer, reader, tid = controls
    rid = "original-" + tid
    writer.begin(rid, tid)
    writer.update(rid, tid, checkpoint={"items": []})
    writer.record_write(rid, tid, "key", {"tool": "write_file"})
    writer.finish(rid, retain=True, status="disconnected", partial="未完成")
    assert not reader.resumable(reader.progress(rid, tid))
    assert reader.claim_continuation(rid, tid, "unsafe-" + tid) is None
    writer.record_write(rid, tid, "key", {"tool": "write_file", "result": "已写入"})
    with ThreadPoolExecutor(2) as executor:
        calls = [executor.submit(store.claim_continuation, rid, tid, f"new-{n}-{tid}")
                 for n, store in enumerate((writer, reader))]
        results = [job.result() for job in calls]
    assert sum(result is not None for result in results) == 1
    assert reader.progress(rid, tid)["partial"] == "未完成"


def test_expired_process_lease_can_be_resumed(controls):
    from app import pg

    writer, reader, tid = controls
    if not writer.dsn:
        pytest.skip("进程失联恢复依赖 PostgreSQL")
    rid = "expired-" + tid
    writer.begin(rid, tid)
    writer.update(rid, tid, checkpoint={"items": []})
    with pg.connect(writer.dsn) as conn:
        conn.execute("UPDATE agent_runs SET heartbeat_at=now()-interval '3 minutes' WHERE run_id=%s",
                     (rid,))
    assert reader.progress(rid, tid)["status"] == "interrupted"
    assert reader.claim_continuation(rid, tid, "continued-" + tid)["checkpoint"] == {"items": []}
    assert not writer.heartbeat(rid)


def test_approval_handoff_stays_sealed_when_original_stream_finishes(controls):
    writer, reader, tid = controls
    rid = "approval-" + tid
    writer.begin(rid, tid)
    writer.append_message(rid, tid, {"kind": "steer", "message": "改查二季度"})
    assert reader.seal_review(rid, tid)[0]["seq"] == 1
    writer.finish(rid, retain=True, status="awaiting_review")
    assert reader.progress(rid, tid)["status"] == "review_resuming"
    assert writer.append_message(rid, tid, {"kind": "steer", "message": "迟到的补充"}) is None


def test_http_distinguishes_received_queued_and_stopped(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main
    from src.agents.runner import TaskOutcome
    from tests.auth_util import auth_headers

    async def run_turn(turn, **kwargs):
        assert turn.prompt == "写周报"
        return TaskOutcome(answer="完成", attempts=1, final_agent="", passed=True, exit_reason="passed")

    control = RunControl()
    monkeypatch.setattr(main, "_RUNS", control)
    monkeypatch.setattr(main, "run_turn", run_turn)
    tid = uuid.uuid4().hex
    main._SESSIONS.claim(tid, "", "tester")
    control.begin("first", tid)
    client = TestClient(main.app, headers=auth_headers())
    url = f"/v1/sessions/{tid}"
    sent = client.post(f"{url}/messages", json={"message": "写周报", "run_id": "first", "kind": "after_turn"},
                       headers={"Idempotency-Key": "durable-" + tid})
    assert sent.status_code == 200, sent.text
    assert sent.json()["state"] == "queued"
    assert client.post("/v1/chat/resume", json={"thread_id": tid, "run_id": "first",
                                               "queued_seq": sent.json()["seq"]}).status_code == 409
    control.finish("first", retain=True, status="stopped", partial="未完成")
    snapshot = client.get(url, params={"run_id": "first"}).json()
    assert snapshot["status"] == "stopped"
    assert snapshot["partial"] == "未完成"
    result = client.post("/v1/chat/resume", json={"thread_id": tid, "run_id": "first", "queued_seq": 1})
    assert result.status_code == 200, result.text
    assert "完成" in result.text
    assert client.get(url, params={"run_id": result.headers["X-Agent-Run-Id"]}).json()["status"] == "completed"
    received = f"{url}/runs/{result.headers['X-Agent-Run-Id']}/feedback"
    assert client.post(received, json={"event": "regenerated"}).json() == {"recorded": True}
    assert client.post(received, json={"event": "regenerated"}).json() == {"recorded": False}
    assert client.post(received, json={"event": "shown"}).json() == {"recorded": False}


def test_approval_after_steering_rechecks_the_pending_action(monkeypatch):
    import json

    from fastapi.testclient import TestClient

    from app import main
    from app.runs import RunStore
    from src.agents.runner import TaskOutcome
    from tests.auth_util import auth_headers

    async def run_turn(turn, **kwargs):
        assert turn.steering_from == "held-run"
        assert not turn.resume.approved
        return TaskOutcome(answer="已按新条件核对", attempts=1, final_agent="", passed=True, exit_reason="passed")

    control, snapshots = RunControl(), RunStore()
    monkeypatch.setattr(main, "_RUNS", control)
    monkeypatch.setattr(main, "run_store", snapshots)
    monkeypatch.setattr(main, "run_turn", run_turn)
    tid = uuid.uuid4().hex
    main._SESSIONS.claim(tid, "", "tester")
    control.begin("held-run", tid)
    control.finish("held-run", retain=True, status="awaiting_review")
    snapshots.save(tid, snapshot=json.dumps({"context": {"context": {"run_id": "held-run"}}}))
    client = TestClient(main.app, headers=auth_headers())
    sent = client.post(f"/v1/sessions/{tid}/messages", json={"run_id": "held-run", "message": "改查二季度"})
    assert sent.status_code == 200, sent.text
    reviewed = client.post("/v1/review", json={"thread_id": tid, "action": "accept"})
    assert reviewed.status_code == 200, reviewed.text
    assert "已按新条件核对" in reviewed.text
    assert control.progress("held-run", tid)["status"] == "completed"


def test_resume_reuses_a_complete_tool_result(tmp_path):
    from agents import Agent, function_tool
    from src.agents import runner

    executed = []

    @function_tool
    def scan() -> str:
        """Read the table."""
        executed.append(True)
        return "查表结果：37"

    class PausingModel(ScriptedModel):
        async def get_response(self, *args, **kwargs):
            if self.calls:
                raise asyncio.CancelledError
            return await super().get_response(*args, **kwargs)

    agent = Agent(name="checkpoint_probe", instructions="回答问题", tools=[scan])
    ctx = make_ctx(tmp_path)
    checkpoints = []

    async def save(checkpoint, steering):
        checkpoints.append(checkpoint)

    ctx.save_checkpoint = save
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.run_agent(agent, prompt="查表", context=ctx,
                                     model=PausingModel([call("scan", {}, "scan-1")])))
    checkpoint = checkpoints[-1]
    calls = {item["call_id"] for item in checkpoint["items"] if item.get("type") == "function_call"}
    outputs = {item["call_id"] for item in checkpoint["items"]
               if item.get("type") == "function_call_output"}
    assert calls == outputs == {"scan-1"}
    continued = make_ctx(tmp_path, checkpoint=checkpoint)
    model = ScriptedModel([say("查表结果是 37。")])
    result = asyncio.run(runner.run_agent(agent, prompt="", context=continued, model=model))
    assert "37" in result.answer
    assert "查表结果：37" in str(model.calls[0].input)
    assert executed == [True]


def test_targeted_steering_invalidates_old_table_results(tmp_path):
    from agents.run_config import CallModelData, ModelInputData

    from agents import Agent
    from src.agents import runner

    ctx = make_ctx(tmp_path, required_table_sources={"orders.csv"}, required_table_quarter=1)
    ctx.queried_sources.add("orders.csv")
    ctx.scoped_totals.add("88")

    async def messages():
        return [{"run_id": "run", "seq": 1, "message": "改查二季度，按城市分组"}]

    ctx.read_steering = messages
    agent = Agent(name="probe", instructions="查表")
    input_data = ModelInputData(input=[{"role": "user", "content": "查一季度"}], instructions="")
    result = asyncio.run(runner.model_input_filter(CallModelData(input_data, agent, ctx)))
    assert ctx.required_table_quarter == 2
    assert not ctx.queried_sources
    assert not ctx.scoped_totals
    assert ctx.applied_steering == {"run": 1}
    assert sum("改查二季度" in str(item) for item in result.input) == 1


def test_stop_before_atomic_commit_preserves_existing_file(tmp_path):
    from src.agents.workspace import Workspace

    ws = Workspace(tmp_path)
    ws.write("report.txt", "原文")
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        ws.write("report.txt", "新稿", before_commit=check)
    assert ws.read("report.txt") == "原文"
    assert not list(tmp_path.glob("*.tmp-*"))

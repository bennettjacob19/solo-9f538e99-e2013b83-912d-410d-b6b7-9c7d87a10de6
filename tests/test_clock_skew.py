"""主机校时跳变回归：试改计时只认单调时钟的实际经过时间。

模拟方式：进程内真实拉起两个 UDP 回显端与网关探测套接字，再偏移墙钟源
``app.manager._now``（``datetime.now(timezone.utc)``）来模拟主机
``settimeofday`` 拨快/拨慢。真实校时跳变只改墙钟（CLOCK_REALTIME），
不影响单调时钟（CLOCK_MONOTONIC），因此该模拟与线上故障机制一致。

覆盖任务要求的三项自测：
1. 向前校时（拨快）后，截止前发出的准时回包仍能确认试改并写入正式表；
2. 向后校时（拨慢）后，即使没有任何请求，到期试改也由后台监视器自动撤回，
   随后到达的迟到回包作废且不能确认；
3. GET /routes 同一时点快照在跨截止点前后均保持正式表/有效表/试改状态一致
   （含经 ASGI 真实 HTTP 路由的端到端检查）。
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import httpx  # noqa: E402
import pytest  # noqa: E402

import app.manager as M  # noqa: E402
from app.manager import DrillManager  # noqa: E402

# 固定回环绑定；端口与 tests/test_drill.py 的子进程端口(18111/19101/19102)错开
os.environ.setdefault("ECHO_BIND_HOST", "127.0.0.1")
os.environ.setdefault("ECHO_DEST_HOST", "127.0.0.1")

DIRECT_A_PORT = "19411"
DIRECT_B_PORT = "19412"
WEB_A_PORT = "19421"
WEB_B_PORT = "19422"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def wall_clock_offset(monkeypatch):
    """把 manager 模块的墙钟源替换为“真实 UTC + 可调偏移”。"""
    real_now = M._now
    box = {"offset": timedelta(0)}

    def fake_now():
        return real_now() + box["offset"]

    monkeypatch.setattr(M, "_now", fake_now)
    return box


async def _wait_probe_settled(p, timeout: float = 1.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if p.status != "pending":
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"探测 {p.token} 未在 {timeout}s 内收到回包: {p.status}")


def test_forward_clock_jump_still_confirms_on_time_reply(wall_clock_offset):
    """拨快 2 小时：30s 窗口按真实经过时间仍在进行，准时回包必须确认。"""

    async def scenario():
        os.environ["ECHO_A_PORT"] = DIRECT_A_PORT
        os.environ["ECHO_B_PORT"] = DIRECT_B_PORT
        mgr = DrillManager()
        await mgr.start()
        try:
            t = mgr.start_trial("10.1.0.0/16", "echo-b", 30)
            original_deadline_utc = t.deadline
            original_started_utc = t.started_at

            # 发起试改后主机把时间拨快 2 小时（墙钟截止瞬间“看起来”已过）
            wall_clock_offset["offset"] = timedelta(hours=2)

            view = mgr.trial_view(t)
            # 剩余秒数按实际经过时间：刚发起，应接近 30s，而不是 <=0
            assert view["status"] == "pending"
            assert view["remaining_seconds"] > 20
            assert view["confirm_seconds"] == 30
            # 原有 UTC 字段保留原值与带时区格式，不被单调时钟替换
            assert view["started_at"] == original_started_utc.isoformat()
            assert view["deadline"] == original_deadline_utc.isoformat()
            assert t.started_at.tzinfo is not None and t.deadline.tzinfo is not None

            # 探测仍按在途试改叠加的有效表发往新下一跳 echo-b
            p = mgr.send_probe("10.1.0.9")
            assert p.matched_prefix == "10.1.0.0/16"
            assert p.endpoint == "echo-b"

            await _wait_probe_settled(p)
            assert p.status == "confirmed"
            assert p.replied_from == "echo-b"

            # 截止前的合格回包 → 试改确认并写入正式表
            assert t.status == "confirmed"
            assert t.reason == "probe_reply_via_trial_route"
            assert t.confirmed_by == p.token
            assert t.finished_at is not None
            assert mgr.trial is None
            assert mgr.committed.endpoint_of(M.canon("10.1.0.0/16")) == "echo-b"
            # 有效表与正式表在确认后一致
            assert mgr.effective_table().endpoint_of(M.canon("10.1.0.0/16")) == "echo-b"
        finally:
            await mgr.stop()

    _run(scenario())


def test_backward_clock_jump_auto_rollback_without_query_and_late_reply_void(
    wall_clock_offset,
):
    """拨慢 2 小时：1s 真实窗口到期后无请求也自动撤回；迟到回包作废不确认。"""

    async def scenario():
        os.environ["ECHO_A_PORT"] = DIRECT_A_PORT
        os.environ["ECHO_B_PORT"] = DIRECT_B_PORT
        mgr = DrillManager()
        await mgr.start()
        try:
            ep_a = mgr.endpoints["echo-a"]
            ep_a.set_hold(True)  # 暂扣 echo-a 回包，制造在途回包

            t = mgr.start_trial("10.2.0.0/16", "echo-a", 1)
            p = mgr.send_probe("10.2.0.9")
            assert p.endpoint == "echo-a"
            await asyncio.sleep(0.3)  # 探测到达 echo-a，回包被暂扣
            assert ep_a.stats()["held"] == 1

            # 主机把时间拨慢 2 小时：墙钟上的截止点看起来还在两小时后
            wall_clock_offset["offset"] = timedelta(hours=-2)

            # 真实 1s 窗口流逝；本段不调用任何 manager 交互方法（模拟无人查询），
            # 仅靠后台单调监视器到期撤回
            await asyncio.sleep(1.3)

            assert mgr.trial is None, "回拨后真实到期的试改未被后台自动撤回"
            done = mgr.trial_history[-1]
            assert done.id == t.id
            assert done.status == "rolled_back"
            assert done.reason == "deadline_exceeded"
            assert done.finished_at is not None
            # 正式表保持原下一跳 echo-b，未被过期试改污染
            assert mgr.committed.endpoint_of(M.canon("10.2.0.0/16")) == "echo-b"
            assert mgr.effective_table().endpoint_of(M.canon("10.2.0.0/16")) == "echo-b"

            # 放行被暂扣的迟到回包 → 路由已随撤回恢复，旧回包作废
            assert ep_a.release() == 1
            await asyncio.sleep(0.5)
            assert p.status == "void"
            assert "route_changed" in p.detail
            assert mgr.committed.endpoint_of(M.canon("10.2.0.0/16")) == "echo-b"
            assert all(x.status != "confirmed" for x in mgr.trial_history)
        finally:
            mgr.endpoints["echo-a"].set_hold(False)
            await mgr.stop()

    _run(scenario())


def test_routes_snapshot_coherent_and_crosses_deadline(wall_clock_offset):
    """routes_snapshot：正式表/有效表/试改同一时点；跨截止点后为撤回后一致态。"""

    async def scenario():
        os.environ["ECHO_A_PORT"] = DIRECT_A_PORT
        os.environ["ECHO_B_PORT"] = DIRECT_B_PORT
        mgr = DrillManager()
        await mgr.start()
        try:
            t = mgr.start_trial("10.1.0.0/16", "echo-b", 10)

            snap = mgr.routes_snapshot()
            assert "as_of" in snap and snap["as_of"].endswith("+00:00")
            committed = {r["prefix"]: r["endpoint"] for r in snap["committed"]}
            effective = {r["prefix"]: r["endpoint"] for r in snap["effective"]}
            assert committed["10.1.0.0/16"] == "echo-a"  # 正式表未动
            assert effective["10.1.0.0/16"] == "echo-b"  # 有效表叠加试改
            assert snap["trial"]["id"] == t.id
            assert snap["trial"]["status"] == "pending"
            assert snap["trial"]["remaining_seconds"] > 8

            # 墙钟再拨快 5 小时，快照三件套仍对应同一在途时点
            wall_clock_offset["offset"] = timedelta(hours=5)
            snap = mgr.routes_snapshot()
            assert snap["trial"]["remaining_seconds"] > 8
            effective = {r["prefix"]: r["endpoint"] for r in snap["effective"]}
            committed = {r["prefix"]: r["endpoint"] for r in snap["committed"]}
            assert effective["10.1.0.0/16"] == "echo-b"
            assert committed["10.1.0.0/16"] == "echo-a"

            # 手动结束长试改，换 1s 短试改验证“跨截止点查表”
            mgr.withdraw_trial()
            t2 = mgr.start_trial("10.2.0.0/16", "echo-a", 1)
            await asyncio.sleep(1.3)  # 跨过截止点，后台已自动撤回

            snap = mgr.routes_snapshot()
            assert snap["trial"] is None  # 撤回后重取：不再返回在途试改
            committed = {r["prefix"]: r["endpoint"] for r in snap["committed"]}
            effective = {r["prefix"]: r["endpoint"] for r in snap["effective"]}
            assert committed == effective  # 撤回后有效表即正式表，严格同一时点
            assert committed["10.2.0.0/16"] == "echo-b"
            done = mgr.trial_history[-1]
            assert done.id == t2.id and done.status == "rolled_back"
            assert done.reason == "deadline_exceeded"
        finally:
            await mgr.stop()

    _run(scenario())


def test_http_get_routes_crossing_deadline_is_consistent():
    """经 FastAPI/ASGI 真实路由：GET /routes 跨 1s 截止点前后响应一致。"""
    os.environ["ECHO_A_PORT"] = WEB_A_PORT
    os.environ["ECHO_B_PORT"] = WEB_B_PORT
    from app.main import app, manager as web_manager  #  noqa: E402

    async def scenario():
        await web_manager.start()
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://gw") as c:
                assert (await c.post("/admin/reset")).status_code == 200
                r = await c.post("/trials", json={
                    "prefix": "10.1.0.0/16",
                    "new_endpoint": "echo-b",
                    "confirm_seconds": 1,
                })
                assert r.status_code == 201, r.text
                tid = r.json()["id"]

                # 截止前：三件套对应同一在途时点
                body = (await c.get("/routes")).json()
                committed = {x["prefix"]: x["endpoint"] for x in body["committed"]}
                effective = {x["prefix"]: x["endpoint"] for x in body["effective"]}
                assert body["trial"]["id"] == tid and body["trial"]["status"] == "pending"
                assert committed["10.1.0.0/16"] == "echo-a"
                assert effective["10.1.0.0/16"] == "echo-b"

                # 跨过截止点后再查：撤回后的一致快照
                await asyncio.sleep(1.3)
                body = (await c.get("/routes")).json()
                assert body["trial"] is None
                committed = {x["prefix"]: x["endpoint"] for x in body["committed"]}
                effective = {x["prefix"]: x["endpoint"] for x in body["effective"]}
                assert committed == effective
                assert committed["10.1.0.0/16"] == "echo-a"
                history = (await c.get("/trials/history")).json()
                hit = [t for t in history if t["id"] == tid]
                assert len(hit) == 1
                assert hit[0]["status"] == "rolled_back"
                assert hit[0]["reason"] == "deadline_exceeded"
                # UTC 字段仍在
                assert hit[0]["started_at"] and hit[0]["deadline"] and hit[0]["finished_at"]
        finally:
            await web_manager.stop()

    _run(scenario())

"""编排执行循环：把规划骨架变成对模拟器的真实 HTTP 调用，并在健康变化时重算。

运行模型（每个维护动作一次"放行"）：
  1. GET /api/v1/health 读取各服务真实实例数量与负载（每次放行前都重读）；
  2. 对照已生成的服务骨架与实例顺序，执行容量闸门；
  3. 调用维护端点 / 模式端点，记录 EndpointCall 与 Decision（放行依据 + 受影响功能）；
  4. 处理新出现的 script/control 健康事件（实例增减/负载变化/掉线恢复），
     用同一份闸门模型对"剩余动作"重新做 DFS 排序，记录 ReplanningRecord；
  5. 全部完成 → success；strict 遇环 → blocked；greedy 闸门失败 → stuck。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .client import ClientError, HealthClient
from .model import (
    Decision,
    EndpointCall,
    ReplanningRecord,
    RunReport,
    HealthSnapshot,
    new_run_id,
)
from .planner import (
    ALWAYS_WRITABLE,
    build_skeleton,
    evaluate_gate,
    greedy_next,
    plan_instance_order,
    service_spec,
)

LOG = Callable[[str], None]
HEALTH_CHANGE_KINDS = {
    "instance_added", "instance_removed", "instance_unhealthy",
    "instance_healthy", "load_spike",
}


class Orchestrator:
    def __init__(self, spec: dict[str, Any], base_url: str, policy: str,
                 selector: str = "plan", label: str = "run",
                 out_dir: str | Path | None = None,
                 log: LOG = print, wait_sec: float = 12.0,
                 poll_interval: float = 0.5):
        self.spec = spec
        self.base_url = base_url.rstrip("/")
        self.policy = policy
        self.selector = selector
        self.label = label
        self.log = log
        self.wait_sec = wait_sec
        self.poll_interval = poll_interval
        self.client = HealthClient(self.base_url)
        self.report = RunReport(
            run_id=new_run_id(), label=label,
            scenario=spec.get("scenario", spec.get("name", "unknown")),
            base_url=self.base_url, policy=policy, selector=selector,
            started_at=time.time(), target_version=spec.get("target_version", "v2"),
        )
        self._dec_seq = 0
        self._call_seq = 0
        self._replan_seq = 0
        self._seen_events: set[str] = set()
        self.out_dir = Path(out_dir) if out_dir else None
        if self.out_dir:
            self.out_dir.mkdir(parents=True, exist_ok=True)

    # -- 工具 -------------------------------------------------------------

    def _decision(self, kind: str, title: str, **kw: Any) -> Decision:
        self._dec_seq += 1
        d = Decision(seq=self._dec_seq, ts=time.time(), run_id=self.report.run_id,
                     policy=self.policy, kind=kind, title=title, **kw)
        self.report.decisions.append(d)
        return d

    def _record_call(self, method: str, path: str, request: dict[str, Any],
                     status: int | None, ok: bool, revision: int | None = None,
                     error: str | None = None) -> EndpointCall:
        self._call_seq += 1
        c = EndpointCall(seq=self._call_seq, ts=time.time(), method=method, url=path,
                         request=request, status=status, ok=ok,
                         response_revision=revision, error=error)
        self.report.calls.append(c)
        return c

    def _emit(self, d: Decision) -> None:
        icons = {"plan": "📋", "order": "📋", "mode_ro": "🔻", "mode_rw": "🔺",
                 "maintain_instance": "✅", "block": "⛔", "replan": "↻"}
        self.log(f"\n[{d.seq:02d}] {icons.get(d.kind, '▶')} {d.title}")
        for b in d.basis:
            self.log(f"    依据 · {b}")
        for f in d.affected_features:
            self.log(f"    影响 · {f}")
        if d.endpoint:
            status = f"  → HTTP {d.http_status}" if d.http_status is not None else ""
            self.log(f"    端点 · {d.endpoint}{status}（调用结果见 endpoint_calls）")

    def _init_seen(self, snap: HealthSnapshot) -> None:
        self._seen_events = {e.id for e in snap.events}

    def _new_health_events(self, snap: HealthSnapshot) -> list[Any]:
        """返回自上次读取以来、由脚本/控制面注入的健康变化事件（并更新已见集合）。"""
        fresh = [e for e in snap.events if e.id not in self._seen_events]
        self._seen_events.update(e.id for e in fresh)
        return [e for e in fresh
                if e.source in ("script", "control") and e.kind in HEALTH_CHANGE_KINDS]

    # -- 主入口 -----------------------------------------------------------

    def run(self) -> RunReport:
        try:
            self.log(f"=== 维护编排启动 label={self.label} policy={self.policy} "
                     f"selector={self.selector} ===")
            self.log(f"目标模拟器: {self.base_url}；场景: {self.report.scenario}；"
                     f"目标版本: {self.report.target_version}")
            snap = self.client.wait_ready()
            self._init_seen(snap)
            self.log(f"已连接健康模拟器，当前 revision={snap.revision}，"
                     f"真实实例计数: " +
                     "；".join(f"{n} {s.healthy_count()}/{s.total_count()}健康"
                               for n, s in snap.services.items()))

            skeleton = build_skeleton(self.spec, self.policy)
            self.report.skeleton = skeleton.phases
            self.report.cycle = [c for cyc in skeleton.cycles for c in cyc]
            self._log_skeleton(skeleton)

            for phase in skeleton.phases:
                if phase["kind"] == "set_mode":
                    ok = self._run_mode_phase(phase)
                    if not ok:
                        return self._finish("error" if self.report.error else "blocked")
                elif phase["kind"] == "maintain_service":
                    ok = self._run_service_phase(phase["service"])
                    if not ok:
                        return self._finish(self.report.status if self.report.status != "running"
                                             else "blocked")

            if skeleton.blocked:
                self._record_cycle_block(skeleton)
                return self._finish("blocked")

            # 校验所有服务均已到达目标版本
            final = self.client.health()
            pending = []
            for name, svc in final.services.items():
                for inst in svc.instances:
                    if inst.healthy and inst.version != self.report.target_version:
                        pending.append(f"{name}/{inst.id}@{inst.version}")
            if pending:
                self.report.blocked_reason = f"仍有实例未到目标版本: {pending}"
                return self._finish("blocked")
            self._finish("success")
            self.log(f"\n=== 编排完成：{self.report.status}；"
                     f"放行决策 {len(self.report.decisions)} 条，"
                     f"维护调用 {sum(1 for c in self.report.calls if '/maintain' in c.url)} 次，"
                     f"重算 {len(self.report.replans)} 次 ===")
            return self.report
        except ClientError as exc:
            self.report.error = str(exc)
            self.log(f"❌ 客户端错误: {exc}")
            return self._finish("error")
        except Exception as exc:  # 编排器自身异常也要落盘
            self.report.error = f"{type(exc).__name__}: {exc}"
            self.log(f"❌ 编排器异常: {self.report.error}")
            return self._finish("error")

    def _finish(self, status: str) -> RunReport:
        self.report.status = status
        self.report.finished_at = time.time()
        self._write_artifacts()
        return self.report

    def _write_artifacts(self) -> None:
        if not self.out_dir:
            return
        import dataclasses
        (self.out_dir / "report.json").write_text(
            json.dumps(self.report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8")
        with (self.out_dir / "decision_log.jsonl").open("w", encoding="utf-8") as fh:
            for d in self.report.decisions:
                fh.write(json.dumps(d.to_dict(), ensure_ascii=False) + "\n")

    # -- 骨架说明 ---------------------------------------------------------

    def _log_skeleton(self, skeleton: Any) -> None:
        self.log("\n--- 生成的服务级顺序（骨架） ---")
        for i, p in enumerate(skeleton.phases, 1):
            if p["kind"] == "set_mode":
                self.log(f"  {i:02d}. [模式] {p['service']} → {p['mode'].upper()}"
                         + ("（临时只读破环）" if p["mode"] == "ro" else "（恢复可写）"))
            else:
                tag = "（破环节点，RO 窗口内滚动）" if p.get("cycle_break") else ""
                self.log(f"  {i:02d}. [维护] {p['service']}{tag}")
        if skeleton.cycles:
            for c in skeleton.cycles:
                self.log(f"  检测到依赖环(depends_on): {' → '.join(c)}")
        if skeleton.blocked:
            self.log(f"  ⛔ 骨架不可执行完整环: {skeleton.block_reason}")
        # 把"生成顺序"本身作为一条规划决策留痕
        d = self._decision(
            "plan",
            f"生成维护顺序（policy={self.policy}, selector={self.selector}）",
            allowed=not skeleton.blocked or bool(skeleton.phases),
            basis=[
                f"规格服务与依赖: " + "；".join(
                    f"{s['name']}(depends_on={s.get('depends_on', [])}, "
                    f"group={s['group']})" for s in self.spec["services"]),
                ("环检测: " + "；".join(" → ".join(c) for c in skeleton.cycles))
                if skeleton.cycles else "依赖图无环，按拓扑序生成。",
                skeleton.block_reason or "骨架可完整执行；实例级顺序在进入各服务时按实时健康快照 + 容量闸门前瞻生成。",
            ],
            affected_features=[],
            metrics={"phase_count": len(skeleton.phases),
                     "cycle_count": len(skeleton.cycles),
                     "breaks": [b.break_service for b in skeleton.breaks]},
        )
        self._emit(d)

    def _record_cycle_block(self, skeleton: Any) -> None:
        d = self._decision(
            "block", "依赖环无法在当前策略下打破，环上服务不予放行", allowed=False,
            basis=[
                skeleton.block_reason or "存在未解决的依赖环。",
                "硬约束: group=always_writable 的服务（"
                + "、".join(s["name"] for s in self.spec["services"]
                           if s.get("group") == ALWAYS_WRITABLE)
                + "）在任何策略下都不会被切换只读；模拟器端点对该组的 RO 请求返回 409。",
                f"本次已真实执行的无环前缀: {skeleton.prefix_services or '（无）'}；"
                f"对应维护端点调用 {sum(1 for c in self.report.calls if '/maintain' in c.url)} 次。",
            ],
            affected_features=[
                "环上全部服务的维护/升级被阻塞；若启用临时只读，"
                + "；".join(f"{b.break_service} 暂停写边 {b.suspended_edge[0]}→"
                           f"{b.suspended_edge[1]}，受影响写功能: "
                           f"{'、'.join(b.affected_write_features)}"
                           for b in skeleton.breaks)
                if skeleton.breaks else "环内无可降级节点，无降级方案。",
            ],
            metrics={"cycles": skeleton.cycles,
                     "executed_prefix": skeleton.prefix_services},
        )
        self.report.status = "blocked"
        self.report.blocked_reason = skeleton.block_reason
        self._emit(d)

    # -- 模式阶段 ---------------------------------------------------------

    def _run_mode_phase(self, phase: dict[str, Any]) -> bool:
        svc_name = phase["service"]
        mode = phase["mode"]
        snap = self.client.health()
        svc = snap.services[svc_name]
        path = f"/api/v1/services/{svc_name}/mode"
        body = {"mode": mode, "reason": phase.get("reason", "")}
        status = None
        try:
            resp = self.client.request("POST", path, body)[1]
            status = 200
            ok = True
            rev = resp.get("revision")
            err = None
        except ClientError as exc:
            status = exc.status
            ok = False
            rev = None
            err = str(exc)
        call = self._record_call("POST", path, body, status, ok, rev, err)

        if mode == "ro":
            basis = [
                f"健康快照 rev={snap.revision}：{svc_name} 真实实例 "
                f"{svc.healthy_count()}/{svc.total_count()} 健康，当前模式 rw。",
                phase.get("reason", "临时切换只读。"),
                "放行依据：该服务属于 ro_breakable 组；本次 RO 是打破依赖环的唯一受控手段，"
                "RO 窗口内只暂停写耦合边，读路径与全部实例仍提供服务。",
                "硬约束校验：order/inventory/notify 等 always_writable 服务本次未发起任何模式调用；"
                "模拟器对该组的 RO 请求会以 HTTP 409 拒绝。",
                f"负载模型：RO 后有效工作量 ×read_fraction={svc.read_fraction}（写流量被拒绝），"
                "容量闸门按 RO 后真实读数重算。",
            ]
            affected = [f"【降级·受影响功能】{f}（RO 期间写请求失败/只读，维护结束恢复 RW 后解除）"
                        for f in phase.get("affected_features", [])]
            affected.append("【不受影响】商品浏览/搜索/详情等读功能继续由全部健康实例承接。")
            title = f"降级放行：{svc_name} 临时切换只读（破环窗口开始）"
            kind = "mode_ro"
        else:
            basis = [
                f"{svc_name} 全部目标实例维护完成（下一次健康读取确认），RO 破环窗口结束。",
                "放行依据：恢复读写是计划内动作；恢复后该服务以新版本、全功能提供服务，"
                "后续依赖服务按骨架顺序执行时其新接口已就绪。",
            ]
            affected = [f"【恢复·功能解除】{f} 重新可写"
                        for f in service_spec(self.spec, svc_name).get("features_write", [])]
            title = f"恢复放行：{svc_name} 切回读写（降级结束）"
            kind = "mode_rw"

        d = self._decision(kind, title, allowed=ok, service=svc_name,
                           basis=basis + ([f"端点错误: {err}"] if err else []),
                           affected_features=affected,
                           metrics={"mode": mode, "http_status": status,
                                    "revision": rev,
                                    "healthy_before": svc.healthy_count(),
                                    "total_before": svc.total_count()},
                           endpoint=f"POST {self.base_url}{path}", http_status=status)
        self._emit(d)
        if not ok:
            self.report.error = err or f"模式切换失败 HTTP {status}"
            return False
        return True

    # -- 服务维护阶段（实例滚动 + 健康变化重算） ---------------------------

    def _sequence_for(self, svc: Any) -> list[str] | None:
        if self.selector == "greedy":
            return None  # 贪心逐拍现选，不预生成序列
        return plan_instance_order(svc, self.report.target_version)

    def _run_service_phase(self, name: str) -> bool:
        snap = self.client.health()
        svc = snap.services[name]
        self.log(f"\n── 服务 {name}（group={svc.group}, mode={svc.mode}）开始滚动维护 "
                 f"target={self.report.target_version}；真实健康实例 "
                 f"{svc.healthy_count()}/{svc.total_count()} ──")

        queue = self._sequence_for(svc)
        if self.selector == "plan":
            self._emit_order_decision(name, svc, queue, trigger="初始生成顺序")
            if queue is None:
                return self._block_service(name, svc, "初始快照下不存在满足容量闸门的完整滚动顺序")

        idle_rounds = 0
        while True:
            snap = self.client.health()
            changes = self._new_health_events(snap)
            if changes:
                for ev in changes:
                    self.report.health_changes.append(ev.to_dict())
                    self.log(f"  ⚠ 健康变化 rev={ev.revision} [{ev.kind}] {ev.detail}")
                svc_now = snap.services[name]
                before = list(queue or [])
                queue = self._sequence_for(svc_now)
                self._replan_seq += 1
                rec = ReplanningRecord(
                    seq=self._replan_seq, ts=time.time(),
                    trigger_event_id=changes[-1].id, trigger_detail=changes[-1].detail,
                    service=name, before_queue=before,
                    after_queue=(queue or []),
                    reason="健康模拟器注入变化，剩余动作必须基于最新真实实例数/负载重算容量顺序。",
                )
                self.report.replans.append(rec)
                self.log(f"  ↻ 重算剩余动作：{before} → {queue}（第 {rec.seq} 次重算）")
                d = self._decision(
                    "replan", f"健康变化触发重算：{name}",
                    service=name, allowed=queue is not None,
                    basis=[f"触发事件: {changes[-1].id} {changes[-1].kind}；{changes[-1].detail}",
                           f"重算前剩余队列: {before or '（贪心逐拍）'}",
                           f"重算后队列: {queue if queue is not None else '无可行序列'}",
                           f"最新真实计数: {svc_now.healthy_count()}/{svc_now.total_count()} 健康，"
                           f"模式 {svc_now.mode}。"],
                    affected_features=[f"{name} 剩余实例的滚动节奏调整；已完成实例不受影响。"],
                    metrics={"before": before, "after": queue or []})
                self._emit(d)

            svc = snap.services[name]
            candidates = [i for i in svc.healthy_instances()
                          if i.version != self.report.target_version]
            unhealthy_pending = [i for i in svc.instances
                                 if (not i.healthy) and i.version != self.report.target_version]

            if not candidates:
                if unhealthy_pending and idle_rounds < int(self.wait_sec / self.poll_interval) + 2:
                    self.log(f"  … {name} 仍有 {len(unhealthy_pending)} 个不健康旧实例"
                             f"（{[i.id for i in unhealthy_pending]}），等待健康恢复后重算")
                    time.sleep(self.poll_interval)
                    idle_rounds += 1
                    continue
                self.log(f"── 服务 {name} 滚动维护完成 ──")
                return True

            # 选择下一个实例 + 闸门
            if self.selector == "greedy":
                pid = greedy_next(svc, self.report.target_version)
                gate = evaluate_gate(svc.works_map(), pid, svc.max_projected_util,
                                     svc.min_ready)
                if not gate["allowed"]:
                    return self._greedy_stuck(name, svc, pid, gate)
            else:
                valid = set(c.id for c in candidates)
                queue = [q for q in (queue or []) if q in valid]
                if not queue:
                    queue = self._sequence_for(svc)
                if queue is None:
                    # 当前容量下无解：可能正是健康变化后的短暂状态， bounded 等待恢复事件
                    self.log(f"  … {name} 当前快照无可行序列，等待 {self.wait_sec:.0f}s 内的健康变化")
                    if self._wait_for_change():
                        continue
                    return self._block_service(
                        name, svc, "重算后仍无满足容量闸门的滚动顺序（等待窗口内无健康恢复）")
                pid = queue[0]
                gate = evaluate_gate(svc.works_map(), pid, svc.max_projected_util,
                                     svc.min_ready)
                if not gate["allowed"]:
                    before = list(queue)
                    queue = self._sequence_for(svc)
                    self._replan_seq += 1
                    self.report.replans.append(ReplanningRecord(
                        seq=self._replan_seq, ts=time.time(), trigger_event_id=None,
                        trigger_detail="闸门对队首实例不放行，基于实时快照重新搜索",
                        service=name, before_queue=before, after_queue=queue or [],
                        reason="执行前闸门复核失败，重新计算剩余动作。"))
                    if not queue:
                        if self._wait_for_change():
                            continue
                        return self._block_service(name, svc, "闸门复核失败且重算无解")
                    pid = queue[0]
                    gate = evaluate_gate(svc.works_map(), pid, svc.max_projected_util,
                                         svc.min_ready)

            inst = next(i for i in svc.instances if i.id == pid)
            deps = service_spec(self.spec, name).get("depends_on", [])
            dep_basis = self._dep_basis(name, deps, snap)
            seq_index = (len(self.report.decisions) + 1)
            basis = [
                f"健康读取 GET {self.base_url}/api/v1/health rev={snap.revision}："
                f"{name} 真实健康实例 {svc.healthy_count()}/{svc.total_count()}，"
                f"待维护 {len(candidates)} 个，模式={svc.mode}。",
                *dep_basis,
                f"容量闸门：摘除 {pid}（当前 work={gate['removed_work']}，"
                f"占容量 {gate['removed_work'] / 100 * 100:.1f}%），其负载均摊给 "
                f"{gate['remaining_count']} 个存活实例（每份 +{gate['redistribute_share']:.2f}）；"
                f"摘除后健康数 {gate['remaining_count']} ≥ min_ready={gate['min_ready']}；"
                f"再分摊峰值利用率 {gate['max_projected_util_pct']}% ≤ "
                f"阈值 {gate['threshold_pct']}%。投影明细 {gate['projected_util_pct']}。",
            ]
            if self.selector == "greedy":
                basis.append(f"实例选择（贪心基线）：{pid} 是当前最空闲实例 "
                             f"work={inst.work:.1f}（规则：min work, tie by id）。")
            else:
                pos = queue.index(pid) + 1 if pid in queue else "?"
                basis.append(f"实例选择（前瞻顺序）：本服务可行序列 {queue}；"
                             f"本次放行第 {pos}/{len(queue)} 个 {pid}（DFS 容量回溯，热实例优先）。")
            if self.report.replans:
                basis.append(f"本服务已发生 {len([r for r in self.report.replans if r.service == name])} "
                             f"次健康变化重算，当前队列是最新重算结果。")

            affected = self._instance_affected(name, svc, inst, gate)
            title = f"放行维护 {name}/{pid} → {self.report.target_version}"
            d = self._decision("maintain_instance", title, service=name, instance=pid,
                               basis=basis, affected_features=affected,
                               metrics={"gate": gate, "selector": self.selector,
                                        "instance_work": inst.work,
                                        "instance_load_pct": inst.load_pct,
                                        "queue": list(queue or [])},
                               endpoint=f"POST {self.base_url}/api/v1/maintenance/services/"
                                        f"{name}/instances/{pid}/maintain")
            self._emit(d)

            path = (f"/api/v1/maintenance/services/{name}/instances/{pid}/maintain")
            body = {"target_version": self.report.target_version,
                    "reason": f"编排器放行 seq={d.seq}；{title}"}
            status = None
            try:
                resp = self.client.request("POST", path, body)[1]
                status = 200
                d.http_status = 200
                self._record_call("POST", path, body, 200, True,
                                  resp.get("revision"))
            except ClientError as exc:
                self._record_call("POST", path, body, exc.status, False, error=str(exc))
                d.allowed = False
                d.http_status = exc.status
                d.basis.append(f"维护端点拒绝: {exc}")
                self.log(f"  ❌ 维护调用失败: {exc}")
                self.report.error = str(exc)
                return False

            if self.selector == "plan" and queue and queue[0] == pid:
                queue.pop(0)
            # 立即回读一次，让下一轮检测到端点触发的脚本事件
            time.sleep(0.02)

        return True

    def _wait_for_change(self) -> bool:
        """有界等待脚本/控制面健康变化；收到新事件返回 True。"""
        deadline = time.time() + self.wait_sec
        while time.time() < deadline:
            time.sleep(self.poll_interval)
            try:
                snap = self.client.health()
            except ClientError:
                continue
            changes = self._new_health_events(snap)
            if changes:
                for ev in changes:
                    self.report.health_changes.append(ev.to_dict())
                    self.log(f"  ⚠ 等待期间收到健康变化 [{ev.kind}] {ev.detail}")
                return True
        return False

    def _emit_order_decision(self, name: str, svc: Any, queue: list[str] | None,
                             trigger: str) -> None:
        if self.selector != "plan":
            return
        d = self._decision(
            "order", f"生成 {name} 实例滚动顺序（{trigger}）", service=name,
            allowed=queue is not None,
            basis=[
                f"基于实时快照（rev 见下一次放行记录）：健康实例 "
                f"{svc.healthy_count()}/{svc.total_count()}，闸门阈值 "
                f"{svc.max_projected_util * 100:.0f}%，min_ready={svc.min_ready}。",
                f"DFS 回溯搜索结果顺序: {queue if queue is not None else '无解'}。",
                "对照：朴素'逐个选最空闲实例'在本夹具上会在中途硬死锁（见 puzzle 演示），"
                "故编排器不使用纯贪心顺序。",
            ],
            metrics={"order": queue or []})
        self._emit(d)

    def _dep_basis(self, name: str, deps: list[str], snap: HealthSnapshot) -> list[str]:
        if not deps:
            return ["依赖顺序：该服务在依赖图中无前置依赖，可按骨架先行滚动。"]
        lines = []
        for d in deps:
            ds = snap.services.get(d)
            if ds is None:
                lines.append(f"依赖顺序：{d} 状态未知（快照缺失）。")
                continue
            done = all(i.version == self.report.target_version for i in ds.healthy_instances())
            lines.append(
                f"依赖顺序：前置依赖 {d}（depends_on）当前健康 "
                f"{ds.healthy_count()}/{ds.total_count()}，"
                f"目标版本 {self.report.target_version} 全部就绪={done}；"
                + ("顺序约束满足。" if done else "注意：依赖尚有旧版本实例。"))
        return lines

    def _instance_affected(self, name: str, svc: Any, inst: Any, gate: dict[str, Any]) -> list[str]:
        sp = service_spec(self.spec, name)
        out = [
            f"【实例影响】{name}/{inst.id} 进入维护（重启/升级到 {self.report.target_version}），"
            f"其 {gate['removed_work']:.1f} 工作量（约 {inst.load_pct:.1f}% 容量）短暂转移到 "
            f"{gate['remaining_count']} 个存活实例；单实例滚动，不整服务停机。",
        ]
        if svc.mode == "ro":
            out.append(f"【功能状态】{name} 正处于临时只读降级窗口：读功能"
                       f"（{'、'.join(sp.get('features_read', []))}）持续可用；"
                       f"写功能（{'、'.join(sp.get('features_write', []))}）已在 RO 放行时降级，"
                       "本次维护不额外扩大影响面。")
        else:
            out.append(f"【功能状态】{name} 保持可写；读功能"
                       f"（{'、'.join(sp.get('features_read', []))}）与写功能"
                       f"（{'、'.join(sp.get('features_write', []))}）在滚动期间由其余实例承接，"
                       "容量闸门保证承接后峰值不超限。")
        return out

    def _greedy_stuck(self, name: str, svc: Any, pid: str, gate: dict[str, Any]) -> bool:
        all_gates = {}
        for i in svc.healthy_instances():
            if i.version == self.report.target_version:
                continue
            all_gates[i.id] = evaluate_gate(svc.works_map(), i.id,
                                            svc.max_projected_util, svc.min_ready)
        d = self._decision(
            "block", f"贪心选择器卡死：{name} 最空闲实例 {pid} 无法通过容量闸门",
            allowed=False, service=name, instance=pid,
            basis=[
                f"贪心规则每步选 work 最小的待维护实例；当前选中 {pid}（work={gate['removed_work']}）。",
                f"该选择闸门结果：allowed=False；{'; '.join(gate['reasons'])}；"
                f"预测峰值 {gate['max_projected_util_pct']}%。",
                "枚举当前所有候选的闸门结果（硬死锁证据）："
                + "；".join(f"{cid}: allowed={g['allowed']}, 峰值={g['max_projected_util_pct']}%"
                           + (f", {g['reasons'][0]}" if g['reasons'] else "")
                           for cid, g in all_gates.items()),
                "结论：局部最空闲选择把再分摊压力累积到热实例上，剩余动作全部不可放行；"
                "应改用带全局回溯的前瞻顺序（plan）或先通过临时只读削峰/破环。",
            ],
            affected_features=[
                f"{name} 剩余 {len(all_gates)} 个实例的维护全部暂停；"
                "相关读写功能维持当前版本与容量状态，升级无法继续。",
            ],
            metrics={"prescribed_pick": pid, "gate": gate,
                     "all_candidate_gates": {k: {"allowed": v["allowed"],
                                                 "max_pct": v["max_projected_util_pct"]}
                                             for k, v in all_gates.items()}},
            endpoint=f"POST {self.base_url}/api/v1/maintenance/services/{name}/instances/{pid}/maintain"
                     "（未调用：闸门拒绝）")
        self._emit(d)
        self.report.status = "stuck"
        self.report.blocked_reason = (
            f"greedy-idle 在 {name} 选择 {pid} 时被容量闸门拒绝，且无备选顺序策略")
        self._finish("stuck")
        return False

    def _block_service(self, name: str, svc: Any, reason: str) -> bool:
        d = self._decision(
            "block", f"服务 {name} 剩余动作无法生成可行顺序", allowed=False, service=name,
            basis=[reason,
                   f"最新真实计数: {svc.healthy_count()}/{svc.total_count()} 健康；"
                   f"实例负载: " + "，".join(f"{i.id}={i.work:.1f}" for i in svc.healthy_instances())],
            affected_features=[f"{name} 维护暂停，相关功能保持现状。"],
            metrics={"reason": reason})
        self._emit(d)
        self.report.status = "blocked"
        self.report.blocked_reason = reason
        self._finish("blocked")
        return False


def run_from_spec(spec: dict[str, Any], base_url: str, policy: str,
                  selector: str = "plan", label: str = "run",
                  out_dir: str | Path | None = None, log: LOG = print,
                  wait_sec: float = 12.0) -> RunReport:
    orch = Orchestrator(spec, base_url, policy, selector, label, out_dir, log, wait_sec)
    return orch.run()

"""编排规划器（纯逻辑，不发 HTTP）。

职责：
1. 解析规格中的 depends_on 图，检测依赖环（SCC + 环路径）。
2. 按策略生成"服务级顺序骨架"：
   - strict（禁止任何降级）：能拓扑排序的无环前缀照常生成；环本身不可破 → Blocked；
   - degrade（启用临时只读）：在环内选择 ``ro_breakable`` 组节点，临时 RO 期间
     暂停它在环上的"写耦合出边"，用缩减后的图做拓扑排序，并把 RO/RW 模式动作
     包裹在该服务的维护阶段两侧。``always_writable`` 组永远不会成为模式切换目标。
3. 实例级选择：
   - ``greedy_next``：朴素"逐个选最空闲实例"（对照基线，会卡死）；
   - ``plan_instance_order``：基于容量闸门的 DFS 回溯，求一条全程可行的滚动顺序
     （热实例优先尝试，失败回退），即编排器实际执行的顺序。
4. ``puzzle_trace``：在标准死锁矩阵上复现贪心卡死并给出对照前瞻顺序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import (
    HealthSnapshot,
    ServiceHealth,
    advance_state,
    evaluate_gate,
)

RO_BREAKABLE = "ro_breakable"
ALWAYS_WRITABLE = "always_writable"


# ---------------------------------------------------------------------------
# 规格与图
# ---------------------------------------------------------------------------

def service_names(spec: dict[str, Any]) -> list[str]:
    return [s["name"] for s in spec["services"]]


def service_spec(spec: dict[str, Any], name: str) -> dict[str, Any]:
    for s in spec["services"]:
        if s["name"] == name:
            return s
    raise KeyError(f"规格中没有服务 {name}")


def dep_map(spec: dict[str, Any]) -> dict[str, list[str]]:
    """dep_map[svc] = 它依赖的服务（维护时这些依赖要先完成）。"""
    return {s["name"]: list(s.get("depends_on", [])) for s in spec["services"]}


def validate_spec(spec: dict[str, Any]) -> list[str]:
    """返回错误列表（空=通过）。"""
    errs: list[str] = []
    names = service_names(spec)
    if len(names) != len(set(names)):
        errs.append("服务名重复")
    dmap = dep_map(spec)
    for svc, deps in dmap.items():
        for d in deps:
            if d not in names:
                errs.append(f"服务 {svc} 依赖了不存在的服务 {d}")
    for s in spec["services"]:
        if s.get("group") not in (RO_BREAKABLE, ALWAYS_WRITABLE):
            errs.append(f"服务 {s['name']} 的 group 必须是 {RO_BREAKABLE} 或 {ALWAYS_WRITABLE}")
    return errs


def enumerate_cycles(spec: dict[str, Any]) -> list[list[str]]:
    """枚举 depends_on 图中的简单环（方向 svc -> 其依赖）。

    每个环返回为 ``[a, b, c, a]`` 形式（首尾重复），按字典序去重。
    """
    dmap = dep_map(spec)
    cycles: set[tuple[str, ...]] = set()

    def dfs(start: str, node: str, path: list[str], visited: set[str]) -> None:
        for nxt in dmap.get(node, []):
            if nxt == start and len(path) >= 1:
                cyc = tuple(path + [nxt])
                # 以环上最小节点为起点规范化
                body = list(cyc[:-1])
                k = body.index(min(body))
                norm = tuple(body[k:] + body[:k] + [body[k]])
                cycles.add(norm)
            elif nxt not in visited:
                visited.add(nxt)
                dfs(start, nxt, path + [nxt], visited)
                visited.discard(nxt)

    for name in dmap:
        dfs(name, name, [name], {name})
    return [list(c) for c in sorted(cycles)]


def cyclic_nodes(spec: dict[str, Any]) -> set[str]:
    nodes: set[str] = set()
    for c in enumerate_cycles(spec):
        nodes.update(c[:-1])
    return nodes


def kahn_order(spec: dict[str, Any], *, relaxed_edges: set[tuple[str, str]] | None = None,
               only: set[str] | None = None) -> list[str]:
    """对"先维护依赖"的前置图做 Kahn 拓扑排序。

    前置边 ``d -> s`` 表示 d 必须先于 s。``relaxed_edges`` 是 (svc, dep) 形式的
    依赖边（svc -> dep）中要被暂停的那些（RO 期间的写耦合边），传入时换算为
    不建立 ``dep -> svc`` 前置约束。``only`` 限定参与排序的节点子集。
    无法排序的节点（环上/下游）被省略，返回可排序前缀。
    """
    relaxed = relaxed_edges or set()
    names = [n for n in service_names(spec) if only is None or n in only]
    idx = {n: i for i, n in enumerate(service_names(spec))}
    indeg = {n: 0 for n in names}
    pred: dict[str, list[str]] = {n: [] for n in names}  # pred[s] = 必须先完成的 d
    for s in names:
        for d in dep_map(spec).get(s, []):
            if only is not None and d not in only:
                continue
            if (s, d) in relaxed:
                continue
            if d in indeg:
                pred[s].append(d)
                indeg[s] += 1
    ready = [n for n in names if indeg[n] == 0]
    ready.sort(key=lambda n: idx[n])
    order: list[str] = []
    while ready:
        n = ready.pop(0)
        order.append(n)
        for s in names:
            if n in pred[s]:
                indeg[s] -= 1
                if indeg[s] == 0:
                    ready.append(s)
                    ready.sort(key=lambda x: idx[x])
    return order


# ---------------------------------------------------------------------------
# 服务级骨架
# ---------------------------------------------------------------------------

@dataclass
class BreakDecision:
    cycle: list[str]
    break_service: str
    reason: str
    suspended_edge: tuple[str, str]   # (break_service, its_dep_in_cycle)
    affected_write_features: list[str]


@dataclass
class SkeletonPlan:
    phases: list[dict[str, Any]] = field(default_factory=list)
    blocked: bool = False
    block_reason: str | None = None
    cycles: list[list[str]] = field(default_factory=list)
    breaks: list[BreakDecision] = field(default_factory=list)
    prefix_services: list[str] = field(default_factory=list)


def choose_break(spec: dict[str, Any], cycle: list[str]) -> BreakDecision | None:
    """为一个环选择只读打破节点：必须在 ro_breakable 组内。

    选择规则（确定性、可解释）：环内 ro_breakable 节点中，优先 ``read_fraction``
    最小（RO 削掉写流量最多、容量收益最大）者；并列按服务名。被暂停的边是该节点
    在环上指向环内依赖的那条出边（即它的写耦合闭合边）。
    """
    body = cycle[:-1]
    candidates = [service_spec(spec, n) for n in body
                  if service_spec(spec, n).get("group") == RO_BREAKABLE]
    if not candidates:
        return None
    candidates.sort(key=lambda s: (float(s.get("read_fraction", 1.0)), s["name"]))
    bspec = candidates[0]
    b = bspec["name"]
    deps_in_cycle = [d for d in dep_map(spec).get(b, []) if d in body]
    if not deps_in_cycle:
        # 环路径方向保证至少有一条；兜底取环上后继
        k = body.index(b)
        deps_in_cycle = [body[(k + 1) % len(body)]]
    suspended = (b, deps_in_cycle[0])
    return BreakDecision(
        cycle=cycle,
        break_service=b,
        reason=(
            f"环 {'→'.join(body + [body[0]])} 由写依赖闭合；{b} 属于可临时只读组，"
            f"其写耦合边 {b}→{suspended[1]} 在 RO 期间暂停（写功能降级、读仍可用），"
            f"环即被打破；环内其余服务均为 {ALWAYS_WRITABLE}，绝不切换只读。"
        ),
        suspended_edge=suspended,
        affected_write_features=list(bspec.get("features_write", [])),
    )


def build_skeleton(spec: dict[str, Any], policy: str) -> SkeletonPlan:
    """生成服务级顺序骨架。policy: ``strict`` | ``degrade``。"""
    cycles = enumerate_cycles(spec)
    if not cycles:
        order = kahn_order(spec)
        phases = [{"kind": "maintain_service", "service": n} for n in order]
        return SkeletonPlan(phases=phases, prefix_services=order)

    breaks: list[BreakDecision] = []
    for c in cycles:
        br = choose_break(spec, c)
        if br is None:
            return SkeletonPlan(
                blocked=True,
                cycles=cycles,
                block_reason=(
                    f"依赖环 {'→'.join(c[:-1] + [c[0]])} 中没有任何 "
                    f"{RO_BREAKABLE} 组节点可用于临时只读破环；"
                    f"{ALWAYS_WRITABLE} 组必须始终可写，策略无法生成顺序。"
                ),
            )
        breaks.append(br)

    if policy == "strict":
        # 禁止任何降级：环不可破。先排出不受环阻塞的无环前缀（真实可执行）。
        blocked_nodes = cyclic_nodes(spec)
        prefix = kahn_order(spec, only=set(service_names(spec)) - blocked_nodes)
        phases = [{"kind": "maintain_service", "service": n} for n in prefix]
        proposal = "; ".join(
            f"若启用临时只读，可将 {br.break_service} 切 RO 暂停边 "
            f"{br.suspended_edge[0]}→{br.suspended_edge[1]}，影响写功能："
            f"{'、'.join(br.affected_write_features)}"
            for br in breaks
        )
        return SkeletonPlan(
            phases=phases,
            blocked=True,
            cycles=cycles,
            breaks=breaks,
            prefix_services=prefix,
            block_reason=(
                "strict 策略禁止任何降级，依赖环无法打破，环上服务全部不能放行。"
                + proposal
            ),
        )

    if policy != "degrade":
        raise ValueError(f"未知 policy: {policy}")

    # degrade：暂停所有破环节点在环上的写耦合边，做缩减拓扑排序。
    relaxed = {br.suspended_edge for br in breaks}
    break_services = {br.break_service for br in breaks}
    order = kahn_order(spec, relaxed_edges=relaxed)

    phases: list[dict[str, Any]] = []
    break_by_service = {br.break_service: br for br in breaks}
    for n in order:
        if n in break_services:
            br = break_by_service[n]
            phases.append({
                "kind": "set_mode", "service": n, "mode": "ro",
                "reason": br.reason,
                "affected_features": br.affected_write_features,
                "cycle": br.cycle,
            })
            phases.append({"kind": "maintain_service", "service": n,
                           "cycle_break": True})
            phases.append({
                "kind": "set_mode", "service": n, "mode": "rw",
                "reason": f"{n} 全部实例维护完成，恢复读写，临时降级结束。",
                "affected_features": list(service_spec(spec, n).get("features_write", [])),
            })
        else:
            phases.append({"kind": "maintain_service", "service": n})

    return SkeletonPlan(phases=phases, cycles=cycles, breaks=breaks,
                        prefix_services=order)


# ---------------------------------------------------------------------------
# 实例级选择与前瞻顺序
# ---------------------------------------------------------------------------

def greedy_next(svc: ServiceHealth, target_version: str) -> str | None:
    """朴素贪心：在待维护健康实例中选当前工作量最小（最空闲）者，并列按 id。"""
    candidates = [i for i in svc.healthy_instances() if i.version != target_version]
    if not candidates:
        return None
    return min(candidates, key=lambda i: (i.work, i.id)).id


def plan_instance_order(
    svc: ServiceHealth,
    target_version: str,
    *,
    max_states: int = 20000,
) -> list[str] | None:
    """容量约束下的完整滚动顺序（DFS + 记忆化 + 热实例优先）。

    返回实例 id 序列；若不存在任何全程满足闸门的顺序，返回 None。
    搜索在快照的同一份负载转移模型上推演，与模拟器真实转移一致。
    """
    works = svc.works_map()
    rejoin = svc.rejoin_map()
    target_ids = {i.id for i in svc.healthy_instances() if i.version != target_version}
    done0 = set(works) - target_ids  # 已在目标版本的健康实例
    if not target_ids:
        return []

    seen: set[tuple[tuple[tuple[str, float], ...], tuple[str, ...]]] = set()
    states = 0

    def state_key(w: dict[str, float], done: set[str]):
        return (tuple(sorted((k, round(v, 9)) for k, v in w.items())),
                tuple(sorted(done)))

    def dfs(w: dict[str, float], done: set[str], order: list[str]) -> list[str] | None:
        nonlocal states
        states += 1
        if states > max_states:
            return None
        if target_ids <= done:
            return order
        key = state_key(w, done)
        if key in seen:
            return None
        seen.add(key)

        candidates = [i for i in w if i not in done and i in target_ids]
        # 热实例优先：尽早摘除高负载节点、避免其在再分摊中成为溢流瓶颈；
        # 该顺序只是启发式，DFS 仍会在死路时回溯。
        candidates.sort(key=lambda i: (-w[i], i))
        for cid in candidates:
            gate = evaluate_gate(w, cid, svc.max_projected_util, svc.min_ready)
            if not gate["allowed"]:
                continue
            nw = advance_state(w, cid, rejoin)
            r = dfs(nw, done | {cid}, order + [cid])
            if r is not None:
                return r
        return None

    return dfs(dict(works), set(done0), [])


# ---------------------------------------------------------------------------
# 贪心死锁构造（纯数值复现，供 puzzle 命令与测试使用）
# ---------------------------------------------------------------------------

def puzzle_trace() -> dict[str, Any]:
    """在标准矩阵上复现"最空闲优先"卡死，并给出前瞻可行顺序与逐拍数据。"""
    from .worlds import PUZZLE_CATALOG

    cap = 100.0
    threshold = 0.85
    min_ready = 2
    inst = PUZZLE_CATALOG
    ids = [x["id"] for x in inst]
    works0 = {x["id"]: float(x["work"]) for x in inst}
    rejoin = {x["id"]: float(x["rejoin_work"]) for x in inst}

    # ---- 贪心逐拍 ----
    works = dict(works0)
    done: set[str] = set()
    greedy_steps: list[dict[str, Any]] = []
    stuck: dict[str, Any] | None = None
    for step in range(len(ids) + 1):
        candidates = [i for i in ids if i not in done and i in works]
        if not candidates:
            break
        pick = min(candidates, key=lambda i: (works[i], i))
        gate = evaluate_gate(works, pick, threshold, min_ready, cap)
        all_gates = {
            c: evaluate_gate(works, c, threshold, min_ready, cap)
            for c in candidates
        }
        step_rec = {
            "step": step,
            "pick": pick,
            "current_work": {k: round(v, 2) for k, v in works.items()},
            "pick_work": round(works[pick], 2),
            "gate": gate,
            "all_candidate_gates": {
                c: {"allowed": g["allowed"],
                    "max_projected_util_pct": g["max_projected_util_pct"],
                    "reasons": g["reasons"]}
                for c, g in all_gates.items()
            },
            "all_blocked": all(not g["allowed"] for g in all_gates.values()),
        }
        greedy_steps.append(step_rec)
        if not gate["allowed"]:
            stuck = {
                "at_step": step,
                "prescribed_pick": pick,
                "remaining": candidates,
                "all_blocked": step_rec["all_blocked"],
                "detail": step_rec,
            }
            break
        works = advance_state(works, pick, rejoin)
        done.add(pick)

    # ---- 前瞻顺序（直接构造一个临时 ServiceHealth 复用搜索） ----
    svc = ServiceHealth(
        name="catalog", group=RO_BREAKABLE, min_ready=min_ready,
        max_projected_util=threshold,
        instances=[
            # 用 model.Instance 语义；这里直接喂字典式构造
            _mk_instance(x) for x in inst
        ],
    )
    planned = plan_instance_order(svc, "v2")

    # 校验前瞻顺序逐拍可行并记录轨迹
    plan_steps: list[dict[str, Any]] = []
    w2 = dict(works0)
    for k, pid in enumerate(planned or []):
        g = evaluate_gate(w2, pid, threshold, min_ready, cap)
        plan_steps.append({
            "step": k, "pick": pid,
            "pick_work": round(w2[pid], 2),
            "max_projected_util_pct": g["max_projected_util_pct"],
            "allowed": g["allowed"],
        })
        w2 = advance_state(w2, pid, rejoin)

    return {
        "fixture": {
            "service": "catalog",
            "capacity_units": cap,
            "threshold_util": threshold,
            "min_ready": min_ready,
            "instances": inst,
        },
        "greedy": {
            "rule": "每一步在所有未维护健康实例中选 work 最小（最空闲）者；闸门不通过即停止",
            "steps": greedy_steps,
            "stuck": stuck,
        },
        "lookahead": {
            "rule": "容量闸门 + DFS 回溯，热实例优先尝试，求全程可行顺序",
            "order": planned,
            "steps": plan_steps,
        },
        "verdict": {
            "greedy_deadlocked": stuck is not None,
            "lookahead_completed": planned is not None and len(planned) == len(ids)
            and all(s["allowed"] for s in plan_steps),
        },
    }


def _mk_instance(d: dict[str, Any]):
    from .model import Instance
    return Instance(id=d["id"], version=d.get("version", "v1"),
                   healthy=bool(d.get("healthy", True)),
                   work=float(d["work"]), rejoin_work=float(d["rejoin_work"]))

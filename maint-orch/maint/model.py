"""核心领域模型与容量/负载数学。

负载模型（健康模拟器与编排器共用同一份纯函数，保证"看到的世界"和"推演的世界"一致）：

* 每个实例容量归一化为 ``CAPACITY_UNITS = 100`` 个工作单位，``work`` 是当前承载的
  绝对工作量；利用率 = work / CAPACITY_UNITS。
* 维护某个实例时，它被摘除，其当前工作量平均分摊给其余健康实例
  （``project_removal``）。闸门要求分摊后每个存活实例的 projected utilization
  不超过 ``max_projected_util``，且摘除后健康实例数 >= ``min_ready``。
* 维护完成后实例以目标版本重新加入，工作负载取场景给定的 ``rejoin_work``
  （新版本预热基线）；分摊给幸存者的负载保留在它们身上（滚动窗口压力）。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

CAPACITY_UNITS = 100.0
GATE_EPS = 1e-9


# ---------------------------------------------------------------------------
# 负载数学
# ---------------------------------------------------------------------------

def projected_loads(works: dict[str, float], remove_id: str) -> dict[str, float]:
    """返回摘除 ``remove_id`` 后其余实例的预测工作量（等量再分摊）。"""
    survivors = [i for i in works if i != remove_id]
    if not survivors:
        return {}
    share = works[remove_id] / len(survivors)
    return {i: works[i] + share for i in survivors}


def evaluate_gate(
    works: dict[str, float],
    remove_id: str,
    max_projected_util: float,
    min_ready: int,
    capacity: float = CAPACITY_UNITS,
) -> dict[str, Any]:
    """容量放行闸门。

    返回 ``allowed`` 与逐项依据（预测利用率、峰值、剩余实例数、拒绝原因）。
    """
    remaining = [i for i in works if i != remove_id]
    projected = projected_loads(works, remove_id)
    projected_util = {i: projected[i] / capacity for i in projected}
    max_util = max(projected_util.values(), default=0.0)
    reasons: list[str] = []

    if len(remaining) < min_ready:
        reasons.append(
            f"摘除后健康实例 {len(remaining)} 个 < min_ready={min_ready}（冗余不足）"
        )
    over = {i: round(u * 100, 2) for i, u in projected_util.items()
            if u > max_projected_util + GATE_EPS}
    if over:
        worst = max(projected_util, key=lambda i: projected_util[i])
        reasons.append(
            f"再分摊后峰值利用率 {projected_util[worst] * 100:.1f}% "
            f"> 阈值 {max_projected_util * 100:.0f}%（超限实例: {over}）"
        )

    return {
        "allowed": not reasons,
        "reasons": reasons,
        "remaining_count": len(remaining),
        "min_ready": min_ready,
        "projected_work": {k: round(v, 4) for k, v in projected.items()},
        "projected_util_pct": {k: round(v * 100, 2) for k, v in projected_util.items()},
        "max_projected_util_pct": round(max_util * 100, 2),
        "threshold_pct": round(max_projected_util * 100, 1),
        "removed_work": round(works[remove_id], 2),
        "redistribute_share": round(works[remove_id] / max(len(remaining), 1), 4),
    }


def advance_state(
    works: dict[str, float],
    remove_id: str,
    rejoin_work: dict[str, float],
) -> dict[str, float]:
    """模拟一次维护完成后的负载状态（供前瞻搜索使用）。

    被摘除实例的负载按 ``projected_loads`` 分摊给幸存者；被维护实例以
    ``rejoin_work[remove_id]`` 重新加入。
    """
    projected = projected_loads(works, remove_id)
    nxt = dict(projected)
    nxt[remove_id] = float(rejoin_work.get(remove_id, works[remove_id] * 0.3))
    return nxt


# ---------------------------------------------------------------------------
# 健康快照模型（与模拟器 HTTP JSON 对应）
# ---------------------------------------------------------------------------

@dataclass
class Instance:
    id: str
    version: str = "v1"
    healthy: bool = True
    state: str = "active"          # active | maintaining
    work: float = 0.0              # 当前有效工作量（容量 100）
    rejoin_work: float = 10.0      # 维护完成重回时的预热工作量

    @property
    def load_pct(self) -> float:
        return self.work / CAPACITY_UNITS * 100.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["load_pct"] = round(self.load_pct, 2)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Instance":
        return cls(
            id=d["id"],
            version=d.get("version", "v1"),
            healthy=bool(d.get("healthy", True)),
            state=d.get("state", "active"),
            work=float(d.get("work", 0.0)),
            rejoin_work=float(d.get("rejoin_work", 10.0)),
        )


@dataclass
class ServiceHealth:
    name: str
    group: str                    # ro_breakable | always_writable
    mode: str = "rw"              # rw | ro
    min_ready: int = 2
    max_projected_util: float = 0.85
    read_fraction: float = 1.0    # RO 时保留的读流量比例
    features_read: list[str] = field(default_factory=list)
    features_write: list[str] = field(default_factory=list)
    instances: list[Instance] = field(default_factory=list)

    def healthy_instances(self) -> list[Instance]:
        return [i for i in self.instances if i.healthy]

    def healthy_count(self) -> int:
        return len(self.healthy_instances())

    def total_count(self) -> int:
        return len(self.instances)

    def works_map(self) -> dict[str, float]:
        """当前健康实例的工作量映射（闸门/搜索的输入）。"""
        return {i.id: i.work for i in self.healthy_instances()}

    def rejoin_map(self) -> dict[str, float]:
        return {i.id: i.rejoin_work for i in self.instances}

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "mode": self.mode,
            "min_ready": self.min_ready,
            "max_projected_util": self.max_projected_util,
            "read_fraction": self.read_fraction,
            "features_read": self.features_read,
            "features_write": self.features_write,
            "healthy_count": self.healthy_count(),
            "total_count": self.total_count(),
            "instances": [i.to_dict() for i in self.instances],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ServiceHealth":
        return cls(
            name=d["name"],
            group=d.get("group", "always_writable"),
            mode=d.get("mode", "rw"),
            min_ready=int(d.get("min_ready", 2)),
            max_projected_util=float(d.get("max_projected_util", 0.85)),
            read_fraction=float(d.get("read_fraction", 1.0)),
            features_read=list(d.get("features_read", [])),
            features_write=list(d.get("features_write", [])),
            instances=[Instance.from_dict(x) for x in d.get("instances", [])],
        )


@dataclass
class HealthEvent:
    id: str
    seq: int
    revision: int
    ts: float
    kind: str                     # mode_changed | maintenance_completed | instance_unhealthy ...
    source: str                   # mode | maintenance | script | control
    service: str | None = None
    instance: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HealthSnapshot:
    revision: int
    ts: float
    services: dict[str, ServiceHealth]
    events: list[HealthEvent] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "ts": self.ts,
            "services": {k: s.to_dict() for k, s in self.services.items()},
            "events": [e.to_dict() for e in self.events],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "HealthSnapshot":
        return cls(
            revision=int(d["revision"]),
            ts=float(d.get("ts", time.time())),
            services={k: ServiceHealth.from_dict(v)
                      for k, v in d.get("services", {}).items()},
            events=[HealthEvent(**{k: e.get(k) for k in
                                    ("id", "seq", "revision", "ts", "kind", "source",
                                     "service", "instance", "detail")})
                    for e in d.get("events", [])],
        )


# ---------------------------------------------------------------------------
# 决策与运行报告（每次放行的依据 / 受影响功能都落在这两个结构里）
# ---------------------------------------------------------------------------

@dataclass
class Decision:
    seq: int
    ts: float
    run_id: str
    policy: str
    kind: str
    title: str
    allowed: bool = True
    service: str | None = None
    instance: str | None = None
    basis: list[str] = field(default_factory=list)
    affected_features: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    endpoint: str | None = None
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EndpointCall:
    seq: int
    ts: float
    method: str
    url: str
    request: dict[str, Any]
    status: int | None
    ok: bool
    response_revision: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReplanningRecord:
    seq: int
    ts: float
    trigger_event_id: str | None
    trigger_detail: str
    service: str
    before_queue: list[str]
    after_queue: list[str]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunReport:
    run_id: str
    label: str
    scenario: str
    base_url: str
    policy: str               # strict | degrade
    selector: str            # plan | greedy
    started_at: float
    finished_at: float = 0.0
    status: str = "running"  # success | blocked | stuck | error
    target_version: str = "v2"
    skeleton: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    calls: list[EndpointCall] = field(default_factory=list)
    replans: list[ReplanningRecord] = field(default_factory=list)
    health_changes: list[dict[str, Any]] = field(default_factory=list)
    blocked_reason: str | None = None
    cycle: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def counts(self) -> dict[str, int]:
        return {
            "decisions": len(self.decisions),
            "endpoint_calls": len(self.calls),
            "maintenance_calls": sum(1 for c in self.calls if "/maintain" in c.url),
            "mode_calls": sum(1 for c in self.calls if "/mode" in c.url),
            "replans": len(self.replans),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "label": self.label,
            "scenario": self.scenario,
            "base_url": self.base_url,
            "policy": self.policy,
            "selector": self.selector,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_sec": round(self.finished_at - self.started_at, 3) if self.finished_at else None,
            "status": self.status,
            "target_version": self.target_version,
            "skeleton": self.skeleton,
            "decisions": [d.to_dict() for d in self.decisions],
            "endpoint_calls": [c.to_dict() for c in self.calls],
            "replans": [r.to_dict() for r in self.replans],
            "health_changes": self.health_changes,
            "blocked_reason": self.blocked_reason,
            "cycle": self.cycle,
            "error": self.error,
            "counts": {
                "decisions": len(self.decisions),
                "endpoint_calls": len(self.calls),
                "maintenance_calls": sum(1 for c in self.calls if "/maintain" in c.url),
                "mode_calls": sum(1 for c in self.calls if "/mode" in c.url),
                "replans": len(self.replans),
            },
        }


def new_run_id() -> str:
    return "run-" + uuid.uuid4().hex[:10]

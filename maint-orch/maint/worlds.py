"""健康模拟器的"真实世界"定义：实例矩阵、负载基线、脚本化健康事件。

规格（依赖图/分组/闸门/功能清单）在 ``specs/<name>.json``，由模拟器与编排器共用；
本模块只定义模拟器一侧的运行时世界（每个实例的真实数量、负载、重回基线）和
脚本事件时间线。数字均为构造好的确定性夹具——``puzzle`` 场景就是贪心死锁矩阵。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPECS_DIR = PROJECT_ROOT / "specs"


def load_spec(scenario: str) -> dict[str, Any]:
    """按场景名加载共用编排规格（scenario 名与 specs 文件名对应，可带 .json）。"""
    name = scenario[:-5] if scenario.endswith(".json") else scenario
    path = SPECS_DIR / f"{name}.json"
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


# 标准贪心死锁矩阵（单位：工作量，容量 100，闸门阈值 85%）。
# 贪心（始终选当前最空闲实例）轨迹：20(catalog-2) -> 21(catalog-4) -> 30(catalog-0)
# 三次放行后，剩余热实例 catalog-1(≈82.9) 与 catalog-3(≈79.9) 互相溢流，
# 任意候选的摘除投影峰值都 > 85，形成硬死锁；前瞻顺序 [1,0,3,4,2] 全程可行。
PUZZLE_CATALOG = [
    {"id": "catalog-0", "version": "v1", "healthy": True, "work": 30.0, "rejoin_work": 6.0},
    {"id": "catalog-1", "version": "v1", "healthy": True, "work": 61.0, "rejoin_work": 10.0},
    {"id": "catalog-2", "version": "v1", "healthy": True, "work": 20.0, "rejoin_work": 10.0},
    {"id": "catalog-3", "version": "v1", "healthy": True, "work": 58.0, "rejoin_work": 12.0},
    {"id": "catalog-4", "version": "v1", "healthy": True, "work": 21.0, "rejoin_work": 6.0},
]

WORLDS: dict[str, dict[str, Any]] = {
    # 纯贪心死锁夹具：单服务、无环、无脚本事件。
    "puzzle": {
        "spec_file": "puzzle.json",
        "instances": {
            "catalog": [dict(x) for x in PUZZLE_CATALOG],
        },
        "script": [],
    },

    # 端到端写依赖环场景：catalog 复用同一死锁矩阵作为初始真实负载，
    # 另加独立叶子 notify、受保护的 inventory/order，以及脚本化健康变化。
    "cycle": {
        "spec_file": "cycle.json",
        "instances": {
            # 独立叶子：3 实例，余量充足，strict 模式下也能完整滚动。
            "notify": [
                {"id": "notify-0", "version": "v1", "healthy": True, "work": 22.0, "rejoin_work": 8.0},
                {"id": "notify-1", "version": "v1", "healthy": True, "work": 26.0, "rejoin_work": 9.0},
                {"id": "notify-2", "version": "v1", "healthy": True, "work": 19.0, "rejoin_work": 7.0},
            ],
            # 可临时只读组：与 puzzle 完全相同的构造矩阵（RW 初始读数）。
            "catalog": [dict(x) for x in PUZZLE_CATALOG],
            # 必须始终可写组：库存 4 实例（负载余量经事件时序调优）。
            "inventory": [
                {"id": "inventory-0", "version": "v1", "healthy": True, "work": 22.0, "rejoin_work": 8.0},
                {"id": "inventory-1", "version": "v1", "healthy": True, "work": 30.0, "rejoin_work": 10.0},
                {"id": "inventory-2", "version": "v1", "healthy": True, "work": 18.0, "rejoin_work": 7.0},
                {"id": "inventory-3", "version": "v1", "healthy": True, "work": 26.0, "rejoin_work": 9.0},
            ],
            # 必须始终可写组：订单 4 实例，承载一次掉线/恢复脚本（时序经模拟验证）。
            "order": [
                {"id": "order-0", "version": "v1", "healthy": True, "work": 24.0, "rejoin_work": 8.0},
                {"id": "order-1", "version": "v1", "healthy": True, "work": 34.0, "rejoin_work": 10.0},
                {"id": "order-2", "version": "v1", "healthy": True, "work": 20.0, "rejoin_work": 7.0},
                {"id": "order-3", "version": "v1", "healthy": True, "work": 28.0, "rejoin_work": 9.0},
            ],
        },
        # 脚本事件时间线。trigger 表示"某服务第 N 次维护端点调用完成后触发一次"；
        # delay_sec>0 的突变由模拟器后台线程延迟执行（用于掉线后自动恢复）。
        "script": [
            {
                "id": "e1-catalog-scale-out",
                "trigger": {"type": "after_maintain_count", "service": "catalog", "count": 2},
                "mutate": {
                    "op": "add_instance",
                    "service": "catalog",
                    "instance": {"id": "catalog-5", "version": "v2", "healthy": True,
                                 "work": 26.0, "rejoin_work": 26.0},
                    "kind": "instance_added",
                    "detail": "健康模拟器注入：catalog 新实例 catalog-5 上线（v2），真实健康实例数 5→6",
                },
            },
            {
                "id": "e2-inventory-load-spike",
                "trigger": {"type": "after_maintain_count", "service": "inventory", "count": 1},
                "mutate": {
                    "op": "set_work",
                    "service": "inventory",
                    "instance": "inventory-2",
                    "work": 52.0,
                    "kind": "load_spike",
                    "detail": "健康模拟器注入：inventory-2 负载被流量突增抬升到 52（成为最热门实例），需重算剩余顺序",
                },
            },
            {
                "id": "e3-order-down",
                "trigger": {"type": "after_maintain_count", "service": "order", "count": 2},
                "mutate": {
                    "op": "set_healthy",
                    "service": "order",
                    "instance": "order-2",
                    "healthy": False,
                    "kind": "instance_unhealthy",
                    "detail": "健康模拟器注入：order-2 健康检查失败被摘除，其负载再分摊，真实健康实例数 4→3",
                },
            },
            {
                "id": "e4-order-recover",
                "trigger": {"type": "after_maintain_count", "service": "order", "count": 3},
                "mutate": {
                    "op": "set_healthy",
                    "service": "order",
                    "instance": "order-2",
                    "healthy": True,
                    "work": 22.0,
                    "kind": "instance_healthy",
                    "detail": "健康模拟器注入：order-2 恢复健康，以基线负载 22 重新入池，真实健康实例数 3→4",
                },
            },
        ],
    },
}


def build_world_state(scenario: str) -> dict[str, Any]:
    """返回模拟器初始状态的深拷贝（services 原始实例字典 + 脚本）。"""
    if scenario not in WORLDS:
        raise KeyError(f"未知场景 {scenario!r}，可选: {sorted(WORLDS)}")
    world = WORLDS[scenario]
    return {
        "scenario": scenario,
        "spec": load_spec(world["spec_file"]),
        "instances": {
            svc: [dict(inst) for inst in insts]
            for svc, insts in world["instances"].items()
        },
        "script": [dict(s) for s in world["script"]],
    }

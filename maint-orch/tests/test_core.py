"""maint-orch 核心与端到端测试（标准库 unittest，无第三方依赖）。

运行：python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from maint.client import ClientError, HealthClient
from maint.model import evaluate_gate
from maint.orchestrator import run_from_spec
from maint.planner import (
    ALWAYS_WRITABLE,
    build_skeleton,
    enumerate_cycles,
    puzzle_trace,
    validate_spec,
)
from maint.simulator import create_server
from maint.worlds import load_spec

SILENT = lambda *_a, **_k: None  # noqa: E731


class SimThread:
    """在后台线程跑一个真实模拟器 HTTP 服务（随机端口）。"""

    def __init__(self, scenario: str):
        self.server = create_server(scenario, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.client = HealthClient(self.url)
        self.client.wait_ready(timeout=10)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class GateMathTests(unittest.TestCase):
    def test_redistribution_and_count(self):
        # 摘除 a(20)：份额 10 分给 b,c -> b=40 c=50，峰值 50%，剩余 2 >= min_ready 2
        g = evaluate_gate({"a": 20.0, "b": 30.0, "c": 40.0}, "a", 0.85, 2)
        self.assertTrue(g["allowed"], g["reasons"])
        self.assertEqual(g["max_projected_util_pct"], 50.0)
        self.assertEqual(g["remaining_count"], 2)

    def test_overload_rejected(self):
        # 两实例各 50，摘除 a 后 b 独占承接 100 -> 100% > 85%
        g = evaluate_gate({"a": 50.0, "b": 50.0}, "a", 0.85, 1)
        self.assertFalse(g["allowed"])
        self.assertAlmostEqual(g["max_projected_util_pct"], 100.0)

    def test_min_ready(self):
        g = evaluate_gate({"a": 10.0, "b": 10.0}, "a", 0.85, 2)
        self.assertFalse(g["allowed"])
        self.assertTrue(any("min_ready" in r for r in g["reasons"]))


class PuzzleFixtureTests(unittest.TestCase):
    def test_canonical_deadlock_and_lookahead(self):
        t = puzzle_trace()
        self.assertTrue(t["verdict"]["greedy_deadlocked"])
        self.assertTrue(t["verdict"]["lookahead_completed"])
        self.assertEqual(
            t["lookahead"]["order"],
            ["catalog-1", "catalog-0", "catalog-3", "catalog-4", "catalog-2"])
        stuck = t["greedy"]["stuck"]
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck["at_step"], 3)
        self.assertTrue(stuck["all_blocked"])
        # 贪心实际放行 3 次
        released = [s for s in t["greedy"]["steps"] if s["gate"]["allowed"]]
        self.assertEqual(len(released), 3)


class GraphAndSkeletonTests(unittest.TestCase):
    def test_specs_valid(self):
        for name in ("puzzle", "cycle"):
            errs = validate_spec(load_spec(name))
            self.assertEqual(errs, [], f"{name}: {errs}")

    def test_cycle_found(self):
        spec = load_spec("cycle")
        cycles = enumerate_cycles(spec)
        # 环以字典序最小节点 catalog 规范化输出：catalog→order→inventory→catalog
        self.assertTrue(any(set(c[:-1]) == {"order", "inventory", "catalog"}
                             for c in cycles), cycles)
        canonical = next(c for c in cycles if set(c[:-1]) == {"order", "inventory", "catalog"})
        self.assertEqual(canonical, ["catalog", "order", "inventory", "catalog"])

    def test_strict_skeleton_blocks_cycle_but_runs_prefix(self):
        sk = build_skeleton(load_spec("cycle"), "strict")
        self.assertTrue(sk.blocked)
        self.assertEqual(sk.prefix_services, ["notify"])
        self.assertEqual([p["service"] for p in sk.phases], ["notify"])
        self.assertEqual(len(sk.breaks), 1)
        br = sk.breaks[0]
        self.assertEqual(br.break_service, "catalog")
        self.assertEqual(br.suspended_edge, ("catalog", "order"))
        # strict 骨架里不允许出现任何模式动作
        self.assertFalse(any(p["kind"] == "set_mode" for p in sk.phases))

    def test_degrade_skeleton_wraps_break_and_orders_chain(self):
        sk = build_skeleton(load_spec("cycle"), "degrade")
        self.assertFalse(sk.blocked)
        kinds = [(p["kind"], p.get("service"), p.get("mode")) for p in sk.phases]
        # catalog 的 RO -> maintain -> RW 包裹
        self.assertIn(("set_mode", "catalog", "ro"), kinds)
        self.assertIn(("set_mode", "catalog", "rw"), kinds)
        cat_ro = kinds.index(("set_mode", "catalog", "ro"))
        cat_maint = next(i for i, k in enumerate(kinds)
                         if k == ("maintain_service", "catalog", None))
        cat_rw = kinds.index(("set_mode", "catalog", "rw"))
        inv = next(i for i, k in enumerate(kinds)
                   if k == ("maintain_service", "inventory", None))
        order = next(i for i, k in enumerate(kinds)
                     if k == ("maintain_service", "order", None))
        self.assertLess(cat_ro, cat_maint)
        self.assertLess(cat_maint, cat_rw)
        self.assertLess(cat_rw, inv)
        self.assertLess(inv, order)
        # 受保护组永远不出现在模式动作里
        for p in sk.phases:
            if p["kind"] == "set_mode":
                sp = next(s for s in load_spec("cycle")["services"]
                          if s["name"] == p["service"])
                self.assertEqual(sp["group"], "ro_breakable")

    def test_puzzle_spec_has_no_cycle(self):
        sk = build_skeleton(load_spec("puzzle"), "strict")
        self.assertFalse(sk.blocked)
        self.assertEqual([p["service"] for p in sk.phases], ["catalog"])


class SimulatorGuardTests(unittest.TestCase):
    def test_protected_group_rejects_readonly_at_endpoint(self):
        sim = SimThread("cycle")
        try:
            client = sim.client
            # catalog 可 RO
            resp = client.set_mode("catalog", "ro", "test")
            self.assertEqual(resp["mode"], "ro")
            # always_writable 组在端点层被拒 409
            with self.assertRaises(ClientError) as cm:
                client.set_mode("order", "ro", "must not happen")
            self.assertEqual(cm.exception.status, 409)
            with self.assertRaises(ClientError):
                client.set_mode("inventory", "ro", "must not happen")
        finally:
            sim.stop()


class EndToEndTests(unittest.TestCase):
    def _out(self):
        return tempfile.mkdtemp(prefix="maint-test-")

    def test_puzzle_greedy_live_stuck(self):
        sim = SimThread("puzzle")
        try:
            rep = run_from_spec(load_spec("puzzle"), sim.url, "strict", "greedy",
                                label="t-puzzle-greedy", out_dir=self._out(), log=SILENT)
            self.assertEqual(rep.status, "stuck", rep.error)
            self.assertEqual(rep.counts["maintenance_calls"], 3)
            block = [d for d in rep.decisions if d.kind == "block"]
            self.assertTrue(block and "卡死" in block[0].title)
            self.assertTrue(any("硬死锁" in b for b in block[0].basis))
            # 卡死时没有对被拒实例发出维护调用
            self.assertFalse(any("catalog-1" in c.url or "catalog-3" in c.url
                                 for c in rep.calls if "/maintain" in c.url))
        finally:
            sim.stop()

    def test_puzzle_plan_live_success(self):
        sim = SimThread("puzzle")
        try:
            rep = run_from_spec(load_spec("puzzle"), sim.url, "strict", "plan",
                                label="t-puzzle-plan", out_dir=self._out(), log=SILENT)
            self.assertEqual(rep.status, "success", rep.error or rep.blocked_reason)
            self.assertEqual(rep.counts["maintenance_calls"], 5)
        finally:
            sim.stop()

    def test_cycle_strict_live_blocked(self):
        sim = SimThread("cycle")
        try:
            rep = run_from_spec(load_spec("cycle"), sim.url, "strict", "plan",
                                label="t-cycle-strict", out_dir=self._out(), log=SILENT)
            self.assertEqual(rep.status, "blocked")
            self.assertEqual(rep.counts["maintenance_calls"], 3)  # notify 3 实例
            self.assertEqual(rep.counts["mode_calls"], 0)
            self.assertIn("catalog", "→".join(rep.cycle) or json_safe(rep))
        finally:
            sim.stop()

    def test_cycle_degrade_live_success_and_replan(self):
        sim = SimThread("cycle")
        try:
            rep = run_from_spec(load_spec("cycle"), sim.url, "degrade", "plan",
                                label="t-cycle-degrade", out_dir=self._out(),
                                log=SILENT, wait_sec=8.0)
            self.assertEqual(rep.status, "success",
                             f"{rep.error} | {rep.blocked_reason}")
            self.assertEqual(rep.counts["maintenance_calls"], 16)
            self.assertEqual(rep.counts["mode_calls"], 2)
            mode_targets = {c.url.split("/services/")[1].split("/mode")[0]
                            for c in rep.calls if "/mode" in c.url}
            self.assertEqual(mode_targets, {"catalog"})
            self.assertGreaterEqual(rep.counts["replans"], 3,
                                    f"replans={rep.counts['replans']}")
            kinds = {e["kind"] for e in rep.health_changes}
            for k in ("instance_added", "load_spike", "instance_unhealthy",
                      "instance_healthy"):
                self.assertIn(k, kinds, f"缺少健康变化类型 {k}: {sorted(kinds)}")
            # 每条维护放行都有依据与受影响功能
            maint_decisions = [d for d in rep.decisions
                               if d.kind == "maintain_instance"]
            self.assertEqual(len(maint_decisions), 16)
            for d in maint_decisions:
                self.assertTrue(len(d.basis) >= 3, d.title)
                self.assertTrue(d.affected_features, d.title)
        finally:
            sim.stop()


def json_safe(rep):
    import json
    return json.dumps(rep.to_dict(), ensure_ascii=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)

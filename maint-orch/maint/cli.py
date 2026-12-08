"""命令行入口：

    python3 -m maint.cli serve  --scenario cycle --port 8765
    python3 -m maint.cli run    --spec specs/cycle.json --base-url http://127.0.0.1:8765 \
                                --policy degrade --selector plan --out runs/cycle-degrade
    python3 -m maint.cli puzzle
    python3 -m maint.cli demo          # 一键：puzzle 复现 + 两类对照 + 报告
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .client import HealthClient
from .orchestrator import run_from_spec
from .planner import puzzle_trace
from .simulator import run_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUNS_DIR = PROJECT_ROOT / "runs"


# ---------------------------------------------------------------------------
# puzzle 文本渲染
# ---------------------------------------------------------------------------

def render_puzzle(t: dict[str, Any]) -> list[str]:
    fx = t["fixture"]
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append("构造示例：逐个选最空闲实例（greedy-idle）的容量死锁")
    lines.append("=" * 78)
    lines.append(f"服务 {fx['service']}：{len(fx['instances'])} 个实例，单实例容量 "
                 f"{fx['capacity_units']:.0f} 工作量；闸门：再分摊峰值利用率 ≤ "
                 f"{fx['threshold_util'] * 100:.0f}%，摘除后健康数 ≥ {fx['min_ready']}")
    lines.append("初始真实负载(work) / 维护后重回基线(rejoin)：")
    for x in fx["instances"]:
        tag = "  ← 最热" if x["work"] == max(i["work"] for i in fx["instances"]) else ""
        lines.append(f"  {x['id']:<12} work={x['work']:>5.1f}  "
                     f"rejoin={x['rejoin_work']:>4.1f}{tag}")
    lines.append("")
    lines.append("【贪心轨迹】规则：每步选 work 最小的未维护实例；闸门不过即停。")
    g = t["greedy"]
    for s in g["steps"]:
        gate = s["gate"]
        cur = " ".join(f"{k.split('-')[1]}:{v:.1f}" for k, v in s["current_work"].items())
        lines.append(f"  step{s['step']} 选 {s['pick']}（work={s['pick_work']:.0f}）"
                     f" 当前负载[{cur}]")
        lines.append(f"        闸门: 剩余 {gate['remaining_count']} ≥ "
                     f"min_ready={gate['min_ready']}；预测峰值 "
                     f"{gate['max_projected_util_pct']:.1f}% / 阈值 "
                     f"{gate['threshold_pct']:.0f}% → "
                     f"{'放行' if gate['allowed'] else '拒绝 ' + '；'.join(gate['reasons'])}")
        if s.get("all_blocked"):
            lines.append("        ★ 此刻所有候选闸门均不通过（硬死锁）：")
            for cid, cg in s["all_candidate_gates"].items():
                lines.append(f"            {cid}: allowed={cg['allowed']}, "
                             f"峰值={cg['max_projected_util_pct']:.1f}% "
                             f"{cg['reasons'][0] if cg['reasons'] else ''}")
    if g["stuck"]:
        lines.append(f"  ⇒ 贪心在 step{g['stuck']['at_step']} 卡死：规定选择 "
                     f"{g['stuck']['prescribed_pick']} 被拒，剩余候选 "
                     f"{g['stuck']['remaining']} 无一可放行。")
    lines.append("")
    la = t["lookahead"]
    lines.append("【前瞻顺序】容量闸门 + DFS 回溯（热实例优先尝试，死路回退）：")
    lines.append(f"  顺序 = {la['order']}")
    for s in la["steps"]:
        lines.append(f"  step{s['step']} 放行 {s['pick']}（work={s['pick_work']:.0f}）"
                     f" → 预测峰值 {s['max_projected_util_pct']:.1f}% → "
                     f"{'可行' if s['allowed'] else '不可行'}")
    v = t["verdict"]
    lines.append("")
    lines.append(f"结论：贪心死锁复现={v['greedy_deadlocked']}；"
                 f"前瞻顺序全程完成={v['lookahead_completed']}")
    lines.append("-" * 78)
    lines.append("机理：贪心先摘最轻的实例，其负载被均摊给含两个热实例的存活池；"
                 "三次轻摘后两个热实例各自≈80+，")
    lines.append("任摘一个都会把自身负载的 1/4 压到另一个热实例上，峰值冲破 85%。"
                 "前瞻顺序先摘最热的 catalog-1，把最大的压力源先移出存活池，"
                 "后续每步都在闸门内完成。")
    lines.append("=" * 78)
    return lines


def cmd_puzzle(args: argparse.Namespace) -> int:
    trace = puzzle_trace()
    for line in render_puzzle(trace):
        print(line)
    if args.json:
        Path(args.json).write_text(json.dumps(trace, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    v = trace["verdict"]
    if not (v["greedy_deadlocked"] and v["lookahead_completed"]):
        print("❌ puzzle 断言失败：死锁或前瞻可行条件不成立")
        return 1
    print("✅ puzzle 断言通过：贪心确实硬死锁，前瞻顺序确实全程可行。")
    return 0


# ---------------------------------------------------------------------------
# serve / run
# ---------------------------------------------------------------------------

def cmd_serve(args: argparse.Namespace) -> int:
    run_server(args.scenario, args.host, args.port)
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    """直接读取健康模拟器上报的各服务真实实例数量与负载。"""
    client = HealthClient(args.base_url, timeout=args.timeout)
    snap = client.wait_ready(timeout=args.timeout)
    if args.json:
        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"健康模拟器 {args.base_url}  revision={snap.revision}  ts={time.strftime('%H:%M:%S')}")
    for name, svc in snap.services.items():
        print(f"\n● {name}  group={svc.group} mode={svc.mode}  "
              f"真实健康实例 {svc.healthy_count()}/{svc.total_count()}  "
              f"闸门阈值 ≤{svc.max_projected_util * 100:.0f}% min_ready={svc.min_ready}")
        for inst in svc.instances:
            flag = "OK  " if inst.healthy else "DOWN"
            print(f"   [{flag}] {inst.id:<14} {inst.version:<3} state={inst.state:<10} "
                  f"work={inst.work:6.1f}  load={inst.load_pct:5.1f}%  rejoin={inst.rejoin_work:5.1f}")
    if snap.events:
        print("\n最近健康事件：")
        for ev in snap.events[-8:]:
            print(f"  rev={ev.revision:<3} [{ev.kind}/{ev.source}] "
                  f"{ev.service or '-'} {ev.instance or ''} :: {ev.detail}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec)
    if not spec_path.is_absolute():
        spec_path = Path.cwd() / spec_path
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    out_dir = Path(args.out) if args.out else RUNS_DIR / args.label
    report = run_from_spec(
        spec, args.base_url, policy=args.policy, selector=args.selector,
        label=args.label, out_dir=out_dir, log=print, wait_sec=args.wait_sec)
    print(f"\n[run] label={args.label} status={report.status} "
          f"decisions={len(report.decisions)} calls={len(report.calls)} "
          f"replans={len(report.replans)} artifacts={out_dir}")
    return {"success": 0, "blocked": 2, "stuck": 3, "error": 1}.get(report.status, 1)


# ---------------------------------------------------------------------------
# demo：一键对照
# ---------------------------------------------------------------------------

def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class ServerProc:
    def __init__(self, scenario: str, port: int, log_path: Path):
        self.port = port
        self.log_fh = log_path.open("w", encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "maint.cli", "serve",
             "--scenario", scenario, "--port", str(port), "--host", "127.0.0.1"],
            cwd=str(PROJECT_ROOT), env=env, stdout=self.log_fh,
            stderr=subprocess.STDOUT, text=True)
        self.client = HealthClient(f"http://127.0.0.1:{port}")

    def wait_ready(self) -> None:
        self.client.wait_ready(timeout=20)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log_fh.close()


def _run_cli(args_list: list[str], console_log: Path) -> int:
    console_log.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    with console_log.open("w", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            [sys.executable, "-m", "maint.cli", *args_list],
            cwd=str(PROJECT_ROOT), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1)
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="")
            lf.write(line)
            lf.flush()
        return proc.wait()


def _load_report(label_dir: Path) -> dict[str, Any]:
    return json.loads((label_dir / "report.json").read_text(encoding="utf-8"))


def _check(checks: list[tuple[str, bool, str]], name: str, ok: bool, detail: str) -> None:
    checks.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} — {detail}")


def cmd_demo(args: argparse.Namespace) -> int:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (RUNS_DIR / "puzzle").mkdir(exist_ok=True)
    checks: list[tuple[str, bool, str]] = []
    t0 = time.time()

    print("#" * 80)
    print("# 维护编排工具 · 端到端对照演示（健康模拟器 + 真实 HTTP 维护端点）")
    print("#" * 80)

    # ---- Act 0: 纯数值贪心死锁构造 -------------------------------------
    print("\n########## Act 0 · 贪心死锁构造（确定性数值复现） ##########")
    trace = puzzle_trace()
    for line in render_puzzle(trace):
        print(line)
    (RUNS_DIR / "puzzle" / "puzzle_trace.json").write_text(
        json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    v = trace["verdict"]
    _check(checks, "贪心矩阵硬死锁可复现", v["greedy_deadlocked"],
           f"stuck_at_step={trace['greedy']['stuck']['at_step'] if trace['greedy']['stuck'] else None}")
    _check(checks, "前瞻顺序全程可行", v["lookahead_completed"],
           f"order={trace['lookahead']['order']}")

    # ---- Act 1: puzzle 场景上的真实 HTTP 贪心 vs 前瞻 -------------------
    print("\n########## Act 1 · 同一夹具经真实端点：greedy 执行器卡死 vs plan 执行器完成 ##########")
    p1 = _free_port()
    srv1 = ServerProc("puzzle", p1, RUNS_DIR / "puzzle-server.log")
    try:
        srv1.wait_ready()
        url1 = f"http://127.0.0.1:{p1}"
        print(f"(puzzle 模拟器已启动 {url1}，日志 runs/puzzle-server.log)")

        print("\n----- Act 1a · selector=greedy（朴素最空闲优先，strict 不降级） -----")
        rc_g = _run_cli(
            ["run", "--spec", str(PROJECT_ROOT / "specs" / "puzzle.json"),
             "--base-url", url1, "--policy", "strict", "--selector", "greedy",
             "--label", "puzzle-greedy", "--out", str(RUNS_DIR / "puzzle-greedy")],
            RUNS_DIR / "puzzle-greedy" / "console.log")
        rep_g = _load_report(RUNS_DIR / "puzzle-greedy")
        _check(checks, "greedy 经真实端点后状态=stuck",
               rep_g["status"] == "stuck" and rc_g == 3,
               f"status={rep_g['status']}, rc={rc_g}, "
               f"maintain_calls={rep_g['counts']['maintenance_calls']}, "
               f"blocked={rep_g.get('blocked_reason')}")

        srv1.client.reset()
        print("\n----- Act 1b · selector=plan（前瞻容量顺序，同一初始矩阵重置后） -----")
        rc_p = _run_cli(
            ["run", "--spec", str(PROJECT_ROOT / "specs" / "puzzle.json"),
             "--base-url", url1, "--policy", "strict", "--selector", "plan",
             "--label", "puzzle-plan", "--out", str(RUNS_DIR / "puzzle-plan")],
            RUNS_DIR / "puzzle-plan" / "console.log")
        rep_p = _load_report(RUNS_DIR / "puzzle-plan")
        _check(checks, "plan 经真实端点后状态=success 且 5 实例全部维护",
               rep_p["status"] == "success" and rc_p == 0
               and rep_p["counts"]["maintenance_calls"] == 5,
               f"status={rep_p['status']}, rc={rc_p}, "
               f"maintain_calls={rep_p['counts']['maintenance_calls']}")
    finally:
        srv1.stop()

    # ---- Act 2: 写依赖环 · strict vs degrade ---------------------------
    print("\n########## Act 2 · 写依赖环场景：禁止任何降级 vs 启用临时只读 ##########")
    p2 = _free_port()
    srv2 = ServerProc("cycle", p2, RUNS_DIR / "cycle-server.log")
    try:
        srv2.wait_ready()
        url2 = f"http://127.0.0.1:{p2}"
        print(f"(cycle 模拟器已启动 {url2}，日志 runs/cycle-server.log)")

        print("\n===== Act 2a · policy=strict（禁止任何降级） =====")
        rc_s = _run_cli(
            ["run", "--spec", str(PROJECT_ROOT / "specs" / "cycle.json"),
             "--base-url", url2, "--policy", "strict", "--selector", "plan",
             "--label", "cycle-strict", "--out", str(RUNS_DIR / "cycle-strict")],
            RUNS_DIR / "cycle-strict" / "console.log")
        rep_s = _load_report(RUNS_DIR / "cycle-strict")
        _check(checks, "strict 状态=blocked（环不可破）",
               rep_s["status"] == "blocked" and rc_s == 2,
               f"status={rep_s['status']}, rc={rc_s}")
        _check(checks, "strict 仍真实执行无环前缀 notify（3 次维护调用）",
               rep_s["counts"]["maintenance_calls"] == 3,
               f"maintain_calls={rep_s['counts']['maintenance_calls']}")
        _check(checks, "strict 未发起任何只读模式调用",
               rep_s["counts"]["mode_calls"] == 0,
               f"mode_calls={rep_s['counts']['mode_calls']}")
        _check(checks, "strict 报告给出环与降级提案",
               len(rep_s.get("cycle", [])) >= 3 and "catalog" in json.dumps(rep_s, ensure_ascii=False),
               f"cycle={rep_s.get('cycle')}")

        srv2.client.reset()
        print("\n===== Act 2b · policy=degrade（启用 catalog 临时只读破环 + 健康变化重算） =====")
        rc_d = _run_cli(
            ["run", "--spec", str(PROJECT_ROOT / "specs" / "cycle.json"),
             "--base-url", url2, "--policy", "degrade", "--selector", "plan",
             "--label", "cycle-degrade", "--out", str(RUNS_DIR / "cycle-degrade"),
             "--wait-sec", "10"],
            RUNS_DIR / "cycle-degrade" / "console.log")
        rep_d = _load_report(RUNS_DIR / "cycle-degrade")
        mode_urls = [c["url"] for c in rep_d["endpoint_calls"] if "/mode" in c["url"]]
        ro_targets = {u.split("/services/")[1].split("/mode")[0] for u in mode_urls}
        kinds = {e["kind"] for e in rep_d.get("health_changes", [])}
        _check(checks, "degrade 状态=success（全部 4 服务 16 实例维护完成）",
               rep_d["status"] == "success" and rc_d == 0
               and rep_d["counts"]["maintenance_calls"] == 16,
               f"status={rep_d['status']}, rc={rc_d}, "
               f"maintain_calls={rep_d['counts']['maintenance_calls']}, "
               f"mode_calls={rep_d['counts']['mode_calls']}")
        _check(checks, "只读只施加于 ro_breakable 组 catalog，always_writable 零模式调用",
               ro_targets == {"catalog"} and rep_d["counts"]["mode_calls"] == 2,
               f"mode targets={sorted(ro_targets)}")
        _check(checks, "健康变化触发了剩余动作重算（≥3 次）",
               rep_d["counts"]["replans"] >= 3,
               f"replans={rep_d['counts']['replans']}, health_kinds={sorted(kinds)}")
        _check(checks, "覆盖实例增减/负载突变/掉线恢复等健康变化",
               {"instance_added", "load_spike", "instance_unhealthy", "instance_healthy"} <= kinds,
               f"health_kinds={sorted(kinds)}")
    finally:
        srv2.stop()

    # ---- 汇总报告 -------------------------------------------------------
    report_md = _write_demo_report(checks, trace, rep_g, rep_p, rep_s, rep_d, time.time() - t0)
    print("\n" + "=" * 80)
    print("演示汇总（详见 runs/demo_report.md 与各 runs/<label>/report.json）")
    print("=" * 80)
    _print_comparison(rep_g, rep_p, rep_s, rep_d)
    failed = [n for n, ok, _ in checks if not ok]
    print(f"\n检查项 {len(checks)} 个，通过 {len(checks) - len(failed)} 个，失败 {len(failed)} 个。")
    if failed:
        print("❌ 失败项: " + "；".join(failed))
        return 1
    print("✅ 全部断言通过：贪心死锁已构造并复现；strict 对照阻塞于环；"
          "临时只读方案在真实端点上完成全部维护并随健康变化重算。")
    print(f"总耗时 {time.time() - t0:.1f}s；报告: {report_md}")
    return 0


def _print_comparison(rep_g: dict, rep_p: dict, rep_s: dict, rep_d: dict) -> None:
    rows = [
        ("puzzle / greedy / strict", rep_g),
        ("puzzle / plan / strict", rep_p),
        ("cycle / strict（禁降级）", rep_s),
        ("cycle / degrade（临时只读）", rep_d),
    ]
    print(f"{'运行':<34}{'状态':<9}{'维护调用':>8}{'模式调用':>8}{'重算':>6}")
    for name, r in rows:
        c = r["counts"]
        print(f"{name:<34}{r['status']:<9}{c['maintenance_calls']:>8}"
              f"{c['mode_calls']:>8}{c['replans']:>6}")


def _write_demo_report(checks, trace, rep_g, rep_p, rep_s, rep_d, elapsed) -> Path:
    path = RUNS_DIR / "demo_report.md"
    L: list[str] = []
    L.append("# 维护编排工具 · 对照演示报告\n")
    L.append(f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}；总耗时 {elapsed:.1f}s\n")
    L.append("## 1. 工具构成\n")
    L.append("- `maint/simulator.py`：健康模拟器（HTTP），上报各服务**真实实例数量/负载**，"
             "提供维护端点、模式切换端点与脚本健康事件。")
    L.append("- `maint/planner.py`：依赖环检测、策略骨架生成、容量闸门、贪心/前瞻实例排序、死锁构造。")
    L.append("- `maint/orchestrator.py`：执行循环——每次放行前重读健康、调用真实端点、"
             "健康变化后重算剩余动作，逐条记录放行依据与受影响功能。")
    L.append("- `specs/*.json`：依赖图、两组服务（`ro_breakable` / `always_writable`）、闸门与功能清单。\n")

    L.append("## 2. 贪心最空闲优先死锁（构造示例）\n")
    L.append("矩阵 `work=[30,61,20,58,21]`，`rejoin=[6,10,10,12,6]`，阈值 85%，min_ready=2。\n")
    g = trace["greedy"]
    if g["stuck"]:
        st = g["stuck"]
        L.append(f"- 贪心轨迹放行 {st['at_step']} 次后在 step{st['at_step']} 卡死："
                 f"规定选择 `{st['prescribed_pick']}` 闸门拒绝，剩余候选 {st['remaining']} "
                 f"全部 `all_blocked={st['all_blocked']}`。")
    L.append(f"- 前瞻 DFS 顺序 `{trace['lookahead']['order']}` 全程闸门可行。")
    L.append("- 机理：先摘轻实例使再分摊压力累积到两个热实例；轻摘三次后两热实例≈80%+，"
             "互溢即破 85%；热实例先行则先移除最大压力源。\n")

    L.append("## 3. 策略对照（同一写依赖环 order→inventory→catalog→order）\n")
    L.append("| 运行 | 策略/选择器 | 结果 | 维护调用 | RO 调用 | 重算次数 | 说明 |")
    L.append("|---|---|---|---:|---:|---:|---|")
    def row(name, r, note):
        c = r["counts"]
        L.append(f"| {name} | {r['policy']}/{r['selector']} | **{r['status']}** | "
                 f"{c['maintenance_calls']} | {c['mode_calls']} | {c['replans']} | {note} |")
    row("puzzle-greedy", rep_g, "最空闲优先在真实端点上硬卡死（退出码 3）")
    row("puzzle-plan", rep_p, "前瞻顺序完成 5 实例滚动")
    row("cycle-strict", rep_s, "禁止降级：先完成无环前缀 notify(3)，环无法打破→blocked")
    row("cycle-degrade", rep_d, "catalog 临时 RO 破环，16 实例全部完成，4 类健康变化触发重算")
    L.append("")

    L.append("## 4. 每次放行依据与受影响功能（cycle-degrade 决策索引）\n")
    L.append("完整逐条依据见 `runs/cycle-degrade/decision_log.jsonl` 与 `report.json`。\n")
    L.append("| # | 类型 | 对象 | 结论 | 放行依据摘要 | 受影响功能摘要 |")
    L.append("|---:|---|---|---|---|---|")
    for d in rep_d["decisions"]:
        obj = "/".join(x for x in [d.get("service"), d.get("instance")] if x) or "-"
        basis = (d["basis"][0] if d["basis"] else "").replace("|", "/")[:120]
        aff = "；".join(d["affected_features"][:2]).replace("|", "/")[:160]
        L.append(f"| {d['seq']} | {d['kind']} | {obj} | "
                 f"{'放行' if d['allowed'] else '拒绝'} | {basis} | {aff} |")
    L.append("")

    L.append("## 5. 检查项\n")
    for name, ok, detail in checks:
        L.append(f"- [{'x' if ok else ' '}] **{name}**：{detail}")
    L.append("")
    L.append("## 6. 复现方式\n")
    L.append("```bash")
    L.append("cd /workspace/maint-orch")
    L.append("./run_demo.sh            # 一键完整演示（自动起停模拟器子进程）")
    L.append("# 或分步：")
    L.append("python3 -m maint.cli puzzle")
    L.append("python3 -m maint.cli serve --scenario cycle --port 8765 &")
    L.append("python3 -m maint.cli run --spec specs/cycle.json \\")
    L.append("  --base-url http://127.0.0.1:8765 --policy degrade --selector plan")
    L.append("python3 -m unittest discover -s tests -v")
    L.append("```\n")
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="maint", description="小型维护编排工具（健康模拟器+编排+对照演示）")
    sub = p.add_subparsers(dest="command", required=True)

    ps = sub.add_parser("serve", help="启动健康模拟器 HTTP 服务")
    ps.add_argument("--scenario", choices=sorted(["puzzle", "cycle"]), default="cycle")
    ps.add_argument("--host", default="127.0.0.1")
    ps.add_argument("--port", type=int, default=8765)
    ps.set_defaults(func=cmd_serve)

    ph = sub.add_parser("health", help="读取模拟器上报的真实实例数量/负载/事件")
    ph.add_argument("--base-url", default="http://127.0.0.1:8765")
    ph.add_argument("--timeout", type=float, default=10.0)
    ph.add_argument("--json", action="store_true", help="输出完整 JSON 快照")
    ph.set_defaults(func=cmd_health)

    pr = sub.add_parser("run", help="按 spec 对模拟器执行一次编排")
    pr.add_argument("--spec", required=True)
    pr.add_argument("--base-url", default="http://127.0.0.1:8765")
    pr.add_argument("--policy", choices=["strict", "degrade"], default="degrade")
    pr.add_argument("--selector", choices=["plan", "greedy"], default="plan")
    pr.add_argument("--label", default="run")
    pr.add_argument("--out", default=None)
    pr.add_argument("--wait-sec", type=float, default=12.0)
    pr.set_defaults(func=cmd_run)

    pp = sub.add_parser("puzzle", help="复现贪心最空闲死锁构造")
    pp.add_argument("--json", default=None)
    pp.set_defaults(func=cmd_puzzle)

    pd = sub.add_parser("demo", help="一键跑完整对照演示并生成报告")
    pd.set_defaults(func=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

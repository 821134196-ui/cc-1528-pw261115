"""健康模拟器：有状态 HTTP 服务。

暴露给编排器的端点（全部为真实 HTTP 调用）：
  GET  /api/v1/health
  GET  /api/v1/sim/script
  POST /api/v1/services/<svc>/mode
  POST /api/v1/maintenance/services/<svc>/instances/<inst>/maintain
  POST /api/v1/sim/reset

模拟器内置与编排器共用的负载转移模型（见 maint.model），并按 worlds.py 的脚本
在指定维护节拍注入健康变化（实例增减、负载突增、掉线/恢复，含延迟恢复）。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .model import (
    HealthEvent,
    HealthSnapshot,
    Instance,
    ServiceHealth,
    advance_state,
    projected_loads,
)
from .planner import ALWAYS_WRITABLE, RO_BREAKABLE
from .worlds import build_world_state


class SimulatorState:
    def __init__(self, scenario: str):
        self.scenario = scenario
        world = build_world_state(scenario)
        self.spec: dict[str, Any] = world["spec"]
        self.script: list[dict[str, Any]] = world["script"]
        self.lock = threading.RLock()
        self.revision = 0
        self.seq = 0
        self.events: list[HealthEvent] = []
        self.maintenance_counts: dict[str, int] = {}
        self.fired_triggers: set[str] = set()
        self._timers: list[threading.Timer] = []
        self.services: dict[str, ServiceHealth] = self._build_services(world["instances"])
        # 初始事件，便于调用方确认场景已加载
        self._add_event("scenario_loaded", "sim", None, None,
                        f"场景 {scenario} 已加载：" +
                        "；".join(f"{n} {s.healthy_count()}/{s.total_count()} 健康实例"
                                  for n, s in self.services.items()))

    def _build_services(self, instances_world: dict[str, list[dict]]) -> dict[str, ServiceHealth]:
        specs = {s["name"]: s for s in self.spec["services"]}
        out: dict[str, ServiceHealth] = {}
        for name, insts in instances_world.items():
            sp = specs[name]
            out[name] = ServiceHealth(
                name=name,
                group=sp.get("group", ALWAYS_WRITABLE),
                mode="rw",
                min_ready=int(sp.get("min_ready", 2)),
                max_projected_util=float(self.spec.get("gate", {}).get(
                    "max_projected_util", 0.85)),
                read_fraction=float(sp.get("read_fraction", 1.0)),
                features_read=list(sp.get("features_read", [])),
                features_write=list(sp.get("features_write", [])),
                instances=[Instance(**{k: v for k, v in d.items()
                                       if k in Instance.__dataclass_fields__})
                          for d in insts],
            )
        return out

    # -- 事件与快照 -------------------------------------------------------

    def _add_event(self, kind: str, source: str, service: str | None,
                   instance: str | None, detail: str) -> HealthEvent:
        self.revision += 1
        self.seq += 1
        ev = HealthEvent(
            id=f"ev-{self.seq:04d}", seq=self.seq, revision=self.revision,
            ts=time.time(), kind=kind, source=source, service=service,
            instance=instance, detail=detail,
        )
        self.events.append(ev)
        if len(self.events) > 200:
            self.events = self.events[-200:]
        return ev

    def snapshot(self) -> HealthSnapshot:
        with self.lock:
            return HealthSnapshot(
                revision=self.revision, ts=time.time(),
                services=dict(self.services),
                events=list(self.events[-80:]),
            )

    def health_dict(self) -> dict[str, Any]:
        snap = self.snapshot()
        return snap.to_dict()

    def reset(self) -> None:
        with self.lock:
            for t in self._timers:
                t.cancel()
            fresh = SimulatorState(self.scenario)
            self.spec = fresh.spec
            self.script = fresh.script
            self.services = fresh.services
            self.revision = fresh.revision
            self.seq = fresh.seq
            self.events = fresh.events
            self.maintenance_counts = {}
            self.fired_triggers = set()
            self._timers = []

    # -- 模式切换 ---------------------------------------------------------

    def set_mode(self, service: str, mode: str, reason: str) -> tuple[int, dict[str, Any]]:
        if mode not in ("ro", "rw"):
            return 400, {"error": f"mode 只能是 ro/rw，收到 {mode!r}"}
        with self.lock:
            svc = self.services.get(service)
            if svc is None:
                return 404, {"error": f"未知服务 {service!r}"}
            if mode == "ro" and svc.group == ALWAYS_WRITABLE:
                return 409, {
                    "error": (f"服务 {service} 属于必须始终可写组（{ALWAYS_WRITABLE}），"
                              f"健康模拟器拒绝将其切换为只读；该约束在端点层强制执行。"),
                    "service": service, "group": svc.group,
                }
            if svc.mode == mode:
                return 200, {"ok": True, "service": service, "mode": mode,
                             "unchanged": True, "revision": self.revision}
            factor = svc.read_fraction if mode == "ro" else (1.0 / svc.read_fraction
                                                             if svc.read_fraction > 0 else 1.0)
            # RO：写流量被拒绝，有效工作量按读比例缩减；RW：流量恢复。
            for inst in svc.instances:
                inst.work = round(inst.work * factor, 4)
                inst.rejoin_work = round(inst.rejoin_work * factor, 4)
            svc.mode = mode
            affected = svc.features_write if mode == "ro" else []
            detail = (f"{service} 模式 {('RW→RO' if mode == 'ro' else 'RO→RW')}；"
                      f"有效负载因子 ×{factor:.3f}（read_fraction={svc.read_fraction}）。"
                      + (f"受影响写功能：{'、'.join(affected)}" if affected else "写功能恢复。"))
            ev = self._add_event("mode_changed", "mode", service, None, detail)
            return 200, {"ok": True, "service": service, "mode": mode,
                         "revision": self.revision, "event": ev.to_dict(),
                         "affected_write_features": affected,
                         "healthy_count": svc.healthy_count(),
                         "total_count": svc.total_count()}

    # -- 维护端点 ---------------------------------------------------------

    def maintain(self, service: str, instance_id: str, target_version: str,
                 reason: str = "") -> tuple[int, dict[str, Any]]:
        with self.lock:
            svc = self.services.get(service)
            if svc is None:
                return 404, {"error": f"未知服务 {service!r}"}
            inst = next((i for i in svc.instances if i.id == instance_id), None)
            if inst is None:
                return 404, {"error": f"服务 {service} 下无实例 {instance_id!r}"}
            if not inst.healthy:
                return 409, {"error": f"实例 {instance_id} 不健康，维护端点拒绝操作",
                             "service": service, "instance": instance_id}
            if inst.version == target_version:
                return 409, {"error": f"实例 {instance_id} 已在目标版本 {target_version}",
                             "service": service, "instance": instance_id}

            works = svc.works_map()
            projected = projected_loads(works, instance_id)
            for jid, new_work in projected.items():
                target_inst = next(i for i in svc.instances if i.id == jid)
                target_inst.work = round(new_work, 4)
            inst.state = "maintaining"
            inst.version = target_version
            inst.work = round(inst.rejoin_work, 4)
            inst.state = "active"

            self.maintenance_counts[service] = self.maintenance_counts.get(service, 0) + 1
            ev = self._add_event(
                "maintenance_completed", "maintenance", service, instance_id,
                f"维护端点已执行 {service}/{instance_id} → {target_version}；"
                f"摘除负载 {works[instance_id]:.1f} 已均摊给 {len(projected)} 个存活实例，"
                f"该实例以预热负载 {inst.work:.1f} 重回。"
                + (f" 编排备注：{reason}" if reason else ""),
            )
            self._fire_triggers(service, self.maintenance_counts[service])
            return 200, {"ok": True, "service": service, "instance": instance_id,
                         "version": target_version, "revision": self.revision,
                         "event": ev.to_dict(),
                         "healthy_count": svc.healthy_count(),
                         "total_count": svc.total_count()}

    # -- 脚本事件 ---------------------------------------------------------

    def _fire_triggers(self, service: str, count: int) -> None:
        for trig in self.script:
            tid = trig["id"]
            if tid in self.fired_triggers:
                continue
            t = trig.get("trigger", {})
            if t.get("type") == "after_maintain_count" and t.get("service") == service \
                    and int(t.get("count", 0)) == count:
                self.fired_triggers.add(tid)
                self._apply_mutate(trig["mutate"], source="script", trigger_id=tid)
                # 链式延迟事件（如掉线 2s 后恢复）
                for nxt in self.script:
                    nt = nxt.get("trigger", {})
                    if nt.get("type") == "delayed_after_event" and \
                            nt.get("after_event") == tid and nxt["id"] not in self.fired_triggers:
                        delay = float(nt.get("delay_sec", 1.0))
                        timer = threading.Timer(delay, self._fire_delayed, args=(nxt,))
                        timer.daemon = True
                        self._timers.append(timer)
                        timer.start()

    def _fire_delayed(self, trig: dict[str, Any]) -> None:
        with self.lock:
            if trig["id"] in self.fired_triggers:
                return
            self.fired_triggers.add(trig["id"])
            self._apply_mutate(trig["mutate"], source="script", trigger_id=trig["id"])

    def _apply_mutate(self, mut: dict[str, Any], source: str, trigger_id: str) -> None:
        op = mut.get("op")
        svc = self.services.get(mut["service"])
        if svc is None:
            return
        kind = mut.get("kind", op)
        detail = f"[{trigger_id}] {mut.get('detail', op)}"
        if op == "add_instance":
            d = dict(mut["instance"])
            if any(i.id == d["id"] for i in svc.instances):
                return
            inst = Instance(**{k: v for k, v in d.items()
                               if k in Instance.__dataclass_fields__})
            svc.instances.append(inst)
            self._add_event(kind, source, svc.name, inst.id, detail)
        elif op == "set_work":
            inst = next((i for i in svc.instances if i.id == mut["instance"]), None)
            if inst is None:
                return
            inst.work = float(mut["work"])
            self._add_event(kind, source, svc.name, inst.id, detail)
        elif op == "set_healthy":
            inst = next((i for i in svc.instances if i.id == mut["instance"]), None)
            if inst is None:
                return
            healthy = bool(mut["healthy"])
            if not healthy and inst.healthy:
                # 掉线：从服务池摘除并把当前负载均摊给其余健康实例
                works = svc.works_map()
                if inst.id in works and len(works) > 1:
                    for jid, new_work in projected_loads(works, inst.id).items():
                        j = next(i for i in svc.instances if i.id == jid)
                        j.work = round(new_work, 4)
                inst.healthy = False
                inst.state = "unhealthy"
            elif healthy and not inst.healthy:
                inst.healthy = True
                inst.state = "active"
                inst.work = float(mut.get("work", inst.work))
            self._add_event(kind, source, svc.name, inst.id, detail)

    def script_state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "scenario": self.scenario,
                "maintenance_counts": dict(self.maintenance_counts),
                "fired_triggers": sorted(self.fired_triggers),
                "script": self.script,
            }


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    server_version = "maint-sim/1.0"

    @property
    def state(self) -> SimulatorState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # 精简访问日志
        print(f"[sim {self.state.scenario}] {self.address_string()} - {fmt % args}",
              flush=True)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/v1/health":
            self._send_json(200, self.state.health_dict())
        elif path == "/api/v1/sim/script":
            self._send_json(200, self.state.script_state())
        elif path == "/api/v1/":
            self._send_json(200, {"service": "maint-health-simulator",
                                  "scenario": self.state.scenario,
                                  "endpoints": ["/api/v1/health", "/api/v1/sim/script"]})
        else:
            self._send_json(404, {"error": f"未知路径 {path}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        body = self._read_json()
        st = self.state
        try:
            if path == "/api/v1/sim/reset":
                st.reset()
                self._send_json(200, {"ok": True, "reset": st.scenario,
                                      "health": st.health_dict()})
                return
            if path.startswith("/api/v1/services/") and path.endswith("/mode"):
                parts = path.strip("/").split("/")
                # api/v1/services/<svc>/mode
                service = parts[3]
                status, payload = st.set_mode(service, body.get("mode", ""),
                                              body.get("reason", ""))
                self._send_json(status, payload)
                return
            if path.startswith("/api/v1/maintenance/services/") and path.endswith("/maintain"):
                parts = path.strip("/").split("/")
                # api/v1/maintenance/services/<svc>/instances/<inst>/maintain
                service = parts[4]
                instance = parts[6]
                status, payload = st.maintain(
                    service, instance, body.get("target_version", "v2"),
                    body.get("reason", ""))
                self._send_json(status, payload)
                return
            self._send_json(404, {"error": f"未知路径 {path}"})
        except Exception as exc:  # 模拟器自身异常不应让连接挂起
            self._send_json(500, {"error": f"模拟器内部错误: {exc}"})


class SimulatorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, host: str, port: int, scenario: str):
        self.state = SimulatorState(scenario)
        super().__init__((host, port), _Handler)


def create_server(scenario: str, host: str = "127.0.0.1", port: int = 0) -> SimulatorServer:
    return SimulatorServer(host, port, scenario)


def run_server(scenario: str, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = create_server(scenario, host, port)
    actual = server.server_address[1]
    print(f"[sim] 健康模拟器已启动 scenario={scenario} "
          f"http://{host}:{actual} （Ctrl+C 停止）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

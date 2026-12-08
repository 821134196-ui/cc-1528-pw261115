"""健康模拟器 HTTP 客户端（仅标准库 urllib）。

编排器通过它真实调用：
  GET  /api/v1/health                                  读取各服务真实实例数/负载
  POST /api/v1/services/<svc>/mode                      临时只读 / 恢复读写
  POST /api/v1/maintenance/services/<svc>/instances/<inst>/maintain  维护端点
  POST /api/v1/sim/reset                               重置场景（演示用）
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .model import HealthSnapshot


class ClientError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


class HealthClient:
    def __init__(self, base_url: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, body: dict[str, Any] | None = None
                ) -> tuple[int, dict[str, Any]]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": raw}
            raise ClientError(
                f"{method} {path} -> HTTP {exc.code}: {payload.get('error', raw[:200])}",
                status=exc.code, body=raw,
            ) from exc
        except urllib.error.URLError as exc:
            raise ClientError(f"{method} {path} 连接失败: {exc.reason}") from exc
        try:
            return status, json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ClientError(f"{method} {path} 返回非 JSON: {raw[:200]}") from exc

    # -- 高层 API ---------------------------------------------------------

    def health(self) -> HealthSnapshot:
        _, data = self.request("GET", "/api/v1/health")
        return HealthSnapshot.from_dict(data)

    def wait_ready(self, timeout: float = 15.0, interval: float = 0.25) -> HealthSnapshot:
        import time
        deadline = time.time() + timeout
        last_err: Exception | None = None
        while time.time() < deadline:
            try:
                return self.health()
            except ClientError as exc:
                last_err = exc
                time.sleep(interval)
        raise ClientError(f"模拟器在 {timeout}s 内未就绪: {last_err}")

    def set_mode(self, service: str, mode: str, reason: str) -> dict[str, Any]:
        status, data = self.request(
            "POST", f"/api/v1/services/{service}/mode",
            {"mode": mode, "reason": reason},
        )
        data["_status"] = status
        return data

    def maintain(self, service: str, instance: str, target_version: str,
                 reason: str = "") -> dict[str, Any]:
        status, data = self.request(
            "POST",
            f"/api/v1/maintenance/services/{service}/instances/{instance}/maintain",
            {"target_version": target_version, "reason": reason},
        )
        data["_status"] = status
        return data

    def reset(self) -> dict[str, Any]:
        status, data = self.request("POST", "/api/v1/sim/reset", {})
        data["_status"] = status
        return data

    def script_state(self) -> dict[str, Any]:
        _, data = self.request("GET", "/api/v1/sim/script")
        return data

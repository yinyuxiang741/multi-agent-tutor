"""模型调用层：兼容 OpenAI 的 /v1/chat/completions（默认指向本机 11435 桥接）。

- mode=auto：先试模型，连不上/超时/返回不是 JSON → 抛 LLMUnavailable，由子智能体降级到离线规则；
  一旦失败会在本次进程内记住（60 秒后再试），避免每个子任务都白等一次超时。
- mode=offline：完全不联网，只用离线规则（测试与演示）。
- mode=http：强制走模型，失败就抛错（不降级）。
- 全局配额（课程二「限制调用次数、耗时及预算」）：每次真实模型调用写 model_calls 表，
  按本地日计数；达到 MULTIAGENT_DAILY_CALL_LIMIT 抛 LLMQuotaExceeded，由 HTTP 层返回真实 429，
  **不降级、不静默吞掉**。耗时上限为 self.timeout（默认 25s），预算上限为 max_cost_units（见评估门）。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

DAILY_CALL_LIMIT = 300


class LLMUnavailable(Exception):
    """模型不可用：调用方应降级并标注 degraded。"""


class LLMQuotaExceeded(Exception):
    """日调用配额用尽：不降级、不静默吞掉，由 HTTP 层返回真实 429。"""

    error_code = "DAILY_CALL_LIMIT"

    def __init__(self, day: str, used: int, limit: int):
        self.day, self.used, self.limit = day, used, limit
        super().__init__(f"今日模型调用已达上限：{used}/{limit} 次（{day}），"
                         "请明天再试或调高 MULTIAGENT_DAILY_CALL_LIMIT")


class _MemoryLedger:
    """无 store 时的进程内兜底记账（CLI / 独立客户端）；服务端一律用 SQLite ledger。"""

    def __init__(self):
        self.rows: list[tuple[str, str]] = []

    def count_model_calls(self, day: str) -> int:
        return sum(1 for d, _ in self.rows if d == day)

    def record_model_call(self, day: str, kind: str = "chat") -> str:
        self.rows.append((day, kind))
        return f"mc_mem_{len(self.rows)}"


class LLMClient:
    def __init__(self, mode: str | None = None, url: str | None = None,
                 api_key: str | None = None, model: str | None = None,
                 timeout: float | None = None, ledger=None, daily_limit: int | None = None):
        self.mode = (mode or os.environ.get("MULTIAGENT_LLM_MODE", "auto")).lower()
        if self.mode not in {"auto", "http", "offline"}:
            raise ValueError("MULTIAGENT_LLM_MODE 只能是 auto / http / offline")
        self.url = url or os.environ.get("MULTIAGENT_LLM_URL", "http://127.0.0.1:11435/v1/chat/completions")
        self.api_key = api_key if api_key is not None else os.environ.get("MULTIAGENT_LLM_KEY", "")
        self.model = model or os.environ.get("MULTIAGENT_LLM_MODEL", "auto")
        self.timeout = float(timeout if timeout is not None else os.environ.get("MULTIAGENT_LLM_TIMEOUT", "25"))
        # ledger 只需实现 count_model_calls(day) / record_model_call(day, kind)
        self.ledger = ledger if ledger is not None else _MemoryLedger()
        self.daily_limit = max(0, int(daily_limit if daily_limit is not None
                                      else os.environ.get("MULTIAGENT_DAILY_CALL_LIMIT", DAILY_CALL_LIMIT)))
        self._down_until = 0.0
        self._last_error = ""

    def set_ledger(self, ledger) -> None:
        """由 L1 编排器注入 SQLite ledger，让配额跨请求、跨进程可查。"""
        self.ledger = ledger

    def usage(self) -> dict:
        """配额可观察：日 / 已用 / 上限 / 剩余 / 单次耗时上限，全部由代码算。"""
        day = time.strftime("%Y-%m-%d")
        used = self.ledger.count_model_calls(day)
        return {"day": day, "used": used, "limit": self.daily_limit,
                "remaining": max(0, self.daily_limit - used),
                "timeout_s": self.timeout, "ledger": type(self.ledger).__name__}

    def _consume_quota(self) -> None:
        """真实调用前检查并记账；offline 不联网也不占配额。"""
        if self.mode == "offline":
            return
        day = time.strftime("%Y-%m-%d")
        used = self.ledger.count_model_calls(day)
        if used >= self.daily_limit:
            raise LLMQuotaExceeded(day, used, self.daily_limit)
        self.ledger.record_model_call(day, "chat")

    @property
    def online(self) -> bool:
        if self.mode == "offline":
            return False
        if self.mode == "http":
            return True
        return time.time() >= self._down_until

    def _post(self, system: str, user: str) -> str:
        return self._request({
            "model": self.model,
            "stream": False,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        })

    def _request(self, payload: dict) -> str:
        self._consume_quota()  # 超限抛 LLMQuotaExceeded（429），不降级
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # 网络/超时/非 JSON
            raise LLMUnavailable(f"{type(exc).__name__}: {str(exc)[:120]}") from exc
        if isinstance(data, dict) and data.get("error"):
            raise LLMUnavailable(str(data["error"])[:160])
        try:
            content = data["choices"][0]["message"]["content"]
        except Exception as exc:
            raise LLMUnavailable("返回缺少 choices[0].message.content") from exc
        if not isinstance(content, str) or not content.strip():
            raise LLMUnavailable("模型返回为空")
        return content

    def chat_messages(self, messages: list[dict], temperature: float = 0.3) -> str:
        """多轮对话：传完整 messages（system / user / assistant），返回纯文本。

        失败抛 LLMUnavailable；auto 模式下顺带熔断 60 秒，由调用方降级到规则回答。
        """
        if self.mode == "offline":
            raise LLMUnavailable("offline 模式不调用模型")
        if self.mode == "auto" and time.time() < self._down_until:
            raise LLMUnavailable("模型最近不可用，已熔断，稍后重试")
        try:
            return self._request({"model": self.model, "stream": False,
                                  "temperature": temperature, "messages": messages})
        except LLMQuotaExceeded:
            raise  # 配额是硬闸门，不降级、不熔断
        except LLMUnavailable as exc:
            self._last_error = str(exc)
            if self.mode == "auto":
                self._down_until = time.time() + 60
            raise

    def chat_json(self, system: str, user: str):
        """调模型并解析 JSON；任何失败都抛 LLMUnavailable（auto 模式下顺带熔断）。"""
        if self.mode == "offline":
            raise LLMUnavailable("offline 模式不调用模型")
        if self.mode == "auto" and time.time() < self._down_until:
            raise LLMUnavailable("模型最近不可用，已熔断，稍后重试")
        try:
            content = self._post(system, user)
            return _extract_json(content)
        except LLMQuotaExceeded:
            raise  # 配额是硬闸门，不降级、不熔断
        except LLMUnavailable as exc:
            self._last_error = str(exc)
            if self.mode == "auto":
                self._down_until = time.time() + 60
            raise
        except Exception as exc:
            self._last_error = f"JSON 解析失败: {exc}"
            if self.mode == "auto":
                self._down_until = time.time() + 60
            raise LLMUnavailable(self._last_error) from exc

    def probe(self) -> bool:
        """0.5 秒 TCP 探活：端口没人听就算离线，避免界面谎报“模型在线”。"""
        if self.mode == "offline":
            return False
        if self.mode == "auto" and time.time() < self._down_until:
            return False
        try:
            from urllib.parse import urlparse
            import socket
            u = urlparse(self.url)
            host, port = u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            return False

    def health(self) -> dict:
        return {"mode": self.mode, "online": self.probe(), "url": self.url,
                "model": self.model, "last_error": self._last_error,
                "quota": self.usage()}


def _extract_json(text: str):
    """容忍 ```json 代码块与前后废话，取第一个完整 JSON 对象/数组。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        pass
    start = min([i for i in (t.find("{"), t.find("[")) if i >= 0], default=-1)
    if start < 0:
        raise ValueError("响应里没有 JSON")
    dec = json.JSONDecoder()
    try:
        obj, _ = dec.raw_decode(t[start:])
        return obj
    except Exception as exc:
        raise ValueError("JSON 不完整") from exc

"""模型调用层：兼容 OpenAI 的 /v1/chat/completions（默认指向本机 11435 桥接）。

- mode=auto：先试模型，连不上/超时/返回不是 JSON → 抛 LLMUnavailable，由子智能体降级到离线规则；
  一旦失败会在本次进程内记住（60 秒后再试），避免每个子任务都白等一次超时。
- mode=offline：完全不联网，只用离线规则（测试与演示）。
- mode=http：强制走模型，失败就抛错（不降级）。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request


class LLMUnavailable(Exception):
    """模型不可用：调用方应降级并标注 degraded。"""


class LLMClient:
    def __init__(self, mode: str | None = None, url: str | None = None,
                 api_key: str | None = None, model: str | None = None,
                 timeout: float | None = None):
        self.mode = (mode or os.environ.get("MULTIAGENT_LLM_MODE", "auto")).lower()
        if self.mode not in {"auto", "http", "offline"}:
            raise ValueError("MULTIAGENT_LLM_MODE 只能是 auto / http / offline")
        self.url = url or os.environ.get("MULTIAGENT_LLM_URL", "http://127.0.0.1:11435/v1/chat/completions")
        self.api_key = api_key if api_key is not None else os.environ.get("MULTIAGENT_LLM_KEY", "")
        self.model = model or os.environ.get("MULTIAGENT_LLM_MODEL", "auto")
        self.timeout = float(timeout if timeout is not None else os.environ.get("MULTIAGENT_LLM_TIMEOUT", "25"))
        self._down_until = 0.0
        self._last_error = ""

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
                "model": self.model, "last_error": self._last_error}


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

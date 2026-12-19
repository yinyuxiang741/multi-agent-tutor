"""沙箱工作进程（受限子进程）。只由 app.sandbox.Sandbox 启动，不对外暴露。

隔离分三层，全部落在代码里（不靠提示词）：
1) 进程隔离：独立子进程（python -I，忽略 PYTHON* 环境变量与用户 site），
   每次作业一个全新目录，作业结束后整目录删除；
2) 系统限额：Windows Job Object / POSIX rlimit 限制内存与 CPU（由父进程设置），
   父进程另有墙钟超时，超时直接强杀；
3) 行为限制：本文件用 sys.addaudithook 拦截——只许读写作业目录（只读范围另含
   Python 运行库与 app 代码目录）；启动子进程/执行命令、任何网络访问一律拒绝。

任何被拦截的动作都会抛 PermissionError，异常信息以 SANDBOX_* 开头，
由本进程写成 result.json 里的错误码（PATH_BLOCKED / COMMAND_BLOCKED / NETWORK_BLOCKED）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)  # 项目根：仅当代码库只读（import app.*）

# 需要拦截的审计事件
_PATH_EVENTS = {"os.listdir", "os.scandir"}
_CHDIR_EVENTS = {"os.chdir"}
_CMD_EVENTS = {
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
    "os.fork", "os.forkpty", "os.startfile",
}
_NET_EVENTS = {
    "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.sendto", "socket.sendmsg", "socket.getnameinfo",
    "urllib.Request", "http.client.connect", "webbrowser.open",
}
_DEVNULL = {"nul", "NUL", "/dev/null"}

_SECURITY_PREFIX = (
    ("SANDBOX_PATH_BLOCKED", "PATH_BLOCKED"),
    ("SANDBOX_COMMAND_BLOCKED", "COMMAND_BLOCKED"),
    ("SANDBOX_NETWORK_BLOCKED", "NETWORK_BLOCKED"),
)


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def _inside(path: str, root: str) -> bool:
    """path 是否在 root 之内（含 root 本身）。不同盘符返回 False。"""
    try:
        p, r = _norm(path), _norm(root)
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r + os.sep)


def _clip(s: str, n: int = 140) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def _python_roots() -> list[str]:
    """只读白名单：Python 运行库 / 虚拟环境 site-packages（不含任意用户目录）。"""
    roots: set[str] = set()
    for d in (sys.prefix, sys.base_prefix, os.path.dirname(os.__file__)):
        if d and os.path.isdir(d):
            roots.add(_norm(d))
    for p in sys.path:
        if p and os.path.isdir(p):
            rp = _norm(p)
            if any(rp.startswith(_norm(pre) ) for pre in (sys.prefix, sys.base_prefix) if pre):
                roots.add(rp)
    return sorted(roots)


def install_hook(job_dir: str, app_dir: str = HERE) -> dict:
    """安装审计钩子：返回允许只读的目录清单（供测试/日志核对）。"""
    job_root = _norm(job_dir)
    app_root = _norm(app_dir)
    py_roots = _python_roots()
    state = {"on": False}

    def _allow_read(p: str) -> bool:
        if _inside(p, job_root):
            return True
        if _inside(p, app_root):
            return True
        return any(_inside(p, r) for r in py_roots)

    def _allow_list(p: str) -> bool:
        # 列目录另允许「项目根」一层：import app.* 时 Python 的查找器要列项目根才能找到 app 包；
        # 但读文件（open）仍只允许作业目录 / app 代码目录 / Python 运行库。
        return _allow_read(p) or _norm(p) == _norm(ROOT)

    def hook(event, args):
        if state["on"]:  # 钩子内部自己调 os.path.realpath 等，防递归
            return
        state["on"] = True
        try:
            if event == "open":
                path = args[0] if args else None
                if path is None or isinstance(path, int):
                    return
                p = os.fsdecode(path) if isinstance(path, bytes) else str(path)
                if p.lower() in _DEVNULL:
                    return
                mode = args[1] if len(args) > 1 else None
                flags = args[2] if len(args) > 2 else 0
                if isinstance(mode, str):
                    writing = any(c in mode for c in "wax+")
                else:
                    writing = bool(isinstance(flags, int) and flags & (
                        os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
                if writing:
                    if not _inside(p, job_root):
                        raise PermissionError(
                            f"SANDBOX_PATH_BLOCKED: 拒绝写入作业目录之外的路径（{_clip(p)}）")
                elif not _allow_read(p):
                    raise PermissionError(
                        f"SANDBOX_PATH_BLOCKED: 拒绝读取作业目录与代码库之外的路径（{_clip(p)}）")
                return
            if event in _PATH_EVENTS:
                p = args[0] if args else None
                if isinstance(p, (str, bytes)):
                    sp = os.fsdecode(p) if isinstance(p, bytes) else p
                    if not _allow_list(sp):
                        raise PermissionError(
                            f"SANDBOX_PATH_BLOCKED: 拒绝列出作业目录之外的位置（{_clip(sp)}）")
                return
            if event in _CHDIR_EVENTS:
                p = args[0] if args else None
                if isinstance(p, (str, bytes)):
                    sp = os.fsdecode(p) if isinstance(p, bytes) else p
                    if not _inside(sp, job_root):
                        raise PermissionError(
                            f"SANDBOX_PATH_BLOCKED: 拒绝切换出作业目录（{_clip(sp)}）")
                return
            if event in _CMD_EVENTS:
                raise PermissionError(
                    f"SANDBOX_COMMAND_BLOCKED: 沙箱禁止启动子进程或执行命令（{event}）")
            if event in _NET_EVENTS:
                raise PermissionError(f"SANDBOX_NETWORK_BLOCKED: 沙箱禁止网络访问（{event}）")
        finally:
            state["on"] = False

    sys.addaudithook(hook)
    return {"job_dir": job_root, "app_dir": app_root, "python_roots": py_roots}


def _safe_join(root: str, rel: str) -> str:
    """工具代理的路径闸门：只接受作业目录内的相对路径，拒绝 .. 与绝对路径。"""
    if not isinstance(rel, str) or not rel.strip():
        raise PermissionError("SANDBOX_PATH_BLOCKED: 路径为空")
    # 跨平台一致性：POSIX 上反斜杠不是分隔符、盘符也不是绝对路径，
    # 但 Windows 风格的穿越写法（..\x、C:\x）换台机器同样必须被拒绝。
    # 作业目录内的文件名由 _safe_filename 生成，本来就不含反斜杠/盘符。
    if "\\" in rel or re.match(r"^[A-Za-z]:", rel):
        raise PermissionError(
            f"SANDBOX_PATH_BLOCKED: 工具代理拒绝 Windows 风格的越界或盘符路径（{_clip(rel)}）")
    if os.path.isabs(rel) or rel.startswith(("/", "\\")) or os.path.splitdrive(rel)[0]:
        raise PermissionError(f"SANDBOX_PATH_BLOCKED: 工具代理拒绝绝对路径或带盘符路径（{_clip(rel)}）")
    joined = os.path.realpath(os.path.join(root, rel))
    if not _inside(joined, root):
        raise PermissionError(f"SANDBOX_PATH_BLOCKED: 工具代理拒绝越出作业目录的路径（{_clip(rel)}）")
    return joined


def _run_probe(spec: dict, job_dir: str) -> dict:
    """隔离探针：只给测试/审计用来验证「哪类动作会被拦住」。"""
    p = str(spec.get("probe") or "")
    arg = spec.get("arg") or {}
    root = os.path.realpath(job_dir)

    if p == "proxy_read":
        path = _safe_join(root, str(arg.get("path") or ""))
        with open(path, "rb") as f:
            data = f.read(64)
        return {"read_bytes": len(data)}

    if p == "open":
        target = str(arg.get("path") or "")
        if not os.path.isabs(target):
            target = _safe_join(root, target)
        with open(target, "rb") as f:
            data = f.read(64)
        return {"read_bytes": len(data), "head": data[:24].decode("utf-8", "replace")}

    if p == "listdir":
        target = str(arg.get("path") or ".")
        if not os.path.isabs(target):
            target = _safe_join(root, target)
        return {"entries": sorted(os.listdir(target))[:8]}

    if p == "write_outside":
        target = str(arg.get("path") or "")
        with open(target, "w", encoding="utf-8") as f:
            f.write("x")
        return {"wrote": True}

    if p == "cmd_system":
        rc = os.system(str(arg.get("command") or "echo sandbox"))
        return {"rc": rc}

    if p == "cmd_subprocess":
        import subprocess
        r = subprocess.run([sys.executable, "-c", "print('hi')"], capture_output=True, text=True, timeout=5)
        return {"rc": r.returncode, "out": r.stdout[:60]}

    if p == "net_connect":
        import socket
        host = str(arg.get("host") or "1.1.1.1")
        port = int(arg.get("port") or 80)
        with socket.create_connection((host, port), timeout=1):
            return {"connected": True}

    if p == "net_dns":
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.connect((str(arg.get("host") or "1.1.1.1"), int(arg.get("port") or 80)))
        finally:
            sock.close()
        return {"connected": True}

    if p == "net_urllib":
        import urllib.request
        with urllib.request.urlopen(str(arg.get("url") or "http://example.com/"), timeout=2) as r:
            return {"status": getattr(r, "status", None)}

    if p == "sleep":
        time.sleep(float(arg.get("seconds") or 30))
        return {"slept": True}

    if p == "cpu":
        # 忙循环只耗 CPU 时间、不耗墙钟：用来验证父进程设的 CPU 限额
        # （POSIX RLIMIT_CPU / Windows Job Object 的作业 CPU 时间上限）确实生效。
        deadline = time.process_time() + float(arg.get("seconds") or 30)
        spins = 0
        while time.process_time() < deadline:
            spins += 1
        return {"spins": spins}

    if p == "memory":
        chunk = int(arg.get("chunk_mb") or 16) * 1024 * 1024
        chunks: list = []
        for _ in range(256):
            chunks.append(bytearray(chunk))
        return {"allocated_mb": len(chunks) * chunk // 1024 // 1024}

    if p == "env":
        want = [str(k) for k in (arg.get("keys") or [])]
        upper = {k.upper() for k in os.environ}
        return {"present": [k for k in want if k.upper() in upper],
                "keys": sorted(os.environ)[:48]}

    raise RuntimeError(f"未知探针：{p!r}")


def _write_result(path: str, payload: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, default=str)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 2
    job_dir = os.path.realpath(argv[1])
    if not os.path.isdir(job_dir):
        return 2
    result_path = os.path.join(job_dir, "result.json")
    spec_path = os.path.join(job_dir, "spec.json")
    with open(spec_path, "r", encoding="utf-8") as f:
        spec = json.load(f)

    # Linux 的 mimetypes 初始化会读 /etc/mime.types（Windows 读注册表）。
    # 在审计钩子安装前先完成初始化，解析 xlsx/docx 时走缓存，不必为此放宽只读白名单。
    try:
        import mimetypes
        mimetypes.init()
    except Exception:
        pass

    install_hook(job_dir)

    payload: dict = {"ok": False, "code": "WORKER_ERROR", "message": "未知错误", "status": 500}
    exit_code = 4
    try:
        kind = spec.get("kind")
        if kind == "parse":
            sys.path.insert(0, ROOT)
            from app import docparse
            input_path = _safe_join(job_dir, str(spec.get("input") or ""))
            with open(input_path, "rb") as f:
                data = f.read()
            parsed = docparse.parse_file(spec.get("filename") or "未命名", data,
                                         allow_ocr=bool(spec.get("allow_ocr", True)))
            payload = {"ok": True, "result": parsed}
            exit_code = 0
        elif kind == "probe":
            payload = {"ok": True, "result": _run_probe(spec, job_dir)}
            exit_code = 0
        else:
            payload = {"ok": False, "code": "BAD_JOB", "message": f"未知作业类型：{kind!r}", "status": 400}
    except PermissionError as exc:
        msg = str(exc)
        code, status = "PERMISSION_BLOCKED", 403
        for prefix, mapped in _SECURITY_PREFIX:
            if msg.startswith(prefix):
                code, status = mapped, 403
                break
        payload = {"ok": False, "code": code, "message": msg[:300], "status": status}
        exit_code = 3
    except MemoryError:
        payload = {"ok": False, "code": "RESOURCE_EXCEEDED",
                   "message": "内存超过沙箱上限，分配失败", "status": 507}
        exit_code = 5
    except BaseException as exc:  # 包含 AgentError：契约层错误原样带回父进程
        code = getattr(exc, "code", None)
        message = getattr(exc, "message", None)
        status = getattr(exc, "status", None)
        if isinstance(code, str) and isinstance(message, str):
            payload = {"ok": False, "code": code, "message": message[:300],
                       "status": int(status or 400), "contract": True}
        else:
            payload = {"ok": False, "code": "WORKER_ERROR",
                       "message": f"{type(exc).__name__}: {str(exc)[:240]}", "status": 500}
        exit_code = 4

    try:
        _write_result(result_path, payload)
    except Exception:
        pass
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv))

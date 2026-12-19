"""受限进程沙箱：上传文件的解析（PDF/Word/PPTX/Excel/图片 OCR/文本）不再在服务主进程里做，
而是丢进一个受限子进程（app/sandbox_worker.py）里跑完再把结果带回来。

隔离手段（每条都有代码/测试，不靠提示词）：
- 受限进程：子进程以 `python -I` 启动，工作目录是每次新建的作业目录（data/sandbox/jobs/<id>），
  作业结束无论成败整目录删除（清理重建：Sandbox.reset() 可清空整个沙箱根）；
- 资源限额：Windows 用 Job Object（进程内存上限 + 作业 CPU 时间上限 + 句柄关闭即杀整棵进程树），
  POSIX 用 rlimit（RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE / RLIMIT_CORE）；
  另加墙钟超时，到点强杀并标记 killed；
- 行为限制（子进程内 sys.addaudithook）：读写只许作业目录；只读另含 Python 运行库与 app 代码目录；
  启动子进程/执行命令、网络访问一律拒绝（越界文件访问、禁止命令、网络操作均落成 blocked）；
- 凭据保护：子进程环境变量走白名单，不继承任何 API Key / Token / 密码类变量；
- 留痕：每次作业写一条 sandbox_jobs 记录（编号、类型、状态、错误码、耗时、退出码、限额），
  与 runs 的运行账本对得上。

对外入口：
  SANDBOX.parse(filename, data, store=None)  → 解析结果（失败按类型抛 AgentError）
  SANDBOX.run(kind="parse"|"probe", ...)     → 完整作业记录（测试/审计用）
  sandbox.status(store)                      → 限额、隔离项、统计、最近作业
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import docparse
from .contracts import AgentError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WORKER = HERE / "sandbox_worker.py"
DEFAULT_ROOT = ROOT / "data" / "sandbox"
IS_WIN = os.name == "nt"

# 安全拦截码：命中即视为「被隔离层阻断」（不是普通报错）
SECURITY_CODES = ("PATH_BLOCKED", "COMMAND_BLOCKED", "NETWORK_BLOCKED", "PERMISSION_BLOCKED")
# 子进程可继承的环境变量白名单（不含任何凭据；TEMP/HOME 改指作业目录）
ENV_KEEP = ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "OS")

_SAFE_NAME = re.compile(r"[^\w.\-\u4e00-\u9fff]+")


def _default_limits() -> dict:
    return {
        "timeout_s": float(os.environ.get("MULTIAGENT_SANDBOX_TIMEOUT", "120")),
        "cpu_s": float(os.environ.get("MULTIAGENT_SANDBOX_CPU", "60")),
        "memory_mb": int(os.environ.get("MULTIAGENT_SANDBOX_MEM_MB", "1536")),
        "max_file_mb": docparse.MAX_BYTES // (1024 * 1024),
    }


# ---------------------------------------------------------------- Windows Job Object
if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]

    _JOB_LIMIT_JOB_TIME = 0x00000004
    # 注意：不设 JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1——venv 的 python.exe 是个转接器，
    # 会再拉起真实解释器（两个进程），限 1 会让子进程直接起不来（退出码 101）。
    # 子进程本来就不许再开进程（审计钩子拦 subprocess/os.system），进程树由 Job 句柄兜底。
    _JOB_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JobObjectExtendedLimitInformation = 9

    def _win_make_job(memory_mb: int, cpu_s: float) -> int | None:
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_LIMIT_KILL_ON_JOB_CLOSE | _JOB_LIMIT_PROCESS_MEMORY | _JOB_LIMIT_JOB_TIME)
        info.BasicLimitInformation.PerJobUserTimeLimit = max(1, int(cpu_s * 10_000_000))
        info.ProcessMemoryLimit = int(memory_mb) * 1024 * 1024
        ok = _k32.SetInformationJobObject(job, _JobObjectExtendedLimitInformation,
                                          ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            _k32.CloseHandle(job)
            return None
        return int(job)

    def _win_assign(job: int, proc: subprocess.Popen) -> bool:
        try:
            return bool(_k32.AssignProcessToJobObject(job, int(proc._handle)))
        except Exception:
            return False

    def _win_terminate(job: int) -> None:
        try:
            _k32.TerminateJobObject(job, 1)
        except Exception:
            pass

    def _win_close(job: int) -> None:
        try:
            _k32.CloseHandle(job)
        except Exception:
            pass


def _posix_preexec(memory_mb: int, cpu_s: float):
    """POSIX：新进程组 + rlimit（内存 / CPU / 文件大小 / core）。"""
    def _fn():  # pragma: no cover - 只在 Linux/macOS 跑
        import resource
        os.setsid()
        mem = int(memory_mb) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        cpu = int(max(1, cpu_s))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        fsize = 32 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
    return _fn


def _child_env(job_dir: Path) -> dict:
    """子进程环境白名单：不带任何凭据；临时目录与 HOME 都指向作业目录。"""
    tmp = job_dir / "tmp"
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update({
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "HOME": str(job_dir), "USERPROFILE": str(job_dir),
        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "MULTIAGENT_SANDBOX_JOB": job_dir.name,
        "OMP_NUM_THREADS": os.environ.get("MULTIAGENT_SANDBOX_OMP", "2"),
    })
    return env


def _tail(data: bytes | None, limit: int = 400) -> str:
    if not data:
        return ""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    return text[-limit:]


def _safe_filename(name: str) -> str:
    base = Path(name or "未命名").name
    base = _SAFE_NAME.sub("_", base).strip("._") or "upload.bin"
    stem, dot, ext = base.rpartition(".")
    if len(base) > 80:
        base = (stem[:60] + "." + ext) if dot else base[:80]
    return base


class Sandbox:
    def __init__(self, root: str | Path | None = None, **limits):
        self.root = Path(root or os.environ.get("MULTIAGENT_SANDBOX_DIR") or DEFAULT_ROOT).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.limits = _default_limits()
        self.limits.update({k: v for k, v in limits.items() if v is not None})
        self.jobs_dir = self.root / "jobs"
        try:  # 启动时顺手清掉一小时前崩溃残留的作业目录
            self.cleanup_orphans(max_age_s=3600)
        except Exception:
            pass

    # ---------- 生命周期 ----------
    def reset(self) -> dict:
        """清理重建：删掉整个沙箱根目录再建空目录（只动沙箱自己的目录）。"""
        existed = self.root.exists()
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        return {"root": str(self.root), "rebuilt": True, "existed": existed}

    def cleanup_orphans(self, max_age_s: float = 0.0) -> int:
        """清理残留作业目录（上次崩溃留下的）；默认只清早于 max_age_s 秒的。"""
        removed = 0
        if not self.jobs_dir.is_dir():
            return 0
        now = time.time()
        for d in self.jobs_dir.iterdir():
            try:
                age = now - d.stat().st_mtime
                if d.is_dir() and age >= max_age_s:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed

    # ---------- 执行一个作业 ----------
    def run(self, kind: str = "parse", *, filename: str = "", data: bytes = b"",
            probe: str | None = None, arg: dict | None = None,
            timeout_s: float | None = None, memory_mb: int | None = None,
            cpu_s: float | None = None, allow_ocr: bool = True,
            store=None) -> dict:
        lim = {
            "timeout_s": float(timeout_s if timeout_s is not None else self.limits["timeout_s"]),
            "cpu_s": float(cpu_s if cpu_s is not None else self.limits["cpu_s"]),
            "memory_mb": int(memory_mb if memory_mb is not None else self.limits["memory_mb"]),
        }
        created = time.time()
        job_id = "sbx_" + uuid.uuid4().hex[:10]
        job_dir = self.jobs_dir / job_id
        (job_dir / "inbox").mkdir(parents=True, exist_ok=True)
        (job_dir / "tmp").mkdir(parents=True, exist_ok=True)

        base = {
            "id": job_id, "kind": kind, "filename": "", "size_bytes": 0,
            "created_at": created, "limits": lim, "probe": probe or None,
            "pid": None, "exit_code": None, "killed": False, "duration_ms": 0.0,
            "result": None, "stdout": "", "stderr": "", "cleaned": False,
            "http_status": None, "platform": "windows-job-object" if IS_WIN else "posix-rlimit",
        }

        # 入库前的上限检查：超大文件不进沙箱（不进 IO、不占内存）
        if kind == "parse" and len(data) > docparse.MAX_BYTES:
            shutil.rmtree(job_dir, ignore_errors=True)
            job = {**base, "status": "error", "code": "FILE_TOO_LARGE", "http_status": 413,
                   "message": f"文件太大（{len(data) / 1024 / 1024:.1f}MB），单文件上限 {docparse.MAX_BYTES // 1024 // 1024}MB",
                   "cleaned": not job_dir.exists()}
            return self._record(job, store)

        try:
            spec: dict = {"kind": kind, "filename": Path(filename or "未命名").name,
                          "allow_ocr": bool(allow_ocr)}
            if kind == "parse":
                safe = _safe_filename(filename)
                input_rel = "inbox/" + safe
                (job_dir / input_rel).write_bytes(data)
                spec["input"] = input_rel
                spec["filename"] = Path(filename or "未命名").name
                base["filename"] = spec["filename"]
                base["size_bytes"] = len(data)
            elif kind == "probe":
                spec["probe"] = probe
                spec["arg"] = arg or {}
            (job_dir / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

            env = _child_env(job_dir)
            cmd = [sys.executable, "-I", str(WORKER), str(job_dir)]
            kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                        "cwd": str(job_dir), "env": env}
            if IS_WIN:
                kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            else:  # pragma: no cover - CI 跑 Linux
                kw["preexec_fn"] = _posix_preexec(lim["memory_mb"], lim["cpu_s"])

            t0 = time.perf_counter()
            proc = subprocess.Popen(cmd, **kw)
            job = None
            if IS_WIN:
                job = _win_make_job(lim["memory_mb"], lim["cpu_s"])
                if job:
                    _win_assign(job, proc)
            base["pid"] = proc.pid

            timed_out = False
            try:
                out, err = proc.communicate(timeout=lim["timeout_s"])
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill(proc, job)
                try:
                    out, err = proc.communicate(timeout=10)
                except Exception:
                    out, err = b"", b""
            finally:
                if IS_WIN and job:
                    _win_close(job)
            base["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            base["exit_code"] = proc.returncode
            base["stdout"] = _tail(out)
            base["stderr"] = _tail(err)
            base["killed"] = bool(timed_out)

            payload = None
            res_path = job_dir / "result.json"
            if res_path.is_file():
                try:
                    payload = json.loads(res_path.read_text(encoding="utf-8"))
                except Exception:
                    payload = None

            if timed_out:
                base.update(status="timeout", code="SANDBOX_TIMEOUT",
                            message=f"超过墙钟上限 {lim['timeout_s']:g} 秒，作业已在沙箱里被强制终止")
            elif isinstance(payload, dict) and payload.get("ok"):
                base.update(status="ok", code=None, message="", result=payload.get("result"))
            elif isinstance(payload, dict):
                code = str(payload.get("code") or "WORKER_ERROR")
                msg = str(payload.get("message") or "")
                if code in SECURITY_CODES:
                    status = "blocked"
                elif code == "RESOURCE_EXCEEDED":
                    status = "resource"
                else:
                    status = "error"
                base.update(status=status, code=code, message=msg[:300],
                            http_status=payload.get("status"))
            else:
                # 没有结果文件：被系统限额终止或进程崩溃
                rc = proc.returncode
                base.update(status="killed", code="SANDBOX_KILLED",
                            message=f"作业没有写出结果就退出了（退出码 {rc}）——可能触发了内存/CPU 限额或进程崩溃")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            base["cleaned"] = not job_dir.exists()

        return self._record(base, store)

    @staticmethod
    def _kill(proc: subprocess.Popen, job) -> None:
        if IS_WIN:
            if job:
                _win_terminate(job)
            try:
                proc.kill()
            except Exception:
                pass
        else:  # pragma: no cover
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    @staticmethod
    def _record(job: dict, store) -> dict:
        """写一条 sandbox_jobs 记录（仅本地 SQLite；写库失败不影响作业结果）。"""
        if store is not None:
            try:
                store.add_sandbox_job({
                    "id": job["id"], "kind": job["kind"], "status": job["status"],
                    "code": job.get("code"), "message": job.get("message") or "",
                    "filename": job.get("filename") or "", "size_bytes": int(job.get("size_bytes") or 0),
                    "duration_ms": float(job.get("duration_ms") or 0),
                    "exit_code": job.get("exit_code"), "killed": 1 if job.get("killed") else 0,
                    "pid": job.get("pid"), "limits": job.get("limits") or {},
                    "detail": {"probe": job.get("probe"), "platform": job.get("platform"),
                               "stdout": job.get("stdout") or "", "stderr": job.get("stderr") or ""},
                })
            except Exception:
                pass
        return job

    # ---------- 解析入口：给 loader 子智能体用 ----------
    def parse(self, filename: str, data: bytes, *, store=None, allow_ocr: bool = True) -> dict:
        job = self.run("parse", filename=filename, data=data, allow_ocr=allow_ocr, store=store)
        if job["status"] == "ok":
            return job["result"], job
        code = job.get("code") or "SANDBOX_FAILED"
        msg = job.get("message") or "沙箱解析失败"
        if job["status"] == "blocked":
            raise AgentError(code, f"安全隔离层拦截：{msg}", 403)
        if job["status"] == "timeout":
            raise AgentError("SANDBOX_TIMEOUT",
                             f"文件解析超时（墙钟上限 {job['limits']['timeout_s']:g} 秒），作业已在沙箱里被终止。请拆分文件或调大 MULTIAGENT_SANDBOX_TIMEOUT。", 504)
        if job["status"] == "resource":
            raise AgentError("SANDBOX_RESOURCE_EXCEEDED",
                             f"文件解析超过沙箱资源上限（内存 {job['limits']['memory_mb']}MB / CPU {job['limits']['cpu_s']:g} 秒），作业已被终止。请换小一点的文件。", 500)
        if job["status"] == "killed":
            raise AgentError("SANDBOX_KILLED", msg, 500)
        status = int(job.get("http_status") or 400)
        raise AgentError(code, msg, status)


SANDBOX = Sandbox()


def status(store=None) -> dict:
    """沙箱当前状态：根目录、限额、隔离手段、统计与最近作业。"""
    out = {
        "root": str(SANDBOX.root),
        "platform": "windows-job-object" if IS_WIN else "posix-rlimit",
        "limits": SANDBOX.limits,
        "isolation": [
            "受限子进程（python -I，独立作业目录，用完即删）",
            "系统限额（Windows Job Object / POSIX rlimit：进程内存上限、作业 CPU 时间上限）",
            "墙钟超时强杀（到点终止并标记 killed）",
            "行为审计钩子（越界文件读写 / 启动命令 / 网络访问一律拒绝）",
            "凭据隔离（子进程环境变量白名单，不继承任何 Key/Token）",
            "清理重建（Sandbox.reset() 清空沙箱根目录）",
        ],
        "orphan_dirs": sum(1 for _ in SANDBOX.jobs_dir.iterdir()) if SANDBOX.jobs_dir.is_dir() else 0,
    }
    if store is not None:
        stats = store.sandbox_stats()
        out.update(stats)
        out["recent"] = store.list_sandbox_jobs(8)
    return out

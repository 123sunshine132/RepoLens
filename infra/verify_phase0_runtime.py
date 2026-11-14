"""Phase 0 Docker Compose 真实运行联调与权限隔离验收脚本。

直接运行（无需任何命令行参数）：
    python3 infra/verify_phase0_runtime.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

# ==================== 顶部固定运行配置区 ====================
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
COMPOSE_FILE = PROJECT_ROOT / "infra" / "docker-compose.yml"
DEFAULT_BACKEND_HOST_PORT = "8000"
DEFAULT_FRONTEND_HOST_PORT = "3000"
READY_TIMEOUT_SECONDS = 90
POLL_INTERVAL_SECONDS = 2
CELERY_TASK_TIMEOUT_SECONDS = 20
SMOKE_PROBE_PATH = "/data/repos/.phase0_smoke_probe.txt"
SMOKE_PROBE_CONTENT = "repolens-phase0-rw-ro-verified"
# ============================================================


def load_dotenv_dict(env_path: Path) -> dict[str, str]:
    """轻量读取根目录 .env 键值（若存在），不依赖第三方包。"""
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip("'\"")
    return values


def build_service_urls() -> tuple[str, str]:
    """根据 .env 或默认配置构建宿主机探针 URL。"""
    env_map = load_dotenv_dict(ENV_FILE)
    backend_port = env_map.get("BACKEND_HOST_PORT", DEFAULT_BACKEND_HOST_PORT) or (
        DEFAULT_BACKEND_HOST_PORT
    )
    frontend_port = env_map.get("FRONTEND_HOST_PORT", DEFAULT_FRONTEND_HOST_PORT) or (
        DEFAULT_FRONTEND_HOST_PORT
    )
    return (
        f"http://127.0.0.1:{backend_port}/api/v1/health",
        f"http://127.0.0.1:{frontend_port}",
    )


def run_compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """执行 docker compose 子命令（存在根目录 .env 时自动附加 --env-file）。"""
    cmd = ["docker", "compose"]
    if ENV_FILE.exists():
        cmd.extend(["--env-file", str(ENV_FILE)])
    cmd.extend(["-f", str(COMPOSE_FILE), *args])
    return subprocess.run(
        cmd,
        cwd=PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=check,
    )


def check_docker_daemon_access() -> None:
    """检查当前用户是否拥有 Docker daemon 访问权限。"""
    proc = subprocess.run(
        ["docker", "info"],
        cwd=PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        print("ERROR: 无法连接 Docker daemon，无法执行真实容器联调验收。", file=sys.stderr)
        print(f"详细错误：{stderr}", file=sys.stderr)
        print(
            "修复指引：执行 `dockerd-rootless-setuptool.sh install` 启用 Rootless Docker，"
            "或由管理员加入 docker 组后重试。",
            file=sys.stderr,
        )
        sys.exit(1)


def wait_for_health_ok(health_url: str) -> dict[str, object]:
    """轮询等待 Backend /api/v1/health 四大真实依赖全部变为 ok。"""
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    last_error = "尚未收到响应"
    while time.monotonic() < deadline:
        try:
            with urlopen(health_url, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if resp.status == 200 and body.get("status") == "ok":
                    return body
                last_error = f"HTTP {resp.status}: {body}"
        except URLError as exc:
            last_error = str(exc)
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(POLL_INTERVAL_SECONDS)

    raise RuntimeError(f"等待 {health_url} 就绪超时：{last_error}")


def wait_for_frontend_ok(frontend_url: str) -> None:
    """轮询等待 Frontend 首页返回 HTTP 200。"""
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    last_error = "尚未收到响应"
    while time.monotonic() < deadline:
        try:
            with urlopen(frontend_url, timeout=5) as resp:
                if resp.status == 200:
                    return
                last_error = f"HTTP {resp.status}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(POLL_INTERVAL_SECONDS)

    raise RuntimeError(f"等待 {frontend_url} 就绪超时：{last_error}")


def verify_celery_roundtrip() -> None:
    """验证任务真实经由 Redis Broker 入队、Worker 消费执行并写回 Result Backend。"""
    code = (
        "from worker.tasks import ping; "
        "async_res = ping.delay(); "
        f"val = async_res.get(timeout={CELERY_TASK_TIMEOUT_SECONDS}); "
        "assert val == 'pong', f'unexpected result: {val}'; "
        "print(f'celery_task_id={async_res.id} result={val}')"
    )
    proc = run_compose("exec", "-T", "backend", "python", "-c", code)
    print(f"[PASS] Celery Redis 队列往返验证通过：{proc.stdout.strip()}")


def cleanup_smoke_probe() -> None:
    """清理共享卷中的 Smoke 探针文件（无论测试成功或异常均执行）。"""
    cleanup_code = (
        "from pathlib import Path; "
        f"p = Path({SMOKE_PROBE_PATH!r}); "
        "existed = p.exists(); "
        "p.unlink(missing_ok=True); "
        "print('CLEANED' if existed else 'MISSING')"
    )
    proc = run_compose("exec", "-T", "worker", "python", "-c", cleanup_code, check=False)
    marker = proc.stdout.strip()
    if marker == "CLEANED":
        print(f"Smoke 临时文件已清理：{SMOKE_PROBE_PATH}")
    elif marker == "MISSING":
        print(f"未发现 Smoke 临时文件，无需清理：{SMOKE_PROBE_PATH}")
    else:
        print(
            f"Smoke 临时文件清理命令返回异常（code={proc.returncode}）：{proc.stderr.strip()}",
            file=sys.stderr,
        )


def verify_snapshot_volume_permissions() -> None:
    """验证 repo_snapshots 共享卷满足 worker 可读写 (:rw)、backend 严格只读 (:ro)。"""
    try:
        write_code = (
            "from pathlib import Path; "
            f"Path({SMOKE_PROBE_PATH!r}).write_text({SMOKE_PROBE_CONTENT!r}, encoding='utf-8')"
        )
        run_compose("exec", "-T", "worker", "python", "-c", write_code)

        read_and_ro_code = (
            "import errno; "
            "from pathlib import Path; "
            f"p = Path({SMOKE_PROBE_PATH!r}); "
            "content = p.read_text(encoding='utf-8'); "
            f"assert content == {SMOKE_PROBE_CONTENT!r}, f'mismatch: {{content}}'; "
            "ro_blocked = False\n"
            "try:\n"
            "    p.write_text('tamper', encoding='utf-8')\n"
            "except OSError as exc:\n"
            "    ro_blocked = exc.errno in (errno.EROFS, errno.EACCES)\n"
            "assert ro_blocked, 'backend unexpectedly succeeded in writing to :ro volume!'\n"
            "print('worker_write_ok=True backend_read_ok=True backend_write_blocked=True')"
        )
        proc = run_compose("exec", "-T", "backend", "python", "-c", read_and_ro_code)
        print(f"[PASS] 共享快照卷权限隔离验证通过：{proc.stdout.strip()}")
    finally:
        cleanup_smoke_probe()


def main() -> None:
    health_url, frontend_url = build_service_urls()
    print("1/4 检查 Docker daemon 访问权限...")
    check_docker_daemon_access()

    print("2/4 启动 Docker Compose 全栈服务并等待健康就绪...")
    up_proc = run_compose("up", "-d", "--build", check=False)
    if up_proc.returncode != 0:
        print(up_proc.stdout)
        print(up_proc.stderr, file=sys.stderr)
        sys.exit(up_proc.returncode)

    health_payload = wait_for_health_ok(health_url)
    components = health_payload.get("components", {})
    assert isinstance(components, dict)
    for required in ("postgres", "qdrant", "redis", "snapshot_storage"):
        comp = components.get(required, {})
        assert isinstance(comp, dict) and comp.get("status") == "ok", (
            f"组件 {required} 未就绪: {comp}"
        )
    wait_for_frontend_ok(frontend_url)
    print(
        f"[PASS] Backend ({health_url}) 与 Frontend ({frontend_url}) 均已就绪："
        f"{json.dumps(health_payload)}"
    )

    print("3/4 验证 Celery -> Redis Broker -> Worker 执行链路...")
    verify_celery_roundtrip()

    print("4/4 验证 repo_snapshots 共享卷 worker(:rw) / backend(:ro) 权限边界...")
    verify_snapshot_volume_permissions()

    print("\n=== Phase 0 基础设施真实联调验收全部通过！===")


if __name__ == "__main__":
    main()

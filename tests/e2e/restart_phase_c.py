"""重启恢复测试 — Phase C：未配置 JWT_SECRET_KEY 时按次启动随机密钥

安全默认验证：漏配密钥的部署不再能被公开默认值伪造 token——每次启动
生成随机密钥，重启后旧登录态失效、重新登录即可。应用由本脚本自行启停
两次（剔除 JWT_SECRET_KEY 的隔离环境，复用 runner 工作目录的 auth.db
使用户跨重启存在）。
"""
import httpx
import os
import socket
import subprocess
import sys
import time
import uuid

results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    tag = "[PASS] " if cond else "[FAIL] "
    print(tag + name + (f" | {extra}" if (extra and not cond) else ""))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(base: str, timeout_s: int = 30) -> bool:
    for _ in range(timeout_s * 2):
        try:
            if httpx.get(base + "/health", timeout=2).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


UVICORN = os.path.join(os.path.dirname(sys.executable), "uvicorn")
REPO_ROOT = os.environ["E2E_REPO_ROOT"]
WORK_DIR = os.environ["E2E_WORK_DIR"]
MOCK_PORT = os.environ.get("E2E_MOCK_PORT", "9377")

# 隔离环境继承 runner 的目录重定向，但剔除 JWT_SECRET_KEY（被测场景：
# 未配置密钥 → 按次启动随机密钥）
app_env = {k: v for k, v in os.environ.items() if k != "JWT_SECRET_KEY"}
app_env.update({
    "DASHSCOPE_API_KEY": "test-key",
    "DASHSCOPE_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}/v1",
    "MILVUS_HOST": "127.0.0.1",
    "MILVUS_PORT": "19555",
    "AUTH_DB_PATH": os.path.join(WORK_DIR, "auth.db"),
    "TASK_DB_PATH": os.path.join(WORK_DIR, "tasks.db"),
    "CHECKPOINT_DB_PATH": os.path.join(WORK_DIR, "checkpoints.db"),
    "MEMORY_DB_PATH": os.path.join(WORK_DIR, "memory.db"),
    "REPORT_OUTPUT_DIR": os.path.join(WORK_DIR, "reports"),
})


def boot() -> tuple[subprocess.Popen, str]:
    port = free_port()
    proc = subprocess.Popen(
        [UVICORN, "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO_ROOT,
        env=app_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    if not wait_health(base):
        proc.terminate()
        raise RuntimeError(f"应用启动失败（端口 {port}）")
    return proc, base


proc = None
try:
    # ---- 第一次启动：注册登录取得 token ----
    proc, base = boot()
    c = httpx.Client(base_url=base, timeout=30)
    username = f"e2e_c_{uuid.uuid4().hex[:8]}"
    r = c.post("/api/register", json={"username": username, "password": "phasec123"})
    check("Phase C: 未配置密钥启动后注册成功", r.status_code == 200, r.text[:200])
    r = c.post("/api/login", json={"username": username, "password": "phasec123"})
    token_a = r.json().get("token", "") if r.status_code == 200 else ""
    check("Phase C: 登录成功取得 token", bool(token_a), r.text[:200])
    r = c.get("/api/me", headers={"Authorization": f"Bearer {token_a}"})
    check("Phase C: token 有效（/api/me 200）", r.status_code == 200, r.text[:200])
    c.close()

    # ---- 第二次启动（新进程=新随机密钥）：旧 token 应失效 ----
    proc.terminate()
    proc.wait(timeout=15)
    proc, base = boot()
    c = httpx.Client(base_url=base, timeout=30)
    r = c.get("/api/me", headers={"Authorization": f"Bearer {token_a}"})
    check("Phase C: 重启后旧 token 失效（401）", r.status_code == 401, f"status={r.status_code}")
    r = c.post("/api/login", json={"username": username, "password": "phasec123"})
    token_b = r.json().get("token", "") if r.status_code == 200 else ""
    check("Phase C: 重启后重新登录成功", bool(token_b), r.text[:200])
    r = c.get("/api/me", headers={"Authorization": f"Bearer {token_b}"})
    check("Phase C: 新 token 有效（/api/me 200）", r.status_code == 200, r.text[:200])
    c.close()
finally:
    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()

print(f"PHASE C RESULT: {sum(results)}/{len(results)}")
sys.exit(0 if all(results) else 1)

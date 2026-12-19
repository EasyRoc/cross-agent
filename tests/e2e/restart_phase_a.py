"""重启恢复测试 — Phase A：注册用户、发起分析、停在决策点、验证会话端点"""
import httpx
import json
import os
import tempfile

BASE = os.environ.get("E2E_BASE_URL", "http://127.0.0.1:8123")
# 阶段间上下文文件：默认系统临时目录，可用 E2E_CTX_FILE 覆盖（run_e2e.sh 指向隔离工作目录）
CTX_FILE = os.environ.get(
    "E2E_CTX_FILE", os.path.join(tempfile.gettempdir(), "crossagent_e2e_restart_ctx.json")
)
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    tag = "[PASS] " if cond else "[FAIL] "
    print(tag + name + (f" | {extra}" if (extra and not cond) else ""))


c = httpx.Client(base_url=BASE, timeout=60)

# 注册 + 登录
c.post("/api/register", json={"username": "restart_user", "password": "pass1234"})
r = c.post("/api/login", json={"username": "restart_user", "password": "pass1234"})
token = r.json()["token"]
headers = {"Authorization": f"Bearer {token}"}
check("Phase A: 登录成功", bool(token))

# 发起分析，读完 SSE 流直到 interrupt（概览出现后流自然结束）
sid = "s_restart_e2e"
events = []
with c.stream("POST", "/api/chat",
              json={"content": "分析男式衬衫爆款趋势", "session_id": sid},
              headers=headers) as resp:
    cur = ""
    for line in resp.iter_lines():
        if line.startswith("event: "):
            cur = line[7:].strip()
        elif line.startswith("data: "):
            try:
                events.append((cur, json.loads(line[6:])))
            except Exception:
                pass

overviews = [d for (e, d) in events if e == "overview"]
check("Phase A: 分析到达概览（interrupt）", len(overviews) == 1)

# 重启前：会话端点应返回 waiting_decision
r = c.get(f"/api/chat/session/{sid}", headers=headers)
d = r.json()
check("Phase A: 会话端点 200", r.status_code == 200, f"status={r.status_code}")
check("Phase A: 重启前状态=waiting_decision", d.get("state") == "waiting_decision", str(d)[:200])
check("Phase A: overview 非空", bool(d.get("overview")))
check("Phase A: task_id 非空", bool(d.get("task_id")))

# 未鉴权访问会话端点被拦截
r = c.get(f"/api/chat/session/{sid}")
check("Phase A: 未鉴权返回 401", r.status_code == 401, f"status={r.status_code}")

json.dump({"token": token, "session_id": sid}, open(CTX_FILE, "w"))
print(f"PHASE A DONE: {sum(results)}/{len(results)}")

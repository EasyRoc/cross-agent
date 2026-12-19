"""重启恢复测试 — Phase B：服务重启后验证 checkpoint 恢复并完成决策"""
import httpx
import json
import os
import tempfile

BASE = os.environ.get("E2E_BASE_URL", "http://127.0.0.1:8123")
# 与 Phase A 一致：默认系统临时目录，可用 E2E_CTX_FILE 覆盖
CTX_FILE = os.environ.get(
    "E2E_CTX_FILE", os.path.join(tempfile.gettempdir(), "crossagent_e2e_restart_ctx.json")
)
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    tag = "[PASS] " if cond else "[FAIL] "
    print(tag + name + (f" | {extra}" if (extra and not cond) else ""))


ctx = json.load(open(CTX_FILE))
token, sid = ctx["token"], ctx["session_id"]
headers = {"Authorization": f"Bearer {token}"}
c = httpx.Client(base_url=BASE, timeout=60)

# 重启后：checkpoint 已持久化，会话端点仍返回 waiting_decision
r = c.get(f"/api/chat/session/{sid}", headers=headers)
d = r.json()
check("Phase B: 重启后状态=waiting_decision（checkpoint 持久化）",
      d.get("state") == "waiting_decision", str(d)[:200])
check("Phase B: 重启后 overview 保留", bool(d.get("overview")))

# 重启后 confirm 决策 → 报告生成
events = []
with c.stream("POST", "/api/chat/decide",
              json={"session_id": sid, "action": "confirm"},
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

rr = [d2 for (e, d2) in events if e == "report_ready"]
check("Phase B: 重启后 confirm 生成 report_ready", len(rr) == 1)
if rr:
    check("Phase B: markdown_url 存在", bool(rr[0].get("markdown_url")))

# 任务列表状态 completed
r = c.get("/api/tasks", headers=headers)
tasks = r.json().get("tasks", [])
check("Phase B: 任务列表状态 completed", any(t.get("status") == "completed" for t in tasks))

print(f"PHASE B RESULT: {sum(results)}/{len(results)}")

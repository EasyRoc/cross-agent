"""E2E 验证脚本：对运行中的 cross-agent 服务做黑盒端到端验证

覆盖：健康检查、注册/登录/鉴权、普通对话流式、商品分析全流程（含质量审核回退）、
决策越权与未登录拦截、确认→报告下载（含数据可视化图表）、PDF 降级语义、
路径穿越防护、重复决策拦截、终止流程、终止后恢复。
"""
import json
import re
import sys
from pathlib import Path

import httpx

import os

BASE = os.environ.get("E2E_BASE_URL", "http://127.0.0.1:8123")
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  | {detail}" if (detail and not cond) else ""))


def sse_post(path, body, token=None, timeout=180):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    events = []
    with httpx.stream("POST", BASE + path, json=body, headers=headers,
                      timeout=httpx.Timeout(timeout, connect=10)) as r:
        if r.status_code != 200:
            raise RuntimeError(f"{path} -> HTTP {r.status_code}: {r.read()[:200]}")
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:].strip()
            elif line.startswith("data: "):
                try:
                    data = json.loads(line[6:])
                except Exception:
                    data = {"raw": line[6:]}
                events.append((event, data))
    return events


def texts_of(events, ev):
    return [d.get("content", "") for e, d in events if e == ev]


def main():
    c = httpx.Client(timeout=30)

    # ===== 1. 健康检查 =====
    r = c.get(BASE + "/health")
    check("健康检查 /health", r.status_code == 200 and r.json().get("status") == "ok")

    # ===== 2. 注册 / 登录 / 鉴权 =====
    r = c.post(BASE + "/api/register",
               json={"username": "e2e_user_a", "password": "pass1234", "display_name": "测试A"})
    check("注册用户A", r.status_code == 200, r.text)
    r = c.post(BASE + "/api/register", json={"username": "e2e_user_a", "password": "pass1234"})
    check("重复注册返回 409", r.status_code == 409, f"got {r.status_code}")
    r = c.post(BASE + "/api/register", json={"username": "e2e_user_b", "password": "pass1234"})
    check("注册用户B", r.status_code == 200, r.text)
    r = c.post(BASE + "/api/login", json={"username": "e2e_user_a", "password": "wrong"})
    check("错误密码登录被拒", r.status_code == 401, f"got {r.status_code}")
    r = c.post(BASE + "/api/login", json={"username": "e2e_user_a", "password": "pass1234"})
    check("登录用户A", r.status_code == 200 and r.json().get("token"), r.text)
    token_a = r.json()["token"]
    r = c.post(BASE + "/api/login", json={"username": "e2e_user_b", "password": "pass1234"})
    token_b = r.json().get("token", "")
    check("登录用户B", bool(token_b))
    r = c.get(BASE + "/api/me", headers={"Authorization": f"Bearer {token_a}"})
    check("GET /api/me 正常鉴权",
          r.status_code == 200 and r.json().get("user", {}).get("username") == "e2e_user_a", r.text)
    r = c.get(BASE + "/api/me", headers={"Authorization": "Bearer bad-token"})
    check("无效 token 返回 401", r.status_code == 401, f"got {r.status_code}")

    # ===== 3. 普通对话（流式，走 429 退避重试路径） =====
    ev = sse_post("/api/chat", {"content": "你好", "session_id": "e2e_chat_1"}, token=token_a)
    tokens = texts_of(ev, "token")
    check("普通对话返回流式 token", len(tokens) > 0, str(ev))
    check("普通对话以 done(normal_chat) 结束",
          any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev), str(ev))

    # ===== 4. 未登录发起分析被拦截 =====
    ev = sse_post("/api/chat", {"content": "男式衬衫爆款分析", "session_id": "e2e_anon"},
                  token=None)
    check("未登录分析被拦截",
          any(e == "error" and "登录" in d.get("content", "") for e, d in ev), str(ev))

    # ===== 5. 商品分析全流程（含质量审核首轮不通过→回退重采集） =====
    ev = sse_post("/api/chat",
                  {"content": "男式衬衫爆款分析", "session_id": "e2e_a1"}, token=token_a)
    statuses = texts_of(ev, "status")
    overview_events = [d for e, d in ev if e == "overview"]
    check("分析：任务已创建",
          any(e == "task_status" and d.get("status") == "running" for e, d in ev), str(ev))
    check("分析：采集阶段提示", any("已采集" in s for s in statuses), str(statuses))
    collect_count = sum(1 for s in statuses if "已采集" in s)
    check("分析：质量审核不通过后回退重新采集（采集出现>=2次）", collect_count >= 2,
          f"采集次数={collect_count}, statuses={statuses}")
    check("分析：首轮审核不通过提示", any("尝试改进中" in s for s in statuses), str(statuses))
    check("分析：二轮审核通过提示", any("质量审核通过" in s for s in statuses), str(statuses))
    # P3-1 结构化进度事件
    stage_steps = [d.get("step") for e, d in ev if e == "stage"]
    check("分析：stage 事件完整（collect/analyze/review/overview）",
          all(s in stage_steps for s in ("collect", "analyze", "review", "overview")),
          f"stages={stage_steps}")
    dim_events = [d for e, d in ev if e == "dimension"]
    check("分析：dimension 事件逐维度推进（>=3 个且结构完整）",
          len(dim_events) >= 3 and all("dimension" in d and "status" in d and "total" in d for d in dim_events),
          f"前3个={dim_events[:3]}, 共{len(dim_events)}个")
    check("分析：返回概览事件",
          bool(overview_events) and isinstance(overview_events[0].get("data"), dict), str(ev))
    ov = overview_events[0]["data"] if overview_events else {}
    check("概览结构完整（summary/key_findings/dimension_summaries）",
          isinstance(ov.get("summary"), str) and isinstance(ov.get("key_findings"), list)
          and isinstance(ov.get("dimension_summaries"), dict) and ov["key_findings"],
          str(ov))

    task_id = next((d.get("task_id") for e, d in ev
                    if e == "task_status" and d.get("task_id")), None)
    check("分析：拿到 task_id", bool(task_id))

    # ===== 6. 决策鉴权 =====
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a1", "action": "confirm"}, token=None)
    check("未登录决策被拦截",
          any(e == "error" and "登录" in d.get("content", "") for e, d in ev), str(ev))
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a1", "action": "confirm"}, token=token_b)
    check("越权决策被拦截（403 语义）",
          any(e == "error" and "无权" in d.get("content", "") for e, d in ev), str(ev))

    # ===== 7. 确认 → 报告生成（weasyprint 未安装 → 无 pdf_url） =====
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a1", "action": "confirm"}, token=token_a)
    report_events = [d for e, d in ev if e == "report_ready"]
    check("确认后返回 report_ready", bool(report_events), str(ev))
    rp = report_events[0] if report_events else {}
    check("report_ready 含 markdown_url", bool(rp.get("markdown_url")), str(rp))
    check("report_ready 无 pdf_url（PDF 不可用时不给死链）", "pdf_url" not in rp, str(rp))
    check("report_ready 文件名为 .md", rp.get("markdown_filename", "").endswith(".md"), str(rp))
    check("确认后任务标记 completed",
          any(e == "task_status" and d.get("status") == "completed" for e, d in ev), str(ev))

    # ===== 7.5 长期记忆：报告生成后沉淀分析历史与偏好 =====
    r = c.get(BASE + "/api/memory", headers={"Authorization": f"Bearer {token_a}"})
    mem = r.json().get("memory", {}) if r.status_code == 200 else {}
    check("长期记忆接口可访问且结构完整",
          r.status_code == 200
          and isinstance(mem.get("analysis_history"), list)
          and isinstance(mem.get("preferences"), dict),
          f"status={r.status_code}, keys={list(mem.keys())}")
    check("长期记忆含本次分析历史（男式衬衫）",
          any("男式衬衫" in (h.get("product") or "") for h in mem.get("analysis_history", [])),
          str(mem.get("analysis_history", [])[:2]))
    check("长期记忆沉淀用户偏好（平台/维度非空）",
          bool(mem.get("preferences", {}).get("platforms"))
          and bool(mem.get("preferences", {}).get("dimensions")),
          str(mem.get("preferences", {})))
    r = c.get(BASE + "/api/memory")
    check("长期记忆接口未鉴权返回 401", r.status_code == 401, f"got {r.status_code}")

    # ===== 8. 重复决策被拦截 =====
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a1", "action": "confirm"}, token=token_a)
    check("重复决策返回'不在等待决策状态'",
          any(e == "error" and "等待决策" in d.get("content", "") for e, d in ev), str(ev))

    # ===== 9. 报告下载（md 可用、路径穿越被拒） =====
    r = c.get(BASE + rp.get("markdown_url", "/api/tasks/x/download/md"))
    check("Markdown 报告可下载且内容正确",
          r.status_code == 200 and r.text.startswith("# 男式衬衫"),
          f"status={r.status_code}, head={r.text[:80]!r}")

    # ===== 9.5 报告图表（数据可视化）：md 内引用 + 图片随报告落盘 =====
    md_text = r.text if r.status_code == 200 else ""
    chart_refs = re.findall(r"!\[[^\]]*\]\(([^)]+_chart_[^)]+\.png)\)", md_text)
    check("报告含图表引用（>=2 张）", len(chart_refs) >= 2, f"refs={chart_refs}")
    report_dir = os.environ.get("E2E_REPORT_DIR", "")
    charts_ok = False
    if report_dir and chart_refs:
        on_disk = {p.name for d in Path(report_dir).glob("*/")
                   for p in d.glob("*_chart_*.png")}
        charts_ok = all(ref in on_disk for ref in chart_refs)
        check("图表 PNG 已随报告移入用户目录且与 md 引用一致", charts_ok,
              f"refs={chart_refs}, on_disk={sorted(on_disk)[:5]}")
    r = c.get(BASE + "/download/..%2F..%2Fapp%2Fconfig.py")
    check("旧版下载端点拒绝路径穿越", r.status_code == 404, f"got {r.status_code}")

    # ===== 9.6 报告打包下载：zip 内含 md + 图表（PDF 未安装时为空） =====
    zip_url = rp.get("markdown_url", "").replace("/download/md", "/download/zip")
    r = c.get(BASE + zip_url)
    zip_ok = r.status_code == 200 and r.content[:2] == b"PK"
    check("报告打包下载返回 200 且为合法 zip", zip_ok,
          f"status={r.status_code}, magic={r.content[:2]!r}")
    if zip_ok:
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = zf.namelist()
        check("zip 内含 1 个 md + >=2 个图表 PNG",
              sum(n.endswith(".md") for n in names) == 1
              and sum(n.endswith(".png") for n in names) >= 2,
              f"names={sorted(names)[:6]}")
    zip_auth_url = zip_url.split("?")[0]
    r = c.get(BASE + zip_auth_url, headers={"Authorization": "Bearer bad-token"})
    check("zip 下载拒绝无效 token", r.status_code == 401, f"got {r.status_code}")

    r = c.get(BASE + f"/api/tasks/{task_id}/download/md?token=bad-token")
    check("任务下载拒绝无效 token", r.status_code == 401, f"got {r.status_code}")
    r = c.get(BASE + f"/api/tasks/{task_id}/download/md",
              headers={"Authorization": f"Bearer {token_b}"})
    check("任务下载拒绝越权用户", r.status_code == 403, f"got {r.status_code}")

    # ===== 10. 任务列表记录正确（pdf 路径为空） =====
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
    tasks = r.json().get("tasks", [])
    task = next((t for t in tasks if t.get("id") == task_id), None)
    check("任务列表包含该任务且状态 completed",
          task is not None and task.get("status") == "completed", r.text)
    check("任务 pdf 路径为空（不冒充）", task is not None and task.get("report_pdf_path") == "",
          str(task))
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_b}"})
    b_task_ids = [t.get("id") for t in r.json().get("tasks", [])]
    check("用户B看不到用户A的任务", task_id not in b_task_ids, str(b_task_ids))

    # ===== 11. 终止流程 =====
    ev = sse_post("/api/chat",
                  {"content": "运动鞋趋势分析", "session_id": "e2e_a2"}, token=token_a)
    check("第二次分析：返回概览（进入等待决策）",
          any(e == "overview" for e, d in ev), str(ev))
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a2", "action": "terminate"}, token=token_a)
    check("终止决策：流正常结束（无错误）",
          not any(e == "error" for e, d in ev), str(ev))
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a2", "action": "confirm"}, token=token_a)
    check("终止后决策被拦截（已不在等待态）",
          any(e == "error" and "等待决策" in d.get("content", "") for e, d in ev), str(ev))

    # ===== 12. 终止后的会话可重新对话 =====
    ev = sse_post("/api/chat",
                  {"content": "你好", "session_id": "e2e_a2"}, token=token_a)
    check("终止后会话可继续普通对话",
          any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev), str(ev))

    # ===== 汇总 =====
    failed = [n for n, ok in results if not ok]
    print(f"\n===== 结果：{len(results) - len(failed)}/{len(results)} 通过 =====")
    if failed:
        print("失败项：", failed)
        sys.exit(1)


if __name__ == "__main__":
    main()

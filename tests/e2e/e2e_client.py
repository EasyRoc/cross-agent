"""E2E 验证脚本：对运行中的 cross-agent 服务做黑盒端到端验证

覆盖：健康检查、注册/登录/鉴权、普通对话流式、商品分析全流程（含质量审核回退）、
决策越权与未登录拦截、确认→报告下载（含数据可视化图表）、PDF 降级语义、
路径穿越防护、重复决策拦截、终止流程、终止后恢复、生命周期异常路径、
短期记忆窗口裁剪。
"""
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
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


def partial_sse(path, body, token=None, max_events=2, timeout=60):
    """发起 SSE 请求，读取少量事件后主动断开连接（模拟用户中途关闭页面）。

    服务端感知断连后取消图执行，checkpoint 停留在最后完成的节点（next 非空）。
    """
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    events = []
    with httpx.stream("POST", BASE + path, json=body, headers=headers,
                      timeout=httpx.Timeout(timeout, connect=10)) as r:
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:].strip()
            elif line.startswith("data: ") and event:
                try:
                    data = json.loads(line[6:])
                except Exception:
                    data = {"raw": line[6:]}
                events.append((event, data))
                event = None
                if len(events) >= max_events:
                    break
    return events


def main():
    c = httpx.Client(timeout=30)

    # ===== 1. 健康检查 =====
    r = c.get(BASE + "/health")
    check("健康检查 /health", r.status_code == 200 and r.json().get("status") == "ok")
    # 安全响应头中间件（main.py SecurityHeadersMiddleware）：所有 HTTP 响应
    # 四头齐全——JSON API 与静态文件两条响应路径各验一次
    sec = {"x-frame-options": "deny", "x-content-type-options": "nosniff",
           "referrer-policy": "strict-origin-when-cross-origin",
           "content-security-policy": "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"}
    check("JSON 响应安全头四件套",
          all(r.headers.get(k, "").lower() == v for k, v in sec.items()),
          str(dict(r.headers)))
    r_page = c.get(BASE + "/login")
    check("页面响应安全头四件套",
          r_page.status_code == 200 and all(
              r_page.headers.get(k, "").lower() == v for k, v in sec.items()),
          str(dict(r_page.headers)))
    # HTML 页面 no-cache：升级后浏览器强制重验证，不用旧 HTML 搭新静态资源
    r_root = c.get(BASE + "/")
    check("HTML 页面禁缓存头",
          r_root.status_code == 200
          and r_root.headers.get("cache-control", "").lower() == "no-cache"
          and r_page.headers.get("cache-control", "").lower() == "no-cache",
          f"root={r_root.headers.get('cache-control')!r} login={r_page.headers.get('cache-control')!r}")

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
    # bcrypt 限制密码最长 72 字节（24 个中文字符即触发）：入口应显式返回
    # 400，而非让底层 ValueError 被误映射为 409/401
    long_pwd = "超" * 40  # 120 字节
    r = c.post(BASE + "/api/register",
               json={"username": "e2e_user_long", "password": long_pwd})
    check("注册超长密码返回 400（而非 409）",
          r.status_code == 400 and "密码过长" in r.json().get("detail", ""), r.text)
    r = c.post(BASE + "/api/login",
               json={"username": "e2e_user_a", "password": long_pwd})
    check("登录超长密码返回 400（而非 401）",
          r.status_code == 400 and "密码过长" in r.json().get("detail", ""), r.text)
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

    # ===== 2b. API 入口输入校验：用户名 strip/长度、任务分页钳制、聊天内容长度 =====
    r = c.post(BASE + "/api/register", json={"username": "  spaced user  ", "password": "pass1234"})
    check("注册带首尾空白的用户名成功（入库前剥离）", r.status_code == 200, r.text)
    r = c.post(BASE + "/api/login", json={"username": "spaced user", "password": "pass1234"})
    check("剥离后用户名可正常登录（缺陷行为下永久 401 锁死）",
          r.status_code == 200 and r.json().get("token"), r.text)
    r = c.post(BASE + "/api/register", json={"username": "u" * 31, "password": "pass1234"})
    check("超长用户名返回 400",
          r.status_code == 400 and "用户名过长" in r.json().get("detail", ""), r.text)
    r = c.post(BASE + "/api/register", json={"username": "ok_name", "password": "pass1234",
                                              "display_name": "d" * 51})
    check("超长显示名返回 400",
          r.status_code == 400 and "显示名过长" in r.json().get("detail", ""), r.text)
    r = c.get(BASE + "/api/tasks?page=0&page_size=-1", headers={"Authorization": f"Bearer {token_a}"})
    data = r.json()
    check("分页参数钳制下限（page=0→1、page_size=-1→1，SQLite 负 LIMIT 全量语义被阻断）",
          r.status_code == 200 and data.get("page") == 1 and data.get("page_size") == 1
          and len(data.get("tasks", [])) <= 1, r.text[:200])
    r = c.get(BASE + "/api/tasks?page_size=100000", headers={"Authorization": f"Bearer {token_a}"})
    check("分页参数钳制上限（page_size=100000→100）",
          r.status_code == 200 and r.json().get("page_size") == 100, r.text[:200])
    r = c.post(BASE + "/api/chat", json={"content": "好" * 8001, "session_id": "e2e_len"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("超长聊天内容返回 400（不进 prompt/历史/checkpoint）",
          r.status_code == 400 and "消息过长" in r.json().get("detail", ""), r.text[:200])
    r = c.post(BASE + "/api/chat", json={"content": "你好", "session_id": "s" * 65},
               headers={"Authorization": f"Bearer {token_a}"})
    check("超长 session_id 返回 400", r.status_code == 400, r.text[:200])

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
    params_events = [d for e, d in ev if e == "params"]
    check("分析：params 事件推送真实参数（商品/维度/时间）",
          len(params_events) == 1
          and params_events[0].get("params", {}).get("product") == "男式衬衫爆款分析"
          and params_events[0].get("params", {}).get("dimensions") == ["爆款", "价格带", "配色"]
          and params_events[0].get("params", {}).get("time_range") == "近30天",
          f"params_events={params_events}")
    check("分析：常规分析 params 事件无 SKILL 命中",
          params_events and params_events[0].get("skill") == "", str(params_events))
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
    # 下载 URL 不再携带凭据（?token= 链路已拆除）：SSE 下发的地址必须零查询串
    check("report_ready URL 零查询串（凭据不进 URL）",
          "?" not in (rp.get("markdown_url") or ""), str(rp))
    check("report_ready 无 pdf_url（PDF 不可用时不给死链）", "pdf_url" not in rp, str(rp))
    check("report_ready 文件名为 .md", rp.get("markdown_filename", "").endswith(".md"), str(rp))
    # 文件名含 6 位随机段：同秒确认同名商品不再互相覆盖（uuid 后缀防碰撞）
    check("report_ready 文件名含随机段（防同秒碰撞）",
          re.search(r"_\d{8}_\d{6}_[0-9a-f]{6}\.md$", rp.get("markdown_filename", "")) is not None,
          str(rp))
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
    # 下载 URL 已不带凭据（?token= 链路拆除），客户端一律走 header
    r = c.get(BASE + rp.get("markdown_url", "/api/tasks/x/download/md"),
              headers={"Authorization": f"Bearer {token_a}"})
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
    r = c.get(BASE + zip_url, headers={"Authorization": f"Bearer {token_a}"})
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
    # ?token= 查询参数兜底已拆除：即使 token 有效，经 URL 传凭据也一律 401
    # （凭据只允许 Authorization header，杜绝落访问日志/历史/referrer）
    r = c.get(BASE + "/api/me", params={"token": token_b})
    check("有效 token 经 URL 传递也拒绝（query 兜底已拆除）",
          r.status_code == 401, f"got {r.status_code}")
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

    # ===== 13. 等待决策时同会话再发分析：守卫前置，不产生孤儿任务 =====
    ev = sse_post("/api/chat",
                  {"content": "母婴用品购买动机分析", "session_id": "e2e_a3"}, token=token_a)
    check("第三次分析：返回概览（进入等待决策）",
          any(e == "overview" for e, d in ev), str(ev))
    ev = sse_post("/api/chat",
                  {"content": "夏季女装价格带与风格分析", "session_id": "e2e_a3"}, token=token_a)
    check("等待决策时再发分析被拦截（不创建新任务）",
          any(e == "error" and "尚未完成" in d.get("content", "") for e, d in ev), str(ev))
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
    tasks = r.json().get("tasks", [])
    running_cnt = sum(1 for t in tasks if t.get("status") == "running")
    check("被拦截后无孤儿 running 任务（仅第三次分析一条）",
          running_cnt == 1, f"tasks={[t.get('status') for t in tasks]}")
    # 清理：REST 硬终止第三次分析，任务应变 terminated
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a3"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("REST 终止返回 terminated", r.status_code == 200 and r.json().get("status") == "terminated",
          r.text)
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
    t3 = next((t for t in r.json().get("tasks", []) if t.get("status") == "terminated"), None)
    check("REST 终止后任务状态为 terminated", t3 is not None, r.text[:300])

    # ===== 14. 分析进行中客户端断连 → REST 硬终止 → 同会话可立即重新分析 =====
    ev = partial_sse("/api/chat",
                     {"content": "宠物食品市场分析", "session_id": "e2e_a4"},
                     token=token_a, max_events=2)
    check("第四次分析：断连前收到阶段事件", len(ev) >= 1, str(ev))
    import time
    time.sleep(1.5)  # 留给服务端感知断连并取消图执行
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a4"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("中断流的会话可被 REST 终止", r.status_code == 200, r.text)
    ev = sse_post("/api/chat",
                  {"content": "宠物食品市场分析", "session_id": "e2e_a4"}, token=token_a)
    check("硬终止后同会话可重新分析到概览（checkpoint 已清理）",
          any(e == "overview" for e, d in ev), str(ev))
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a4"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("重新分析后清理会话", r.status_code == 200, r.text)

    # ===== 15. 连续 reject 达最大迭代：图侧自动终止有显式收尾 =====
    ev = sse_post("/api/chat",
                  {"content": "蓝牙耳机竞品分析", "session_id": "e2e_a5"}, token=token_a)
    check("第五次分析：返回概览", any(e == "overview" for e, d in ev), str(ev))
    got_terminated = False
    for i in range(3):
        ev = sse_post("/api/chat/decide",
                      {"session_id": "e2e_a5", "action": "reject",
                       "feedback": f"第{i + 1}次反馈：请补充价格带数据"},
                      token=token_a)
        if any(e == "terminated" for e, d in ev):
            got_terminated = True
            check("第 3 次 reject 流内无错误", not any(e == "error" for e, d in ev), str(ev))
            break
        check(f"第 {i + 1} 次 reject 重新回到概览",
              any(e == "overview" for e, d in ev), str(ev))
    check("连续 reject 达上限收到 terminated 事件", got_terminated)
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
    t5 = next((t for t in r.json().get("tasks", [])
               if t.get("product_name", "").startswith("蓝牙耳机竞品分析")), None)
    check("达上限自动终止后任务状态为 terminated",
          t5 is not None and t5.get("status") == "terminated", str(t5))

    # ===== 16. completed 终态保护：terminate 不可改写已完成任务 =====
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a1"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("对已完成会话调 terminate 返回 200", r.status_code == 200, r.text)
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
    t1 = next((t for t in r.json().get("tasks", []) if t.get("id") == task_id), None)
    check("completed 任务状态未被 terminate 改写",
          t1 is not None and t1.get("status") == "completed", str(t1))
    r = c.get(BASE + f"/api/tasks/{task_id}/download/md",
              headers={"Authorization": f"Bearer {token_a}"})
    check("completed 任务报告仍可下载", r.status_code == 200 and r.text.startswith("# 男式衬衫"),
          f"status={r.status_code}")

    # ===== 17. 短期记忆：超窗原地裁剪，助手回复不丢、上下文有界 =====
    # 缺陷行为下（裁剪副本不回写缓存）：第 11 条消息起 assistant 回复丢失，
    # 缓存只增不减，上下文中的助手消息在 ~30 轮时衰减归零——以此作为观测点
    last_reply = ""
    normal_ok = True
    for i in range(1, 31):
        ev = sse_post("/api/chat",
                      {"content": f"记忆测试第{i}轮", "session_id": "e2e_a6"},
                      token=token_a)
        if not any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev):
            normal_ok = False
            break
        chunks = texts_of(ev, "token")
        if chunks:
            last_reply = "".join(chunks)
    check("连续 30 轮普通对话均正常结束", normal_ok and "记忆回声" in last_reply,
          f"第{i}轮回复: {last_reply[:80]!r}")
    m_total = re.search(r"上下文 (\d+) 条", last_reply)
    m_assist = re.search(r"助手消息 (\d+) 条", last_reply)
    # 窗口 20 条 + 至多 1 条滚动摘要 system 消息（超窗后摘要自动注入）
    check("上下文被窗口裁剪（≤21 条）",
          bool(m_total) and int(m_total.group(1)) <= 21, last_reply[:80])
    check("超窗裁剪后助手消息仍在上下文中（≥5 条）",
          bool(m_assist) and int(m_assist.group(1)) >= 5, last_reply[:80])

    # ===== 18. 参数 schema 防御：LLM 返回字符串型 dimensions/platforms 不按字符 fan-out =====
    ev = sse_post("/api/chat",
                  {"content": "维度字符串测试分析", "session_id": "e2e_a7"}, token=token_a)
    dim_events = [(d.get("dimension"), d.get("index"), d.get("total"))
                  for e, d in ev if e == "dimension"]
    check("畸形参数下分析正常到达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    # 缺陷行为："价格带,配色" 按字符 fan-out 出 6 个事件（含单字维度与逗号）
    check("dimensions 字符串按分隔符拆分（total==2 而非 6）",
          bool(dim_events) and all(t == 2 for _, _, t in dim_events),
          f"dim_events={dim_events}")
    check("维度名称为拆分后的合法维度",
          {n for n, _, _ in dim_events} == {"价格带", "配色"},
          f"dim_events={dim_events}")
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a7", "action": "confirm"}, token=token_a)
    check("畸形参数下确认仍生成报告（主流程不中断）",
          any(e == "report_ready" for e, d in ev), str(ev)[-200:])

    # ===== 18b. 概览畸形类型防御：数组/对象字段以字符串、标量形态返回不炸前端 =====
    ev = sse_post("/api/chat",
                  {"content": "概览畸形测试分析", "session_id": "e2e_a12"}, token=token_a)
    ov_events = [d for e, d in ev if e == "overview"]
    check("畸形概览仍返回 overview 事件", bool(ov_events), str(ev)[-200:])
    ov = ov_events[0].get("data", {}) if ov_events else {}
    check("概览 key_findings 字符串形态被规范化为数组（2 项）",
          isinstance(ov.get("key_findings"), list) and len(ov.get("key_findings", [])) == 2,
          str(ov))
    check("概览 dimension_summaries 列表形态被规范化为字典（按 '维度: 结论' 解析）",
          isinstance(ov.get("dimension_summaries"), dict)
          and set(ov.get("dimension_summaries", {})) == {"爆款", "价格带"},
          str(ov))
    check("概览 title/summary 标量形态被规范化为字符串",
          isinstance(ov.get("title"), str) and isinstance(ov.get("summary"), str), str(ov))
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a12", "action": "confirm"}, token=token_a)
    check("畸形概览确认仍生成报告（主流程不中断）",
          any(e == "report_ready" for e, d in ev), str(ev)[-200:])

    # ===== 18c. 审核畸形类型防御：passed 返回字符串 "false" 不得绕过质量门 =====
    ev = sse_post("/api/chat",
                  {"content": "审核畸形测试分析", "session_id": "e2e_a13"}, token=token_a)
    statuses = texts_of(ev, "status")
    collect_count = sum(1 for s in statuses if "已采集" in s)
    check("审核 passed 字符串 \"false\" 被判不通过（触发重采集，采集>=2次）",
          collect_count >= 2,
          f"采集次数={collect_count}, statuses={statuses}")
    check("畸形审核后分析正常到达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a13", "action": "confirm"}, token=token_a)
    check("畸形审核流程确认仍生成报告",
          any(e == "report_ready" for e, d in ev), str(ev)[-200:])

    # ===== 19. 落盘失败任务重试：源文件保留 → 任务列表一键恢复 =====
    # 用同名文件占住用户目录，使用户目录 mkdir 失败 → 报告落盘走优雅 failed
    # 分支（SSE 流正常收尾），源文件保留在 reports 根目录；解除阻塞后经
    # retry 端点恢复为 completed 且可下载。
    import io
    import zipfile
    report_root = Path(os.environ.get("E2E_REPORT_DIR", ""))
    r = c.post(BASE + "/api/register", json={"username": "e2e_user_retry", "password": "pass1234"})
    check("注册重试用户", r.status_code == 200, r.text)
    r = c.post(BASE + "/api/login", json={"username": "e2e_user_retry", "password": "pass1234"})
    token_r = r.json().get("token", "")
    check("登录重试用户", bool(token_r))
    r = c.get(BASE + "/api/me", headers={"Authorization": f"Bearer {token_r}"})
    uid_r = r.json().get("user", {}).get("id", "")
    check("重试用户可取 user_id", bool(uid_r), r.text)

    blocker = report_root / uid_r
    blocker.write_text("占位：阻断用户目录创建", encoding="utf-8")
    ev = sse_post("/api/chat", {"content": "重试测试分析", "session_id": "e2e_a8"}, token=token_r)
    check("落盘失败前分析正常到达概览", any(e == "overview" for e, d in ev), str(ev)[-200:])
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a8", "action": "confirm"}, token=token_r)
    check("落盘失败收到 error 事件且流正常收尾",
          any(e == "error" and "保存失败" in d.get("content", "") for e, d in ev), str(ev)[-300:])
    check("落盘失败不返回 report_ready",
          not any(e == "report_ready" for e, d in ev), str(ev)[-300:])
    r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_r}"})
    tasks_r = [t for t in r.json().get("tasks", []) if t.get("status") == "failed"]
    check("落盘失败任务状态为 failed 且记录源路径",
          len(tasks_r) == 1 and tasks_r[0].get("report_md_path", "").endswith(".md")
          and "保存失败" in tasks_r[0].get("error_message", ""), r.text[:300])
    retry_task_id = tasks_r[0]["id"] if tasks_r else ""

    r = c.post(BASE + f"/api/tasks/{retry_task_id}/retry",
               headers={"Authorization": f"Bearer {token_a}"})
    check("越权重试他人任务返回 403", r.status_code == 403, f"got {r.status_code}")

    blocker.unlink(missing_ok=True)  # 解除阻塞，模拟临时故障（磁盘满/权限）已排除
    r = c.post(BASE + f"/api/tasks/{retry_task_id}/retry",
               headers={"Authorization": f"Bearer {token_r}"})
    check("解除阻塞后重试成功转 completed",
          r.status_code == 200 and r.json().get("status") == "completed", r.text)
    r = c.get(BASE + f"/api/tasks/{retry_task_id}",
              headers={"Authorization": f"Bearer {token_r}"})
    t = r.json().get("task", {})
    md_dest = t.get("report_md_path", "")
    check("重试后报告已移入用户目录",
          md_dest.startswith(str(report_root / uid_r)) and Path(md_dest).is_file(), r.text[:300])
    r = c.get(BASE + f"/api/tasks/{retry_task_id}/download/md",
              headers={"Authorization": f"Bearer {token_r}"})
    check("重试后 md 可下载且含图表小节",
          r.status_code == 200 and "数据可视化" in r.text, f"got {r.status_code}")
    r = c.get(BASE + f"/api/tasks/{retry_task_id}/download/zip",
              headers={"Authorization": f"Bearer {token_r}"})
    zip_names = zipfile.ZipFile(io.BytesIO(r.content)).namelist() if r.status_code == 200 else []
    check("重试后 zip 含 md 与图表",
          r.status_code == 200 and any(n.endswith(".md") for n in zip_names)
          and any(n.endswith(".png") for n in zip_names),
          f"got {r.status_code}, names={zip_names}")
    r = c.post(BASE + f"/api/tasks/{retry_task_id}/retry",
               headers={"Authorization": f"Bearer {token_r}"})
    check("completed 任务重试返回 400", r.status_code == 400, f"got {r.status_code}")

    # ===== 20. 终态 checkpoint 清理：任务完结即删线程数据，防 checkpoint 库膨胀 =====
    # 每次分析在 checkpoint 库留 9-16 行完整状态 JSON；completed/terminated 后
    # 必须清零，waiting_decision 必须保留（重启恢复依赖）。
    import sqlite3
    ckpt_db = os.environ.get("E2E_CHECKPOINT_DB", "")

    def ckpt_rows(session: str) -> int:
        conn = sqlite3.connect(ckpt_db)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (session,)
            ).fetchone()[0]
        finally:
            conn.close()

    check("checkpoint 库存在（runner 已导出路径）", bool(ckpt_db) and Path(ckpt_db).is_file(),
          f"E2E_CHECKPOINT_DB={ckpt_db}")
    ev = sse_post("/api/chat", {"content": "checkpoint清理测试分析", "session_id": "e2e_a9"},
                  token=token_a)
    check("新分析到达概览", any(e == "overview" for e, d in ev), str(ev)[-200:])
    check("等待决策时 checkpoint 保留（重启恢复依赖）", ckpt_rows("e2e_a9") > 0,
          f"rows={ckpt_rows('e2e_a9')}")
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a9", "action": "confirm"}, token=token_a)
    ckpt_task_id = next((d.get("task_id") for e, d in ev
                         if e == "task_status" and d.get("status") == "completed"), "")
    check("确认后任务 completed", bool(ckpt_task_id), str(ev)[-200:])
    check("completed 后 checkpoint 行数清零", ckpt_rows("e2e_a9") == 0,
          f"rows={ckpt_rows('e2e_a9')}")
    r = c.get(BASE + "/api/chat/session/e2e_a9",
              headers={"Authorization": f"Bearer {token_a}"})
    check("checkpoint 清理后 session 恢复仍为 completed（任务记录锚定）",
          r.status_code == 200 and r.json().get("state") == "completed"
          and r.json().get("task_id") == ckpt_task_id, r.text)

    # ===== 21. 自定义分析 SKILL：CRUD + LLM 命中模板覆盖分析参数 =====
    r = c.get(BASE + "/api/skills")
    check("未登录获取 SKILL 列表返回 401", r.status_code == 401, f"got {r.status_code}")
    r = c.get(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"})
    skills = r.json().get("skills", []) if r.status_code == 200 else []
    preset_names = {s.get("name") for s in skills}
    check("预置 SKILL 已初始化（5 个）",
          r.status_code == 200 and {"爆款挖掘", "竞品监控", "设计趋势", "市场洞察", "用户画像"} <= preset_names,
          str(preset_names))

    r = c.post(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"}, json={
        "name": "电商大促复盘", "description": "大促活动效果复盘",
        "platforms": ["淘宝", "tavily", "不存在平台"], "dimensions": ["价格带", "非法维度"],
        "instructions": "重点对比活动前后的销量与价格变化"})
    # 平台宽松消毒（未知平台由 tavily 兜底，仅剔除系统保留值 tavily）；
    # 维度严格枚举过滤（下游按维度 fan-out，非法维度会产生垃圾分析）
    check("创建 SKILL 成功且 tavily/非法维度被过滤",
          r.status_code == 200 and r.json()["skill"]["platforms"] == ["淘宝", "不存在平台"]
          and r.json()["skill"]["dimensions"] == ["价格带"], r.text)
    r = c.post(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"}, json={
        "name": "电商大促复盘"})
    check("重名创建返回 409", r.status_code == 409, f"got {r.status_code}")
    r = c.post(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"}, json={
        "name": "   "})
    check("空名创建返回 400", r.status_code == 400, f"got {r.status_code}")

    custom_id = ""
    r = c.get(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"})
    for s in r.json().get("skills", []):
        if s.get("name") == "电商大促复盘":
            custom_id = s["id"]
    check("自定义 SKILL 出现在列表", bool(custom_id))
    r = c.put(BASE + f"/api/skills/{custom_id}",
              headers={"Authorization": f"Bearer {token_a}"}, json={
                  "name": "电商大促复盘", "instructions": "更新后的复盘指令"})
    check("更新 SKILL 成功", r.status_code == 200
          and r.json()["skill"]["instructions"] == "更新后的复盘指令", r.text)
    r = c.put(BASE + "/api/skills/not-exists",
              headers={"Authorization": f"Bearer {token_a}"}, json={"name": "x"})
    check("更新不存在的 SKILL 返回 404", r.status_code == 404, f"got {r.status_code}")

    # SKILL 命中：LLM 意图识别返回 skill 名称 → 预设覆盖维度（3 项而非全维度）
    ev = sse_post("/api/chat", {"content": "用爆款挖掘分析男式羽绒服", "session_id": "e2e_a10"},
                  token=token_a)
    skill_dims = [(d.get("dimension"), d.get("total"))
                  for e, d in ev if e == "dimension"]
    check("SKILL 分析到达概览", any(e == "overview" for e, d in ev), str(ev)[-200:])
    check("SKILL 预设维度覆盖（total==3 而非全维度）",
          bool(skill_dims) and all(t == 3 for _, t in skill_dims),
          f"skill_dims={skill_dims}")
    skill_params = [d for e, d in ev if e == "params"]
    check("SKILL：params 事件含命中模板与预设覆盖参数",
          len(skill_params) == 1
          and skill_params[0].get("skill") == "爆款挖掘"
          and skill_params[0].get("params", {}).get("dimensions") == ["爆款", "价格带", "购买动机"]
          and skill_params[0].get("params", {}).get("platforms") == ["淘宝", "抖音"],
          f"skill_params={skill_params}")
    check("SKILL 维度为预设组合",
          {n for n, _ in skill_dims} == {"爆款", "价格带", "购买动机"},
          f"skill_dims={skill_dims}")
    r = c.get(BASE + "/api/skills", headers={"Authorization": f"Bearer {token_a}"})
    hot = next((s for s in r.json().get("skills", []) if s["name"] == "爆款挖掘"), {})
    check("SKILL 命中后 use_count 递增", hot.get("use_count", 0) >= 1, str(hot)[:200])

    r = c.delete(BASE + f"/api/skills/{custom_id}",
                 headers={"Authorization": f"Bearer {token_a}"})
    check("删除 SKILL 成功", r.status_code == 200, r.text)
    r = c.delete(BASE + f"/api/skills/{custom_id}",
                 headers={"Authorization": f"Bearer {token_a}"})
    check("重复删除返回 404", r.status_code == 404, f"got {r.status_code}")

    # ===== 22. 认证接口防爆破限流：登录失败锁定 + 注册限频 =====
    # 进程内状态：连续失败 >= 5 锁定 15 分钟（锁定期内凭据正确也拒绝，
    # 不查库防时序探测）；成功登录清零；注册按 IP 限 50 次/小时。
    r = c.post(BASE + "/api/register", json={"username": "bruteforce_user", "password": "right-pass"})
    check("注册爆破测试用户", r.status_code == 200, r.text)

    # 成功登录清零：失败 4 次 → 成功 → 再失败 4 次 → 正确密码仍可登录
    # （若不清零，累计 8 次失败早已锁定）
    r = c.post(BASE + "/api/register", json={"username": "clearcount_user", "password": "right-pass"})
    check("注册清零测试用户", r.status_code == 200, r.text)
    for i in range(4):
        c.post(BASE + "/api/login",
               json={"username": "clearcount_user", "password": "wrong-pass"})
    r = c.post(BASE + "/api/login",
               json={"username": "clearcount_user", "password": "right-pass"})
    check("失败 4 次后正确密码仍可登录", r.status_code == 200, f"got {r.status_code}")
    for i in range(4):
        c.post(BASE + "/api/login",
               json={"username": "clearcount_user", "password": "wrong-pass"})
    r = c.post(BASE + "/api/login",
               json={"username": "clearcount_user", "password": "right-pass"})
    check("成功登录清零计数（再失败 4 次未锁定）", r.status_code == 200, f"got {r.status_code}")

    for i in range(5):
        r = c.post(BASE + "/api/login",
                   json={"username": "bruteforce_user", "password": "wrong-pass"})
        assert r.status_code == 401, f"第{i + 1}次失败登录应 401，got {r.status_code}"
    check("连续 5 次失败登录均 401", True)
    r = c.post(BASE + "/api/login",
               json={"username": "bruteforce_user", "password": "wrong-pass"})
    check("第 6 次失败登录返回 429", r.status_code == 429, f"got {r.status_code}, {r.text}")
    r = c.post(BASE + "/api/login",
               json={"username": "bruteforce_user", "password": "right-pass"})
    check("锁定期内凭据正确仍 429（不查库防时序探测）", r.status_code == 429,
          f"got {r.status_code}")
    r = c.post(BASE + "/api/login",
               json={"username": "e2e_user_a", "password": "pass1234"})
    check("锁定按用户名隔离（他人正常登录）", r.status_code == 200, f"got {r.status_code}")

    # 注册限频：既有用例已消耗少量配额，循环注册直到触发 429（阈值 50/小时/IP）
    got_429 = False
    for i in range(60):
        r = c.post(BASE + "/api/register",
                   json={"username": f"user_rl_{i}", "password": "pass1234"})
        if r.status_code == 429:
            got_429 = True
            break
    check("注册超限返回 429", got_429, f"循环 {i + 1} 次未触发")
    r = c.post(BASE + "/api/register",
               json={"username": "user_rl_extra", "password": "pass1234"})
    check("窗口内继续注册仍 429", r.status_code == 429, f"got {r.status_code}")

    # ===== 23. 摘要记忆：溢出窗口的对话滚动压缩，注入后续上下文 =====
    # 窗口 20 条、每轮写入 2 条（用户+助手）：第 23 轮起溢出累积达阈值 6 条，
    # 触发 LLM 滚动摘要；此后摘要以 system 消息持续注入对话上下文。
    # 填充话术避开 mock 全部分派标记词（分析/记忆测试/总编等）。
    fill_ok = True
    for i in range(1, 27):
        ev = sse_post("/api/chat",
                      {"content": f"闲聊填充第{i}轮", "session_id": "e2e_a8"},
                      token=token_a)
        if not any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev):
            fill_ok = False
            break
    check("超窗填充 26 轮普通对话均正常结束（摘要链路不阻塞主流程）", fill_ok)
    ev = sse_post("/api/chat",
                  {"content": "记忆测试摘要验证", "session_id": "e2e_a8"}, token=token_a)
    reply = "".join(texts_of(ev, "token"))
    check("溢出内容触发滚动摘要（上下文含 1 条系统消息）",
          "系统消息 1 条" in reply, reply[:100])
    check("摘要内容真实到达模型（含固定摘要标记）",
          "含滚动摘要：是" in reply, reply[:100])
    check("摘要注入后对话仍正常收尾",
          any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev),
          reply[:100])

    # ===== 24. 商品实物图片：采集数据图片 URL 下载嵌入报告（需求计划 1.2） =====
    # mock 兜底商品 tags 携带本机 /images/ URL → 报告节点下载落盘 →
    # md 相对路径引用 → zip 打包 → PDF base64 内嵌。
    # 第 21 节 SKILL 分析停在决策点，任务仍占用 user_a 唯一活跃名额，
    # 先硬终止释放（同时覆盖 terminate 对 running 任务的语义）。
    r = c.post(BASE + "/api/chat/terminate",
               json={"session_id": "e2e_a10"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("终止残留 SKILL 分析释放活跃任务名额", r.status_code == 200, r.text)
    import io as _io
    import zipfile as _zipfile
    ev = sse_post("/api/chat",
                  {"content": "商品图片测试男装分析", "session_id": "e2e_a11"}, token=token_a)
    check("商品图分析正常到达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a11", "action": "confirm"}, token=token_a)
    rp9 = next((d for e, d in ev if e == "report_ready"), {})
    check("商品图分析确认后生成报告", bool(rp9.get("markdown_url")), str(ev)[-200:])
    r = c.get(BASE + rp9.get("markdown_url", ""),
              headers={"Authorization": f"Bearer {token_a}"})
    md9 = r.text if r.status_code == 200 else ""
    img_refs = re.findall(r"!\[[^\]]*\]\(([^)]+_img_[^)]+\.(?:png|jpg|webp))\)", md9)
    check("报告含商品图片展示小节且引用 >=1 张图",
          "商品图片展示" in md9 and len(img_refs) >= 1,
          f"status={r.status_code}, refs={img_refs}")
    r = c.get(BASE + rp9.get("markdown_url", "").replace("/download/md", "/download/zip"),
              headers={"Authorization": f"Bearer {token_a}"})
    img_in_zip = []
    if r.status_code == 200 and r.content[:2] == b"PK":
        img_in_zip = [n for n in _zipfile.ZipFile(_io.BytesIO(r.content)).namelist()
                      if "_img_" in n]
    check("商品图片随 zip 打包（zip 内含 _img_ 文件）", len(img_in_zip) >= 1,
          f"status={r.status_code}, names={img_in_zip}")
    pdf_url9 = rp9.get("pdf_url", "")
    r = c.get(BASE + pdf_url9) if pdf_url9 else None
    check("PDF 可下载（或环境未装 weasyprint 时 pdf_url 为空）",
          r is None or (r.status_code == 200 and r.content[:4] == b"%PDF"),
          f"status={getattr(r, 'status_code', None)}")
    # 并行下载验证：mock 图片端点统计在途请求峰值，串行实现峰值恒为 1
    mock_base = f"http://127.0.0.1:{os.environ.get('E2E_MOCK_PORT', '9377')}"
    r = c.get(f"{mock_base}/images/stats")
    stats9 = r.json() if r.status_code == 200 else {}
    check("商品图片并发下载（在途请求峰值 >=2）",
          stats9.get("max_concurrent", 0) >= 2, f"stats={stats9}")

    # ===== 25. 断连恢复：分析中断开连接 → 任务终态化 + 会话如实报告 =====
    # 缺陷行为：断连后 SSE 生成器被取消但无清理，任务永久 running 占死
    # 唯一活跃名额，会话端点谎报 idle，前端无恢复出口。
    import time as _time
    sid25 = "e2e_a12"
    with httpx.stream("POST", BASE + "/api/chat",
                      json={"content": "断连恢复测试分析", "session_id": sid25},
                      headers={"Authorization": f"Bearer {token_a}"},
                      timeout=httpx.Timeout(60, connect=10)) as resp:
        n_events = 0
        for line in resp.iter_lines():
            if line.startswith("event: "):
                n_events += 1
            if n_events >= 2:
                break  # 主动断开（模拟刷新/断网）
    # 轮询等待服务端感知断连并终态化（uvicorn 取消是异步的）
    t25 = None
    for _ in range(20):
        _time.sleep(0.5)
        r = c.get(BASE + "/api/tasks", headers={"Authorization": f"Bearer {token_a}"})
        t25 = next((t for t in r.json().get("tasks", [])
                    if t.get("product_name", "").startswith("断连恢复测试")), None)
        if t25 and t25.get("status") == "terminated":
            break
    check("断连后任务自动终态化（terminated，释放活跃名额）",
          t25 is not None and t25.get("status") == "terminated", str(t25))
    r = c.get(BASE + f"/api/chat/session/{sid25}",
              headers={"Authorization": f"Bearer {token_a}"})
    check("断连后会话端点如实报告 interrupted（不再谎报 idle）",
          r.status_code == 200 and r.json().get("state") == "interrupted", r.text)
    # 终态化后新分析不再被活跃名额阻塞（模拟前端轮转会话后的新请求）
    ev = sse_post("/api/chat",
                  {"content": "断连后新分析", "session_id": "e2e_a13"}, token=token_a)
    check("断连终态化后新分析可达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])

    # ===== 26. 删除任务状态守卫：进行中任务不可删（防孤儿文件与并发图） =====
    # 缺陷行为：删除 running 任务不停止执行中的图——完成时 update_task
    # 命中 0 行，报告文件已移入用户目录而无任务记录（孤儿），且行被删后
    # 每用户单活跃唯一索引失效、可双图并发。
    # 前置清理：第 25 节的分析停在决策点，占住用户活跃名额
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a13"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("删除守卫前置：第 25 节决策点分析已终止", r.status_code == 200, r.text)
    ev = sse_post("/api/chat",
                  {"content": "删除守卫测试分析", "session_id": "e2e_a14"}, token=token_a)
    check("删除守卫：分析到达概览（任务进行中）",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    gid = next((d.get("task_id") for e, d in ev
                if e == "task_status" and d.get("task_id")), None)
    check("删除守卫：拿到进行中任务 ID", bool(gid), str(ev)[-200:])
    r = c.delete(BASE + f"/api/tasks/{gid}", headers={"Authorization": f"Bearer {token_a}"})
    check("进行中任务删除被拒（409）",
          r.status_code == 409 and "终止" in r.json().get("detail", ""), r.text)
    r = c.post(BASE + "/api/chat/terminate", json={"session_id": "e2e_a14"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("删除守卫：终止后任务转 terminated",
          r.status_code == 200 and r.json().get("status") == "terminated", r.text)
    r = c.delete(BASE + f"/api/tasks/{gid}", headers={"Authorization": f"Bearer {token_a}"})
    check("终态任务可删除", r.status_code == 200, r.text)
    r = c.get(BASE + "/api/tasks?page_size=100", headers={"Authorization": f"Bearer {token_a}"})
    check("删除后任务列表不再包含该任务",
          all(t.get("id") != gid for t in r.json().get("tasks", [])), r.text[:200])

    # ===== 27. 删除任务文件清理：终态任务删除后报告文件不滞留磁盘 =====
    # 文件生命周期随任务记录：删除只删记录会让 md/pdf/图表/商品图永留
    # 用户目录（不可达不可清理）；删除成功后应同步 best-effort 清理。
    ev = sse_post("/api/chat",
                  {"content": "文件清理测试分析", "session_id": "e2e_a15"}, token=token_a)
    check("文件清理：分析到达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    ev = sse_post("/api/chat/decide",
                  {"session_id": "e2e_a15", "action": "confirm"}, token=token_a)
    check("文件清理：确认生成报告",
          any(e == "report_ready" for e, d in ev), str(ev)[-200:])
    r = c.get(BASE + "/api/tasks?page_size=100", headers={"Authorization": f"Bearer {token_a}"})
    t27 = next((t for t in r.json().get("tasks", [])
                if t.get("product_name", "").startswith("文件清理测试")), None)
    check("文件清理：拿到完成任务及报告路径",
          t27 is not None and t27.get("report_md_path"), str(t27)[:200])
    md_file = Path(t27["report_md_path"]) if t27 else None
    check("文件清理：删除前报告文件在盘",
          md_file is not None and md_file.is_file(), str(md_file))
    r = c.delete(BASE + f"/api/tasks/{t27['id']}", headers={"Authorization": f"Bearer {token_a}"})
    check("文件清理：删除终态任务成功", r.status_code == 200, r.text)
    # 按 stem 前缀检查零残留：md/pdf/图表 _chart_*/商品图 _img_* 同前缀
    leftovers = sorted(str(p) for p in md_file.parent.glob(md_file.stem + "*") if p.is_file())
    check("文件清理：删除后报告与配套图片零残留",
          not leftovers, f"leftovers={leftovers}")

    # ===== 28. 匿名聊天限流 + chat/decide/terminate/session 入参钳制 =====
    # /api/chat 对匿名请求按 IP 固定窗口限频（CHAT_ANON_RATE_LIMIT，runner
    # 设 5）：先限流后校验——未超限的超长消息返回 400，超限后一律 429；
    # 认证用户同 IP 不受限。置于末节：套件前部匿名用量仅第 4 节 1 次。
    limit = int(os.environ.get("CHAT_ANON_RATE_LIMIT", "30"))
    codes = []
    for _ in range(limit + 2):
        r = c.post(BASE + "/api/chat",
                   json={"content": "超" * 8001, "session_id": "e2e_rl"})
        codes.append(r.status_code)
    check("匿名限流：未超限返回 400（先限流后校验）",
          codes[0] == 400, str(codes))
    check("匿名限流：超限后返回 429",
          codes[-1] == 429 and 429 in codes, str(codes))
    check("匿名限流：400→429 单调转换（无放行回跳）",
          set(codes) <= {400, 429} and codes == sorted(codes),
          str(codes))
    r = c.post(BASE + "/api/chat", json={"content": "你好", "session_id": "e2e_rl"})
    check("匿名限流：超限后正常匿名消息也 429",
          r.status_code == 429 and "频繁" in r.json().get("detail", ""), r.text[:200])
    ev = sse_post("/api/chat", {"content": "你好", "session_id": "e2e_rl_auth"}, token=token_a)
    check("匿名限流：认证用户同 IP 不受限",
          any(e == "done" and d.get("intent") == "normal_chat" for e, d in ev), str(ev)[-200:])
    r = c.post(BASE + "/api/chat/decide",
               json={"session_id": "e2e_rl", "action": "reject", "feedback": "超" * 8001},
               headers={"Authorization": f"Bearer {token_a}"})
    check("decide 钳制：超长 feedback 返回 400",
          r.status_code == 400 and "反馈内容过长" in r.json().get("detail", ""), r.text[:200])
    r = c.post(BASE + "/api/chat/decide",
               json={"session_id": "s" * 65, "action": "confirm"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("decide 钳制：超长 session_id 返回 400",
          r.status_code == 400 and "会话标识过长" in r.json().get("detail", ""), r.text[:200])
    r = c.post(BASE + "/api/chat/terminate",
               json={"session_id": "s" * 65, "action": "terminate"},
               headers={"Authorization": f"Bearer {token_a}"})
    check("terminate 钳制：超长 session_id 返回 400",
          r.status_code == 400 and "会话标识过长" in r.json().get("detail", ""), r.text[:200])
    # session 查询端点同规格：path 参数进 aget_state thread_id 与任务表查询，
    # 钳制与三个兄弟端点对齐（置于鉴权前）
    r = c.get(BASE + "/api/chat/session/" + "s" * 65,
              headers={"Authorization": f"Bearer {token_a}"})
    check("session 钳制：超长 session_id 返回 400",
          r.status_code == 400 and "会话标识过长" in r.json().get("detail", ""), r.text[:200])

    # ===== 29. 决策并发守卫：同一 interrupt 只允许一次 resume =====
    # 并发 decide（双击/双端）都通过 snapshot.next 检查会各自 resume 同一
    # 中断——同一分析双跑、双份报告文件。会话级锁串行化后，后到者重读
    # 快照落入"不在等待决策"分支，仅一份报告落盘。
    ev = sse_post("/api/chat",
                  {"content": "并发决策守卫分析", "session_id": "e2e_a16"}, token=token_a)
    check("并发守卫：分析到达概览",
          any(e == "overview" for e, d in ev), str(ev)[-200:])
    report_root = Path(os.environ.get("E2E_REPORT_DIR", ""))
    md_before = sum(1 for _ in report_root.rglob("*.md"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(sse_post, "/api/chat/decide",
                         {"session_id": "e2e_a16", "action": "confirm"}, token_a)
        f2 = pool.submit(sse_post, "/api/chat/decide",
                         {"session_id": "e2e_a16", "action": "confirm"}, token_a)
        ev1, ev2 = f1.result(), f2.result()
    ok1 = any(e == "report_ready" for e, d in ev1)
    ok2 = any(e == "report_ready" for e, d in ev2)
    check("并发守卫：恰好一次 resume 成功出报告",
          ok1 != ok2, f"ok1={ok1} ok2={ok2}")
    rejected = [ev for ev in (ev1, ev2)
                if any(e == "error" and "等待决策" in d.get("content", "") for e, d in ev)]
    check("并发守卫：另一请求被拒（不在等待决策）",
          len(rejected) == 1, str(rejected)[:300])
    md_after = sum(1 for _ in report_root.rglob("*.md"))
    check("并发守卫：仅生成一份报告文件（无双跑产物）",
          md_after - md_before == 1, f"md {md_before} -> {md_after}")

    # ===== 30. 双用户并发分析：图表生成线程安全 + 多用户并发路径回归 =====
    # pyplot 全局状态非线程安全而图表生成在 to_thread 中执行——两个用户
    # 并发分析并并发确认时两次报告生成真实并发，是图表锁的覆盖路径。
    # 用户 B 复用配额打满前已注册的 e2e_user_retry（第 22 节已打满注册
    # 限流，此处再注册必然 429）；其历史任务均已终态，活跃名额空闲
    r = c.post(BASE + "/api/login", json={"username": "e2e_user_retry", "password": "pass1234"})
    token_b = r.json().get("token", "")
    check("双用户并发：用户 B 登录（复用既有账号）", bool(token_b), r.text[:200])
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(sse_post, "/api/chat",
                         {"content": "并发用户A爆款分析", "session_id": "e2e_ca"}, token_a)
        fb = pool.submit(sse_post, "/api/chat",
                         {"content": "并发用户B趋势分析", "session_id": "e2e_cb"}, token_b)
        ev_a, ev_b = fa.result(), fb.result()
    check("双用户并发：用户 A 到达概览",
          any(e == "overview" for e, d in ev_a), str(ev_a)[-200:])
    check("双用户并发：用户 B 到达概览",
          any(e == "overview" for e, d in ev_b), str(ev_b)[-200:])
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(sse_post, "/api/chat/decide",
                         {"session_id": "e2e_ca", "action": "confirm"}, token_a)
        fb = pool.submit(sse_post, "/api/chat/decide",
                         {"session_id": "e2e_cb", "action": "confirm"}, token_b)
        ev_a, ev_b = fa.result(), fb.result()
    ok_a = any(e == "report_ready" for e, d in ev_a)
    ok_b = any(e == "report_ready" for e, d in ev_b)
    check("双用户并发：并发确认各自出报告（A/B 均成功）", ok_a and ok_b,
          f"A={str(ev_a)[-120:]} B={str(ev_b)[-120:]}")

    # ===== 汇总 =====
    failed = [n for n, ok in results if not ok]
    print(f"\n===== 结果：{len(results) - len(failed)}/{len(results)} 通过 =====")
    if failed:
        print("失败项：", failed)
        sys.exit(1)


if __name__ == "__main__":
    main()

"""E2E mock：OpenAI 兼容 LLM 服务（阿里百炼替身）

行为设计：
- /v1/chat/completions 前 6 次请求返回 429（耗尽 openai SDK 内部 2 次重试后，
  仍能让 app 层的限流退避重试逻辑生效：第 3 次应用层尝试起放行）
- 按 prompt 特征分发响应，覆盖：意图识别 / 参数提取 / 数据兜底生成 /
  查询改写 / 12 维分析 / 质量审核（首轮故意不通过）/ 概览 / 报告
- /v1/embeddings 返回 1024 维固定向量
"""
import base64
import json
import os
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

app = FastAPI()
state = {"chat_requests": 0, "quality_reviews": 0,
         "img_in_flight": 0, "img_max_concurrent": 0}

MOCK_PORT = int(os.environ.get("E2E_MOCK_PORT", "9377"))
# 1x1 透明 PNG，供商品图片下载链路（需求计划 1.2）
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def intent_of(prompt: str) -> str:
    m = re.search(r"用户输入：(.+)", prompt)
    user_input = m.group(1).strip() if m else ""
    if "分析" in user_input:
        # SKILL 命中分支：模拟 LLM 在意图识别时按名称匹配到预设模板
        skill = "爆款挖掘" if "爆款挖掘" in user_input else None
        return json.dumps(
            {"intent": "product_analysis", "confidence": 0.95, "skill": skill},
            ensure_ascii=False,
        )
    return json.dumps({"intent": "normal_chat", "confidence": 0.9}, ensure_ascii=False)


def params_of(prompt: str) -> str:
    m = re.search(r"用户请求：(.+)", prompt)
    product = (m.group(1).strip() if m else "男式衬衫")[:20]
    if "维度字符串测试" in prompt:
        # schema 防御验证：LLM 把数组字段返回为字符串的畸形形态
        # （缺陷行为下 analyzer 会按字符 fan-out 出 6 个单字维度）
        return json.dumps({
            "product": product,
            "platforms": "淘宝",
            "dimensions": "价格带,配色",
            "time_range": "近30天",
            "custom_start": None,
            "custom_end": None,
        }, ensure_ascii=False)
    return json.dumps({
        "product": product,
        "platforms": ["全网"],
        "dimensions": ["爆款", "价格带", "配色"],
        "time_range": "近30天",
        "custom_start": None,
        "custom_end": None,
    }, ensure_ascii=False)


def products() -> list:
    return [
        {"name": f"测试衬衫A{i}", "price": 99.0 + i * 120, "category": "男装",
         "material": "纯棉", "color": ["白", "蓝", "灰"][i % 3], "style": "商务",
         "target_audience": "男性", "description": f"mock 商品{i}",
         "tags": ["爆款", "夏季", f"http://127.0.0.1:{MOCK_PORT}/images/mock_{i}.png"]}
        for i in range(5)
    ]


def answer_for(prompt: str, messages: list | None = None) -> str:
    if "意图识别器" in prompt:
        return intent_of(prompt)
    if "对话摘要器" in prompt:
        # 滚动摘要分支（须先于"记忆测试"判断：摘要 prompt 内嵌被裁掉的
        # 溢出消息，其中可能包含"记忆测试"字样）。固定文本带独特标记
        # "滚动摘要已生效"，供记忆回声检测摘要是否真的进入模型上下文。
        return "滚动摘要已生效：早期对话为多轮填充消息，无新增偏好与结论。"
    if "提取商品分析参数" in prompt:
        return params_of(prompt)
    if "生成合理的模拟商品数据" in prompt:
        return json.dumps(products(), ensure_ascii=False)
    if "商品向量检索的格式" in prompt:
        return "男式衬衫 爆款"
    if "记忆测试" in prompt and messages is not None:
        # 短期/摘要记忆验证：回显模型实际收到的上下文构成（总条数 / 助手消息
        # 条数 / 系统消息条数 / 是否含滚动摘要），供 e2e 断言"超窗裁剪后上下文
        # 有界、溢出内容经摘要仍可达模型"
        n_assistant = sum(1 for m in messages if m.get("role") == "assistant")
        n_system = sum(1 for m in messages if m.get("role") == "system")
        has_summary = any("滚动摘要已生效" in str(m.get("content", "")) for m in messages)
        return (f"记忆回声：上下文 {len(messages)} 条，助手消息 {n_assistant} 条，"
                f"系统消息 {n_system} 条，含滚动摘要：{'是' if has_summary else '否'}")
    if "质量审核专家" in prompt:
        state["quality_reviews"] += 1
        if state["quality_reviews"] == 1:
            # 首轮故意不通过，触发 quality_review → data_collector 回退分支
            return json.dumps({
                "passed": False, "score": 55,
                "issues": [{"severity": "medium", "description": "mock: 首轮不通过"}],
                "missing_dimensions": [], "suggestions": ["mock 改进建议"],
            }, ensure_ascii=False)
        if "审核畸形测试" in prompt and not state.get("malformed_review_done"):
            # 审核畸形子分支：字段以失效形态返回——passed 为字符串 "false"
            # （真值为真，缺陷行为下误判通过→采集仅 1 次）、score 为字符串
            # （缺陷行为下日志 %d 抛异常被 except 吞掉绕过质量门）、issues/
            # suggestions 为字符串（缺陷行为下 dict.get 对字符串项崩溃）。
            # 重审放行正常通过，验证畸形形态被判不通过并触发重采集。
            state["malformed_review_done"] = True
            return json.dumps({
                "passed": "false", "score": "55",
                "issues": "mock: 字符串形态问题",
                "suggestions": "mock: 字符串形态建议",
                "missing_dimensions": None,
            }, ensure_ascii=False)
        return json.dumps({"passed": True, "score": 88, "issues": [],
                           "missing_dimensions": [], "suggestions": []}, ensure_ascii=False)
    if "总编" in prompt:
        if "概览畸形测试" in prompt:
            # 概览畸形子分支：数组/对象/标量字段以失效形态返回——key_findings
            # 为字符串（缺陷行为下前端 forEach 抛 TypeError 中断 SSE 流）、
            # dimension_summaries 为 "维度: 结论" 列表（缺陷行为下逐字符渲染）、
            # title/summary 为数字与 null，验证节点侧 schema 防御全部规范化
            return json.dumps({
                "title": 12345,
                "summary": None,
                "key_findings": "发现一：字符串形态,发现二：畸形输出",
                "dimension_summaries": ["爆款: 字符串列表形态", "价格带: 100-400 元"],
            }, ensure_ascii=False)
        return json.dumps({
            "title": "男式衬衫市场分析概览",
            "summary": "mock 概览摘要：市场平稳增长，价格带集中在 100-400 元。",
            "key_findings": ["发现一：基础款销量占比最高", "发现二：纯棉材质为主流",
                             "发现三：价格带 100-400 元竞争最激烈"],
            "dimension_summaries": {"爆款": "基础款是爆款主力", "价格带": "100-400 元为主",
                                    "配色": "白蓝灰为主流"},
        }, ensure_ascii=False)
    if "撰写专家" in prompt:
        return "# 男式衬衫 市场分析报告\n\n## 一、核心发现\n\nmock 报告正文，含数据支撑。\n"
    if "维度进行深入分析" in prompt or "重新从" in prompt:
        m = re.search(r'从"(.+?)"维度', prompt)
        dim = m.group(1) if m else "未知"
        return f"【{dim}维度分析】mock 分析结论：该维度表现平稳，有数据支撑。"
    return "mock 默认回复"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    state["chat_requests"] += 1
    if state["chat_requests"] <= 6:
        return JSONResponse(
            status_code=429,
            content={"error": {"message": "mock rate limited", "code": "rate_limit_exceeded"}},
        )
    body = await request.json()
    content = answer_for(body["messages"][-1]["content"], body.get("messages") or [])
    if body.get("stream"):
        def gen():
            for i in range(0, len(content), 8):
                chunk = {"choices": [{"delta": {"content": content[i:i + 8]}}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "id": "mock", "object": "chat.completion", "created": 0,
        "model": body.get("model", "mock"),
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@app.get("/images/stats")
async def image_stats():
    """图片端点并发统计（路由须先于 /images/{name} 注册，否则被吞）"""
    return {"max_concurrent": state["img_max_concurrent"]}


@app.get("/images/{name}")
async def image(name: str):
    """商品图片端点：tags 携带的图片 URL 指向此处，验证下载嵌入链路。

    统计在途请求峰值供 e2e 断言并行下载（串行下载峰值恒为 1）；
    sleep 让出事件循环制造重叠窗口——无 await 的 handler 不会交错执行。
    """
    state["img_in_flight"] += 1
    state["img_max_concurrent"] = max(state["img_max_concurrent"], state["img_in_flight"])
    try:
        import asyncio
        await asyncio.sleep(0.05)
    finally:
        state["img_in_flight"] -= 1
    return Response(content=TINY_PNG, media_type="image/png")


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    return {"object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.01] * 1024}],
            "model": "mock-embedding",
            "usage": {"prompt_tokens": 1, "total_tokens": 1}}


if __name__ == "__main__":
    import uvicorn
    import os

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("E2E_MOCK_PORT", "9377")), log_level="warning")

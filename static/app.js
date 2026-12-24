/**
 * 商品分析 Agent — 前端应用脚本
 *
 * 功能：
 * - SSE 流式通信（取代 WebSocket）
 * - 左侧对话区 + 右侧分析侧边栏
 * - 流式消息展示
 * - 分析进度跟踪与概览确认
 * - 报告下载
 * - 暗色模式切换
 */

// ==================== 状态管理 ====================

const STATE = {
  sessionId: null,
  isProcessing: false,
  pendingDecision: null,   // 'confirm' | 'reject' | 'terminate'：决策请求已发出、未确认
  currentStreamMsg: null,
  currentAbort: null,      // 当前 SSE 请求的 AbortController（分析中终止用）
  currentStreamKind: null, // 当前流类型 'chat' | 'decide'：流结束兜底按其分类复位（onStreamEnd）
  tokenBuffer: '',         // 流式 token 缓冲，rAF 节流后一次性写入
  scrollPinned: true,      // 用户是否停留在聊天底部（上滑查看历史时不强制滚底）
  overviewData: null,
  reportUrls: { md: '', mdName: '', pdf: '', pdfName: '' },
  analysisProgress: [],
  analysisUiShown: false,  // 本次消息流是否已亮出分析侧边栏（闲聊不亮，见 ensureAnalysisSidebar）
  steps: [
    { id: 'params', label: '分析请求参数' },
    { id: 'collect', label: '采集商品数据' },
    { id: 'analyze', label: '多维度分析' },
    { id: 'review', label: '质量审核' },
    { id: 'overview', label: '生成分析概览' },
  ],
};

// ==================== 会话管理 ====================

function getSessionId() {
  if (!STATE.sessionId) {
    // 优先从 sessionStorage 恢复（刷新页面后会话不丢，服务重启后可恢复决策界面）
    STATE.sessionId = sessionStorage.getItem('agent_session_id') ||
      's_' + Date.now() + '_' + Math.random().toString(36).substr(2, 6);
    sessionStorage.setItem('agent_session_id', STATE.sessionId);
  }
  return STATE.sessionId;
}

function getToken() {
  return localStorage.getItem('agent_token');
}

// ==================== 会话恢复 ====================

async function restoreSession() {
  // 页面刷新/服务重启后，检查上次会话是否停在"等待决策"，是则重建决策卡片
  const token = getToken();
  const sessionId = sessionStorage.getItem('agent_session_id');
  if (!token || !sessionId) return;
  STATE.sessionId = sessionId;

  try {
    const resp = await fetch(`/api/chat/session/${sessionId}`, {
      headers: { 'Authorization': `Bearer ${token}` },
    });
    if (!resp.ok) return; // 401/403/无会话 → 不恢复
    const data = await resp.json();

    if (data.state === 'waiting_decision' && data.overview &&
        Object.keys(data.overview).length) {
      hideWelcome();
      STATE.overviewData = data.overview;
      showOverview(data.overview);
      setProcessing(false);
      // 分析仍在等待决策，输入区保持禁用，与收到 overview 事件后的状态一致
      document.getElementById('inputBox').disabled = true;
      document.getElementById('sendBtn').disabled = true;
      addMessage('检测到未完成的分析，请在右侧查看概览并做出决策。', 'system');
    } else if (data.state === 'completed') {
      addMessage('上次分析已完成，可在任务列表中查看和下载报告。', 'system');
    } else if (data.state === 'interrupted') {
      // 分析在执行中被中断（刷新/断网/服务重启）：任务已终态化，轮转新会话
      addMessage('上次分析在执行中被中断，任务已自动终止，可以直接发起新请求。', 'system');
      STATE.sessionId = Date.now().toString(36) + '_' + Math.random().toString(36).substr(2, 6);
      sessionStorage.setItem('agent_session_id', STATE.sessionId);
    }
  } catch (e) {
    console.warn('[restore] 会话状态恢复失败:', e);
  }
}

// ==================== SSE 流式请求 ====================

async function sseFetch(url, body) {
  const token = getToken();
  let resp;
  STATE.currentAbort = new AbortController();
  // 流类型标记：onStreamEnd 据此区分闲聊/分析流与决策流，异常断流时按类兜底
  STATE.currentStreamKind = url.endsWith('/decide') ? 'decide' : 'chat';
  try {
    resp = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
      },
      body: JSON.stringify(body),
      signal: STATE.currentAbort.signal,
    });
  } catch (e) {
    if (e && e.name === 'AbortError') {
      // 主动中止（如分析中终止），不算错误
      onStreamEnd();
      return;
    }
    console.error('[SSE] 网络错误:', e);
    handleMessage({ type: 'error', content: '网络连接失败，请检查网络后重试' });
    return;
  }

  if (!resp.ok) {
    // 401 统一处理：清 token 跳登录页（带回跳地址）
    if (resp.status === 401 && typeof handle401 === 'function') {
      handle401();
      return;
    }
    let detail = '请求失败';
    try {
      const err = await resp.json();
      detail = err.detail || detail;
    } catch (_) { /* ignore */ }
    handleMessage({ type: 'error', content: detail });
    return;
  }

  if (!resp.body) {
    handleMessage({ type: 'error', content: '浏览器不支持流式读取' });
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let currentEvent = '';

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.startsWith('event: ')) {
          currentEvent = line.slice(7).trim();
        } else if (line.startsWith('data: ')) {
          try {
            const msg = JSON.parse(line.slice(6));
            msg.type = currentEvent;
            handleMessage(msg);
          } catch (e) {
            console.error('[SSE] 解析错误:', e);
          }
        }
        // 空行表示事件结束
        if (line === '') {
          currentEvent = '';
        }
      }
    }
  } catch (e) {
    if (e && e.name === 'AbortError') {
      onStreamEnd();
      return;
    }
    console.error('[SSE] 读取流错误:', e);
    handleMessage({ type: 'error', content: '网络中断，本次回复未完成，请重试' });
  }
  onStreamEnd();
}

// ==================== 消息分发 ====================

function handleMessage(msg) {
  const input = document.getElementById('inputBox');
  const sendBtn = document.getElementById('sendBtn');

  switch (msg.type) {

    case 'token':
      // 流式 token：先入缓冲，rAF 节流后一次性写入（避免逐 token O(n²) 重排）
      if (!STATE.currentStreamMsg) {
        hideWelcome();
        STATE.currentStreamMsg = addMessage('', 'assistant streaming');
      }
      STATE.tokenBuffer += msg.content;
      scheduleTokenFlush();
      break;

    case 'done':
      // 流式结束：先同步刷出残余缓冲再收尾（rAF 可能尚未触发）
      flushTokenBuffer();
      if (STATE.currentStreamMsg) {
        STATE.currentStreamMsg.classList.remove('streaming');
        STATE.currentStreamMsg = null;
      }
      removeTyping();
      if (msg.intent === 'normal_chat') {
        // 闲聊兜底复位：确保没有分析 UI 残留（终止按钮被点会经后端兜底
        // 误杀同用户其他会话的分析，进度/参数卡则是假进度）
        hideStopButton();
        document.getElementById('analysisProgress').style.display = 'none';
        document.getElementById('analysisParams').style.display = 'none';
        setProcessing(false);
        input.disabled = false;
        sendBtn.disabled = false;
        input.focus();
      }
      break;

    case 'status':
      // 状态提示
      ensureAnalysisSidebar();
      removeTyping();
      if (STATE.pendingDecision) {
        // 决策请求已被后端接受，收起概览卡并清空反馈框
        STATE.pendingDecision = null;
        setDecisionBusy(false);
        document.getElementById('overviewCard').style.display = 'none';
        document.getElementById('feedbackInput').value = '';
      }
      break;

    case 'stage':
      // 阶段推进事件：由后端显式驱动进度条，替代中文子串匹配
      ensureAnalysisSidebar();
      removeTyping();
      advanceToStep(msg.step);
      break;

    case 'params':
      // 后端真实分析参数推送（含 SKILL 预设覆盖结果）
      ensureAnalysisSidebar();
      renderParams(msg);
      break;

    case 'dimension':
      // 维度级进度事件：逐维度点亮清单
      ensureAnalysisSidebar();
      renderDimensionProgress(msg);
      break;

    case 'overview':
      // 概览就绪
      removeTyping();
      STATE.overviewData = msg.data;
      STATE.pendingDecision = null;
      setDecisionBusy(false);
      hideStopButton();
      if (getToken()) {
        showOverview(msg.data);
        setProcessing(false);
        input.disabled = true;
        sendBtn.disabled = true;
      } else {
        setProcessing(false);
        input.disabled = false;
        sendBtn.disabled = false;
        input.focus();
      }
      break;

    case 'report_ready':
      // 报告就绪
      removeTyping();
      STATE.pendingDecision = null;
      setDecisionBusy(false);
      hideStopButton();
      if (getToken()) {
        showReportPanel(msg);
      } else {
        setProcessing(false);
        input.disabled = false;
        sendBtn.disabled = false;
        input.focus();
      }
      break;

    case 'error':
      removeTyping();
      hideStopButton();
      // 收尾未完成的流式消息：先刷出已收到的部分文本再摘 streaming 样式
      flushTokenBuffer();
      if (STATE.currentStreamMsg) {
        STATE.currentStreamMsg.classList.remove('streaming');
        STATE.currentStreamMsg = null;
      }
      if (STATE.pendingDecision) {
        // 决策请求失败：恢复概览卡，用户可重试或终止
        restoreDecisionCard();
        addMessage('❌ ' + msg.content, 'error');
        break;
      }
      addMessage('❌ ' + msg.content, 'error');
      setProcessing(false);
      input.disabled = false;
      sendBtn.disabled = false;
      break;

    case 'task_status':
      // 任务状态更新（仅当 task list 可见时刷新）。分析期间事件密集
      // 到达（创建/running/进度…），尾沿去抖 300ms 合并为一次全页重建，
      // 与 8 秒轮询叠加时不放大请求量
      if (document.getElementById('taskListCard').style.display !== 'none') {
        if (_taskStatusRefreshTimer) clearTimeout(_taskStatusRefreshTimer);
        _taskStatusRefreshTimer = setTimeout(() => {
          _taskStatusRefreshTimer = null;
          renderTaskList();
        }, 300);
      }
      break;

    case 'terminated':
      // 图侧自动终止（如 reject 达最大迭代上限）：任务已同步为 terminated，
      // 复位侧边栏与输入区，与 decide 终止流结束的收尾保持一致
      removeTyping();
      hideStopButton();
      // 先刷出残余缓冲再收尾流式消息（与 done/error 同理）
      flushTokenBuffer();
      if (STATE.currentStreamMsg) {
        STATE.currentStreamMsg.classList.remove('streaming');
        STATE.currentStreamMsg = null;
      }
      STATE.pendingDecision = null;
      setDecisionBusy(false);
      resetSidebar();
      setProcessing(false);
      addMessage('⏹ ' + (msg.content || '分析已终止'), 'system');
      document.getElementById('inputBox').disabled = false;
      document.getElementById('sendBtn').disabled = false;
      document.getElementById('inputBox').focus();
      break;

    case 'task_list':
      // 任务列表数据（由 tasks.js 处理）
      break;
  }
}

// ==================== 发送消息 ====================

function sendMessage() {
  const input = document.getElementById('inputBox');
  const content = input.value.trim();
  if (!content || STATE.isProcessing) return;

  // 重置界面
  document.getElementById('overviewCard').style.display = 'none';
  document.getElementById('reportCard').style.display = 'none';
  hideWelcome();

  // 分析侧边栏不预置：普通闲聊也会走这里，提前亮出"进度卡/参数占位/终止
  // 按钮"既留下假进度残留，终止按钮还会经后端兜底误杀同用户其他会话的
  // 分析。改为等首个分析事件到达时再亮出（ensureAnalysisSidebar）
  STATE.analysisUiShown = false;
  document.getElementById('analysisProgress').style.display = 'none';
  document.getElementById('analysisParams').style.display = 'none';

  addMessage(content, 'user');
  input.value = '';
  autoResize(input);
  autoScroll(true);  // 用户主动发言，强制滚到底部

  setProcessing(true);
  input.disabled = true;
  document.getElementById('sendBtn').disabled = true;

  // 新流开始前丢弃任何残留缓冲（异常路径未清空时防止拼进新消息开头）
  STATE.tokenBuffer = '';
  STATE.currentStreamMsg = null;
  addTyping();

  sseFetch('/api/chat', { content, session_id: getSessionId() });
}

function quickInput(text) {
  document.getElementById('inputBox').value = text;
  autoResize(document.getElementById('inputBox'));
  sendMessage();
}

// ==================== 用户决策 ====================

function setDecisionBusy(busy) {
  ['confirmBtn', 'rejectBtn', 'terminateBtn'].forEach(id => {
    const btn = document.getElementById(id);
    if (btn) btn.disabled = busy;
  });
  const feedback = document.getElementById('feedbackInput');
  if (feedback) feedback.disabled = busy;
}

function restoreDecisionCard() {
  // 决策失败后回到"等待决策"状态：概览卡恢复、输入区保持禁用
  STATE.pendingDecision = null;
  setDecisionBusy(false);
  STATE.isProcessing = false;
  removeTyping();
  if (STATE.overviewData) {
    showOverview(STATE.overviewData);
  }
}

function onStreamEnd() {
  const kind = STATE.currentStreamKind;
  STATE.currentStreamKind = null;

  // terminate 决策：后端不产生流事件，流结束即视为终止完成
  if (STATE.pendingDecision === 'terminate') {
    // 本地 abort 中断流：与 terminated 事件同理，先刷缓冲再收尾流式消息
    flushTokenBuffer();
    if (STATE.currentStreamMsg) {
      STATE.currentStreamMsg.classList.remove('streaming');
      STATE.currentStreamMsg = null;
    }
    STATE.pendingDecision = null;
    setDecisionBusy(false);
    removeTyping();
    addMessage('分析已终止，可以输入新请求。', 'system');
    resetSidebar();
    setProcessing(false);
    document.getElementById('inputBox').focus();
    return;
  }

  // confirm/reject 决策流被"干净断流"（200 + EOF、零事件：服务重启/代理
  // 空闲超时等）：onStreamEnd 是唯一收口，不兜底则决策按钮/反馈框/输入框
  // 永久禁用（isProcessing 恒 true），只能刷新页面。恢复决策卡等待重试。
  if (STATE.pendingDecision) {
    addMessage('⚠ 连接中断，本次决策未完成，请在下方重试。', 'system');
    restoreDecisionCard();
    return;
  }

  // 决策已被后端接受（status 事件清掉 pendingDecision）但终局事件前断流：
  // 服务端流被取消后任务会终态化为 terminated（chat.py 取消路径），前端
  // 对齐 terminated 事件复位语义，避免输入框永久禁用。
  // 正常路径不会误入此分支：所有终局事件（done/overview/report_ready/
  // error/terminated）都会先复位 isProcessing，EOF 时已为 false。
  if (kind === 'decide' && STATE.isProcessing) {
    flushTokenBuffer();
    if (STATE.currentStreamMsg) {
      STATE.currentStreamMsg.classList.remove('streaming');
      STATE.currentStreamMsg = null;
    }
    removeTyping();
    hideStopButton();
    resetSidebar();
    setProcessing(false);
    addMessage('⚠ 连接中断，处理未完成。可在任务列表查看结果，或重新发起分析。', 'system');
    document.getElementById('inputBox').disabled = false;
    document.getElementById('sendBtn').disabled = false;
    document.getElementById('inputBox').focus();
  }
}

function confirmAnalysis() {
  if (STATE.isProcessing) return;
  STATE.pendingDecision = 'confirm';
  setDecisionBusy(true);
  STATE.isProcessing = true;
  addMessage('已确认，正在生成详细报告...', 'system');
  addTyping();
  sseFetch('/api/chat/decide', {
    session_id: getSessionId(),
    action: 'confirm',
  });
}

function rejectAnalysis() {
  if (STATE.isProcessing) return;
  // 反馈允许为空：等价于"重新分析"（后端无反馈时按原始维度重跑）
  const feedbackEl = document.getElementById('feedbackInput');
  const feedback = feedbackEl.value.trim();
  STATE.pendingDecision = 'reject';
  setDecisionBusy(true);
  STATE.isProcessing = true;
  addMessage(feedback ? '已提交反馈，正在重新分析...' : '正在重新分析...', 'system');
  resetProgress();
  showStopButton();
  STATE.analysisUiShown = true;  // 决策重跑确定是分析：急切亮出，ensure 变为空操作
  addTyping();
  sseFetch('/api/chat/decide', {
    session_id: getSessionId(),
    action: 'reject',
    feedback,
  });
}

function terminateAnalysis() {
  if (STATE.isProcessing) return;
  if (!confirm('确定要终止当前分析吗？')) return;
  STATE.pendingDecision = 'terminate';
  setDecisionBusy(true);
  STATE.isProcessing = true;
  addMessage('正在终止当前分析...', 'system');
  sseFetch('/api/chat/decide', {
    session_id: getSessionId(),
    action: 'terminate',
  });
}

// 分析进行中（非决策阶段）的终止：中断 SSE 流 + 调用 REST 终止端点
async function terminateRunningAnalysis() {
  if (!confirm('确定要终止当前分析吗？')) return;
  addMessage('正在终止当前分析...', 'system');
  // 先中断本地流（服务端检测到断连会取消图执行），再同步任务状态
  if (STATE.currentAbort) {
    STATE.currentAbort.abort();
  }
  hideStopButton();
  resetSidebar();
  setProcessing(false);
  const input = document.getElementById('inputBox');
  input.disabled = false;
  document.getElementById('sendBtn').disabled = false;
  const token = getToken();
  let terminateOk = false;
  try {
    const resp = await fetch('/api/chat/terminate', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({ session_id: getSessionId(), action: 'terminate' }),
    });
    terminateOk = resp.ok;
  } catch (e) {
    console.warn('[terminate] 终止请求失败:', e);
  }
  // 终止即放弃该会话：本地流已中断（服务端检测到断连会取消图执行），
  // 轮转新 sessionId 避免后续请求与已清理的会话状态产生交集
  STATE.sessionId = Date.now().toString(36) + '_' + Math.random().toString(36).substr(2, 6);
  sessionStorage.setItem('agent_session_id', STATE.sessionId);
  if (terminateOk) {
    addMessage('分析已终止，可以输入新请求。', 'system');
  } else {
    // REST 终止失败：本地流虽已断开，任务状态未确认——不能谎报终止成功
    addMessage('⚠️ 本地已中断分析流，但服务端状态同步失败，任务可能仍在运行，请稍后在任务列表确认。', 'error');
  }
  input.focus();
}

function startNewAnalysis() {
  document.getElementById('reportCard').style.display = 'none';
  document.getElementById('overviewCard').style.display = 'none';
  resetSidebar();
  if (getToken()) {
    document.getElementById('taskListCard').style.display = 'block';
  }
  setProcessing(false);
  document.getElementById('inputBox').disabled = false;
  document.getElementById('sendBtn').disabled = false;
  STATE.sessionId = Date.now().toString(36) + '_' + Math.random().toString(36).substr(2, 6);
  sessionStorage.setItem('agent_session_id', STATE.sessionId);
  document.getElementById('inputBox').focus();
}

// ==================== 侧边栏：分析进度 ====================

// 首个分析专属事件到达时才亮出分析侧边栏（进度卡 + 终止按钮 + 参数占位）。
// advanceToStep 等渲染依赖 resetProgress 构建的步骤 DOM，故必须在各事件
// 分支的既有渲染之前调用
function ensureAnalysisSidebar() {
  if (STATE.analysisUiShown || !getToken()) return;
  STATE.analysisUiShown = true;
  resetProgress();
  showStopButton();
  showSidebarParams();
}

function resetProgress() {
  STATE.analysisProgress = [];
  document.getElementById('analysisProgress').style.display = 'block';
  const list = document.getElementById('progressList');
  list.innerHTML = '';
  STATE.steps.forEach((step, i) => {
    const div = document.createElement('div');
    div.className = 'progress-step' + (i === 0 ? ' active' : '');
    div.id = 'step_' + step.id;
    div.innerHTML = `
      <span class="step-dot" id="dot_${step.id}"></span>
      <span class="step-label">${step.label}</span>
    `;
    list.appendChild(div);
  });
  // 清空上一轮的维度进度
  const dimWrap = document.getElementById('dimensionProgress');
  if (dimWrap) dimWrap.style.display = 'none';
  const dimList = document.getElementById('dimensionList');
  if (dimList) dimList.innerHTML = '';
}

function advanceToStep(stepId) {
  // stage 事件驱动：stepId 之前的步骤全部标记完成，stepId 处于进行中。
  // 完全由后端显式事件推进，后端改文案不影响进度渲染
  const ids = STATE.steps.map(s => s.id);
  const idx = ids.indexOf(stepId);
  if (idx < 0) return;  // 'report' 等未在侧边栏展示的步骤直接忽略
  for (let i = 0; i < idx; i++) markStepDone(ids[i]);
  const cur = document.getElementById('step_' + stepId);
  if (cur) {
    cur.classList.remove('done');
    cur.classList.add('active');
  }
}

function renderDimensionProgress(msg) {
  const card = document.getElementById('analysisProgress');
  const wrap = document.getElementById('dimensionProgress');
  const list = document.getElementById('dimensionList');
  if (!card || !wrap || !list) return;

  card.style.display = 'block';
  wrap.style.display = 'block';

  // 同一维度只渲染一次（reject 重跑时先由 resetProgress 清空）
  const rowId = 'dim_row_' + msg.index;
  if (document.getElementById(rowId)) return;

  const row = document.createElement('div');
  row.id = rowId;
  row.className = 'progress-step done';
  const dot = document.createElement('span');
  dot.className = 'step-dot';
  dot.textContent = msg.status === 'failed' ? '✕' : '✓';
  if (msg.status === 'failed') dot.style.color = 'var(--danger, #ef4444)';
  const label = document.createElement('span');
  label.className = 'step-label';
  label.textContent = msg.dimension;  // LLM 返回值，必须用 textContent 防 XSS
  row.appendChild(dot);
  row.appendChild(label);
  list.appendChild(row);
  autoScroll();
}

function markStepDone(id) {
  const step = document.getElementById('step_' + id);
  const dot = document.getElementById('dot_' + id);
  if (!step || step.classList.contains('done')) return;

  step.classList.remove('active');
  step.classList.add('done');
  dot.textContent = '✓';

  // 激活下一步
  const steps = STATE.steps;
  const idx = steps.findIndex(s => s.id === id);
  if (idx < steps.length - 1) {
    const next = document.getElementById('step_' + steps[idx + 1].id);
    if (next) next.classList.add('active');
  }
}

// ==================== 侧边栏：参数展示 ====================

function showSidebarParams(content) {
  document.getElementById('sidebarPlaceholder').style.display = 'none';
  document.getElementById('analysisParams').style.display = 'block';

  // 真实参数由后端 params 事件推送（LLM 提取 + SKILL 预设覆盖），
  // 此处仅渲染提取中占位，避免展示与实际分析无关的假参数
  const list = document.getElementById('paramList');
  list.innerHTML = '';
  const span = document.createElement('span');
  span.className = 'param-tag';
  span.textContent = '正在提取分析参数...';
  list.appendChild(span);
}

// 渲染后端推送的真实分析参数（params 事件）
function renderParams(msg) {
  document.getElementById('sidebarPlaceholder').style.display = 'none';
  document.getElementById('analysisParams').style.display = 'block';

  const list = document.getElementById('paramList');
  list.innerHTML = '';
  const p = msg.params || {};
  const tags = [
    { label: '商品', value: p.product || '未识别' },
    { label: '时间', value: p.time_range || '近30天' },
    { label: '平台', value: (p.platforms || []).join('、') || '全网' },
    { label: '维度', value: (p.dimensions || []).length ? `${p.dimensions.length} 项` : '全维度' },
  ];
  if (msg.skill) {
    tags.push({ label: 'SKILL', value: msg.skill });
  }
  tags.forEach(t => {
    const span = document.createElement('span');
    span.className = 'param-tag';
    // 参数值含 LLM 提取结果，不能拼 innerHTML，用 textContent 防 XSS
    span.textContent = `${t.label}: ${t.value}`;
    list.appendChild(span);
  });
  // 维度较多时列出明细，便于用户核对预设是否生效
  if ((p.dimensions || []).length) {
    const dims = document.createElement('div');
    dims.style.cssText = 'font-size:11px;color:var(--text-secondary);margin-top:6px;';
    dims.textContent = p.dimensions.join(' / ');
    list.appendChild(dims);
  }
}

// ==================== 侧边栏：概览展示 ====================

function showOverview(data) {
  document.getElementById('analysisProgress').style.display = 'none';
  const card = document.getElementById('overviewCard');
  card.style.display = 'flex';

  // 摘要
  document.getElementById('overviewSummary').textContent = data.summary || '';

  // 核心发现
  const findings = document.getElementById('overviewFindings');
  findings.innerHTML = '<div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;font-weight:600;">核心发现</div>';
  (data.key_findings || []).forEach(f => {
    const div = document.createElement('div');
    div.className = 'finding-item';
    div.textContent = f;
    findings.appendChild(div);
  });

  // 维度摘要
  const dims = document.getElementById('overviewDims');
  dims.innerHTML = '<div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px;font-weight:600;">分析维度</div>';
  const dimData = data.dimension_summaries || {};
  Object.entries(dimData).forEach(([key, val]) => {
    const div = document.createElement('div');
    div.className = 'dim-tag';
    // LLM 返回值不可拼 innerHTML，用 DOM API + textContent 防 XSS
    const strong = document.createElement('strong');
    strong.textContent = key;
    div.appendChild(strong);
    div.appendChild(document.createTextNode(val));
    dims.appendChild(div);
  });

  // 将操作按钮区域滚动到可视区
  setTimeout(() => {
    const actions = card.querySelector('.overview-actions');
    if (actions) {
      actions.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
    // 同时确保整个侧边栏可以滚动
    const sidebar = document.getElementById('sidebar');
    if (sidebar) {
      sidebar.scrollTop = sidebar.scrollHeight;
    }
  }, 100);
}

// ==================== 侧边栏：报告下载 ====================

function stripTokenFromUrl(url) {
  // 剥除下载 URL 上的查询串（纵深防御）：token 只允许存在于 fetch 的
  // Authorization header，杜绝其随 href 进入浏览器历史、剪贴板与下载
  // 记录。服务端已不再下发带 token 的 URL（历史协议曾有 ?token=<JWT>），
  // 此剥除对旧后端/异常路径仍兜底；下载地址无其他查询参数，整体剥除安全
  return url ? url.split('?')[0] : '';
}

function showReportPanel(data) {
  document.getElementById('overviewCard').style.display = 'none';
  document.getElementById('analysisProgress').style.display = 'none';
  const card = document.getElementById('reportCard');
  card.style.display = 'block';

  // 记录下载地址（点击时走 blob 下载，token 走 Authorization header，不进浏览器历史）
  // 服务端下发的 URL 已无查询串；此处仍统一剥除作为纵深防御——任何写入
  // DOM href / 状态存储的点都不应携带凭据（中键新标签打开、右键复制链
  // 接都会把带 token 的 URL 交进浏览器历史/剪贴板）
  STATE.reportUrls = {
    md: stripTokenFromUrl(data.markdown_url || ''),
    mdName: data.markdown_filename || 'report.md',
    pdf: stripTokenFromUrl(data.pdf_url || ''),
    pdfName: data.pdf_filename || 'report.pdf',
    // zip 打包地址由 md 地址派生（/download/md → /download/zip）
    zip: stripTokenFromUrl(data.markdown_url || '').replace('/download/md', '/download/zip'),
    zipName: (data.markdown_filename || 'report.md').replace(/\.md$/, '.zip'),
  };
  const mdBtn = document.getElementById('downloadMd');
  mdBtn.href = STATE.reportUrls.md || '#';
  mdBtn.download = data.markdown_filename;
  const pdfBtn = document.getElementById('downloadPdf');
  if (data.pdf_url) {
    pdfBtn.style.display = '';
    pdfBtn.href = STATE.reportUrls.pdf;
    pdfBtn.download = data.pdf_filename;
  } else {
    // PDF 生成失败时隐藏下载入口，避免给出死链接
    pdfBtn.style.display = 'none';
  }
  // zip 打包含 md + 全部图表，始终可用
  const zipBtn = document.getElementById('downloadZip');
  if (zipBtn) {
    zipBtn.style.display = '';
    zipBtn.onclick = () => blobDownload(STATE.reportUrls.zip, STATE.reportUrls.zipName);
  }

  addMessage('✅ 报告已生成，请在右侧下载。', 'system');
  autoScroll();

  setProcessing(false);
  document.getElementById('inputBox').disabled = false;
  document.getElementById('sendBtn').disabled = false;
  document.getElementById('inputBox').focus();
}

// ==================== 侧边栏：重置 ====================

function resetSidebar() {
  document.getElementById('sidebarPlaceholder').style.display = 'flex';
  document.getElementById('analysisParams').style.display = 'none';
  document.getElementById('analysisProgress').style.display = 'none';
  document.getElementById('overviewCard').style.display = 'none';
  document.getElementById('reportCard').style.display = 'none';
  hideStopButton();
  // 不隐藏 taskListCard（由登录状态控制）
}

// ==================== UI 辅助 ====================

function addMessage(content, className = 'assistant') {
  const container = document.getElementById('chatContainer');
  const msg = document.createElement('div');
  msg.className = `message ${className}`;
  msg.textContent = content;
  container.appendChild(msg);
  autoScroll();
  return msg;
}

function addTyping() {
  removeTyping();
  const container = document.getElementById('chatContainer');
  const typing = document.createElement('div');
  typing.className = 'typing-indicator';
  typing.id = 'typingIndicator';
  for (let i = 0; i < 3; i++) {
    const dot = document.createElement('div');
    dot.className = 'typing-dot';
    typing.appendChild(dot);
  }
  container.appendChild(typing);
  autoScroll();
}

function removeTyping() {
  const el = document.getElementById('typingIndicator');
  if (el) el.remove();
}

function autoScroll(force = false) {
  // 滚动发生在 .chat-container（.chat-section 本身 overflow:hidden）
  const section = document.getElementById('chatContainer');
  if (!section) return;
  // 用户上滑查看历史时不强制滚底，force 用于用户主动发言等场景
  if (!force && !STATE.scrollPinned) return;
  section.scrollTop = section.scrollHeight;
}

function scrollToBottom() {
  STATE.scrollPinned = true;
  autoScroll(true);
}

// 同步刷出 token 缓冲：流结束/出错/终止路径在收尾前必须调用——最后一批
// token 常与结束事件在同一网络分片到达，rAF 尚未触发时置空流式消息引用
// 会让尾部字符滞留缓冲丢失，并在下一轮输出时泄漏进新消息开头
function flushTokenBuffer() {
  if (!(STATE.currentStreamMsg && STATE.tokenBuffer)) return false;
  STATE.currentStreamMsg.textContent += STATE.tokenBuffer;
  STATE.tokenBuffer = '';
  return true;
}

// 流式 token 缓冲刷新：requestAnimationFrame 节流，一帧最多写一次 DOM
let _tokenFlushScheduled = false;
// task_status 事件去抖定时器：尾沿 300ms 合并密集事件为一次列表刷新
let _taskStatusRefreshTimer = null;
function scheduleTokenFlush() {
  if (_tokenFlushScheduled) return;
  _tokenFlushScheduled = true;
  requestAnimationFrame(() => {
    _tokenFlushScheduled = false;
    if (flushTokenBuffer()) autoScroll();
  });
}

// ===== 分析中终止按钮 =====

function showStopButton() {
  const btn = document.getElementById('stopAnalysisBtn');
  if (btn) btn.style.display = 'block';
}

function hideStopButton() {
  const btn = document.getElementById('stopAnalysisBtn');
  if (btn) btn.style.display = 'none';
}

// ===== 报告 blob 下载（token 走 header，不进 URL/历史） =====

async function blobDownload(url, filename) {
  if (!url) return;
  try {
    const token = getToken();
    const resp = await fetch(url, {
      headers: token ? { 'Authorization': `Bearer ${token}` } : {},
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename || 'report';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(a.href);
  } catch (e) {
    console.error('[download] 下载失败:', e);
    addMessage('❌ 报告下载失败，请稍后重试。', 'error');
  }
}

function autoResize(textarea) {
  textarea.style.height = 'auto';
  textarea.style.height = Math.min(textarea.scrollHeight, 120) + 'px';
}

function setProcessing(val) {
  STATE.isProcessing = val;
  document.getElementById('sendBtn').disabled = val;
  document.getElementById('inputBox').disabled = val;
}

function hideWelcome() {
  const w = document.getElementById('welcome');
  if (w) w.style.display = 'none';
}

// ==================== 暗色模式 ====================

function toggleTheme() {
  const html = document.documentElement;
  const isDark = html.getAttribute('data-theme') === 'dark';
  html.setAttribute('data-theme', isDark ? 'light' : 'dark');
  document.getElementById('themeToggle').textContent = isDark ? '🌙' : '☀️';
  localStorage.setItem('theme', isDark ? 'light' : 'dark');
}

// ==================== 侧边栏折叠 ====================

function toggleSidebar() {
  const sidebar = document.getElementById('sidebar');
  const isHide = sidebar.classList.toggle('hide');
  document.getElementById('sidebarToggle').textContent = isHide ? '☰' : '✕';
}

// ==================== 键盘事件 ====================

document.addEventListener('DOMContentLoaded', () => {
  // 恢复主题图标（data-theme 已在 head 内联脚本中设置，避免闪白）
  const saved = localStorage.getItem('theme');
  if (saved) {
    document.getElementById('themeToggle').textContent = saved === 'dark' ? '☀️' : '🌙';
  }

  const input = document.getElementById('inputBox');
  input.addEventListener('keydown', (e) => {
    // isComposing：IME 组合态（拼音候选中）回车不发送
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendMessage();
    }
  });

  // 聊天区滚动：用户上滑时暂停自动滚底并显示"回到底部"按钮
  const chatContainer = document.getElementById('chatContainer');
  if (chatContainer) {
    chatContainer.addEventListener('scroll', () => {
      const nearBottom = chatContainer.scrollHeight - chatContainer.scrollTop - chatContainer.clientHeight < 40;
      STATE.scrollPinned = nearBottom;
      const btn = document.getElementById('scrollBottomBtn');
      if (btn) btn.style.display = nearBottom ? 'none' : 'block';
    });
  }

  // 报告下载：blob 方式（token 走 Authorization header）
  const mdBtn = document.getElementById('downloadMd');
  if (mdBtn) {
    mdBtn.addEventListener('click', (e) => {
      e.preventDefault();
      blobDownload(STATE.reportUrls.md, STATE.reportUrls.mdName);
    });
  }
  const pdfBtn = document.getElementById('downloadPdf');
  if (pdfBtn) {
    pdfBtn.addEventListener('click', (e) => {
      e.preventDefault();
      blobDownload(STATE.reportUrls.pdf, STATE.reportUrls.pdfName);
    });
  }

  if (window.updateUserUI) {
    window.updateUserUI();
  }
  if (getToken()) {
    // updateUserUI 内部已按登录态触发任务列表渲染，此处不再重复调用
    // （此前 update+显式渲染+tasks.js 初始化三重请求放大）；轮询启动
    // 原在 tasks.js 初始化块中，随初始化收口一并迁移到这里
    document.getElementById('taskListCard').style.display = 'block';
    startTaskPolling(8000);
  }

  restoreSession();
});

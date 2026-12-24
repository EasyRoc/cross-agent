/**
 * 任务列表组件 — 用户认证 + 任务管理
 *
 * 提供：
 * - Token 管理（存/取/清）
 * - 用户登录状态检测
 * - 任务列表拉取与展示
 * - 任务状态轮询
 */

// ==================== Token 管理 ====================

const TOKEN_KEY = 'agent_token';
const USER_KEY = 'agent_user';

function getToken() {
  return localStorage.getItem(TOKEN_KEY);
}

function getUser() {
  const raw = localStorage.getItem(USER_KEY);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    // 仅接受对象形态：数字/字符串等非对象脏值同样按损坏处理
    if (typeof parsed === 'object' && parsed !== null) return parsed;
  } catch (_) { /* 落入下方自愈 */ }
  // 脏数据（配额截断/扩展改写/历史 schema）自愈：清除坏键并按未登录
  // 处理——裸 JSON.parse 抛错会炸断 DOMContentLoaded 初始化链（任务列表/
  // 轮询/会话恢复全不执行）并打失 handle401 的跳转兜底
  console.warn('[auth] agent_user 数据损坏，已清除');
  localStorage.removeItem(USER_KEY);
  return null;
}

function saveAuth(token, user) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, JSON.stringify(user));
}

function clearAuth() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

function isLoggedIn() {
  return !!getToken();
}

// ==================== 401 统一处理 ====================

function handle401() {
  // Token 失效：清凭据、停轮询、复位 UI，跳登录页并携带回跳地址
  clearAuth();
  stopTaskPolling();
  updateUserUI();
  if (typeof resetSidebar === 'function') resetSidebar();
  const returnUrl = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.href = '/login?return=' + returnUrl;
}

// ==================== API 请求 ====================

async function apiRequest(url, options = {}) {
  const token = getToken();
  const headers = { ...options.headers };
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  const resp = await fetch(url, { ...options, headers });
  if (resp.status === 401) {
    handle401();
    return null;
  }
  return resp.json();
}

// ==================== 任务列表 ====================

async function fetchTasks(page = 1) {
  const data = await apiRequest(`/api/tasks?page=${page}&page_size=20`);
  return data || { tasks: [], page: 1 };
}

// 任务分页状态（"加载更多"用）
let taskPage = 1;
let taskHasMore = false;
// 渲染序号令牌：仅最新一次渲染允许写 DOM——轮询/task_status 事件与
// "加载更多"并发时，迟到的旧响应直接丢弃，防交叠追加产生重复条目
let taskRenderSeq = 0;

// 进度文本容错解析：DB 契约为 JSON（{"step": "..."}），但渲染循环里裸
// parse 遇到单行脏数据会炸掉整次列表渲染（轮询下每 5-8s 反复失败）。
// 解析成功且形状正确才采用 step；非 JSON 按纯文本展示（与 SSE
// task_status 事件的同字段纯文本语义对齐，escapeHtml 已兜 XSS）；
// 是 JSON 但形状不对（如 "null"/数字）返回空串。
function parseProgressText(raw) {
  if (!raw) return '';
  try {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && typeof parsed.step === 'string') {
      return parsed.step;
    }
    return '';
  } catch (_) {
    return raw;
  }
}

async function renderTaskList(page = 0, append = false) {
  const container = document.getElementById('taskListContent');
  if (!container) return;
  // page=0（默认）为被动刷新（轮询/task_status/删除重试后）：重建已加载的
  // 全部页（1..taskPage）——只重渲染当前页会清掉"加载更多"累积的内容，
  // 重置到第 1 页则打回用户分页位置。显式传页码为单页渲染（append 时追加）
  const passive = page === 0;
  taskPage = passive ? taskPage : page;
  const seq = ++taskRenderSeq;

  if (!isLoggedIn()) {
    container.innerHTML = '<div style="text-align:center;padding:20px;color:var(--text-muted);font-size:13px;">请先<a href="/login" style="color:var(--primary);">登录</a>后查看任务</div>';
    return;
  }

  let tasks = [];
  if (passive) {
    // 并发取回 1..taskPage 全部已加载页，按页序拼接后一次性重建
    const results = await Promise.all(
      Array.from({ length: taskPage }, (_, i) => fetchTasks(i + 1))
    );
    if (seq !== taskRenderSeq) return;  // 已有更新的渲染，丢弃本次结果
    for (const d of results) tasks.push(...((d && d.tasks) || []));
    taskHasMore = ((results[results.length - 1] || {}).tasks || []).length >= 20;
  } else {
    const data = await fetchTasks(page);
    // 已有更新的渲染请求发起，本次为迟到响应：丢弃，不写 DOM
    if (seq !== taskRenderSeq) return;
    tasks = (data && data.tasks) || [];
    taskHasMore = tasks.length >= 20;  // 与 page_size 一致，返回满页视为可能还有更多
  }

  if (tasks.length === 0) {
    if (passive) taskPage = 1;  // 任务已全部删空：重置分页位置
    container.innerHTML = '<div style="text-align:center;padding:20px;color:var(--text-muted);font-size:13px;">暂无分析任务</div>';
    const oldMore = document.getElementById('loadMoreTasks');
    if (oldMore) oldMore.remove();
    return;
  }

  const STATUS_LABELS = {
    completed: '✅ 已完成',
    failed: '❌ 失败',
    running: '⏳ 进行中',
    pending: '📋 等待中',
    terminated: '⏹ 已终止',
  };

  const fragment = document.createElement('div');
  let html = '';
  for (const t of tasks) {
    const statusLabel = STATUS_LABELS[t.status] || `📋 ${t.status}`;
    const progressText = parseProgressText(t.progress);
    const time = t.created_at ? new Date(t.created_at + 'Z').toLocaleString('zh-CN') : '';

    html += `<div style="padding:10px 12px;margin-bottom:6px;background:var(--bg);border-radius:8px;border:1px solid var(--border);font-size:13px;">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <span><strong>${escapeHtml(t.product_name || '')}</strong></span>
        <span style="color:var(--text-muted);font-size:11px;">${statusLabel}</span>
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;margin-top:2px;">
        <span style="color:var(--text-muted);font-size:11px;">${time}</span>
      </div>`;

    if (progressText && t.status === 'running') {
      html += `<div style="color:var(--text-secondary);font-size:12px;margin-top:4px;">${escapeHtml(progressText)}</div>`;
    }
    if (t.status === 'failed' && t.error_message) {
      html += `<div style="color:var(--danger);font-size:12px;margin-top:4px;">${escapeHtml(t.error_message)}</div>`;
    }

    // 操作按钮（下载走 blob，token 经 Authorization header，不进 URL 历史）
    html += '<div style="margin-top:6px;display:flex;gap:6px;align-items:center;">';
    if (t.status === 'completed') {
      html += `<button onclick="downloadTaskReport('${t.id}','md')" class="btn btn-outline" style="padding:3px 10px;font-size:12px;">📥 MD</button>
        <button onclick="downloadTaskReport('${t.id}','pdf')" class="btn btn-outline" style="padding:3px 10px;font-size:12px;">📥 PDF</button>
        <button onclick="downloadTaskReport('${t.id}','zip')" class="btn btn-outline" style="padding:3px 10px;font-size:12px;">📦 ZIP</button>`;
    }
    // 落盘失败的任务：源文件仍保留，可一键重试恢复（report_md_path 由失败分支写入）
    if (t.status === 'failed' && t.report_md_path) {
      html += `<button onclick="retryTask('${t.id}')" class="btn btn-outline" style="padding:3px 10px;font-size:12px;">🔄 重试</button>`;
    }
    // 删除按钮：仅终态任务可删——进行中任务先终止（删除运行中任务不停图，
    // 会产生孤儿报告文件并绕过每用户单活跃约束；后端 409 兜底）
    if (t.status !== 'pending' && t.status !== 'running') {
      html += `<button onclick="deleteTask('${t.id}')" style="margin-left:auto;background:none;border:none;color:var(--text-muted);cursor:pointer;font-size:12px;padding:2px 6px;" title="删除">🗑️</button>`;
    }
    html += '</div></div>';
  }
  fragment.innerHTML = html;
  if (append) {
    // 翻页：移除旧的"加载更多"后追加新任务
    const oldMore = document.getElementById('loadMoreTasks');
    if (oldMore) oldMore.remove();
    while (fragment.firstChild) container.appendChild(fragment.firstChild);
  } else {
    container.innerHTML = '';
    while (fragment.firstChild) container.appendChild(fragment.firstChild);
  }

  // "加载更多"入口
  let moreBtn = document.getElementById('loadMoreTasks');
  if (taskHasMore) {
    if (!moreBtn) {
      moreBtn = document.createElement('button');
      moreBtn.id = 'loadMoreTasks';
      moreBtn.className = 'btn btn-outline btn-block';
      moreBtn.style.marginTop = '4px';
      moreBtn.textContent = '加载更多';
      container.appendChild(moreBtn);
    }
    moreBtn.onclick = async () => {
      // 防连点：同一页并发追加会产生重复条目
      moreBtn.disabled = true;
      try {
        await renderTaskList(taskPage + 1, true);
      } finally {
        moreBtn.disabled = false;
      }
    };
    moreBtn.style.display = 'block';
  } else if (moreBtn) {
    moreBtn.style.display = 'none';
  }
}

// 报告 blob 下载：token 走 Authorization header，不进浏览器历史
async function downloadTaskReport(taskId, fmt) {
  const token = getToken();
  try {
    const resp = await fetch(`/api/tasks/${taskId}/download/${fmt}`, {
      headers: token ? { 'Authorization': `Bearer ${token}` } : {},
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    // 从 Content-Disposition 解析服务端文件名（优先 RFC 5987 filename*，支持中文名）
    const cd = resp.headers.get('content-disposition') || '';
    const m = cd.match(/filename\*=UTF-8''([^;]+)/i)
      || cd.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = m ? decodeURIComponent(m[1]) : `report.${fmt}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(a.href);
  } catch (e) {
    console.error('[download] 下载失败:', e);
    alert('报告下载失败，请稍后重试');
  }
}

function escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

async function deleteTask(taskId) {
  if (!confirm('确定要删除此任务吗？')) return;
  const data = await apiRequest(`/api/tasks/${taskId}`, { method: 'DELETE' });
  if (data && data.detail) {
    // 409（任务进行中）/404 等：把后端原因亮给用户（对齐 retryTask 模式）
    alert(`删除失败：${data.detail}`);
  } else if (data) {
    renderTaskList();
  }
}

// 重试落盘失败的任务：源文件重新提交进用户目录，成功后刷新列表
async function retryTask(taskId) {
  // apiRequest 对非 401 错误也返回 JSON（如 {detail}），须按业务字段判断成败
  const data = await apiRequest(`/api/tasks/${taskId}/retry`, { method: 'POST' });
  if (data && data.status === 'completed') {
    alert('重试成功，报告已恢复');
    renderTaskList();
  } else if (data && data.detail) {
    alert(`重试失败：${data.detail}`);
  } else {
    alert('重试失败，请稍后重试');
  }
}

// ==================== 用户 UI ====================

function updateUserUI() {
  const userInfo = document.getElementById('userInfo');
  const userMenu = document.getElementById('userMenu');
  if (!userInfo || !userMenu) return;

  // SKILL 卡片随登录态显隐（skills.js 提供，未加载时静默跳过）
  if (window.refreshSkillCard) refreshSkillCard();

  const user = getUser();
  if (user) {
    userInfo.innerHTML = `👤 ${escapeHtml(user.display_name || user.username)}`;
    userMenu.innerHTML = '<button onclick="doLogout()" style="background:none;border:none;color:var(--text-secondary);cursor:pointer;font-size:13px;padding:4px 8px;">退出</button>';
  } else {
    userInfo.innerHTML = '<a href="/login" style="color:var(--primary);text-decoration:none;font-size:13px;">登录</a>';
    userMenu.innerHTML = '';
  }

  // 刷新任务列表
  if (document.getElementById('taskListContent')) {
    renderTaskList();
  }
}

// 登出兜底清理：中止在途 SSE 流并清空聊天区。两条不跳转的登出路径
// （本页退出/多标签 storage 同步）共用——不中止则幽灵 UI 在登出后继续
// 消费前用户的流事件；不清空则前用户对话残留 DOM，与下个会话混排。
// abort 触发的 onStreamEnd 在微任务运行，届时登出方已完成 STATE 复位、
// 各分支均为静默 no-op，不会在登出后的页面弹提示或写消息；服务端按
// 既有断连取消语义终态化任务（与关标签页/终止按钮一致）。
function resetChatShell() {
  if (typeof STATE !== 'undefined') {
    if (STATE.currentAbort) {
      STATE.currentAbort.abort();
      STATE.currentAbort = null;
    }
    STATE.currentStreamMsg = null;  // flushTokenBuffer 有 null 守卫
  }
  const chat = document.getElementById('chatContainer');
  if (chat) {
    // 只删动态消息节点，保留 welcome 引导（容器内嵌节点）
    chat.querySelectorAll('.message').forEach(m => m.remove());
    const w = document.getElementById('welcome');
    if (w) w.style.display = '';
  }
}

function doLogout() {
  // 完整清理：停轮询、清凭据与会话、复位侧边栏与输入区
  stopTaskPolling();
  resetChatShell();
  clearAuth();
  sessionStorage.removeItem('agent_session_id');
  if (typeof resetSidebar === 'function') resetSidebar();
  if (typeof STATE !== 'undefined') {
    STATE.overviewData = null;
    STATE.pendingDecision = null;
    STATE.isProcessing = false;
    STATE.sessionId = null;
  }
  const input = document.getElementById('inputBox');
  if (input) input.disabled = false;
  const send = document.getElementById('sendBtn');
  if (send) send.disabled = false;
  updateUserUI();
}

// ==================== 自动轮询 ====================

let pollTimer = null;

function startTaskPolling(intervalMs = 5000) {
  stopTaskPolling();
  if (!isLoggedIn()) return;
  pollTimer = setInterval(() => {
    renderTaskList();  // 被动刷新保留当前页（重置到第 1 页会清掉用户已加载的分页）
  }, intervalMs);
}

function stopTaskPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

// 页面不可见时暂停轮询，回到前台立即刷新并恢复
document.addEventListener('visibilitychange', () => {
  if (document.getElementById('taskListContent') === null) return;
  if (document.hidden) {
    stopTaskPolling();
  } else if (isLoggedIn()) {
    renderTaskList();  // 回前台：保留用户当前页
    startTaskPolling(8000);
  }
});

// 多标签页同步：token 变化（登录/登出）时同步本页状态
window.addEventListener('storage', (e) => {
  if (e.key !== TOKEN_KEY) return;
  updateUserUI();
  if (!e.newValue) {
    // 其他标签页已登出：本页同步登出态
    stopTaskPolling();
    resetChatShell();
    if (typeof resetSidebar === 'function') resetSidebar();
    const input = document.getElementById('inputBox');
    if (input) input.disabled = false;
    const send = document.getElementById('sendBtn');
    if (send) send.disabled = false;
  } else if (document.getElementById('taskListContent')) {
    renderTaskList(1);
    startTaskPolling(8000);
  }
});

// ==================== 初始化 ====================

// 初始化由 app.js 的 DOMContentLoaded 统一负责（updateUserUI 内部已按
// 登录态渲染任务列表并启动轮询）——此处不再重复注册，否则登录态下
// 页面加载会对 /api/tasks 发起三重请求

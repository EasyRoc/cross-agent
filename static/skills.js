// SKILL 模板侧栏交互
//
// - 登录后展示 SKILL 卡片，chips 按使用频次排列
// - 点击 chip → 输入框自动填充 "用{名称}分析"，一键复用分析配置
// - chip 侧 ✏️ 编辑（表单回填走 PUT）/ 🗑 删除（confirm 后走 DELETE）
// - 轻量表单创建/编辑二用（editingId 区分），重名 409 由后端判定
// - 依赖 tasks.js 的 isLoggedIn/apiRequest（全局复用）

// ==================== 展示与刷新 ====================

async function refreshSkillCard() {
  const card = document.getElementById('skillCard');
  if (!card) return;
  if (!isLoggedIn()) {
    card.style.display = 'none';
    return;
  }
  card.style.display = 'block';
  const data = await apiRequest('/api/skills');
  const skills = (data && data.skills) || [];
  const box = document.getElementById('skillChips');
  box.textContent = '';  // 清空重建，避免重复渲染
  if (!skills.length) {
    const empty = document.createElement('div');
    empty.style.cssText = 'font-size:12px;color:var(--text-muted);';
    empty.textContent = '暂无 SKILL，点击下方创建';
    box.appendChild(empty);
    return;
  }
  for (const s of skills) {
    box.appendChild(buildSkillChip(s));
  }
}

// 单个 chip：主按钮（点击填充）+ 编辑/删除图标（DOM API 构建，用户文本
// 一律 textContent 赋值，不经 innerHTML 拼接）
function buildSkillChip(s) {
  const wrap = document.createElement('div');
  wrap.style.cssText = 'display:inline-flex;align-items:center;';

  const chip = document.createElement('button');
  chip.className = 'btn btn-outline';
  chip.style.cssText = 'padding:3px 6px 3px 10px;font-size:12px;border-radius:6px 0 0 6px;';
  chip.title = s.description || '';
  chip.textContent = `${s.icon || '🛠'} ${s.name}`;
  chip.onclick = () => applySkill(s);
  wrap.appendChild(chip);

  const mkIcon = (label, tip, handler) => {
    const icon = document.createElement('button');
    icon.style.cssText = 'background:var(--bg);border:1px solid var(--border);'
      + 'border-left:none;border-radius:0;padding:3px 5px;font-size:11px;'
      + 'cursor:pointer;color:var(--text-muted);';
    icon.title = tip;
    icon.textContent = label;
    icon.onclick = handler;
    return icon;
  };

  wrap.appendChild(mkIcon('✏️', `编辑「${s.name}」`, () => editSkill(s)));
  wrap.appendChild(mkIcon('🗑️', `删除「${s.name}」`, () => deleteSkill(s)));
  return wrap;
}

// 点击 chip：输入框填充 SKILL 引用句式，用户补商品名后发送
function applySkill(skill) {
  const input = document.getElementById('inputBox');
  if (!input) return;
  input.value = `用${skill.name}分析`;
  input.focus();
}

// ==================== 创建/编辑表单 ====================

// 当前表单编辑的 SKILL id；空串表示创建模式
let editingSkillId = '';

function toggleSkillForm(show, title = '创建新 SKILL') {
  document.getElementById('skillForm').style.display = show ? 'block' : 'none';
  document.getElementById('skillFormToggle').style.display = show ? 'none' : 'block';
  document.getElementById('skillFormTitle').textContent = title;
  if (show) document.getElementById('skillName').focus();
}

// 编辑：表单回填既有字段，保存走 PUT
function editSkill(s) {
  editingSkillId = s.id;
  document.getElementById('skillName').value = s.name || '';
  document.getElementById('skillDesc').value = s.description || '';
  document.getElementById('skillPlatforms').value = (s.platforms || []).join(',');
  document.getElementById('skillDims').value = (s.dimensions || []).join(',');
  document.getElementById('skillInstructions').value = s.instructions || '';
  toggleSkillForm(true, `编辑 SKILL：${s.name}`);
}

function clearSkillForm() {
  ['skillName', 'skillDesc', 'skillPlatforms', 'skillDims', 'skillInstructions']
    .forEach(id => { document.getElementById(id).value = ''; });
}

async function saveSkill() {
  const payload = {
    name: document.getElementById('skillName').value.trim(),
    description: document.getElementById('skillDesc').value.trim(),
    platforms: document.getElementById('skillPlatforms').value
      .split(/[,，、]/).map(s => s.trim()).filter(Boolean),
    dimensions: document.getElementById('skillDims').value
      .split(/[,，、]/).map(s => s.trim()).filter(Boolean),
    instructions: document.getElementById('skillInstructions').value.trim(),
  };
  if (!payload.name) {
    alert('请填写 SKILL 名称');
    return;
  }
  const editing = Boolean(editingSkillId);
  // 防连点：请求期间禁用保存按钮（双击会产生并发双 POST——创建场景
  // 第二个命中重名 409，用户在成功提示后随即看到失败弹窗）
  const btn = document.getElementById('skillSaveBtn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = editing ? '保存中...' : '创建中...';
  }
  // apiRequest 对非 401 错误也返回 JSON（如 {detail}），按业务字段判断成败
  try {
    const data = await apiRequest(
      editing ? `/api/skills/${editingSkillId}` : '/api/skills',
      {
        method: editing ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
    if (data && data.skill) {
      editingSkillId = '';
      toggleSkillForm(false);
      clearSkillForm();
      refreshSkillCard();
    } else if (data && data.detail) {
      alert(`${editing ? '保存' : '创建'}失败：${data.detail}`);
    } else {
      alert(`${editing ? '保存' : '创建'}失败，请稍后重试`);
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '保存';
    }
  }
}

// ==================== 删除 ====================

async function deleteSkill(skill) {
  if (!confirm(`确定删除 SKILL「${skill.name}」吗？`)) return;
  const data = await apiRequest(`/api/skills/${skill.id}`, { method: 'DELETE' });
  if (data && data.message) {
    if (editingSkillId === skill.id) {
      // 正在编辑的模板被删：退出编辑态，避免保存时 404
      editingSkillId = '';
      toggleSkillForm(false);
      clearSkillForm();
    }
    refreshSkillCard();
  } else if (data && data.detail) {
    alert(`删除失败：${data.detail}`);
  } else {
    alert('删除失败，请稍后重试');
  }
}

// 页面加载即按登录态初始化（登录经登录页跳转回来，必然重新执行本脚本）
document.addEventListener('DOMContentLoaded', refreshSkillCard);

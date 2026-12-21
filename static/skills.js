// SKILL 模板侧栏交互
//
// - 登录后展示 SKILL 卡片，chips 按使用频次排列
// - 点击 chip → 输入框自动填充 "用{名称}分析"，一键复用分析配置
// - 轻量创建表单 → POST /api/skills（重名 409 由后端判定）
// - 依赖 tasks.js 的 isLoggedIn/apiRequest/escapeHtml（全局复用）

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
    const chip = document.createElement('button');
    chip.className = 'btn btn-outline';
    chip.style.cssText = 'padding:3px 10px;font-size:12px;';
    chip.title = s.description || '';
    // 名称为用户可控文本：textContent 赋值，不经 innerHTML 拼接
    chip.textContent = `${s.icon || '🛠'} ${s.name}`;
    chip.onclick = () => applySkill(s);
    box.appendChild(chip);
  }
}

// 点击 chip：输入框填充 SKILL 引用句式，用户补商品名后发送
function applySkill(skill) {
  const input = document.getElementById('inputBox');
  if (!input) return;
  input.value = `用${skill.name}分析`;
  input.focus();
}

// ==================== 创建表单 ====================

function toggleSkillForm(show) {
  document.getElementById('skillForm').style.display = show ? 'block' : 'none';
  document.getElementById('skillFormToggle').style.display = show ? 'none' : 'block';
  if (show) document.getElementById('skillName').focus();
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
  // apiRequest 对非 401 错误也返回 JSON（如 {detail}），按业务字段判断成败
  const data = await apiRequest('/api/skills', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (data && data.skill) {
    toggleSkillForm(false);
    ['skillName', 'skillDesc', 'skillPlatforms', 'skillDims', 'skillInstructions']
      .forEach(id => { document.getElementById(id).value = ''; });
    refreshSkillCard();
  } else if (data && data.detail) {
    alert(`创建失败：${data.detail}`);
  } else {
    alert('创建失败，请稍后重试');
  }
}

// 页面加载即按登录态初始化（登录经登录页跳转回来，必然重新执行本脚本）
document.addEventListener('DOMContentLoaded', refreshSkillCard);

if (new URLSearchParams(window.location.search).get('embedded') === '1') document.documentElement.classList.add('embedded');

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
const icon = (name) => `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
let progressTimers = [];

function setPageProgress(value) {
  const progress = $('#page-progress');
  progress.setAttribute('aria-valuenow', String(value));
  $('i', progress).style.width = `${value}%`;
}

function startPageProgress() {
  progressTimers.forEach(clearTimeout);
  progressTimers = [];
  $('#page-progress').classList.add('active');
  setPageProgress(12);
  progressTimers.push(setTimeout(() => setPageProgress(46), 80));
  progressTimers.push(setTimeout(() => setPageProgress(76), 180));
}

function finishPageProgress() {
  progressTimers.forEach(clearTimeout);
  progressTimers = [];
  setPageProgress(100);
  progressTimers.push(setTimeout(() => {
    $('#page-progress').classList.remove('active');
    setPageProgress(0);
  }, 320));
}

const state = {
  trainees: [
    { id: 1, uid: '80001', nickname: '林小满', hall: '心动恋人', level: '银牌', plus: 1, week: 3, tasks: 8, revenue: 1680, schedule: 4, boundAt: '2026-11-09', windowEnd: '2026-12-07', lastQuery: '2026-11-30 09:15', color: 'amber' },
    { id: 2, uid: '80002', nickname: '苏苏', hall: '云端歌厅', level: '初级银牌', plus: 1, week: 2, tasks: 6, revenue: 1050, schedule: 3, boundAt: '2026-11-16', windowEnd: '2026-12-14', lastQuery: '2026-11-30 09:16', color: 'green' },
    { id: 3, uid: '80003', nickname: '阿梨', hall: '星河漫游', level: '金牌', plus: 3, week: 4, tasks: 9, revenue: 2360, schedule: 5, boundAt: '2026-11-02', windowEnd: '2026-11-30', lastQuery: '2026-11-30 09:17', color: 'purple' },
  ],
  rewards: [
    { id: 1, uid: '80001', nickname: '林小满', label: '周任务 ≥ 6 次 + 铜牌及以上', amount: 12.8, status: 'pending', date: '' },
    { id: 2, uid: '80003', nickname: '阿梨', label: '晋升金牌', amount: 52, status: 'pending', date: '' },
    { id: 3, uid: '80002', nickname: '苏苏', label: '晋升初级银牌', amount: 12.8, status: 'granted', date: '2026-11-23 10:20' },
    { id: 4, uid: '80001', nickname: '林小满', label: '周任务 ≥ 6 次 + 铜牌及以上', amount: 12.8, status: 'granted', date: '2026-11-23 10:22' },
    { id: 5, uid: '80003', nickname: '阿梨', label: '晋升银牌', amount: 23.3, status: 'granted', date: '2026-11-16 11:05' },
    { id: 6, uid: '80002', nickname: '苏苏', label: '周任务 ≥ 6 次 + 铜牌及以上', amount: 12.8, status: 'granted', date: '2026-11-16 11:08' },
  ],
  history: [
    { id: 90, uid: '80002', trainee: '苏苏', trainer: '青柠队长', trainerUid: '91008', boundAt: '2026-10-05 14:20', unboundAt: '2026-11-02 09:00', window: '2026-10-12 ~ 2026-11-09', weeks: 4, note: '4 周带教周期正常结束', rewards: [{ label: '晋升初级银牌', status: 'granted', date: '2026-10-26 10:00' }] },
  ],
  rewardFilter: 'pending',
  candidate: null,
  unbindId: null,
  nextId: 4,
};

const candidates = {
  '80004': { uid: '80004', nickname: '小桃', hall: '蜜桃乐园', level: '铜牌', protection: '2026-12-20', history: false, checks: [{ text: '新人保护期至 2026-12-20', ok: true }, { text: '非精英队长，可绑定', ok: true }, { text: '未发现姐妹团或培训师冲突', ok: true }] },
  '80005': { uid: '80005', nickname: '星野', hall: '月亮邮局', level: '初级银牌', protection: '2026-12-10', history: true, checks: [{ text: '新人保护期至 2026-12-10', ok: true }, { text: '非精英队长，可绑定', ok: true }, { text: '原培训师绑定已解散，可换绑', ok: true }] },
  '80006': { uid: '80006', nickname: '精英队长演示', hall: '荣耀大厅', level: '金牌', protection: '2026-12-31', history: false, checks: [{ text: '新人保护期至 2026-12-31', ok: true }, { text: '该 UID 是精英队长，不能绑定为妹妹', ok: false }, { text: '未通过身份核验', ok: false }] },
  '80007': { uid: '80007', nickname: '出保演示', hall: '明日大厅', level: '铜牌', protection: '2026-11-01', history: false, checks: [{ text: '保护期已于 2026-11-01 结束', ok: false }, { text: '非精英队长', ok: true }, { text: '未通过保护期核验', ok: false }] },
};

const ecologyByUid = {
  '80001': { score: 786, grade: 'A', delta: 66, active: 86, maintain: 72, flow: 1680, weeks: [['11-02', 720], ['11-09', 738], ['11-16', 761], ['11-23', 786]] },
  '80002': { score: 654, grade: 'B', delta: 74, active: 68, maintain: 61, flow: 1050, weeks: [['11-02', 580], ['11-09', 601], ['11-16', 628], ['11-23', 654]] },
  '80003': { score: 892, grade: 'S', delta: 102, active: 94, maintain: 88, flow: 2360, weeks: [['11-02', 790], ['11-09', 824], ['11-16', 861], ['11-23', 892]] },
  '80004': { score: 682, grade: 'A', delta: 72, active: 77, maintain: 66, flow: 1280, weeks: [['11-02', 610], ['11-09', 635], ['11-16', 650], ['11-23', 682]] },
  '80005': { score: 588, grade: 'B', delta: -52, active: 49, maintain: 45, flow: 860, weeks: [['11-02', 640], ['11-09', 622], ['11-16', 600], ['11-23', 588]] },
  '80006': { score: 942, grade: 'S+', delta: 55, active: 97, maintain: 93, flow: 3260, weeks: [['11-02', 887], ['11-09', 910], ['11-16', 926], ['11-23', 942]] },
  '80007': { score: 410, grade: 'C', delta: -68, active: 22, maintain: 31, flow: 420, weeks: [['11-02', 478], ['11-09', 452], ['11-16', 435], ['11-23', 410]] },
};

function renderEcology(uid, compact = false) {
  const eco = ecologyByUid[uid];
  if (!eco) return '';
  const scores = eco.weeks.map((week) => week[1]);
  const min = Math.min(...scores) - 25;
  const max = Math.max(...scores) + 10;
  return `<section class="eco-panel ${compact ? 'compact' : ''}" aria-label="生态分最近四周趋势，演示数据">
    <div class="eco-head"><div><span>生态分 · ${esc(eco.grade)} 级 <small>演示数据</small></span><strong>${eco.score}</strong></div><span class="eco-delta ${eco.delta >= 0 ? 'up' : 'down'}">${eco.delta >= 0 ? '↑' : '↓'} ${Math.abs(eco.delta)}<small>较四周前</small></span></div>
    <div class="eco-bars">${eco.weeks.map((week) => {
      const height = Math.max(18, Math.round((week[1] - min) / (max - min) * 100));
      return `<div class="eco-bar" title="${esc(week[0])} 生态分 ${week[1]}"><span>${week[1]}</span><div><i style="height:${height}%"></i></div><small>${esc(week[0])}</small></div>`;
    }).join('')}</div>
    <div class="eco-sub"><span>活跃大厅 <b>${eco.active}</b></span><span>维护老板 <b>${eco.maintain}</b></span><span>上周流水 <b>¥${eco.flow}</b></span></div>
  </section>`;
}

function toast(message) {
  const el = $('#toast');
  $('span', el).textContent = message;
  el.classList.remove('hidden');
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.add('hidden'), 3200);
}

const modalFocusOrigins = {};
function openModal(id) {
  const modal = $(`#${id}`);
  modalFocusOrigins[id] = document.activeElement;
  modal.classList.remove('hidden');
  document.body.style.overflow = 'hidden';
  const focusable = $('button, input', modal);
  if (focusable) setTimeout(() => focusable.focus(), 30);
}

function closeModal(id) {
  $(`#${id}`).classList.add('hidden');
  if (id === 'trainee-modal') $$('[data-trainee]').forEach((card) => card.classList.remove('is-selected'));
  if ($$('.modal-mask:not(.hidden)').length === 0) document.body.style.overflow = '';
  const origin = modalFocusOrigins[id];
  if (origin && origin.isConnected && origin.offsetParent !== null) origin.focus();
}

const viewOrder = ['home', 'bind', 'rewards', 'rules'];
function updateNavSlider() {
  const nav = $('.bottom-nav');
  const active = $('.nav-item.active', nav);
  const slider = $('.nav-slider', nav);
  if (!active || !slider) return;
  slider.style.width = `${active.offsetWidth}px`;
  slider.style.transform = `translateX(${active.offsetLeft}px)`;
}
window.addEventListener('resize', updateNavSlider);

function switchView(viewName) {
  const current = $('.view.active');
  const next = $(`#view-${viewName}`);
  if (!next || current === next) return;
  const direction = viewOrder.indexOf(viewName) >= viewOrder.indexOf(current.id.replace('view-', '')) ? 1 : -1;
  startPageProgress();
  $$('.view').forEach((view) => view.classList.toggle('active', view === next));
  $$('.nav-item[data-view]').forEach((item) => {
    const active = item.dataset.view === viewName;
    item.classList.toggle('active', active);
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });
  requestAnimationFrame(updateNavSlider);
  if (!reducedMotion.matches && next.animate) {
    next.animate([
      { opacity: 0, transform: `translateX(${direction * 32}px)` },
      { opacity: 1, transform: 'translateX(0)' },
    ], { duration: 300, easing: 'cubic-bezier(.2,.75,.2,1)' });
  }
  window.scrollTo({ top: 0, behavior: 'auto' });
  if (document.documentElement.classList.contains('embedded') && window.parent !== window) {
    window.parent.postMessage({ type: 'trainer-view-change', view: viewName }, '*');
  }
  progressTimers.push(setTimeout(finishPageProgress, 320));
}

function levelClass(level) {
  if (level.includes('金') || level.includes('王牌')) return 'gold';
  if (level.includes('银')) return 'purple';
  return 'green';
}

function avatarStyle(color) {
  const styles = {
    amber: '--avatar-bg:#f9e8bd;--avatar-color:#8b4e24',
    green: '--avatar-bg:#e0eee5;--avatar-color:#36745a',
    purple: '--avatar-bg:#eae4f1;--avatar-color:#74608f',
  };
  return styles[color] || styles.amber;
}

function renderTrainees() {
  const query = $('#trainee-search').value.trim().toLowerCase();
  const filtered = state.trainees.filter((t) => `${t.nickname} ${t.uid}`.toLowerCase().includes(query));
  $('#trainee-list').innerHTML = filtered.map((t, index) => `
    <button class="trainee-card" data-trainee="${t.id}" style="--i:${index}" aria-label="查看 ${esc(t.nickname)} 的带教详情">
      <div class="trainee-top">
        <span class="trainee-avatar" style="${avatarStyle(t.color)}">${esc(t.nickname.slice(0, 1))}</span>
        <div class="trainee-name"><strong>${esc(t.nickname)}</strong><span>UID ${esc(t.uid)} · ${esc(t.hall)}</span></div>
        <span class="trainee-arrow">${icon('arrow')}</span>
      </div>
      <div class="trainee-tags"><span class="tag ${levelClass(t.level)}">${esc(t.level)}</span><span class="tag">名额 +${t.plus}</span><span class="tag green">任务 ${t.tasks} 次</span></div>
      <div class="cycle-head"><span>唯一奖励周期</span><strong>第 ${t.week} / 4 周</strong></div>
      <div class="progress-track"><i style="width:${Math.min(t.week / 4 * 100, 100)}%"></i></div>
      <div class="cycle-foot"><span>${esc(t.boundAt)} 绑定</span><span>${esc(t.windowEnd)} 到期</span></div>
    </button>`).join('');
  $('#trainee-empty').classList.toggle('hidden', filtered.length > 0);
  $('#trainee-list').classList.toggle('hidden', filtered.length === 0);
  renderQuota();
}

function renderQuota() {
  const used = state.trainees.length;
  const percent = Math.min(used / 5 * 100, 100);
  $('#hero-used').textContent = used;
  $('#quota-used').textContent = used;
  $('#quota-available').textContent = used < 5 ? `还可绑定 ${5 - used} 人` : '名额已用完';
  $('#quota-ring').style.background = `conic-gradient(#efbc5d 0 ${percent}%, rgba(255,255,255,.12) ${percent}% 100%)`;
  $('#active-reward-count').textContent = used;
}

function openTrainee(id) {
  const t = state.trainees.find((item) => item.id === id);
  if (!t) return;
  $$('[data-trainee]').forEach((card) => card.classList.toggle('is-selected', Number(card.dataset.trainee) === id));
  $('#trainee-detail').innerHTML = `
    <div class="detail-person"><span class="trainee-avatar" style="${avatarStyle(t.color)}">${esc(t.nickname.slice(0, 1))}</span><div><h2 id="trainee-modal-title">${esc(t.nickname)}</h2><p>UID ${esc(t.uid)} · ${esc(t.hall)} · ${esc(t.level)}</p></div></div>
    <div class="detail-metrics"><div class="detail-metric"><span>上周任务</span><strong>${t.tasks} 次</strong></div><div class="detail-metric"><span>上周流水</span><strong>¥ ${t.revenue}</strong></div><div class="detail-metric"><span>当周排档</span><strong>${t.schedule} 天</strong></div></div>
    <div class="detail-cycle"><div class="cycle-head"><h3>唯一 4 周奖励窗口</h3><strong>第 ${t.week} / 4 周</strong></div><div class="progress-track"><i style="width:${Math.min(t.week / 4 * 100, 100)}%"></i></div><p>${esc(t.boundAt)} 绑定 · ${esc(t.windowEnd)} 到期</p><p>重绑或换培训师也沿用首次窗口，不会重新开始计算。最后查询：${esc(t.lastQuery)}</p></div>
    ${renderEcology(t.uid)}
    <div class="detail-footer"><span>解散不会删除历史奖励；再次绑定仍沿用原周期。</span><button class="btn danger" id="detail-unbind" data-id="${t.id}">解散绑定</button></div>`;
  openModal('trainee-modal');
  $('#detail-unbind').addEventListener('click', () => {
    state.unbindId = t.id;
    closeModal('trainee-modal');
    $('#confirm-copy').textContent = `将解散与「${t.nickname}」（UID ${t.uid}）的绑定。历史奖励会保留，重新绑定也不会重置首次奖励窗口。`;
    openModal('confirm-modal');
  });
}

function confirmUnbind() {
  const t = state.trainees.find((item) => item.id === state.unbindId);
  if (!t) return;
  state.trainees = state.trainees.filter((item) => item.id !== t.id);
  state.history.unshift({ id: Date.now(), uid: t.uid, trainee: t.nickname, trainer: '思思仙女', trainerUid: '91001', boundAt: `${t.boundAt} 09:00`, unboundAt: '2026-11-30 16:00', window: `${t.boundAt} ~ ${t.windowEnd}`, weeks: t.week, note: '用户手动解散，历史保留', rewards: [] });
  closeModal('confirm-modal');
  state.unbindId = null;
  renderAll();
  toast(`已解散与「${t.nickname}」的绑定（演示）`);
}

function renderRewards() {
  const rewards = state.rewards.filter((r) => r.status === state.rewardFilter);
  $('#reward-list').innerHTML = rewards.length ? rewards.map((r, index) => {
    const trainee = state.trainees.find((t) => t.uid === r.uid);
    return `<article class="reward-item" style="--i:${index}"><div class="reward-person"><span class="trainee-avatar" style="${avatarStyle(trainee?.color || 'amber')}">${esc(r.nickname.slice(0, 1))}</span><div><h3>${esc(r.nickname)} <span class="tag ${r.status === 'granted' ? 'green' : 'gold'}">${r.status === 'granted' ? '已发放' : '待确认'}</span></h3><p>UID ${esc(r.uid)} · ${esc(r.label)}${r.date ? ` · ${esc(r.date)}` : ''}</p></div></div><div class="reward-amount"><strong>${r.amount} × 2</strong><span>培训师和妹妹各一份</span>${r.status === 'pending' ? `<div class="reward-actions"><button class="btn primary" data-grant="${r.id}">标记已发</button></div>` : ''}</div></article>`;
  }).join('') : '<div class="empty-state"><h3>当前没有该状态的奖励</h3><p>切换上方标签查看其他记录。</p></div>';
  const pending = state.rewards.filter((r) => r.status === 'pending').length;
  const granted = state.rewards.filter((r) => r.status === 'granted').length;
  const summaryStats = $$('.reward-summary-stat strong');
  summaryStats[0].innerHTML = `${pending}<small>档</small>`;
  summaryStats[1].innerHTML = `${granted}<small>档</small>`;
  $('#reward-nav-count').textContent = pending;
  $('#mobile-reward-count').textContent = pending;
  $('#reward-nav-count').classList.toggle('hidden', pending === 0);
  $('#mobile-reward-count').classList.toggle('hidden', pending === 0);
}

function renderHistory() {
  $('#history-list').innerHTML = state.history.length ? state.history.map((h) => `
    <article class="history-item"><div class="history-head"><strong>${esc(h.trainee)} <span class="tag">UID ${esc(h.uid)}</span></strong><span>原培训师：${esc(h.trainer)}（${esc(h.trainerUid)}）</span></div><div class="history-meta"><span>绑定 ${esc(h.boundAt)}</span><span>解散 ${esc(h.unboundAt)}</span><span>窗口 ${esc(h.window)}</span><span>累计 ${h.weeks}/4 周</span></div><div class="history-rewards">${h.rewards.length ? h.rewards.map((r) => `<span class="tag green">${esc(r.label)} · 已发放 ${esc(r.date)}</span>`).join('') : '<span class="tag">无奖励记录</span>'}<span class="tag">${esc(h.note)}</span></div></article>`).join('') : '<div class="empty-state"><p>暂无历史培训师绑定。</p></div>';
}

function renderAll() {
  renderTrainees();
  renderRewards();
  renderHistory();
}

function setBindStep(step) {
  $$('.step-indicator > div').forEach((item, index) => item.classList.toggle('active', index < step));
}

function lookupUid(uid) {
  const result = $('#lookup-result');
  const candidate = candidates[uid];
  state.candidate = candidate || null;
  if (!candidate) {
    setBindStep(1);
    result.innerHTML = `<div class="lookup-profile"><div class="check-item failed">${icon('x')}未找到该 UID 的演示资料，请输入 80004、80005、80006 或 80007。</div></div>`;
    return;
  }
  setBindStep(2);
  const hasSlots = state.trainees.length < 5;
  const alreadyBound = state.trainees.some((trainee) => trainee.uid === uid);
  const checks = [...candidate.checks,
    { text: alreadyBound ? '该妹妹已在你的生效绑定中，不能重复绑定' : '当前没有重复的生效绑定', ok: !alreadyBound },
    { text: hasSlots ? `当前名额 ${state.trainees.length}/5，可以绑定` : '当前名额已满，无法继续绑定', ok: hasSlots }];
  const eligible = checks.every((check) => check.ok);
  const windowNote = candidate.history
    ? '<strong>检测到历史培训师绑定</strong>首次窗口为 2026-11-02 ~ 2026-11-30，已使用 3 周。本次换绑仅继承最后 1 周，不会获得新的 4 周。'
    : '<strong>这是首次培训师绑定</strong>奖励从次周周一开始，共 4 周。以后解散、重绑或换培训师，都沿用这个窗口。';
  result.innerHTML = `<div class="lookup-profile"><div class="lookup-person"><span class="trainee-avatar">${esc(candidate.nickname.slice(0, 1))}</span><div><h3>${esc(candidate.nickname)}</h3><p>UID ${esc(candidate.uid)} · ${esc(candidate.hall)} · ${esc(candidate.level)}</p></div></div><div class="check-list">${checks.map((check) => `<div class="check-item ${check.ok ? '' : 'failed'}">${icon(check.ok ? 'check' : 'x')}<span>${esc(check.text)}</span></div>`).join('')}</div><div class="window-note">${windowNote}</div>${renderEcology(uid, true)}<div class="lookup-actions"><button class="btn secondary" id="lookup-cancel">重新输入</button>${eligible ? '<button class="btn primary" id="lookup-confirm">确认绑定</button>' : '<button class="btn secondary" disabled>暂不可绑定</button>'}</div></div>`;
  $('#lookup-cancel').addEventListener('click', resetLookup);
  if (eligible) $('#lookup-confirm').addEventListener('click', confirmBind);
}

function resetLookup() {
  state.candidate = null;
  $('#lookup-result').innerHTML = '';
  $('#bind-uid').value = '';
  syncFloatField($('#bind-uid'));
  $('#bind-uid').focus();
  setBindStep(1);
}

function confirmBind() {
  const candidate = state.candidate;
  if (!candidate || state.trainees.length >= 5 || state.trainees.some((trainee) => trainee.uid === candidate.uid)) {
    toast(candidate && state.trainees.some((trainee) => trainee.uid === candidate.uid) ? '该妹妹已在生效绑定中，不能重复绑定' : '当前名额已满或绑定已失效');
    return;
  }
  setBindStep(3);
  state.trainees.push({ id: state.nextId++, uid: candidate.uid, nickname: candidate.nickname, hall: candidate.hall, level: candidate.level, plus: candidate.level.includes('金') ? 3 : candidate.level.includes('银') ? 1 : 0, week: candidate.history ? 4 : 1, tasks: 0, revenue: 0, schedule: 0, boundAt: '2026-11-30', windowEnd: candidate.history ? '2026-11-30' : '2026-12-28', lastQuery: '刚刚', color: state.nextId % 2 ? 'green' : 'amber' });
  state.rewards.unshift({ id: Date.now(), uid: candidate.uid, nickname: candidate.nickname, label: '周任务 ≥ 6 次 + 铜牌及以上', amount: 12.8, status: 'pending', date: '' });
  renderAll();
  resetLookup();
  switchView('home');
  toast(`已绑定「${candidate.nickname}」，奖励周期未重置（演示）`);
}

function simulateRefresh(button) {
  startPageProgress();
  button.disabled = true;
  toast('正在同步演示数据…');
  setTimeout(() => {
    button.disabled = false;
    closeModal('account-modal');
    finishPageProgress();
    toast('昵称、大厅和周数据已刷新（演示）');
  }, 700);
}

$$('[data-view]').forEach((button) => button.addEventListener('click', () => switchView(button.dataset.view)));
$('#trainee-search').addEventListener('input', renderTrainees);
$('#trainee-list').addEventListener('click', (event) => {
  const card = event.target.closest('[data-trainee]');
  if (card) openTrainee(Number(card.dataset.trainee));
});
$('#confirm-unbind').addEventListener('click', () => confirmUnbind());
$('#lookup-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const uid = $('#bind-uid').value.trim();
  if (!uid) return toast('请先输入妹妹 UID');
  const submit = $('button[type="submit"]', event.currentTarget);
  startPageProgress();
  submit.disabled = true;
  submit.textContent = '查询中…';
  $('#lookup-result').setAttribute('aria-busy', 'true');
  $('#lookup-result').innerHTML = '<div class="lookup-skeleton" aria-label="正在查询 UID"><div class="skeleton-person"><div class="skeleton-avatar"></div><div class="skeleton-line"></div></div><div class="skeleton-line"></div><div class="skeleton-line"></div><div class="skeleton-line"></div></div>';
  setTimeout(() => {
    submit.disabled = false;
    submit.innerHTML = `${icon('search')}查询`;
    lookupUid(uid);
    $('#lookup-result').setAttribute('aria-busy', 'false');
    finishPageProgress();
  }, 650);
});
$$('[data-reward-filter]').forEach((button) => button.addEventListener('click', () => {
  state.rewardFilter = button.dataset.rewardFilter;
  $$('[data-reward-filter]').forEach((item) => {
    const active = item === button;
    item.classList.toggle('active', active);
    item.setAttribute('aria-selected', active);
  });
  renderRewards();
}));
$('#reward-list').addEventListener('click', (event) => {
  const button = event.target.closest('[data-grant]');
  if (!button) return;
  const reward = state.rewards.find((r) => r.id === Number(button.dataset.grant));
  reward.status = 'granted';
  reward.date = '2026-11-30 16:30';
  renderRewards();
  toast(`已确认「${reward.nickname}」的奖励（演示）`);
});
$$('[data-close]').forEach((button) => button.addEventListener('click', () => closeModal(button.dataset.close)));
$$('.modal-mask').forEach((modal) => modal.addEventListener('click', (event) => {
  if (event.target === modal) closeModal(modal.id);
}));
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') $$('.modal-mask:not(.hidden)').forEach((modal) => closeModal(modal.id));
  if (event.key === 'Tab') {
    const modal = $('.modal-mask:not(.hidden)');
    if (!modal) return;
    const focusable = $$('button:not(:disabled), input:not(:disabled), [tabindex="0"]', modal).filter((el) => el.offsetParent !== null);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  }
});
$('#refresh-data').addEventListener('click', (event) => simulateRefresh(event.currentTarget));
$('#account-refresh').addEventListener('click', (event) => simulateRefresh(event.currentTarget));
['#side-menu', '#mobile-menu'].forEach((selector) => $(selector).addEventListener('click', () => openModal('account-modal')));
$('#change-password').addEventListener('click', () => {
  closeModal('account-modal');
  openModal('password-modal');
});
$('#password-form').addEventListener('submit', (event) => {
  event.preventDefault();
  closeModal('password-modal');
  event.currentTarget.reset();
  toast('密码修改交互已完成（演示，不会真实修改）');
});
function showLogin() {
  $$('.modal-mask:not(.hidden)').forEach((modal) => closeModal(modal.id));
  clearLoginError();
  loginScreen.classList.remove('is-entering');
  $('#login-screen').classList.remove('hidden');
  document.body.style.overflow = 'hidden';
}
function hideLogin() {
  loginScreen.classList.remove('is-entering');
  $('#login-screen').classList.add('hidden');
  document.body.style.overflow = '';
}
function clearLoginError() {
  $('#login-form').classList.remove('has-error');
  $('#login-password').removeAttribute('aria-invalid');
  $('#login-error').classList.add('hidden');
}
function showLoginError(message) {
  const form = $('#login-form');
  form.classList.remove('has-error');
  void form.offsetWidth;
  form.classList.add('has-error');
  $('#login-password').setAttribute('aria-invalid', 'true');
  $('#login-error').textContent = message;
  $('#login-error').classList.remove('hidden');
  $('#login-password').focus();
}
$('#account-login').addEventListener('click', showLogin);
$('#login-password').addEventListener('input', clearLoginError);
$('#login-uid').addEventListener('input', clearLoginError);
$('#login-form').addEventListener('submit', (event) => {
  event.preventDefault();
  clearLoginError();
  const uid = $('#login-uid').value.trim();
  const password = $('#login-password').value;
  if (!uid || !password) return showLoginError('请输入 UID 和密码');
  if (uid !== '91001' || password !== '1001') return showLoginError('UID 或密码错误，请重新输入（演示密码 1001）');
  const submit = $('.login-submit');
  submit.disabled = true;
  submit.classList.add('is-success');
  $('#login-submit-label').textContent = '验证成功，正在进入';
  loginScreen.classList.add('is-entering');
  startPageProgress();
  setTimeout(() => {
    hideLogin();
    switchView('home');
    submit.disabled = false;
    submit.classList.remove('is-success');
    $('#login-submit-label').textContent = '进入演示工作台';
    finishPageProgress();
    toast('欢迎回来，思思仙女（演示）');
  }, reducedMotion.matches ? 80 : 750);
});

const loginScreen = $('#login-screen');
loginScreen.addEventListener('pointermove', (event) => {
  if (reducedMotion.matches || window.innerWidth <= 760) return;
  const x = event.clientX / window.innerWidth - .5;
  const y = event.clientY / window.innerHeight - .5;
  loginScreen.style.setProperty('--mx', `${x * 22}px`);
  loginScreen.style.setProperty('--my', `${y * 18}px`);
  $('#login-form').style.setProperty('--rx', `${-y * 3}deg`);
  $('#login-form').style.setProperty('--ry', `${x * 4}deg`);
  const cardRect = $('#login-form').getBoundingClientRect();
  $('#login-form').style.setProperty('--gx', `${event.clientX - cardRect.left}px`);
  $('#login-form').style.setProperty('--gy', `${event.clientY - cardRect.top}px`);
});
loginScreen.addEventListener('pointerleave', () => {
  loginScreen.style.setProperty('--mx', '0px');
  loginScreen.style.setProperty('--my', '0px');
  $('#login-form').style.setProperty('--rx', '0deg');
  $('#login-form').style.setProperty('--ry', '0deg');
});

function updateBackTop() {
  $('#back-top').classList.toggle('hidden', window.scrollY < 240);
}
window.addEventListener('scroll', updateBackTop, { passive: true });
$('#back-top').addEventListener('click', () => window.scrollTo({ top: 0, behavior: reducedMotion.matches ? 'auto' : 'smooth' }));
updateBackTop();

document.addEventListener('pointerdown', (event) => {
  const button = event.target.closest('.btn');
  if (!button || button.disabled || reducedMotion.matches) return;
  const rect = button.getBoundingClientRect();
  const ripple = document.createElement('span');
  ripple.className = 'button-ripple';
  ripple.style.left = `${event.clientX - rect.left - 9}px`;
  ripple.style.top = `${event.clientY - rect.top - 9}px`;
  button.appendChild(ripple);
  setTimeout(() => ripple.remove(), 600);
});

let ruleIndex = 0;
const ruleTitles = ['名额规则', '奖励周期', '绑定资格', '解散判定', '数据与操作'];
function renderRuleDeck() {
  const cards = $$('[data-rule-card]');
  cards.forEach((card, index) => {
    const offset = (index - ruleIndex + cards.length) % cards.length;
    card.dataset.position = offset === 0 ? 'current' : offset === 1 ? 'next' : offset === 2 ? 'behind' : 'hidden';
    card.setAttribute('aria-hidden', String(offset !== 0));
    card.inert = offset > 2;
  });
  $$('[data-rule-dot]').forEach((dot, index) => {
    dot.classList.toggle('active', index === ruleIndex);
    dot.setAttribute('aria-current', index === ruleIndex ? 'true' : 'false');
  });
  $('#rule-live').textContent = `第 ${ruleIndex + 1} 张，共 ${cards.length} 张：${ruleTitles[ruleIndex]}`;
}
function changeRuleCard(step) {
  const count = $$('[data-rule-card]').length;
  ruleIndex = (ruleIndex + step + count) % count;
  renderRuleDeck();
}
$$('[data-rule-card]').forEach((card) => card.addEventListener('click', () => {
  if (card.dataset.position !== 'current') {
    ruleIndex = Number(card.dataset.ruleCard);
    renderRuleDeck();
  }
}));
$$('[data-rule-dot]').forEach((dot) => dot.addEventListener('click', () => {
  ruleIndex = Number(dot.dataset.ruleDot);
  renderRuleDeck();
}));
$('#rule-deck').addEventListener('keydown', (event) => {
  if (event.key === 'ArrowLeft') { event.preventDefault(); changeRuleCard(-1); }
  if (event.key === 'ArrowRight') { event.preventDefault(); changeRuleCard(1); }
});
renderRuleDeck();

renderAll();
const requestedView = new URLSearchParams(window.location.search).get('view');
if (viewOrder.includes(requestedView)) switchView(requestedView);
requestAnimationFrame(updateNavSlider);
startPageProgress();
if (document.readyState === 'complete') finishPageProgress();
else window.addEventListener('load', finishPageProgress, { once: true });
setTimeout(finishPageProgress, 1600);

if (document.documentElement.classList.contains('embedded') && window.parent !== window) {
  const sendContentHeight = () => {
    const height = Math.max(document.body.scrollHeight, document.documentElement.scrollHeight);
    window.parent.postMessage({ type: 'trainer-content-height', height }, '*');
  };
  if (window.ResizeObserver) new ResizeObserver(sendContentHeight).observe(document.body);
  window.addEventListener('load', sendContentHeight, { once: true });
  sendContentHeight();
}

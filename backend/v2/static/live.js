let liveCsrfToken = '';
let liveCandidate = null;
const liveEcology = {};
const openTraineeWithMockData = openTrainee;

async function liveApi(url, options = {}) {
  const method = options.method || 'GET';
  const headers = { Accept: 'application/json', ...(options.headers || {}) };
  if (options.body && typeof options.body !== 'string') {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(options.body);
  }
  if (method !== 'GET' && method !== 'HEAD') {
    if (!liveCsrfToken) {
      const csrf = await fetch('/api/v2/csrf', { headers: { Accept: 'application/json' } });
      const data = await csrf.json();
      if (!csrf.ok) throw new Error(data.msg || '无法获取安全令牌');
      liveCsrfToken = data.token;
    }
    headers['X-CSRF-Token'] = liveCsrfToken;
  }
  const response = await fetch(url, { ...options, method, headers });
  const data = await response.json().catch(() => ({ ok: false, msg: '响应解析失败' }));
  if (response.status === 403 && !options._csrfRetried) {
    liveCsrfToken = '';
    return liveApi(url, { ...options, _csrfRetried: true });
  }
  if (response.status === 401 && !options.noAuthRedirect) showLogin();
  if (!response.ok) {
    const error = new Error(data.msg || `请求失败 (${response.status})`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function liveLevel(level) {
  return String(level || '').split('（')[0] || '未评级';
}

function liveMapTrainee(t) {
  const weeksLeft = Number(t.weeks_left || 0);
  return {
    id: t.binding_id, binding_id: t.binding_id, uid: t.uid, nickname: t.nickname,
    hall: t.hall_name || '', level: liveLevel(t.best_level), plus: t.slot_plus || 0,
    week: t.window_status === 'not_started' ? 0 : t.window_status === 'in_window' ? Math.max(4 - weeksLeft, 1) : 4,
    tasks: 0, revenue: 0, schedule: 0, boundAt: t.bound_at,
    windowEnd: t.window_end, lastQuery: t.last_queried_at || '本月未查询', color: 'amber',
  };
}

const closeModalBeforePolicy = closeModal;
closeModal = function (id) {
  if (id === 'password-modal' && state.forcePasswordChange) {
    toast('首次登录需要先设置新密码');
    return;
  }
  closeModalBeforePolicy(id);
};

function livePasswordPolicy(required) {
  state.forcePasswordChange = required;
  if (!required) {
    $('#password-title').textContent = '修改密码';
    $('#password-help').textContent = '修改成功后，请使用新密码重新登录。';
    $$('[data-close="password-modal"]').forEach((el) => el.classList.remove('hidden'));
    return;
  }
  $('#password-title').textContent = '首次登录，请设置新密码';
  $('#password-help').textContent = '初始密码只能作为首次登录凭证；未完成改密前，业务操作不可用。';
  $$('[data-close="password-modal"]').forEach((el) => el.classList.add('hidden'));
  openModal('password-modal');
}

async function liveLoadSession() {
  try {
    const r = await liveApi('/api/portal/me', { noAuthRedirect: true });
    state.currentUser = r.trainer;
    $$('.side-user strong, .account-profile strong').forEach((el) => { el.textContent = r.trainer.nickname; });
    $$('.side-user span').forEach((el) => { el.textContent = `UID ${r.trainer.uid}`; });
    $$('.side-user .avatar, .account-profile .avatar').forEach((el) => { el.textContent = r.trainer.nickname.slice(0, 1); });
    $('.account-profile p').textContent = `UID ${r.trainer.uid} · ${r.role === 'trainer' ? '培训师' : r.role === 'sister' ? '姐妹团姐姐' : '新人'}`;
    $('.mobile-header .brand span').textContent = `${r.trainer.nickname} · ${r.trainer.uid}`;
    $('#home-title').textContent = `下午好，${r.trainer.nickname}`;
    $('#uid-help').textContent = `培训师固定为当前登录的「${r.trainer.nickname}」，请输入需要查询或绑定的妹妹 UID。`;
    const qualified = r.role === 'trainer' && Boolean(r.slots);
    state.trainees = qualified ? r.slots.trainees.map(liveMapTrainee) : [];
    state.totalSlots = qualified ? r.slots.total_slots : 0;
    state.baseSlots = qualified ? r.slots.base_slots : 0;
    livePasswordPolicy(Boolean(r.needs_password_change));
    renderAll();
    if (!qualified) {
      state.rewards = [];
      state.history = [];
      renderRewards();
      renderHistory();
      toast('账号无培训师权限');
      return true;
    }
    if (!r.needs_password_change) await liveLoadRewards();
    return true;
  } catch (error) {
    if (error.status !== 401) toast(error.message);
    return false;
  }
}

renderQuota = function () {
  const used = state.trainees.length;
  const total = state.totalSlots || 0;
  const percent = total ? Math.min(used / total * 100, 100) : 0;
  $('#hero-used').textContent = used;
  $('#quota-used').textContent = used;
  $('.quota-ring span').textContent = `/ ${total} 人已绑定`;
  $('#quota-available').textContent = used < total ? `还可绑定 ${total - used} 人` : '名额已用完';
  $('#quota-ring').style.background = `conic-gradient(#efbc5d 0 ${percent}%, rgba(255,255,255,.12) ${percent}% 100%)`;
  $('#active-reward-count').textContent = used;
  $('.metric-strip > div:first-child small').textContent = `基础 ${state.baseSlots || 0} + 额外 ${Math.max(total - (state.baseSlots || 0), 0)}`;
  $('.metric-strip > div:first-child > strong').textContent = total;
};

async function liveLoadRewards() {
  const r = await liveApi('/api/v2/rewards');
  state.rewards = r.items.filter((item) => ['pending', 'granted'].includes(item.status)).map((item) => ({
    id: item.id, uid: item.uid, nickname: item.nickname, label: item.label,
    amount: item.amount, status: item.status, date: item.date,
  }));
  state.history = r.history.map((h) => ({
    id: h.binding_id, uid: h.uid || '', trainee: h.trainee_nickname || h.trainee || '',
    trainer: h.side_nickname, trainerUid: h.side_uid, boundAt: h.bound_at,
    unboundAt: h.unbound_at, window: `${h.window_start} ~ ${h.window_end}`,
    weeks: h.weeks_consumed, note: h.note,
    rewards: h.rewards.map((g) => ({ label: g.label, status: g.status, date: g.granted_at })),
  }));
  $('.reward-summary > div:first-child > strong').textContent = '每位妹妹按首次绑定独立计算';
  renderRewards();
  renderHistory();
}

renderRewards = function () {
  const rewards = state.rewards.filter((r) => r.status === state.rewardFilter);
  $('#reward-list').innerHTML = rewards.length ? rewards.map((r, index) => `
    <article class="reward-item" style="--i:${index}"><div class="reward-person"><span class="trainee-avatar">${esc(r.nickname.slice(0, 1))}</span><div><h3>${esc(r.nickname)} <span class="tag ${r.status === 'granted' ? 'green' : 'gold'}">${r.status === 'granted' ? '已发放' : '待发放'}</span></h3><p>UID ${esc(r.uid)} · ${esc(r.label)}${r.date ? ` · ${esc(r.date)}` : ''}</p></div></div><div class="reward-amount"><strong>${r.amount} × 2</strong><span>${r.status === 'pending' ? '等待管理员确认发放' : '培训师和妹妹各一份'}</span></div></article>`).join('') : '<div class="empty-state"><h3>当前没有该状态的奖励</h3><p>切换上方标签查看其他记录。</p></div>';
  const pending = state.rewards.filter((r) => r.status === 'pending').length;
  const granted = state.rewards.filter((r) => r.status === 'granted').length;
  const summaryStats = $$('.reward-summary-stat strong');
  summaryStats[0].innerHTML = `${pending}<small>档</small>`;
  summaryStats[1].innerHTML = `${granted}<small>档</small>`;
  $('#reward-nav-count').textContent = pending;
  $('#mobile-reward-count').textContent = pending;
  $('#reward-nav-count').classList.toggle('hidden', pending === 0);
  $('#mobile-reward-count').classList.toggle('hidden', pending === 0);
};

function liveMapEcology(history) {
  const valid = history.filter((row) => row.score !== null && row.score !== undefined).slice().reverse();
  if (!valid.length) return null;
  const latest = valid[valid.length - 1];
  return {
    score: latest.score, grade: latest.eco_grade || '未评级',
    delta: Math.round((latest.score - valid[0].score) * 10) / 10,
    active: latest.active_hall ?? 0, maintain: latest.maintain_score ?? 0, flow: latest.flow ?? 0,
    weeks: valid.map((row) => [row.week_start.slice(5), row.score]),
  };
}

renderEcology = function (uid, compact = false) {
  const eco = liveEcology[uid];
  if (!eco) return '<div class="muted" style="margin-top:12px">暂无可展示的生态分归档数据</div>';
  const scores = eco.weeks.map((week) => Number(week[1]));
  const min = Math.min(...scores) - 25;
  const max = Math.max(...scores) + 10;
  return `<section class="eco-panel ${compact ? 'compact' : ''}" aria-label="生态分最近四周趋势"><div class="eco-head"><div><span>生态分 · ${esc(eco.grade)} 级</span><strong>${eco.score}</strong></div><span class="eco-delta ${eco.delta >= 0 ? 'up' : 'down'}">${eco.delta >= 0 ? '↑' : '↓'} ${Math.abs(eco.delta)}<small>较最早有效周</small></span></div><div class="eco-bars">${eco.weeks.map((week) => {
    const height = Math.max(18, Math.round((Number(week[1]) - min) / (max - min) * 100));
    return `<div class="eco-bar" title="${esc(week[0])} 生态分 ${week[1]}"><span>${week[1]}</span><div><i style="height:${height}%"></i></div><small>${esc(week[0])}</small></div>`;
  }).join('')}</div><div class="eco-sub"><span>活跃大厅 <b>${eco.active}</b></span><span>维护老板 <b>${eco.maintain}</b></span><span>最新流水 <b>¥${eco.flow}</b></span></div></section>`;
};

openTrainee = async function (id) {
  const t = state.trainees.find((item) => item.id === id);
  if (!t) return;
  startPageProgress();
  openModal('trainee-modal');
  $('#trainee-detail').innerHTML = '<div class="lookup-skeleton"><div class="skeleton-person"><div class="skeleton-avatar"></div><div class="skeleton-line"></div></div><div class="skeleton-line"></div><div class="skeleton-line"></div></div>';
  try {
    const r = await liveApi(`/api/v2/trainee/${encodeURIComponent(t.uid)}/detail`);
    const compare = r.result.compare || {};
    t.tasks = Number(compare.daily_task_count?.last || 0);
    t.revenue = compare.week_revenue?.last || 0;
    t.schedule = Number(compare.week_schedule_days?.this || 0);
    liveEcology[t.uid] = liveMapEcology(r.ecology.history || []);
    openTraineeWithMockData(id);
  } catch (error) {
    $('#trainee-detail').innerHTML = `<div class="empty-state"><h3>数据查询失败</h3><p>${esc(error.message)}</p></div>`;
  } finally {
    finishPageProgress();
  }
};

async function liveLookup(uid) {
  const result = $('#lookup-result');
  startPageProgress();
  result.setAttribute('aria-busy', 'true');
  result.innerHTML = '<div class="lookup-skeleton"><div class="skeleton-person"><div class="skeleton-avatar"></div><div class="skeleton-line"></div></div><div class="skeleton-line"></div><div class="skeleton-line"></div></div>';
  try {
    const lookup = await liveApi(`/api/uid-lookup?uid=${encodeURIComponent(uid)}`);
    if (!lookup.found) throw new Error(lookup.msg || '未找到该 UID');
    const info = lookup.info;
    const cycle = await liveApi(`/api/v2/reward-cycle/${encodeURIComponent(uid)}`);
    const ecology = await liveApi(`/api/v2/ecology/${encodeURIComponent(uid)}`);
    liveEcology[uid] = liveMapEcology(ecology.history || []);
    liveCandidate = { ...info, uid, cycle };
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const protectionDate = new Date(`${info.protection_end || ''}T23:59:59`);
    const inProtection = info.protection_end && !Number.isNaN(protectionDate.getTime()) && protectionDate >= today;
    const notElite = info.is_elite !== '是';
    const hasSlots = state.trainees.length < state.totalSlots;
    const alreadyBound = state.trainees.some((trainee) => trainee.uid === uid);
    const checks = [
      { ok: inProtection, text: inProtection ? `保护期至 ${info.protection_end}` : '不在新人保护期内，不能绑定' },
      { ok: notElite, text: notElite ? '非精英队长，可绑定' : '该 UID 是精英队长，不能绑定' },
      { ok: !alreadyBound, text: alreadyBound ? '该妹妹已在你的生效绑定中' : '当前没有重复的生效绑定' },
      { ok: hasSlots, text: hasSlots ? `当前名额 ${state.trainees.length}/${state.totalSlots}，可以绑定` : '当前名额已满' },
    ];
    const eligible = checks.every((check) => check.ok);
    const windowNote = cycle.has_history
      ? `<strong>检测到历史培训师绑定</strong>首次窗口 ${cycle.window_start} ~ ${cycle.window_end}，累计已计 ${cycle.total_weeks_consumed}/4 周，剩余 ${cycle.weeks_left} 周。重绑不会获得新的周期。`
      : '<strong>这是首次培训师绑定</strong>奖励从次周周一开始，共 4 周。以后重绑或换培训师都沿用这个窗口。';
    setBindStep(2);
    result.innerHTML = `<div class="lookup-profile"><div class="lookup-person"><span class="trainee-avatar">${esc(info.nickname.slice(0, 1))}</span><div><h3>${esc(info.nickname)}</h3><p>UID ${esc(uid)} · ${esc(info.hall_name || '')} · ${esc(info.week_level || '')}</p></div></div><div class="check-list">${checks.map((check) => `<div class="check-item ${check.ok ? '' : 'failed'}">${icon(check.ok ? 'check' : 'x')}<span>${esc(check.text)}</span></div>`).join('')}</div><div class="window-note">${windowNote}</div>${renderEcology(uid, true)}<div class="lookup-actions"><button class="btn secondary" id="lookup-cancel" type="button">重新输入</button>${eligible ? '<button class="btn primary" id="lookup-confirm" type="button">确认绑定</button>' : '<button class="btn secondary" disabled type="button">暂不可绑定</button>'}</div></div>`;
    $('#lookup-cancel').addEventListener('click', resetLookup);
    if (eligible) $('#lookup-confirm').addEventListener('click', liveConfirmBind);
  } catch (error) {
    result.innerHTML = `<div class="lookup-profile"><div class="check-item failed">${icon('x')}${esc(error.message)}</div></div>`;
  } finally {
    result.setAttribute('aria-busy', 'false');
    finishPageProgress();
  }
}

async function liveConfirmBind() {
  if (!liveCandidate) return;
  const uid = liveCandidate.uid;
  if (state.trainees.some((trainee) => trainee.uid === uid) || state.trainees.length >= state.totalSlots) {
    toast('名额已满或该妹妹已有生效绑定');
    return;
  }
  const button = $('#lookup-confirm');
  button.disabled = true;
  button.textContent = '绑定中…';
  startPageProgress();
  try {
    await liveApi('/api/portal/bind', { method: 'POST', body: {
      trainee_uid: uid, trainee_nickname: liveCandidate.nickname, trainee_hall: liveCandidate.hall_name,
    } });
    await liveLoadSession();
    resetLookup();
    switchView('home');
    toast(`已绑定「${liveCandidate.nickname}」`);
  } catch (error) {
    toast(error.message);
  } finally {
    liveCandidate = null;
    finishPageProgress();
  }
}

confirmUnbind = async function () {
  const t = state.trainees.find((item) => item.id === state.unbindId);
  if (!t) return;
  startPageProgress();
  try {
    await liveApi('/api/portal/unbind', { method: 'POST', body: { binding_id: t.binding_id } });
    closeModal('confirm-modal');
    state.unbindId = null;
    await liveLoadSession();
    toast(`已解散与「${t.nickname}」的绑定`);
  } catch (error) {
    toast(error.message);
  } finally {
    finishPageProgress();
  }
};

simulateRefresh = async function (button) {
  button.disabled = true;
  startPageProgress();
  try {
    const r = await liveApi('/api/portal/refresh', { method: 'POST' });
    await liveLoadSession();
    closeModal('account-modal');
    toast(`已刷新 ${r.queried.length} 人${r.errors.length ? `，${r.errors.length} 人失败` : ''}`);
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
    finishPageProgress();
  }
};

$('#lookup-form').addEventListener('submit', (event) => {
  event.preventDefault();
  event.stopImmediatePropagation();
  const uid = $('#bind-uid').value.trim();
  if (!/^\d+$/.test(uid)) return toast('UID 应为数字');
  liveLookup(uid);
}, true);

$('#password-form').addEventListener('submit', (event) => {
  event.preventDefault();
  event.stopImmediatePropagation();
  const oldPassword = $$('#password-form input[type=password]')[0].value;
  const newPassword = $('#new-password').value;
  const submit = $('#password-form button[type=submit]');
  submit.disabled = true;
  liveApi('/api/portal/change-password', { method: 'POST', body: { old_password: oldPassword, new_password: newPassword } })
    .then(async () => {
      livePasswordPolicy(false);
      closeModal('password-modal');
      event.target.reset();
      await liveLoadRewards();
      toast('密码已修改，业务功能已解锁');
    })
    .catch((error) => toast(error.message))
    .finally(() => { submit.disabled = false; });
}, true);

function syncFloatField(input) {
  const field = input?.closest('[data-float-field]');
  if (field) field.classList.toggle('is-filled', Boolean(input.value));
}

['login-uid', 'login-password', 'bind-uid'].forEach((id) => {
  const input = document.getElementById(id);
  if (!input) return;
  input.addEventListener('input', () => syncFloatField(input));
  syncFloatField(input);
});

$('#login-password-toggle').addEventListener('click', () => {
  const input = $('#login-password');
  const show = input.type === 'password';
  input.type = show ? 'text' : 'password';
  $('#login-password-toggle').setAttribute('aria-pressed', show ? 'true' : 'false');
  $('#login-password-toggle').setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
});

$('#login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  event.stopImmediatePropagation();
  clearLoginError();
  const uid = $('#login-uid').value.trim();
  const password = $('#login-password').value;
  const nickname = $('#login-nickname')?.value.trim() || '';
  if (!uid || !password) return showLoginError('请输入 UID 和密码');
  const submit = $('.login-submit');
  submit.disabled = true;
  startPageProgress();
  try {
    const loginResult = await liveApi('/api/v2/login', { method: 'POST', body: { uid, password, nickname } });
    submit.classList.add('is-success');
    $('#login-submit-label').textContent = '验证成功，正在进入';
    loginScreen.classList.add('is-entering');
    setTimeout(async () => {
      hideLogin();
      switchView('home');
      await liveLoadSession();
      if (loginResult.needs_password_change) $('#old-password').value = password;
      submit.disabled = false;
      submit.classList.remove('is-success');
      $('#login-submit-label').textContent = '进入培训师工作台';
      finishPageProgress();
      toast(state.currentUser?.role === 'trainer' ? '登录成功' : '账号无培训师权限');
    }, reducedMotion.matches ? 80 : 750);
  } catch (error) {
    if (error.data?.need_nickname) {
      $('#login-nickname-row').classList.remove('hidden');
      $('#login-nickname').focus();
    }
    showLoginError(error.message);
    submit.disabled = false;
    finishPageProgress();
  }
}, true);

(async function liveInit() {
  const loggedIn = await liveLoadSession();
  if (!loggedIn) showLogin();
  document.body.classList.remove('live-booting');
})();

"use strict";

const list = document.querySelector('#task-list');
const view = document.querySelector('#task');
const search = document.querySelector('#search');
const connection = document.querySelector('#connection');
const announcement = document.querySelector('#task-announcement');
const feedbackNotes = new Map();
const feedbackErrors = new Map();
const openDetails = new Map();
const historyFilters = new Map();
const labels = {
  IN_PROGRESS: ['已登记执行', ''], ACTIVE: ['已领取', ''], OFFERED: ['待下一端领取', ''],
  OFFER_HELD: ['发行复核中', 'hold'], AWAIT_USER_REVIEW: ['待用户验收', 'review'],
  DONE: ['用户已验收', 'done'], VOIDED: ['已作废', 'neutral'], BLOCKED: ['有阻断', 'hold'], CANCELLED: ['已取消', 'neutral'],
};
const collaborationStates = {
  solo: '单 Agent 执行', awaiting: '等待接力', collaborating: '协作中', completed: '协作已完成', paused: '协作已暂停',
};
const roundStates = {
  working: ['进行中', ''], awaiting_user: ['待你验收本轮', 'review'], complete: ['本轮已完成', 'done'],
  transferred: ['本轮已交接', 'neutral'], returned: ['本轮已退回', 'hold'], unknown: ['本轮状态待确认', 'neutral'],
};
const finalStates = {
  working: ['全任务进行中', ''], awaiting_user: ['待你验收全任务', 'review'],
  done: ['全任务已完成', 'done'], voided: ['全任务已作废', 'neutral'],
};
const reviewMethods = {agent: '由 Agent 核对 · 无需你验收', user: '由你验收', unknown: '验收人待确认'};
const qualityPhases = {
  intake: '核对要求', building: '执行任务', reviewing: '核对结果', repairing: '修正问题', verified: '已核对',
};
const modelStatuses = {
  READY: ['模型分工已核验', 'done'], UNKNOWN: ['模型分工待核', 'neutral'], MISMATCH: ['模型分工错配', 'hold'],
};
const receiverStates = {waiting: '等待领取', claiming: '正在领取', running: '执行中', failed: '执行失败',
  stopped: '已经退出', needs_followup: '待续接', advanced: '交接已推进'};
const runtimeLabels = {
  recent_activity: ['近期工具活动', 'live'],
  running: ['宿主观测到运行', 'live'], idle: ['宿主报告空闲', 'neutral'],
  waiting: ['宿主报告等待', 'review'], blocked: ['宿主报告阻断', 'hold'],
  closed: ['宿主报告已关闭', 'neutral'], archived: ['宿主报告已归档', 'neutral'], error: ['宿主报告异常', 'hold'],
  unknown: ['运行状态未核', 'neutral'],
};
let agents = {codex: 'Codex', workbuddy: 'WorkBuddy', dsh: 'DSH',
  doubao: '豆包工作', qwen: '通义千问', kimi: 'Kimi'};
const phaseLabels = {working: '已登记执行', checkpoint: '已存进展', blocked: '已登记阻断', idle: '已登记空闲'};
const roles = {owner: '负责端', reviewer: '审核端', producer: '生产端', author: '执行端', coordinator: '协调端', executor: '执行端'};
const dates = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});
let data = {tasks: [], unreadable: []};
let current = null;
let filter = 'all';
let shown = '';
let listed = '';
let requestInFlight = false;
let pendingRefresh = false;
let voteInFlight = null;
let notificationTimer;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}
function append(parent, ...children) {
  parent.append(...children);
  return parent;
}
function agent(value) {
  return agents[value] || value || '未分派';
}
function date(value) {
  if (!value) return '';
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) ? dates.format(parsed) : '';
}
function taskKey(task) {
  return task.project + '/' + task.task;
}
function statusBadge(label, style = '') {
  return element('span', label, 'badge ' + style);
}
function reviewScope(task) {
  return task.workflow?.review_scope === 'round' || task.workflow?.review_scope === 'final'
    ? task.workflow.review_scope : null;
}
function taskBadge(task) {
  if (task.state === 'AWAIT_USER_REVIEW') {
    if (reviewScope(task) === 'round') return statusBadge('待本轮验收', 'review');
    if (reviewScope(task) === 'final') return statusBadge('待全任务验收', 'review');
  }
  if (task.quality?.user_action === 'answer' && !['DONE', 'VOIDED', 'CANCELLED'].includes(task.state)) {
    return statusBadge('待你答复', 'review');
  }
  return statusBadge(...(labels[task.state] || [task.state || '状态未核', 'neutral']));
}
function modelAssignment(task) {
  return task.quality?.assignment;
}
function modelApprovalRequired(task) {
  return modelAssignment(task)?.status === 'MISMATCH' && modelAssignment(task).requires_user === true
    && !['DONE', 'VOIDED', 'CANCELLED'].includes(task.state);
}
function collaborationText(workflow) {
  if (!workflow) return '';
  const state = collaborationStates[workflow.state];
  if (workflow.need === 'solo') return `无需协作 · ${state || collaborationStates.solo}`;
  if (workflow.need !== 'needed') return '是否需要协作待确认';
  return state && workflow.state !== 'solo' ? `需要协作 · ${state}` : '需要协作 · 状态待确认';
}
function runtimeStatus(participant) {
  return runtimeLabels[String(participant?.runtime?.status || '').toLowerCase()] || runtimeLabels.unknown;
}
function runtimeBadge(participant) {
  return statusBadge(...runtimeStatus(participant));
}
function text(value) {
  if (value === null || value === undefined || value === '') return '';
  if (Array.isArray(value)) return value.map(text).filter(Boolean).join('、');
  if (typeof value === 'object') {
    return Object.entries(value).map(([key, item]) => `${key} ${text(item)}`).join('\n');
  }
  return String(value);
}
function titleOf(participant) {
  return participant?.runtime?.title || participant?.window || participant?.title || '';
}
function ownerOf(task) {
  return (task.participants || []).find(item => item.agent === task.owner && item.session === task.owner_session);
}
function windowName(participant) {
  return [agent(participant.agent), titleOf(participant) || '窗口名称未核'].join(' · ');
}
function toast(message) {
  const bar = document.querySelector('#toast');
  bar.textContent = message;
  bar.hidden = false;
  clearTimeout(notificationTimer);
  notificationTimer = setTimeout(() => { bar.hidden = true; }, 3500);
}
function button(title, className, action, key = '') {
  const control = element('button', title, className);
  control.type = 'button';
  control.dataset.control = key || title;
  control.addEventListener('click', action);
  return control;
}
async function copy(value) {
  try {
    await navigator.clipboard.writeText(value);
    toast('已复制');
  } catch {
    const box = element('textarea', null, 'copy-box');
    box.readOnly = true;
    box.value = value;
    box.setAttribute('aria-label', '可复制内容');
    const dialog = document.createElement('dialog');
    dialog.append(box, button('关闭', 'quiet', () => dialog.close()));
    dialog.addEventListener('close', () => dialog.remove());
    document.body.append(dialog);
    dialog.showModal();
    box.select();
  }
}
function panel(title, className = 'panel') {
  return append(element('section', null, className), element('h2', title));
}
function bullets(parent, values, render = value => element('li', text(value))) {
  if (values?.length) parent.append(append(element('ul', null, 'list'), ...values.map(render)));
}
function pathRow(label, value, key = value, copyLabel = '复制路径') {
  if (!value) return document.createDocumentFragment();
  return append(element('div', null, 'meta'), element('span', label), element('span', value, 'path'),
    button(copyLabel, 'quiet', () => copy(value), 'path:' + key));
}
function terms(rows) {
  const details = element('dl', null, 'terms');
  for (const [label, value] of rows) {
    const formatted = text(value);
    if (formatted) details.append(element('dt', label), element('dd', formatted));
  }
  return details.childNodes.length ? details : document.createDocumentFragment();
}
function details(key, label, className, defaultOpen = false) {
  const summary = append(element('summary'), label);
  summary.dataset.control = 'summary:' + key;
  const block = append(element('details', null, className), summary);
  block.dataset.detail = key;
  block.open = openDetails.get(key) ?? defaultOpen;
  return block;
}
function keepInput(container) {
  for (const block of container.querySelectorAll('details[data-detail]')) openDetails.set(block.dataset.detail, block.open);
  const focused = document.activeElement;
  if (!container.contains(focused) || !focused.dataset.control) return () => {};
  const key = focused.dataset.control;
  const start = focused.selectionStart;
  const end = focused.selectionEnd;
  const direction = focused.selectionDirection;
  return () => {
    const replacement = [...container.querySelectorAll('[data-control]')].find(item => item.dataset.control === key);
    if (!replacement) return;
    replacement.focus({preventScroll: true});
    if (Number.isInteger(start) && typeof replacement.setSelectionRange === 'function') replacement.setSelectionRange(start, end, direction);
  };
}
function progressOf(task) {
  const progress = task.progress || {};
  const {total, verified} = progress;
  const usable = Number.isInteger(total) && Number.isInteger(verified) && total > 0 && verified >= 0 && verified <= total;
  const result = usable ? Math.floor(100 * verified / total) : null;
  const estimate = progress.estimated_percent;
  const basis = text(progress.estimate_basis);
  const estimated = Number.isFinite(estimate) && estimate >= 0 && estimate <= 100 && basis ? estimate : null;
  return {...progress, result, estimated, basis};
}
function assignment(task) {
  const owner = ownerOf(task);
  if (task.state === 'OFFER_HELD' && !owner) return ['当前处理', '候选复核中'];
  if (task.state === 'VOIDED') return ['作废时间', date(task.lifecycle?.latest?.at) || '待核'];
  if (task.state === 'OFFERED') return ['下一接收端', agent(task.receiver)];
  if (task.quality?.user_action === 'answer' && !['DONE', 'VOIDED', 'CANCELLED'].includes(task.state)) {
    return ['下一步', '你答复问题'];
  }
  if (modelApprovalRequired(task)) return ['下一步', '你确认模型更换'];
  if (task.state === 'AWAIT_USER_REVIEW') {
    const scope = reviewScope(task);
    const action = scope === 'round' ? '你验收本轮' : scope === 'final' ? '你验收全任务' : '用户验收';
    return ['下一步', action];
  }
  if (task.state === 'DONE') return ['任务状态', '已完成验收'];
  return ['当前负责窗口', owner ? windowName(owner) : agent(task.owner)];
}
function matches(task) {
  const phrase = search.value.trim().toLowerCase();
  const windows = (task.participants || []).map(item => `${agent(item.agent)} ${titleOf(item)} ${item.session}`).join(' ');
  const round = task.workflow?.round;
  const matchesQuery = !phrase || [taskKey(task), task.goal, task.stage, round?.label, round?.goal, windows]
    .filter(Boolean).join(' ').toLowerCase().includes(phrase);
  if (!matchesQuery) return false;
  if (filter === 'voided') return task.state === 'VOIDED';
  if (task.state === 'VOIDED') return false;
  if (filter === 'review') return task.state === 'AWAIT_USER_REVIEW';
  if (filter === 'active') return !['AWAIT_USER_REVIEW', 'DONE', 'CANCELLED'].includes(task.state);
  if (filter === 'done') return task.state === 'DONE';
  return true;
}
function renderList() {
  const tasks = data.tasks.filter(matches);
  const filteredOut = current && !tasks.some(task => taskKey(task) === current);
  if (filteredOut || !current) current = tasks[0] ? taskKey(tasks[0]) : null;
  const archived = data.tasks.filter(task => task.state === 'VOIDED').length;
  const total = filter === 'voided' ? archived : data.tasks.length - archived;
  document.querySelector('#count').textContent = `${tasks.length} / ${total}`;
  const cards = tasks.map(task => {
    const progress = progressOf(task);
    const [lead, who] = assignment(task);
    return [taskKey(task), task.goal, task.state, lead, who, progress.result, progress.verified, progress.total,
      task.review_view?.label, task.final_view, collaborationText(task.workflow), reviewScope(task), task.quality?.user_action, task.delivery?.mode,
      modelAssignment(task)?.status];
  });
  const signature = JSON.stringify([current, cards]);
  if (signature === listed) return;
  listed = signature;
  const restore = keepInput(list);
  const rows = tasks.map((task, index) => {
    const [key, goal, , lead, who, result, verified, total, collaboration, , , , modelStatus] = cards[index];
    const row = button('', 'task-button', () => {
      current = key;
      renderList();
      renderTask();
    }, 'task:' + key);
    if (current === key) row.setAttribute('aria-current', 'true');
    const progress = progress.stale === true ? '待返工' : result === null ? '进度待核' : `${result}% · ${verified}/${total} 项`;
    append(row, append(element('span', null, 'row-head'), taskBadge(task),
      element('span', progress, 'row-progress' + (result === null ? ' pending' : ''))),
      element('strong', goal.length > 83 ? goal.slice(0, 83) + '…' : goal), element('small', key),
      element('span', `${lead} · ${who}`, 'row-lead'));
    if (collaboration) row.append(element('small', collaboration, 'row-collaboration'));
    if (modelStatus === 'MISMATCH') row.append(statusBadge(...modelStatuses.MISMATCH));
    return row;
  });
  list.replaceChildren(...(rows.length ? rows : [element('p', '当前筛选下没有任务', 'hint')]));
  restore();
}

function taskAction(task) {
  const restore = task.state === 'VOIDED';
  const action = restore ? 'restore' : 'void';
  const dialog = element('dialog', null, 'task-action-dialog');
  const title = element('h2', restore ? '恢复任务' : '作废任务');
  title.id = 'task-action-title';
  dialog.setAttribute('aria-labelledby', title.id);
  const description = restore ? '恢复作废前的任务状态，重新加入任务列表。' : '从默认列表移出此任务。归档、历史和证据可在「已作废」中查看和恢复。';
  dialog.append(title, element('p', task.goal, 'task-action-name'), element('p', description, 'hint'));
  if (!restore && ['IN_PROGRESS', 'ACTIVE'].includes(task.state)) {
    dialog.append(element('p', '正在运行的会话由对应宿主控制。', 'hint'));
  }
  const note = element('textarea');
  note.setAttribute('aria-label', '作废原因（可选）');
  note.placeholder = '作废原因（可选）';
  note.maxLength = 1000;
  if (!restore) dialog.append(note);
  const error = element('p', '', 'error');
  error.setAttribute('role', 'alert');
  const cancel = button('取消', 'quiet', () => dialog.close());
  const confirm = button(restore ? '确认恢复' : '确认作废', restore ? 'primary' : 'return', async () => {
    confirm.disabled = true;
    cancel.disabled = true;
    error.textContent = '';
    try {
      const response = await fetch('/api/task-lifecycle', {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-ERP-User-Action': 'task-lifecycle'},
        body: JSON.stringify({project: task.project, task: task.task, etag: task.lifecycle.etag,
          action, event_id: eventId, note: restore ? '' : note.value}),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || '任务状态未保存');
      dialog.close();
      if (restore) selectFilter('all');
      toast(restore ? '已恢复任务' : '已作废，可在「已作废」中查看或恢复');
      await refresh();
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      confirm.disabled = false;
      cancel.disabled = false;
    }
  });
  const eventId = crypto.randomUUID();
  dialog.addEventListener('cancel', event => { if (confirm.disabled) event.preventDefault(); });
  dialog.addEventListener('close', () => dialog.remove());
  dialog.append(append(element('div', null, 'actions'), cancel, confirm), error);
  document.body.append(dialog);
  dialog.showModal();
  cancel.focus();
}

async function submitFeedback(task, selection) {
  if (voteInFlight) return;
  voteInFlight = task.ticket;
  feedbackErrors.delete(task.ticket);
  renderTask();
  let sent = false;
  try {
    const response = await fetch('/api/feedback', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-ERP-User-Action': 'feedback'},
      body: JSON.stringify({project: task.project, task: task.task, ticket: task.ticket,
        event_id: crypto.randomUUID(), decision: selection,
        note: selection === 'return' ? feedbackNotes.get(task.ticket) || '' : ''}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || '反馈未保存');
    sent = true;
    feedbackNotes.delete(task.ticket);
    const scope = reviewScope(task);
    const approved = scope === 'round' ? '已通过本轮验收，任务将继续推进'
      : scope === 'final' ? '已通过全任务验收' : '已记录该版验收通过';
    toast(selection === 'approve' ? approved : '已保存退回意见');
  } catch (error) {
    feedbackErrors.set(task.ticket, error.message);
  } finally {
    voteInFlight = null;
    if (sent) await refresh();
    renderTask();
  }
}
function filesPanel(task, record, scope) {
  const files = Object.entries(record.files || {});
  if (!files.length) return document.createDocumentFragment();
  const box = details(`${taskKey(task)}:files:${scope}`, `本版文件及摘要（${files.length}）`, 'artifact-details');
  bullets(box, files, ([path, info]) => {
    const row = element('li');
    row.append(element('strong', path, 'artifact-name'));
    const metadata = [Number.isInteger(info.bytes) ? `${info.bytes.toLocaleString()} 字节` : '', info.sha256].filter(Boolean).join(' · ');
    if (metadata) row.append(element('div', metadata, 'path'));
    return row;
  });
  return box;
}
function review(task) {
  const scope = reviewScope(task);
  const revision = task.revision ? `第 ${task.revision} 版` : '当前版本';
  const title = scope === 'round' ? '验收本轮' : scope === 'final' ? '验收全任务' : `验收${revision}`;
  const section = panel(title, 'review');
  section.id = 'task-review';
  section.firstElementChild.id = 'task-review-heading';
  section.setAttribute('aria-labelledby', 'task-review-heading');
  section.firstElementChild.tabIndex = -1;
  if (scope) {
    const description = scope === 'round' ? '通过后继续推进全任务。' : '通过后关闭全任务。';
    section.append(element('p', `${revision} · ${description}`, 'hint'));
  }
  section.append(pathRow(scope === 'round' ? '本轮工件' : '成品快照', task.candidate,
    `${task.ticket}:candidate`, '复制成品目录'));
  for (const path of Object.keys(task.candidate_files || {})) {
    if (path.startsWith('交付物/')) section.append(element('p', '成品　' + path, 'path'));
  }
  section.append(filesPanel(task, {files: task.candidate_files}, 'candidate:' + task.ticket));
  const notes = element('textarea');
  notes.id = 'feedback-note';
  notes.dataset.control = 'feedback-note:' + task.ticket;
  notes.placeholder = '填写退回原因（可选）';
  notes.setAttribute('aria-label', '退回意见');
  notes.value = feedbackNotes.get(task.ticket) || '';
  notes.addEventListener('input', () => feedbackNotes.set(task.ticket, notes.value));
  const approve = scope === 'round' ? '通过本轮' : scope === 'final' ? '通过全任务' : '验收通过';
  const decline = scope === 'round' ? '退回本轮' : scope === 'final' ? '退回全任务' : '退回修改';
  const controls = [button(approve, 'primary', () => submitFeedback(task, 'approve'), 'approve:' + task.ticket),
    button(decline, 'return', () => submitFeedback(task, 'return'), 'return:' + task.ticket)];
  if (voteInFlight) for (const control of controls) control.disabled = true;
  const error = element('p', feedbackErrors.get(task.ticket) || '', 'error');
  if (error.textContent) error.setAttribute('role', 'alert');
  return append(section, notes, append(element('div', null, 'actions'), ...controls), error);
}
function people(task) {
  const entries = task.participants || [];
  const count = new Set(entries.map(item => item.agent)).size;
  const section = panel('参与 Agent 和任务窗口');
  section.append(element('p', `${count} 个 Agent · ${entries.length} 个已关联会话`, 'hint'));
  for (const item of entries) {
    const active = item.agent === task.owner && item.session === task.owner_session;
    const prefix = `agent:${item.agent}:${item.session}`;
    const runtime = item.runtime || {};
    const signal = item.signal || {};
    const row = append(element('article', null, 'agent'), append(element('header'),
      element('strong', windowName(item)), runtimeBadge(item),
      active ? statusBadge('当前负责') : document.createDocumentFragment(),
      item.role ? statusBadge(roles[item.role] || item.role, 'neutral') : document.createDocumentFragment()));
    if (item.session) row.append(pathRow('会话 ID', item.session, prefix + ':session', '复制会话 ID'));
    row.append(terms([
      ['任务阶段', item.stage], ['工作记录', phaseLabels[item.phase]], ['模型', runtime.model || item.model],
      ['会话类型', runtime.window_kind], ['推理档位', runtime.reasoning_effort], ['宿主工作区', runtime.host_workspace],
      ['窗口来源', runtime.title_source || runtime.window_source || (runtime.title && runtime.source) || (item.window ? '任务登记' : '')],
      ['运行状态来源', runtime.source], ['最近宿主观测', date(runtime.observed_at)],
      ['最近宿主事件', [signal.event, date(signal.at)].filter(Boolean).join(' · ')],
      ['宿主索引更新', date(runtime.recorded_at)], ['最近归档更新', date(item.at)],
      ['观测说明', runtime.details], ['宿主证据', runtime.evidence],
    ]));
    if (item.workspace) row.append(pathRow('工作区', item.workspace, prefix + ':folder', '复制工作区路径'));
    section.append(row);
  }
  if (!entries.length) section.append(element('p', '等待首个关联会话。', 'hint'));
  return section;
}
function windowMetric(task) {
  const [label, who] = assignment(task);
  const box = append(element('div', null, 'metric'), element('span', label, 'mini'), element('strong', who, 'window-summary'));
  const owner = ownerOf(task);
  const running = Array.isArray(task.active_windows) ? task.active_windows : (task.participants || []).filter(item => item.runtime?.status === 'running');
  if (owner && !['OFFERED', 'AWAIT_USER_REVIEW', 'DONE'].includes(task.state)) box.append(runtimeBadge(owner));
  const others = running.filter(item => item.agent !== owner?.agent || item.session !== owner?.session);
  if (others.length) box.append(element('p', `已观测运行 · ${others.map(windowName).join('、')}`, 'hint'));
  return box;
}
function reviewMetric(task) {
  const view = task.review_view || null;
  const box = append(element('div', null, 'metric'), element('span', '独立审核', 'mini'));
  if (!view) return append(box, element('strong', '未开始', 'value'), element('p', '尚无独立审核记录', 'hint'));
  return append(box, element('strong', view.label || view.phase, 'value'), element('p', '独立审核结果', 'hint'));
}
function finalMetric(task) {
  const box = append(element('div', null, 'metric'), element('span', '最终验收', 'mini'));
  return append(box, element('strong', task.final_view || '未到终验', 'value'), element('p', '只有当前有效的终验回执才算全任务完成', 'hint'));
}
function progressMetric(task, progress) {
  const box = append(element('div', null, 'metric'), element('span', '生产待办', 'mini'));
  if (progress.stale === true) {
    return append(box, element('strong', '待返工', 'value'),
      element('p', progress.estimate_basis || '返工未领取前不显示上一版的完成百分比', 'hint'));
  }
  if (progress.result === null) return append(box, element('strong', '待核', 'value'),
    element('p', progress.scope_basis || '待建立可核验的清单分母', 'hint'));
  const ratio = `已核验 ${progress.verified} / ${progress.total} 项`;
  const meter = element('progress');
  meter.max = progress.total;
  meter.value = progress.verified;
  meter.setAttribute('aria-label', ratio);
  box.append(element('strong', `${progress.result}%`, 'value'), meter, element('p', ratio, 'hint'));
  return box;
}
function estimateMetric(task, progress) {
  const box = append(element('div', null, 'metric'), element('span', '预计完成度', 'mini'));
  if (progress.stale === true || progress.estimated === null) return append(box, element('strong', '不可估', 'value'),
    element('p', progress.basis || '待提供有依据的估算', 'hint'));
  const basis = details(`${taskKey(task)}:estimate`, '查看估算依据', 'hint');
  const observed = date(progress.estimate_at);
  basis.append(element('p', progress.basis));
  if (observed) basis.append(element('p', `估算于 ${observed}`));
  return append(box, element('strong', `${progress.estimated}%`, 'value'), basis);
}
function queueStatus(row) {
  if (row.verified === true) return ['已核验', 'done'];
  if (row.blocked_reason || row.status === 'blocked') return ['阻断', 'hold'];
  if (row.done || row.awaiting_evidence || row.status === 'awaiting_evidence') return ['待核证据', 'review'];
  return ['待处理', ''];
}
function workQueue(task, progress) {
  const rows = task.queue?.length ? task.queue : (task.open || []).map(row => ({
    id: row.item, title: row.item, criterion: row.criterion, dependencies: row.dependency, next: row.next,
  }));
  const issues = [...new Set([...(task.issues || []), ...(task.risks || [])].map(text).filter(Boolean))];
  if (!rows.length && !issues.length) return document.createDocumentFragment();
  const section = panel('待办、依赖与风险');
  const counts = [['待处理', progress.pending], ['阻断', progress.blocked], ['待核证据', progress.awaiting_evidence]];
  const summary = counts.filter(([, count]) => Number.isInteger(count)).map(([label, count]) => `${label} ${count} 项`).join(' · ');
  if (summary) section.append(element('p', summary, 'hint queue-summary'));
  if (progress.scope_basis) section.append(element('p', progress.scope_basis, 'hint'));
  bullets(section, issues, issue => element('li', issue, 'issue'));
  for (const [index, row] of rows.entries()) {
    const label = append(element('span'), statusBadge(...queueStatus(row)), element('strong', row.title || row.id || '未命名事项'));
    const block = details(`${taskKey(task)}:queue:${row.id || index}`, label, 'check-row');
    block.append(append(element('div', null, 'detail-body'), terms([
      ['待办 ID', row.id], ['验收判据', row.criterion], ['下一动作', row.next],
      ['依赖', row.dependencies || row.dependency], ['阻断原因', row.blocked_reason],
      ['恢复条件', row.resume_when], ['阻断证据', row.blocker_evidence],
      ['验收证据', row.evidence], ['证据问题', row.evidence_issue],
    ])));
    section.append(block);
  }
  return section;
}
function criterionList(values) {
  return Array.isArray(values) ? values.filter(value => typeof value === 'string' && value.trim()) : [];
}
function addCriteria(container, items, empty) {
  const criteria = criterionList(items);
  if (criteria.length) bullets(container, criteria);
  else if (empty) container.append(element('p', empty, 'hint'));
}
function roundRatio(result) {
  const verified = result?.verified;
  const total = result?.total;
  if (!Number.isInteger(verified) || !Number.isInteger(total) || total <= 0 || verified < 0 || verified > total) return '';
  return `${verified} / ${total} 项已核验`;
}
function workflowCards(task) {
  const workflow = task.workflow;
  if (!workflow) return document.createDocumentFragment();
  const round = workflow.round || {};
  const label = round.label && round.label !== '本轮' ? round.label : '';
  const currentRound = panel(label && label !== '最近一轮' ? `本轮 · ${label}` : label || '本轮目标', 'workflow-card');
  currentRound.append(append(element('div', null, 'subline'), statusBadge(...(roundStates[round.state] || roundStates.unknown)),
    element('span', reviewMethods[round.review] || reviewMethods.unknown, 'hint')));
  currentRound.append(element('p', round.goal || '本轮目标待登记', round.goal ? 'round-goal' : 'hint'));
  currentRound.append(element('h3', '本轮完成条件'));
  addCriteria(currentRound, round.criteria, '本轮完成条件待登记');
  const ratio = roundRatio(round.result || workflow.round_result);
  if (ratio) currentRound.append(element('p', ratio, 'hint'));
  if (Array.isArray(round.items) && round.items.length) {
    const queue = new Map((task.queue || []).map(row => [row.id, row]));
    const box = details(`${taskKey(task)}:round:${round.label || ''}:items`, `关联待办（${round.items.length} 项）`, 'hint round-items');
    bullets(box, round.items, id => element('li', queue.get(id)?.title || String(id)));
    currentRound.append(box);
  }
  const final = panel('全任务完成条件', 'workflow-card');
  if (finalStates[workflow.final_state]) final.append(statusBadge(...finalStates[workflow.final_state]));
  addCriteria(final, workflow.final_criteria, '全任务完成条件待登记');
  return append(element('div', null, 'workflow-grid'), currentRound, final);
}
function userActionLabel(task) {
  if (['DONE', 'VOIDED', 'CANCELLED'].includes(task.state)) return '';
  if (task.state === 'AWAIT_USER_REVIEW') {
    const scope = reviewScope(task);
    if (scope === 'round') return '需要你验收本轮';
    if (task.quality?.user_action === 'final') return '等待最终验收';
    return scope === 'final' ? '需要你验收全任务' : '需要你验收';
  }
  if (task.quality?.user_action === 'answer') return '需要你答复';
  if (task.quality?.user_action === 'final') return '等待最终验收';
  if (modelApprovalRequired(task)) return '需要你确认模型更换';
  if (['user', 'owner'].includes(task.wait_role)) return '需要你处理';
  if (task.state === 'OFFERED' && task.delivery?.mode === 'receiver_ready') return '等待接收器自动领取，暂无操作';
  if (task.state === 'OFFERED' && task.prompt) return '等待接力';
  if (task.state === 'ACTIVE' && task.delivery?.mode === 'receiver_unavailable') return '接收器需要续接';
  if (task.state === 'ACTIVE' && task.delivery?.mode === 'receiver_ready') return '接收器正在处理，暂无操作';
  if (task.state === 'BLOCKED' || task.state === 'OFFER_HELD') return '下一步';
  if (task.quality?.phase === 'verified') return '已核对，暂无操作';
  return task.quality ? 'Agent 正在处理，暂无操作' : '下一步';
}
function nextStep(task, label) {
  if (!label) return document.createDocumentFragment();
  const quality = task.quality;
  const automatic = task.state === 'OFFERED' && task.delivery?.mode === 'receiver_ready';
  const ownerWait = ['user', 'owner'].includes(task.wait_role);
  const modelWait = modelApprovalRequired(task);
  const needsAction = task.state === 'AWAIT_USER_REVIEW' || quality?.user_action === 'answer' || ownerWait || modelWait;
  const action = element('section', null, 'next' + (needsAction ? ' attention' : ''));
  const heading = append(element('div', null, 'actions'), element('strong', label));
  action.append(heading);
  if (task.state === 'AWAIT_USER_REVIEW') {
    const jump = button('查看待验收工件', 'quiet', () => {
      const reviewHeading = document.querySelector('#task-review-heading');
      if (reviewHeading) {
        reviewHeading.focus({preventScroll: true});
        reviewHeading.scrollIntoView({block: 'start'});
      }
    }, 'go-to-review');
    heading.append(jump);
    return action;
  }
  const step = quality?.next || task.next;
  if (quality?.user_action === 'answer') {
    const count = quality.question_count;
    if (Number.isInteger(count) && count > 0) heading.append(statusBadge(`${count} 个问题待答复`, 'review'));
    action.append(element('p', step || '请在当前任务会话答复。'));
    const questions = Array.isArray(quality.questions) ? quality.questions : [];
    bullets(action, questions, item => element('li', item.question, 'issue'));
    return action;
  }
  if (modelWait) return action;
  if (task.state === 'OFFERED') {
    const details = text(task.delivery?.details);
    if (automatic) {
      action.append(element('p', details || `${agent(task.receiver)} 的接收器已就绪。`));
    } else if (task.prompt) {
      if (step) action.append(element('p', step));
      if (details) action.append(element('p', details, 'hint'));
      action.append(element('p', `可复制提示词交给 ${agent(task.receiver)}。`, 'hint'));
    } else if (details || step) {
      action.append(element('p', details || step));
    }
  } else {
    const receiver = task.state === 'ACTIVE' && ['receiver_unavailable', 'receiver_ready'].includes(task.delivery?.mode);
    if (receiver && task.delivery.details) action.append(element('p', text(task.delivery.details)));
    if (step) action.append(element('p', step));
    else if (ownerWait) action.append(element('p', '请查看当前任务记录。'));
    if (task.wait_role && !ownerWait) {
      action.append(element('p', `等待 · ${agent(task.wait_role)}`, 'hint'));
    } else if (!ownerWait && !quality && ['ACTIVE', 'IN_PROGRESS'].includes(task.state) && task.owner) {
      action.append(element('p', `由 ${agent(task.owner)} 继续处理。`, 'hint'));
    }
  }
  return quality || action.childElementCount > 1 ? action : document.createDocumentFragment();
}
function modelIssues(plan) {
  const byRole = (plan.roles || []).flatMap(row => {
    const role = roles[row.role] || row.role || '任务角色';
    return criterionList(row.issues).map(issue => `${agent(row.agent)}（${role}）${issue}`);
  });
  return [...new Set(byRole.length ? byRole : criterionList(plan.issues))];
}
function modelWarning(task) {
  const plan = modelAssignment(task);
  if (plan?.status !== 'MISMATCH') return document.createDocumentFragment();
  const box = panel('模型分工错配', 'model-warning');
  if (modelApprovalRequired(task)) box.append(statusBadge('待你确认更换', 'review'));
  const issues = modelIssues(plan);
  if (issues.length) bullets(box, issues);
  box.append(element('p', plan.action || '请核对实际模型、工作模式和推理档位，按任务授权调整。'));
  return box;
}
function modelDetails(task, plan) {
  const [label, style] = modelStatuses[plan.status] || modelStatuses.UNKNOWN;
  const section = details(`${taskKey(task)}:quality:assignment`, statusBadge(label, style), 'quality-fold model-details');
  for (const row of plan.roles || []) {
    const role = roles[row.role] || row.role || '任务角色';
    const heading = `${role} · ${agent(row.agent)}`;
    const status = row.status ? (modelStatuses[row.status]?.[0] || row.status) : '待核';
    const item = append(element('div', null, 'repair-item'), element('strong', heading));
    item.append(terms([['实际模型', row.model || '待核'], ['实际模式', row.mode || '待核'],
      ['实际档位', row.level ?? '待核'], ['状态', status], ['来源', row.source], ['证据', row.evidence]]));
    bullets(item, criterionList(row.issues));
    section.append(item);
  }
  if (plan.status !== 'MISMATCH') {
    bullets(section, criterionList(plan.issues));
    if (plan.action) section.append(element('p', plan.action, 'hint'));
  }
  return section;
}
function roleRoutingPanel(task) {
  const r = task.role_routing;
  const pending = task.role_pending;
  const waitState = task.wait_state;
  if (!r && !pending) return document.createDocumentFragment();
  const section = panel('动态角色链路（role_routing）', 'role-routing');
  if (waitState === 'NEEDS_USER_CLARIFICATION') {
    section.append(statusBadge('等待用户答复 NEEDS_USER_CLARIFICATION', 'review'));
  }
  const cur = r?.current || {};
  const a = r?.assignment || {};
  const specialists = Array.isArray(r?.specialists) ? r.specialists.join('、') : '';
  section.append(terms([
    ['当前 Agent', cur.agent || task.owner || task.current_agent],
    ['当前角色', cur.receiver && cur.agent === cur.receiver ? 'receiver（当前接收端）'
      : task.current_role || (cur.agent === r?.producer ? 'producer' : cur.agent === r?.reviewer ? 'reviewer' : '')],
    ['profile', r?.profile],
    ['producer', r?.producer],
    ['reviewer', r?.reviewer],
    ['coordinator', r?.coordinator],
    ['specialists', specialists],
    ['receiver', r?.receiver],
    ['owner', r?.owner],
    ['selection_mode', r?.selection_mode],
    ['selection_reason', r?.selection_reason],
    ['当前模型', a?.producer?.model || r?.model],
    ['能力证据', a?.producer?.evidence || r?.capability_evidence],
  ]));
  if (pending) {
    const ids = (pending.clarification_ids || []).join('、');
    section.append(terms([['待澄清 ID', ids], ['等待原因', pending.selection_reason]]));
  }
  if (Array.isArray(r?.clarification_ids) && r.clarification_ids.length) {
    section.append(terms([['clarification_ids', r.clarification_ids.join('、')]]));
  }
  return section;
}
function concurrencyPanel(task) {
  const c = task.concurrency;
  if (!c) return document.createDocumentFragment();
  const section = panel('并发判定与子 Agent 窗口（Rule-37）', 'concurrency');
  const d = c.decision || null;
  const host = c.host || {};
  const model = c.model || {};
  if (!d) {
    const label = c.state_label || '尚无前置并发判定';
    section.append(statusBadge(label, 'review'));
    section.append(terms([['当前状态', label], ['下一步', c.next || '复杂任务先用 dispatch_guard.py --decide 登记验收项/依赖/写集、宿主能力、授权、槽位与模型凭据']]));
    return section;
  }
  const factual = d.facts || {};
  const stateLabel = c.state_label || '状态待核';
  const stateStyle = c.state === 'REVIEWED_RECLAIMED' ? 'done' : (c.state === 'WITHDRAWN' ? 'neutral' : 'review');
  section.append(statusBadge(stateLabel, stateStyle));
  section.append(terms([
    ['当前状态', stateLabel],
    ['前置判定', d.decision === 'parallel' ? '并发 parallel（无需用户提醒）' : '串行 serial'],
    ['判定原因', d.reason_code ? `${d.reason_code} · ${d.reason || ''}` : '存在独立可并发子任务'],
    ['判定事实', `条目 ${factual.item_count ?? '?'} · 可并发对 ${factual.has_parallel_pair ? '有' : '无'} · 槽位 ${factual.slots_effective ?? '?'} · 空闲 ${factual.free_slots ?? '?'} · 冲突 ${(factual.write_conflicts || []).length}`],
    ['宿主能力', host.platform ? `${host.platform} · ${host.subagent_tool || ''} · ${host.available ? '可用' : '不可用'} · 槽位 ${host.max_slots ?? '?'} · 证据 ${(host.evidence || []).join('；')}` : '未登记'],
    ['模型凭据', model.name ? `${model.name} · 档位 ${model.tier || '未知'} · 证据 ${(model.evidence || []).join('；') || '无'} · 核验方法 ${model.verify || '—'}` : '未知'],
    ['下一步', c.next || ''],
  ]));
  const progress = c.progress || {};
  if (progress.total_waves) {
    section.append(terms([
      ['当前波次', progress.current_wave || '无（全部已复核或撤回）'],
      ['已完成波次', (progress.completed_waves || []).join('、') || '无'],
      ['剩余波次', (progress.remaining_waves || []).join('、') || '无'],
      ['分支进展', `${progress.reported_branches ?? 0}/${progress.total_branches ?? 0} · 共 ${progress.total_waves} 波`],
    ]));
  }
  for (const w of (c.waves || [])) {
    const obs = w.observation || {};
    const rev = w.review || {};
    const head = `波次 ${w.wave_id}（第 ${w.wave_index ?? 1}/${w.wave_total ?? 1} 波${w.queued ? ' · 排队' : ''}） · 状态 ${w.state_label || '待核'} · 上限 ${w.limit ?? '?'} · 宿主观测 ${obs.state || 'UNVERIFIABLE'}${obs.peak ? ' 峰值 ' + obs.peak : ''} · 父级复核 ${rev.state || '待复核'}${(w.remaining_waves || []).length ? ' · 剩余波次 ' + w.remaining_waves.join('、') : ''}`;
    const box = details(`${taskKey(task)}:concurrency:${w.wave_id}`, head, 'quality-fold');
    for (const b of (w.branches || [])) {
      box.append(terms([
        ['子 Agent', b.id],
        ['事项', (b.item_id || b.id) + (b.goal ? ' · ' + b.goal : '')],
        ['判据', b.criterion],
        ['依赖', (b.depends_on || []).join('、') || '无'],
        ['写集', (b.writes || []).join('、') || '只读'],
        ['开始', date(b.start)],
        ['结束', date(b.finish)],
        ['宿主事件', b.tool_call_id || 'UNVERIFIABLE'],
        ['回报', b.reported ? (b.met ? '达标' : '未达标') : '未回报'],
      ]));
    }
    if (rev.note) box.append(element('p', `父复核：${rev.note}`, 'hint'));
    section.append(box);
  }
  return section;
}
function qualityDetails(task) {

  const quality = task.quality;
  const plan = modelAssignment(task);
  const delivery = task.delivery;
  const showReceiver = ['OFFERED', 'ACTIVE'].includes(task.state) && delivery?.heartbeat_at;
  if (!quality && !showReceiver) return document.createDocumentFragment();
  const phase = quality?.progress_label || qualityPhases[quality?.phase];
  const coverage = quality?.coverage;
  const total = coverage?.total;
  const checked = coverage?.checked;
  const scoped = Number.isInteger(total) && total > 0 && Number.isInteger(checked) && checked >= 0 && checked <= total;
  const count = quality?.review_count;
  const blockers = Array.isArray(quality?.blockers) ? quality.blockers : [];
  const area = element('div', null, 'quality-details');
  if (scoped || Number.isInteger(count)) {
    const label = scoped ? `核对范围 · ${checked} / ${total} 项` : '核对范围';
    const scope = details(`${taskKey(task)}:quality:coverage`, label, 'quality-fold');
    scope.append(terms([['当前进展', phase], ['已核对', scoped ? `${checked} 项，共 ${total} 项` : '范围待登记'],
      ['复核次数', Number.isInteger(count) && count >= 0 ? String(count) : '']]));
    area.append(scope);
  }
  if (blockers.length) {
    const repairs = details(`${taskKey(task)}:quality:blockers`, `合并返工项 · ${blockers.length} 项`, 'quality-fold');
    for (const item of blockers) {
      const head = [item.id, item.criterion].filter(Boolean).join(' · ');
      const row = append(element('div', null, 'repair-item'), element('strong', head || '待修正事项'));
      row.append(terms([['发现的问题', item.observation], ['修正要求', item.expected], ['证据', item.evidence]]));
      repairs.append(row);
    }
    area.append(repairs);
  }
  if (plan) area.append(modelDetails(task, plan));
  if (showReceiver) {
    const receiver = details(`${taskKey(task)}:delivery:receiver`, '本机接收器', 'quality-fold');
    receiver.append(terms([['接收端', agent(delivery.agent || task.receiver)],
      ['状态', receiverStates[delivery.state] || delivery.state], ['接收方式', delivery.adapter],
      ['最近心跳', date(delivery.heartbeat_at)], ['会话', delivery.host_session], ['修订摘要', delivery.ticket]]));
    area.append(receiver);
  }
  if (delivery) {
    const note = delivery.mode === 'receiver_ready' ? '本机接收器已就绪，无需人工复制。'
      : delivery.mode === 'receiver_unavailable' ? '接收器不可用或心跳过期，请使用手工复制接力。'
      : (delivery.details || '按当前任务状态继续，可复制接力。');
    area.append(element('p', `交接方式：${note}`, 'hint'));
  }
  return area.childElementCount ? area : document.createDocumentFragment();
}
function entry(task, record, index) {
  const key = taskKey(task) + ':entry:' + (record.event_id || record.ticket || `${record.at}:${record.kind}:${index}`);
  const name = record.kind === 'lifecycle' ? '任务管理' : record.kind === 'feedback' ? '用户验收' : agent(record.agent);
  const revision = record.kind === 'revision' ? ` · 修订 ${record.revision}` : '';
  const round = record.workflow?.round;
  const result = record.workflow?.round_result || record.round_result;
  const heading = [date(record.at), name + revision, round?.label || record.stage || record.message || record.event].filter(Boolean).join(' · ');
  const node = details(key, heading, 'entry');
  const body = element('div', null, 'detail-body');
  const parent = record.parent_ticket || record.issued?.parent_ticket;
  body.append(terms([
    ['会话', record.session], ['接收端', record.receiver ? agent(record.receiver) : ''], ['下一步', record.next],
    ['父修订摘要', parent], ['当前修订摘要', record.ticket], ['用户退回', record.returned_review?.message],
    ['分工观察', record.role_assessment?.reason], ['作废原因', record.kind === 'lifecycle' ? record.message : ''],
  ]));
  if (round) {
    body.append(element('h3', '当轮目标与验收'));
    const ratio = roundRatio(result);
    body.append(terms([['当轮目标', round.goal], ['验收人', reviewMethods[round.review]],
      ['关联待办', round.items], ['当轮核验', ratio], ['记录阶段', record.stage]]));
    addCriteria(body, round.criteria);
  }
  if (record.archive) body.append(pathRow('归档快照', record.archive, key + ':archive', '复制修订目录'));
  if (record.workspace) body.append(pathRow('工作区', record.workspace, key + ':workspace', '复制工作区路径'));
  const sections = [
    ['修改与理由', record.changes, row => [row.path, row.change, row.reason].filter(Boolean).join(' · ')],
    ['决策与依据', record.decisions, row => [row.choice, row.reason, row.basis && `依据 ${row.basis}`].filter(Boolean).join(' · ')],
    ['问题与尝试', record.attempts, row => [row.action, row.result, row.basis && `依据 ${row.basis}`].filter(Boolean).join(' · ')],
    ['阻断与风险', record.issues, text],
    ['验收证据', record.completed, row => [row.item, text(row.evidence)].filter(Boolean).join(' · ')],
    ['开放项和依赖', record.open, row => [row.item, row.next, row.criterion, row.dependency].filter(Boolean).join(' · ')],
    ['产物与输出', record.outputs, text],
  ];
  for (const [label, lines, format] of sections) {
    if (!lines?.length) continue;
    body.append(element('h3', label));
    bullets(body, lines, row => element('li', format(row)));
  }
  if (record.file_delta?.length) {
    body.append(element('h3', '快照文件变动'));
    bullets(body, record.file_delta, row => {
      const line = element('li', [row.action, row.path].filter(Boolean).join(' · '));
      return append(line, terms([['变更依据', row.reason], ['旧摘要', row.before_sha256], ['新摘要', row.after_sha256]]));
    });
  }
  body.append(filesPanel(task, record, key));
  return append(node, body);
}
function history(task) {
  const chain = panel('工作链路');
  const all = task.timeline || [];
  const author = row => ['feedback', 'lifecycle'].includes(row.kind) ? 'user' : row.agent;
  const owners = [...new Set(all.map(author).filter(Boolean))];
  const key = taskKey(task);
  const selected = historyFilters.get(key) || 'all';
  if (owners.length > 1) {
    const filters = element('div', null, 'actions filters');
    for (const owner of ['all', ...owners]) {
      const name = owner === 'all' ? '全部记录' : owner === 'user' ? '用户反馈' : agent(owner);
      const option = button(name, 'quiet', () => { historyFilters.set(key, owner); renderTask(); }, 'history:' + owner);
      option.setAttribute('aria-pressed', String(selected === owner));
      filters.append(option);
    }
    chain.append(filters);
  }
  for (const [index, record] of all.entries()) {
    if (selected === 'all' || selected === author(record)) chain.append(entry(task, record, index));
  }
  if (!all.length) chain.append(element('p', '等待首个检查点。', 'hint'));
  return chain;
}
function renderTask() {
  const task = data.tasks.find(item => taskKey(item) === current);
  const next = JSON.stringify({current, task, unreadable: data.unreadable, voteInFlight,
    error: feedbackErrors.get(task?.ticket), history: historyFilters.get(current)});
  if (shown === next) return;
  shown = next;
  const restore = keepInput(view);
  view.replaceChildren();
  if (data.unreadable?.length) {
    const issues = panel('部分归档需要核对');
    bullets(issues, data.unreadable, item => element('li', item.task + ' · ' + item.reason, 'error'));
    view.append(issues);
  }
  if (!task) {
    announcement.textContent = '';
    view.append(append(element('section', null, 'empty'), element('h1', '暂无可显示任务'),
      element('p', filter === 'voided' ? '已作废的任务会出现在这里。' : '复杂任务登记后会出现在这里。')));
    return;
  }
  const progress = progressOf(task);
  const update = date(task.updated);
  const header = append(element('div', null, 'subline'), taskBadge(task), element('span', taskKey(task), 'identity'));
  if (task.revision) header.append(element('span', `第 ${task.revision} 版`, 'hint'));
  const participants = task.participants || [];
  const participantsCount = new Set(participants.map(item => item.agent)).size;
  if (participantsCount) header.append(element('span', `参与 ${participantsCount} 个 Agent · ${participants.length} 个会话`, 'hint'));
  if (update) header.append(element('span', `任务记录更新 ${update}`, 'hint'));
  const hero = append(element('section', null, 'panel hero'), header,
    element('p', '最终目标', 'goal-label'), element('h1', task.goal));
  const actionLabel = userActionLabel(task);
  const mismatch = modelAssignment(task)?.status === 'MISMATCH' ? '模型分工错配' : '';
  const status = [actionLabel, mismatch].filter(Boolean).join(' · ');
  const message = status ? `${task.goal} · ${status}` : '';
  if (announcement.textContent !== message) announcement.textContent = message;
  hero.append(nextStep(task, actionLabel), modelWarning(task));
  const stage = task.quality?.progress_label || qualityPhases[task.quality?.phase] || task.stage;
  if (stage) hero.append(element('p', stage, 'hint'));
  const workflow = task.workflow;
  if (workflow) {
    hero.append(append(element('p', null, 'collaboration-summary'), element('strong', collaborationText(workflow)),
      element('span', workflow.reason, 'hint')));
  }
  const rolePanel = roleRoutingPanel(task);
  const concurrencyView = concurrencyPanel(task);
  hero.append(qualityDetails(task), rolePanel, concurrencyView, workflowCards(task));
  const who = task.who ? `第 ${task.revision || '?'} 版 · ${task.who}` : '';
  const action = task.user_action ? `用户是否需操作：${task.user_action}` : '';
  if (who || action) hero.append(element('p', [who, action].filter(Boolean).join(' ｜ '), 'topline'));
  hero.append(append(element('div', null, 'grid three'), progressMetric(task, progress), reviewMetric(task), finalMetric(task),
    estimateMetric(task, progress)));
  if (Array.isArray(task.projections) && task.projections.length) {
    const box = append(element('div', null, 'metric projection'), element('span', '返工投影', 'mini'));
    for (const item of task.projections) {
      box.append(element('p', `第 ${item.revision} 版退回需重开：${(item.reopen || []).join('、') || '业务合同'}`, 'hint'));
      if (item.message) box.append(element('p', item.message, 'hint'));
    }
    hero.append(box);
  }
  if (task.state === 'VOIDED' && task.lifecycle?.latest?.note) {
    hero.append(terms([['作废原因', task.lifecycle.latest.note]]));
  }
  if (task.lifecycle?.etag) {
    const label = task.state === 'VOIDED' ? '恢复任务' : '作废任务';
    hero.append(append(element('div', null, 'actions task-controls'), button(label, 'quiet', () => taskAction(task), 'task-action')));
  }
  if (task.archive) hero.append(pathRow('共同归档', task.archive, 'task:archive', '复制归档位置'));
  if (task.latest_delivery?.path) hero.append(pathRow(`最近快照${task.latest_delivery.revision ? ' · 第 ' + task.latest_delivery.revision + ' 版' : ''}`,
    task.latest_delivery.path, 'task:delivery', '复制交付位置'));
  view.append(hero);
  if (task.prompt && task.state === 'OFFERED' && task.delivery?.mode !== 'receiver_ready') {
    const route = panel(`接力至 ${agent(task.receiver)}`);
    if (task.returned) route.append(element('p', task.returned.message, 'issue'));
    const hs = task.handoff || {};
    if (hs.delivered === true) route.append(element('p', '终答已附本次票据的接力指令（已观测送达）。', 'hint'));
    else if (hs.delivered === false) route.append(element('p', `终答尚未附本次票据指令，宿主已拦截 ${hs.blocked_attempts || 0} 次；请从下方复制。`, 'issue'));
    else route.append(element('p', hs.note || '尚无终答观测；请从下方复制本修订指令。', 'hint'));
    route.append(button('复制接力提示词', 'primary', () => copy(task.prompt)));
    const box = element('textarea', null, 'copy-box');
    box.readOnly = true;
    box.value = task.prompt;
    box.setAttribute('aria-label', '可直接复制的接力指令');
    route.append(box);
    view.append(route);
  }
  if (task.state === 'AWAIT_USER_REVIEW') view.append(review(task));
  view.append(workQueue(task, progress), people(task), history(task));
  restore();
}
async function refresh() {
  if (requestInFlight) {
    pendingRefresh = true;
    return;
  }
  requestInFlight = true;
  try {
    const response = await fetch('/api/tasks', {cache: 'no-store'});
    if (!response.ok) throw new Error('状态接口不可用');
    const incoming = await response.json();
    if (!Array.isArray(incoming.tasks)) throw new Error('任务数据无法核对');
    if (incoming.agents && typeof incoming.agents === 'object') agents = incoming.agents;
    data = incoming;
    connection.classList.remove('offline');
    document.querySelector('#sync-line').textContent = '本机同步 · ' + date(data.at);
    renderList();
    renderTask();
  } catch {
    connection.classList.add('offline');
    document.querySelector('#sync-line').textContent = '连接中断 · 保留最后记录';
  } finally {
    requestInFlight = false;
    if (pendingRefresh) {
      pendingRefresh = false;
      void refresh();
    }
  }
}
search.addEventListener('input', () => { renderList(); renderTask(); });
const controls = [...document.querySelectorAll('.filters button[data-filter]')];
function selectFilter(value) {
  filter = value;
  for (const option of controls) option.setAttribute('aria-pressed', String(option.dataset.filter === value));
  renderList();
  renderTask();
}
for (const control of controls) control.addEventListener('click', () => selectFilter(control.dataset.filter));
refresh();
setInterval(refresh, 3000);

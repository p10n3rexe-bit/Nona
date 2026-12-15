const glyph={spin:'<svg viewBox="0 0 24 24"><path d="M12 3a9 9 0 1 1-9 9"/><path d="M12 3h.1"/></svg>',done:'<svg viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg>',send:'<svg viewBox="0 0 24 24"><path d="M12 20V4m-6 6 6-6 6 6"/></svg>',stop:'<svg viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/></svg>',copy:'<svg viewBox="0 0 24 24"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/></svg>'};
const WELCOME = '<svg class="brand" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 10v4M7.5 5v14M12 8v8M16.5 6.5v11M21 10v4"/></svg><strong>Чем могу помочь?</strong><span>Ваш персональный искусственный интеллект.</span>';
const $ = id => document.getElementById(id);
const chat = $('chat');
const tg = window.Telegram?.WebApp;
const terminal = new Set(['request.completed', 'request.failed', 'request.cancelled']);
const unavailable = {
  web: 'Веб-поиск недоступен для подключённых маршрутов.',
  think: 'Отдельный режим рассуждения недоступен.',
  mic: 'Голосовой ввод недоступен.',
};
let token = '', expires = 0, refreshing, models = [], selected = 'Auto', defaultModel = 'Auto';
let current = null, active = null, sending = false, uploads = [], loadingFiles = false;
let toastTimer, historyTimer, searchVersion = 0, viewVersion = 0, lastDraft = null;

function viewport() {
  const vh = window.visualViewport?.height || window.innerHeight;
  const height = tg?.viewportHeight > 0 ? Math.min(vh, tg.viewportHeight) : vh;
  const css = document.documentElement.style;
  css.setProperty('--app-height', height + 'px');
  for (const edge of ['top', 'bottom']) {
    const inset = Math.max(tg?.contentSafeAreaInset?.[edge] || 0, tg?.safeAreaInset?.[edge] || 0);
    css.setProperty('--app-' + edge, inset + 'px');
  }
}
function gate(message) {
  $('shell').hidden = true;
  $('gate').hidden = false;
  $('gate').firstElementChild.textContent = message;
}
function toast(text) {
  $('toast').textContent = text;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 2700);
}
async function raw(path, method = 'GET', body = undefined, signal = undefined, binary = false) {
  const headers = {};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body !== undefined) headers['Content-Type'] = binary ? 'application/octet-stream' : 'application/json';
  const response = await fetch('/api' + path, {
    method, headers, signal, cache: 'no-store', body: binary || body === undefined ? body : JSON.stringify(body),
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    const error = new Error(typeof payload.detail === 'string' ? payload.detail : 'Ошибка запроса.');
    error.status = response.status;
    if (response.status === 401 && token) {
      token = '';
      gate('Сессия завершена. Откройте приложение снова из Telegram.');
    }
    throw error;
  }
  return response;
}
async function api(path, method, body, signal, binary) {
  if (token && expires - Date.now() / 1000 < 75) {
    refreshing ??= raw('/auth/refresh', 'POST', {}).then(response => response.json()).then(session => {
      token = session.token;
      expires = session.expires;
    }).finally(() => { refreshing = undefined; });
    await refreshing;
  }
  return raw(path, method, body, signal, binary);
}
async function json(path, method, body) {
  return (await api(path, method, body)).json();
}
function add(className, text = '', root = chat) {
  const node = document.createElement('div');
  node.className = className;
  node.textContent = text;
  root.append(node);
  return node;
}
function scroll() {
  chat.scrollTop = chat.scrollHeight;
}
function controls() {
  const busy = Boolean(active || sending);
  $('send').innerHTML = busy ? glyph.stop : glyph.send;
  $('send').setAttribute('aria-label', busy ? 'Остановить' : 'Отправить');
  $('hint').placeholder = busy ? 'Выполняется запрос…' : 'Напишите сообщение...';
  $('hint').disabled = busy;
  $('attach').disabled = busy || loadingFiles;
}
function closeModels() {
  $('modelList').hidden = true;
  $('model').setAttribute('aria-expanded', 'false');
}
function modelLabel(model) {
  selected = model;
  $('modelName').textContent = model;
  closeModels();
}
function openModels() {
  $('modelOptions').replaceChildren();
  for (const model of models) {
    const button = document.createElement('button');
    button.textContent = model.name;
    if (model.name === selected) {
      button.classList.add('selected');
      button.insertAdjacentHTML('beforeend', glyph.done);
    }
    button.onclick = async () => {
      modelLabel(model.name);
      const id = current;
      if (id) {
        try {
          await json('/chats/' + id, 'PATCH', {model: model.name});
        } catch (error) {
          toast(error.message);
        }
      }
    };
    $('modelOptions').append(button);
  }
  $('modelList').hidden = false;
  $('model').setAttribute('aria-expanded', 'true');
}
function mark(node, text) {
  if (!window.marked || !window.DOMPurify) {
    node.textContent = text;
    return;
  }
  node.innerHTML = DOMPurify.sanitize(marked.parse(text, {breaks: true}), {
    ALLOWED_TAGS: ['p', 'br', 'b', 'strong', 'i', 'em', 'del', 's', 'a', 'blockquote', 'code', 'pre',
      'ol', 'ul', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'table', 'thead', 'tbody', 'tr', 'th', 'td'],
    ALLOWED_ATTR: ['href', 'title'],
    ALLOWED_URI_REGEXP: /^https?:\/\//i,
  });
  for (const a of node.querySelectorAll('a[href]')) {
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
  }
  if (window.renderMathInElement) {
    renderMathInElement(node, {
      delimiters: [{left:'$$', right:'$$', display:true}, {left:'$', right:'$', display:false}],
      trust: false, throwOnError: false, maxExpand: 200, maxSize: 8,
    });
  }
}
function activity(label, running) {
  const row = add('activity' + (running ? ' active' : ''));
  row.innerHTML = running ? glyph.spin : glyph.done;
  const span = document.createElement('span');
  span.textContent = label;
  row.append(span);
  return row;
}
function fileLabels(node, files) {
  for (const file of files) add('attachment', '＋ ' + file.name, node);
}
function actionRow(text, requestId, canRetry) {
  const row = add('actions');
  if (text) {
    const copy = document.createElement('button');
    copy.innerHTML = glyph.copy;
    copy.title = 'Копировать';
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(text);
        toast('Скопировано');
      } catch {
        toast('Не удалось скопировать');
      }
    };
    row.append(copy);
  }
  if (canRetry && requestId) {
    const retry = document.createElement('button');
    retry.title = 'Повторить';
    retry.setAttribute('aria-label', 'Повторить');
    retry.innerHTML = '<svg viewBox="0 0 24 24"><path d="M20 7v5h-5m5 0a8 8 0 1 0-2 6"/></svg>';
    retry.onclick = () => send(requestId);
    row.append(retry);
  }
}
function dayLabel(time) {
  return new Date(time * 1000).toDateString() === new Date().toDateString()
    ? 'Сегодня' : new Intl.DateTimeFormat('ru', {day:'numeric', month:'long', year:'numeric'}).format(time * 1000);
}
function renderMessages(items) {
  const lastUser = items.findLastIndex(item => item.role === 'user');
  if (items.length) add('date', dayLabel(items[0].created));
  items.forEach((item, index) => {
    if (item.role === 'user') {
      fileLabels(add('user', item.text), item.attachments);
    } else if (item.status !== 'running') {
      if (item.text) mark(add('assistant'), item.text);
      if (item.error) add('activity', item.error);
      if (item.status === 'cancelled') add('activity', 'Генерация остановлена');
      actionRow(item.text, item.request_id, index > lastUser);
    }
  });
}
function clearDraft() {
  $('hint').value = '';
  lastDraft = null;
  const previous = uploads;
  uploads = [];
  renderUploads();
  for (const file of previous) json('/uploads/' + file.id, 'DELETE').catch(() => {});
}
function reset() {
  viewVersion++;
  current = null;
  clearDraft();
  chat.replaceChildren();
  add('empty').innerHTML = WELCOME;
  $('panel').classList.remove('open');
  modelLabel(defaultModel);
}
async function openChat(id) {
  const version = ++viewVersion;
  try {
    const [details, page] = await Promise.all([json('/chats/' + id), json('/chats/' + id + '/messages')]);
    if (version !== viewVersion) return;
    if (current !== id) clearDraft();
    current = id;
    modelLabel(details.model);
    $('panel').classList.remove('open');
    chat.replaceChildren();
    renderMessages(page.items);
    if (page.before) {
      const earlier = document.createElement('button');
      earlier.textContent = 'Предыдущие сообщения';
      chat.prepend(earlier);
      let before = page.before;
      earlier.onclick = async () => {
        try {
          const older = await json('/chats/' + id + '/messages?before=' + before);
          if (current !== id) return;
          const previous = [...chat.children].filter(child => child !== earlier);
          chat.replaceChildren();
          renderMessages(older.items);
          chat.append(...previous);
          before = older.before;
          if (before) chat.prepend(earlier);
        } catch (error) {
          toast(error.message);
        }
      };
    }
    scroll();
    if (details.active) observe(details.active, id, true);
  } catch (error) {
    toast(error.message);
  }
}
async function history(append = false, offset = 0) {
  const version = append ? searchVersion : ++searchVersion;
  const parent = $('history');
  try {
    const result = await json('/chats?q=' + encodeURIComponent($('historySearch').value.trim()) + '&offset=' + offset);
    if (version !== searchVersion) return;
    if (!append) parent.replaceChildren();
    parent.querySelector('.more')?.remove();
    for (const item of result.items) {
      const holder = add('history-item', '', parent);
      const button = document.createElement('button');
      button.innerHTML = '<svg viewBox="0 0 24 24"><path d="M20 11a7 7 0 0 1-7 7H5l1-4a7 7 0 1 1 14-3z"/></svg>';
      const text = document.createElement('span');
      text.textContent = item.title;
      button.append(text);
      button.onclick = () => openChat(item.id);
      const menu = document.createElement('button');
      menu.textContent = '⋯';
      menu.setAttribute('aria-label', 'Действия с диалогом');
      menu.onclick = () => {
        menu.remove();
        const rename = document.createElement('button');
        const del = document.createElement('button');
        rename.textContent = 'Имя';
        del.textContent = 'Удалить';
        rename.onclick = async () => {
          const title = window.prompt('Название диалога', item.title)?.trim();
          if (!title) return;
          try {
            await json('/chats/' + item.id, 'PATCH', {title});
            await history();
          } catch (error) {
            toast(error.message);
          }
        };
        del.onclick = async () => {
          if (!window.confirm('Удалить диалог?')) return;
          try {
            await json('/chats/' + item.id, 'DELETE');
            if (current === item.id) reset();
            await history();
          } catch (error) {
            toast(error.message);
          }
        };
        holder.append(rename, del);
      };
      holder.append(button, menu);
    }
    if (!parent.children.length) {
      const empty = document.createElement('p');
      empty.textContent = 'Нет диалогов';
      parent.append(empty);
    }
    if (result.more) {
      const more = document.createElement('button');
      more.className = 'more';
      more.textContent = 'Ещё';
      more.onclick = () => history(true, offset + result.items.length);
      parent.append(more);
    }
  } catch (error) {
    toast(error.message);
  }
}
function renderUploads() {
  const list = $('files');
  list.replaceChildren();
  list.hidden = !uploads.length;
  for (const file of uploads) {
    const button = document.createElement('button');
    button.textContent = file.name + ' ×';
    button.setAttribute('aria-label', 'Убрать ' + file.name);
    button.onclick = async () => {
      try {
        await json('/uploads/' + file.id, 'DELETE');
        uploads = uploads.filter(item => item.id !== file.id);
        renderUploads();
      } catch (error) {
        toast(error.message);
      }
    };
    list.append(button);
  }
}
async function selectFiles() {
  loadingFiles = true;
  controls();
  const version = viewVersion;
  try {
    for (const file of Array.from($('fileInput').files)) {
      if (uploads.length >= 4) {
        toast('До четырёх вложений на запрос.');
        break;
      }
      try {
        const response = await api('/uploads?name=' + encodeURIComponent(file.name), 'POST', file, undefined, true);
        const item = await response.json();
        if (version !== viewVersion) await json('/uploads/' + item.id, 'DELETE');
        else uploads.push(item);
        renderUploads();
      } catch (error) {
        toast(error.message);
      }
    }
  } finally {
    $('fileInput').value = '';
    loadingFiles = false;
    controls();
  }
}
function handleEvent(run, event) {
  if (run.replaced || event.sequence <= run.sequence) return;
  run.sequence = event.sequence;
  const payload = event.payload;
  const visible = current === run.chat;
  if (visible && event.type === 'activity.started') {
    run.activity?.remove();
    run.activity = activity(payload.label, true);
  } else if (visible && event.type === 'activity.completed') {
    run.activity?.remove();
    run.activity = null;
    if (payload.label) activity(payload.label, false);
  } else if (event.type === 'assistant.delta' || event.type === 'assistant.message') {
    run.text = event.type === 'assistant.message' ? payload.text : run.text + payload.text;
    if (visible) {
      run.answer ??= add('assistant');
      run.answer.textContent = run.text;
    }
  }
  if (terminal.has(event.type)) {
    run.done = true;
    if (visible) {
      run.activity?.remove();
      if (run.answer) mark(run.answer, run.text);
      if (payload.error) add('activity', payload.error);
      if (event.type === 'request.cancelled') add('activity', 'Генерация остановлена');
      actionRow(run.text, run.id, true);
    }
  }
  if (visible) scroll();
}
async function stream(run) {
  const ctl = new AbortController();
  run.controller = ctl;
  const watchdog = setTimeout(() => ctl.abort(), 25000);
  try {
    const response = await api('/requests/' + run.id + '/events?after=' + run.sequence, 'GET', undefined, ctl.signal);
    if (!response.body?.getReader) return;
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (!run.done) {
      const {done, value} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream:true}).replace(/\r/g, '');
      let end;
      while ((end = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const data = frame.split('\n').filter(line => line.startsWith('data: ')).map(line => line.slice(6)).join('\n');
        if (data) handleEvent(run, JSON.parse(data));
      }
    }
  } finally {
    clearTimeout(watchdog);
    ctl.abort();
  }
}
async function observe(id, chatId, reopen = false) {
  if (active?.id === id && !reopen) return;
  if (active?.id === id && reopen) {
    active.replaced = true;
    active.controller?.abort();
  }
  const run = {id, chat:chatId, sequence:0, text:'', done:false, replaced:false};
  active = run;
  controls();
  try {
    await stream(run);
  } catch {
    // Resume using the durable sequence already rendered.
  }
  let failures = 0;
  while (!run.done && !run.replaced && token && failures < 12) {
    try {
      const events = await json('/requests/' + id + '/events?poll=true&after=' + run.sequence);
      for (const event of events) handleEvent(run, event);
      if (!events.length) {
        const status = await json('/requests/' + id);
        if (status.status !== 'running') {
          run.done = true;
          if (current === run.chat) await openChat(run.chat);
        }
      }
      failures = 0;
    } catch (error) {
      if (error.status === 404) break;
      failures++;
    }
    if (!run.done) await new Promise(resolve => setTimeout(resolve, Math.min(3000, 800 + failures * 200)));
  }
  if (active === run) {
    active = null;
    controls();
    if (!run.done && token) toast('Связь прервалась. Откройте диалог из истории для восстановления.');
  }
}
async function send(retry) {
  if (active) {
    if (!retry) {
      try {
        await json('/requests/' + active.id + '/cancel', 'POST', {});
      } catch (error) {
        toast(error.message);
      }
    }
    return;
  }
  if (sending || loadingFiles) return;
  const text = retry ? '' : $('hint').value.trim();
  if (!retry && !text && !uploads.length) return;
  const files = retry ? [] : uploads.slice();
  $('panel').classList.remove('open');
  sending = true;
  controls();
  const version = viewVersion;
  let id = current;
  try {
    if (!id) {
      id = (await json('/chats', 'POST', {model:selected})).id;
      if (version === viewVersion) current = id;
    }
    const signature = JSON.stringify([id, text, retry, selected, files.map(file => file.id)]);
    if (!lastDraft || lastDraft.signature !== signature) {
      lastDraft = {signature, id:crypto.randomUUID().replace(/-/g, '')};
    }
    const result = await json('/chats/' + id + '/requests', 'POST', {
      id:lastDraft.id, text, model:selected, retry, attachments:files.map(file => file.id),
    });
    lastDraft = null;
    if (version === viewVersion) {
      if (!retry) {
        $('hint').value = '';
        uploads = [];
        renderUploads();
      }
      chat.querySelector('.empty')?.remove();
      if (!chat.children.length) add('date', 'Сегодня');
      if (!retry) fileLabels(add('user', text), files);
      scroll();
    }
    observe(result.id, id);
  } catch (error) {
    toast(error.message);
  } finally {
    sending = false;
    controls();
  }
}

async function start() {
  viewport();
  window.visualViewport?.addEventListener('resize', viewport);
  window.addEventListener('resize', viewport);
  tg?.onEvent?.('viewportChanged', viewport);
  tg?.onEvent?.('safeAreaChanged', viewport);
  tg?.onEvent?.('contentSafeAreaChanged', viewport);
  tg?.onEvent?.('fullscreenChanged', viewport);
  tg?.ready?.();
  tg?.expand?.();
  try {
    if (tg?.isVersionAtLeast?.('8.0')) tg.requestFullscreen?.();
  } catch {
    viewport();
  }
  if (!tg?.initData) {
    gate('Откройте приложение кнопкой «Открыть AI» в Telegram.');
    return;
  }
  try {
    const session = await json('/auth/telegram', 'POST', {initData:tg.initData});
    token = session.token;
    expires = session.expires;
    const [catalog, settings] = await Promise.all([json('/models'), json('/settings')]);
    models = catalog;
    defaultModel = settings.model;
    for (const item of models) $('defaultModel').add(new Option(item.name, item.name));
    $('defaultModel').value = defaultModel;
    reset();
    controls();
    $('gate').hidden = true;
    $('shell').hidden = false;
    const keepAlive = setInterval(() => {
      if (!token) clearInterval(keepAlive);
      else if (document.visibilityState === 'visible' && expires - Date.now() / 1000 < 75) {
        json('/settings').catch(() => {});
      }
    }, 35000);
  } catch (error) {
    gate(error.message || 'Не удалось проверить доступ.');
  }
}

$('model').onclick = () => $('modelList').hidden ? openModels() : closeModels();
$('send').onclick = () => send();
$('hint').onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && !matchMedia('(pointer:coarse)').matches) {
    event.preventDefault();
    send();
  }
};
$('new').onclick = reset;
$('reset').onclick = reset;
$('menu').onclick = () => { closeModels(); history(); $('panel').classList.add('open'); };
$('close').onclick = () => $('panel').classList.remove('open');
$('attach').onclick = () => $('fileInput').click();
$('fileInput').onchange = selectFiles;
for (const id of Object.keys(unavailable)) $(id).onclick = () => toast(unavailable[id]);
$('historySearch').oninput = () => {
  clearTimeout(historyTimer);
  historyTimer = setTimeout(() => history(), 220);
};
$('settings').onclick = () => { $('settingsView').hidden = false; };
$('settingsClose').onclick = () => { $('settingsView').hidden = true; };
$('defaultModel').onchange = async () => {
  try {
    defaultModel = (await json('/settings', 'PATCH', {model:$('defaultModel').value})).model;
  } catch (error) {
    toast(error.message);
  }
  $('defaultModel').value = defaultModel;
};
$('clearHistory').onclick = async () => {
  if (!window.confirm('Очистить историю всех диалогов?')) return;
  try {
    await json('/chats', 'DELETE');
    reset();
    await history();
    toast('История очищена');
  } catch (error) {
    toast(error.message);
  }
};
document.addEventListener('click', event => {
  if (!event.target.closest('.model-list,.model-wrap')) closeModels();
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    closeModels();
    $('panel').classList.remove('open');
    $('settingsView').hidden = true;
  }
});
start();

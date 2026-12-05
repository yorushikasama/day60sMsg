(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const titles = { all: '全部资讯', topics: '主题', sources: '来源', events: '事件', opportunities: '机会' };
  const filterKeys = ['q', 'source', 'topic', 'start', 'end'];
  const followKeys = ['q', 'source', 'topic'];
  const viewKeys = ['sort', 'since'];
  const storageKeys = { follows: 'rihe.follows.v1', checkpoint: 'rihe.checkpoint.v1', visit: 'rihe.visit.v1' };
  const maxFollows = 24;
  const maxHistoryEntries = 6;
  const maxHistoryRows = 120;
  const maxHistoryPages = 5;
  const form = $('filters');
  const fields = Object.fromEntries(filterKeys.map(key => [key, form.elements.namedItem(key)]));
  const countFormat = new Intl.NumberFormat('zh-CN');
  const dateTimeFormat = new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
    hourCycle: 'h23', timeZone: 'Asia/Shanghai',
  });
  const sourceStatuses = new Map([
    ['ok', '正常'], ['empty', '未发现条目'], ['partial', '部分成功'], ['failed', '采集失败'],
    ['standby', '待命'], ['cooldown', '限流暂停'], ['unobserved', '未观测'],
  ]);
  const feed = { request: null, phase: 'idle', cursor: null, total: 0, pageError: false, snapshot: null };
  const ids = new Set();
  const usedCursors = new Set();
  const catalog = { phase: 'idle', data: null, sourceNames: new Map() };
  const pastEntries = new Map();
  const eventGroups = {
    case: { label: '案号进展', unit: '份文书', empty: '同一案号下至少两份官方文书，才会形成案件进展。' },
    remedy: { label: '产品与产地聚类', unit: '条公告', empty: '暂无可以归类的产品与产地公告。' },
  };
  const eventState = Object.fromEntries(Object.keys(eventGroups).map(kind => [kind,
    { request: null, phase: 'idle', cursor: null, total: 0, pageError: false, seen: new Set(), usedCursors: new Set() }]));
  const documentRequests = new WeakMap();
  const historyPrefix = `${Date.now()}-${Math.random()}`;
  let entryNumber = 0;
  let activeRoute;
  let follows = readFollows();
  let checkpoint = readStorageTime(storageKeys.checkpoint);
  const previousVisit = readStorageTime(storageKeys.visit);
  let visitRecorded = false;

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    const use = document.createElementNS(ns, 'use');
    svg.setAttribute('aria-hidden', 'true');
    use.setAttribute('href', `#i-${name}`);
    svg.append(use);
    return svg;
  }

  function dayPart(value) {
    const day = typeof value === 'string' ? value.match(/^\d{4}-\d{2}-\d{2}(?=$|T| )/)?.[0] : null;
    if (!day || day.startsWith('0000')) return null;
    const date = new Date(`${day}T00:00:00Z`);
    return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === day ? day : null;
  }

  function stampTime(value) {
    const date = typeof value === 'string' && /T\d{2}:\d{2}/.test(value) ? new Date(value) : null;
    if (!date || !Number.isFinite(date.getTime())) return null;
    const time = node('time', `${dateTimeFormat.format(date)} (北京时间)`);
    time.dateTime = date.toISOString();
    return time;
  }

  function calendarDay(value) {
    const day = dayPart(value);
    if (!day) return null;
    const time = node('time', day);
    time.dateTime = day;
    return time;
  }

  function setTimeNote(id, prefix, time) {
    const target = $(id);
    target.textContent = '';
    if (time) target.append(node('span', prefix), time);
    target.hidden = !time;
  }

  function countText(value) {
    return Number.isSafeInteger(value) && value >= 0 ? countFormat.format(value) : null;
  }

  function instant(value) {
    const date = typeof value === 'string' && /T\d{2}:\d{2}.*(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? new Date(value) : null;
    return date && Number.isFinite(date.getTime()) ? date.toISOString() : '';
  }

  function readStorage(key) {
    try { return localStorage.getItem(key); } catch { return null; }
  }

  function writeStorage(key, value) {
    try { localStorage.setItem(key, value); return true; } catch { return false; }
  }

  function readStorageTime(key) {
    const time = instant(readStorage(key));
    return time && Date.parse(time) <= Date.now() ? time : '';
  }

  function queryString(values, keys = [...filterKeys, ...viewKeys]) {
    const params = new URLSearchParams();
    for (const key of keys) {
      if (values[key]) params.set(key, values[key]);
    }
    return params.toString();
  }

  function followFilters(values) {
    return Object.fromEntries(followKeys.map(key => [key, typeof values?.[key] === 'string' ? values[key].trim().slice(0, key === 'q' ? 160 : 256) : '']));
  }

  function readFollows() {
    try {
      const saved = JSON.parse(readStorage(storageKeys.follows));
      if (!Array.isArray(saved)) return [];
      const unique = new Map();
      for (const filters of saved.slice(0, maxFollows).map(followFilters)) {
        const key = queryString(filters, followKeys);
        if (key && !unique.has(key)) unique.set(key, filters);
      }
      return [...unique.values()];
    } catch { return []; }
  }

  function allHash(filters) {
    const query = queryString(filters);
    return query ? `#all?${query}` : '#all';
  }

  function readRoute(hash) {
    const divider = hash.indexOf('?');
    const name = hash.slice(1, divider < 0 ? undefined : divider);
    const page = Object.hasOwn(titles, name) ? name : 'all';
    const params = new URLSearchParams(divider < 0 ? '' : hash.slice(divider + 1));
    const filters = Object.fromEntries(filterKeys.map(key => [key, page === 'all' ? params.get(key) || '' : '']));
    filters.q = filters.q.trim().slice(0, 160);
    for (const key of ['start', 'end']) {
      if (dayPart(filters[key]) !== filters[key]) filters[key] = '';
    }
    if (filters.start && filters.end && filters.start > filters.end) {
      filters.start = '';
      filters.end = '';
    }
    const since = page === 'all' ? params.get('since') : '';
    const view = {
      sort: page === 'all' && params.get('sort') === 'collected' ? 'collected' : '',
      since: instant(since) ? since : '',
    };
    return { page, filters, view, query: queryString({ ...filters, ...view }) };
  }

  function fillSelect(field, label, entries, selected) {
    const options = [node('option', label)];
    options[0].value = '';
    const values = new Set(['']);
    for (const [value, name] of entries) {
      if (typeof value !== 'string' || !value || values.has(value)) continue;
      const option = node('option', name || value);
      option.value = value;
      options.push(option);
      values.add(value);
    }
    if (!values.has(selected)) {
      const option = node('option', selected);
      option.value = selected;
      options.push(option);
    }
    field.replaceChildren(...options);
    field.value = selected;
    field.disabled = options.length === 1;
  }

  function syncSelects(filters) {
    const data = catalog.data;
    fillSelect(fields.source, '所有来源', data?.sources.map(source => [source.key, source.name]) || [], filters.source);
    fillSelect(fields.topic, '所有主题', data?.topics.map(topic => [topic.name, topic.name]) || [], filters.topic);
  }

  function syncForm(filters) {
    for (const key of ['q', 'start', 'end']) fields[key].value = filters[key];
    syncSelects(filters);
    $('date-error').hidden = true;
    fields.end.removeAttribute('aria-invalid');
    renderDraft();
  }

  function draftFilters() {
    return Object.fromEntries(filterKeys.map(key => [key, key === 'q' ? fields[key].value.trim() : fields[key].value]));
  }

  function renderDraft() {
    const draft = draftFilters();
    const applied = activeRoute.filters;
    const changed = filterKeys.some(key => draft[key] !== applied[key]);
    $('draft-note').textContent = changed ? '筛选条件尚未应用' : '';
    $('clear-filters').disabled = !filterKeys.some(key => draft[key] || applied[key]);
  }

  function dateBasis() {
    return activeRoute.view.sort === 'collected' ? '收录' : '发布';
  }

  function filterLabel(key, value) {
    const basis = dateBasis();
    const labels = { q: '关键词', source: '来源', topic: '主题', start: `${basis}起始`, end: `${basis}结束` };
    return `${labels[key]}：${key === 'source' ? catalog.sourceNames.get(value) || value : value}`;
  }

  function renderApplied() {
    const { filters, view } = activeRoute;
    const chips = filterKeys.filter(key => filters[key]).map(key => {
      const li = node('li');
      const label = filterLabel(key, filters[key]);
      const chip = node('button', undefined, 'filter-chip');
      chip.type = 'button';
      chip.dataset.filter = key;
      chip.setAttribute('aria-label', `移除筛选：${label}`);
      chip.append(node('span', label), icon('close'));
      chip.addEventListener('click', () => {
        const retained = { ...draftFilters(), [key]: '' };
        navigate(allHash({ ...filters, ...view, [key]: '' }));
        for (const name of filterKeys) fields[name].value = retained[name];
        renderDraft();
        ($('applied-list').querySelector('button') || $('apply-filters')).focus({ preventScroll: true });
      });
      li.append(chip);
      return li;
    });
    $('applied-list').replaceChildren(...chips);
    $('applied-bar').hidden = !chips.length;
  }

  function renderFollows() {
    const applied = followFilters(activeRoute.filters);
    const signature = queryString(applied, followKeys);
    const existing = follows.some(filters => queryString(filters, followKeys) === signature);
    const save = $('save-follow');
    save.hidden = !signature;
    save.setAttribute('aria-pressed', String(existing));
    $('follow-count').textContent = follows.length ? `· ${countText(follows.length)}` : '';
    $('follow-empty').hidden = Boolean(follows.length);
    const rows = follows.map(filters => {
      const row = node('li');
      const name = followKeys.filter(key => filters[key]).map(key => filterLabel(key, filters[key])).join(' · ');
      const link = node('a', name, 'inline-link');
      link.href = allHash(filters);
      const remove = node('button', '取消关注', 'button quiet-button');
      remove.type = 'button';
      remove.setAttribute('aria-label', `取消关注：${name}`);
      remove.addEventListener('click', () => {
        if (updateFollows(filters)) $('follow-menu').querySelector('summary').focus({ preventScroll: true });
      });
      row.append(link, remove);
      return row;
    });
    $('follow-list').replaceChildren(...rows);
    $('follow-list').hidden = !rows.length;
  }

  function updateFollows(filters) {
    const signature = queryString(filters, followKeys);
    if (!signature) return false;
    const index = follows.findIndex(saved => queryString(saved, followKeys) === signature);
    if (index < 0 && follows.length >= maxFollows) {
      $('follow-status').textContent = `最多保存 ${maxFollows} 项关注。`;
      return false;
    }
    const next = follows.slice();
    if (index < 0) next.push(filters);
    else next.splice(index, 1);
    if (!writeStorage(storageKeys.follows, JSON.stringify(next))) {
      $('follow-status').textContent = '浏览器未允许保存关注。';
      return false;
    }
    follows = next;
    renderFollows();
    $('follow-status').textContent = index < 0 ? '已保存到此浏览器。' : '已取消关注。';
    return true;
  }

  function renderView() {
    const { sort, since } = activeRoute.view;
    const baseline = checkpoint || previousVisit;
    const basis = dateBasis();
    $('start-date-label').textContent = `${basis}起始日期`;
    $('end-date-label').textContent = `${basis}结束日期`;
    $('sort-items').value = sort;
    $('since-toggle').disabled = !since && !baseline;
    $('since-toggle').setAttribute('aria-pressed', String(Boolean(since)));
    const note = $('since-note');
    const time = stampTime(since || baseline);
    const label = since ? '仅显示此时间后首次收录的资讯：' : checkpoint ? '新增起点：' : '上次访问：';
    note.replaceChildren(...(time ? [node('span', label), time] : [node('span', '暂无新增起点') ]));
  }

  function renderAllControls() {
    syncForm(activeRoute.filters);
    renderApplied();
    renderFollows();
    renderView();
  }

  function nextEntry() {
    return `${historyPrefix}-${++entryNumber}`;
  }

  function saveEntry() {
    if (!activeRoute) return;
    const focused = document.activeElement;
    const list = $('news-list');
    const row = list.contains(focused) ? focused.closest('.news-row') : null;
    // A focus reference must not keep discarded feed rows alive.
    const focus = list.contains(focused) && !feed.snapshot?.rows.includes(row) ? null : focused;
    pastEntries.delete(activeRoute.entry);
    pastEntries.set(activeRoute.entry, { scrollY: window.scrollY, focus, snapshot: activeRoute.page === 'all' ? feed.snapshot : null });
    if (pastEntries.size > maxHistoryEntries) pastEntries.delete(pastEntries.keys().next().value);
  }

  function showRoute({ focus = false, scroll = false, restore = false } = {}) {
    if (location.hash === '#content' && activeRoute) return;
    const next = readRoute(location.hash);
    next.entry = history.state?.archiveEntry;
    if (!next.entry) {
      next.entry = nextEntry();
      history.replaceState({ archiveEntry: next.entry }, '', location.href);
    }
    const changedPage = next.page !== activeRoute?.page;
    const changedQuery = next.query !== activeRoute?.query;
    const changedEntry = next.entry !== activeRoute?.entry;
    if (!changedPage && !changedQuery && !changedEntry) {
      if (restore) return;
      if (focus) $(`${next.page}-title`).focus({ preventScroll: true });
      if (scroll) window.scrollTo(0, 0);
      return;
    }
    saveEntry();
    const saved = restore && pastEntries.get(next.entry);
    activeRoute = next;

    if (changedPage) {
      for (const page of Object.keys(titles)) $(page).hidden = page !== next.page;
      document.querySelectorAll('[data-section]').forEach(link => {
        if (link.dataset.section === next.page) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      });
      document.title = `日和 · ${titles[next.page]}`;
    }

    if (next.page === 'all') {
      $('follow-status').textContent = '';
      renderAllControls();
      if (saved?.snapshot) restoreFeed(saved.snapshot);
      else startFeed();
    } else {
      cancelFeed();
    }
    if (next.page === 'events') startEvents();
    else cancelEvents();
    if (next.page !== 'opportunities') loadCatalog();
    const canRestore = saved && (next.page !== 'all' || saved.snapshot);
    const target = canRestore && $(next.page).contains(saved.focus) ? saved.focus : $(`${next.page}-title`);
    if (focus) target.focus({ preventScroll: true });
    if (scroll) window.scrollTo(0, canRestore ? saved.scrollY : 0);
  }

  function navigate(hash, options) {
    if (location.hash !== hash) history.pushState({ archiveEntry: nextEntry() }, '', hash);
    showRoute(options);
  }

  function applyFilters() {
    const filters = draftFilters();
    const invalid = filters.start && filters.end && filters.start > filters.end;
    $('date-error').hidden = !invalid;
    if (invalid) {
      fields.end.setAttribute('aria-invalid', 'true');
      fields.end.focus();
      return;
    }
    const hash = allHash({ ...filters, ...activeRoute.view });
    if (hash === location.hash) syncForm(activeRoute.filters);
    else navigate(hash);
  }

  function changeView(changes) {
    const draft = draftFilters();
    navigate(allHash({ ...activeRoute.filters, ...activeRoute.view, ...changes }));
    for (const key of filterKeys) fields[key].value = draft[key];
    renderDraft();
  }

  async function fetchJson(url, controller) {
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(url, { signal: controller.signal, headers: { Accept: 'application/json' }, cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return await response.json();
    } finally {
      window.clearTimeout(timeout);
    }
  }

  async function loadCatalog(retry = false) {
    if (catalog.phase !== 'idle' && !(retry && catalog.phase === 'error')) return;
    catalog.phase = 'loading';
    renderCatalog();
    try {
      const data = await fetchJson('/api/sources', new AbortController());
      if (!Array.isArray(data?.sources) || !Array.isArray(data.topics)) throw new Error('Invalid catalog');
      catalog.data = {
        ...data,
        sources: data.sources.filter(source => typeof source?.key === 'string' && source.key),
        topics: data.topics.filter(topic => typeof topic?.name === 'string' && topic.name),
      };
      catalog.sourceNames = new Map(catalog.data.sources.map(source => [source.key, source.name || source.key]));
      catalog.phase = 'ready';
    } catch {
      catalog.phase = 'error';
    }
    renderCatalog();
  }

  function renderCatalog() {
    const { phase, data } = catalog;
    const loading = phase === 'loading';
    const error = phase === 'error';
    if (activeRoute.page === 'all') {
      syncSelects(draftFilters());
      if (phase === 'ready') {
        renderApplied();
        renderFollows();
      }
    }
    setTimeNote('coverage', '收录起始：', calendarDay(data?.coverage_start));
    setTimeNote('updated-at', '数据更新：', stampTime(data?.updated_at) || calendarDay(data?.updated_at));
    $('filter-note').hidden = !loading && !error;
    $('filter-feedback').textContent = loading ? '正在载入来源和主题选项…' : error ? '来源和主题选项加载失败。' : '';
    $('retry-filters').hidden = !error;

    const topics = data?.topics || [];
    const sources = data?.sources || [];
    const total = countText(data?.total);
    $('topics-status').textContent = loading ? '正在加载主题…' : error ? '未能加载主题。' :
      topics.length ? `共 ${countText(topics.length)} 个主题` : '暂无已收录的主题。';
    $('sources-status').textContent = loading ? '正在加载来源…' : error ? '未能加载来源。' :
      sources.length ? [`${countText(sources.length)} 个来源`, total !== null ? `收录 ${total} 条资讯` : null].filter(Boolean).join(' · ') : '暂无已登记的来源。';
    for (const page of ['topics', 'sources']) {
      $(`${page}-skeleton`).hidden = !loading;
      $(`retry-${page}`).hidden = !error;
    }
    $('topic-list').replaceChildren(...topics.map(renderTopic));
    $('source-list').replaceChildren(...sources.map(renderSource));
    $('topic-list').hidden = !topics.length;
    $('source-list').hidden = !sources.length;
  }

  function renderTopic(topic) {
    const row = node('li');
    const link = node('a', undefined, 'topic-item');
    link.href = allHash({ topic: topic.name });
    const count = countText(topic.count);
    link.append(node('span', topic.name, 'topic-name'));
    if (count !== null) link.append(node('span', `${count} 条`, 'topic-count'));
    link.append(icon('arrow'));
    row.append(link);
    return row;
  }

  function sourceStatus(status, newCount) {
    const key = sourceStatuses.has(status) ? status : 'unobserved';
    const text = key === 'ok' && newCount === 0 ? '正常，未新增' : sourceStatuses.get(key);
    return node('span', text, `source-status status-${key}`);
  }

  function sourceTime(value) {
    return stampTime(value) || calendarDay(value) || node('span', '暂无记录');
  }

  const errorKinds = new Map([
    ['timeout', '请求超时'], ['http', 'HTTP 错误'], ['rate_limited', '上游限流'], ['network', '网络错误'],
    ['parse', '解析失败'], ['format', '格式异常'], ['blocked', '请求被拒绝'],
  ]);

  function renderRun(run) {
    const row = node('li');
    const timing = countText(run.elapsed_ms);
    const collected = countText(run.count);
    const added = countText(run.new_count);
    const stats = [collected !== null ? `读到 ${collected} 条` : '', added !== null ? `新增 ${added} 条` : '',
      timing !== null ? `耗时 ${timing} 毫秒` : ''].filter(Boolean);
    const error = typeof run.error_kind === 'string' && /^[a-z0-9_-]{1,48}$/i.test(run.error_kind) ?
      errorKinds.get(run.error_kind) || `错误类型：${run.error_kind}` : '';
    row.append(sourceTime(run.observed_at), sourceStatus(run.status, run.new_count));
    if (stats.length) row.append(node('span', stats.join(' · '), 'run-stats'));
    if (error) row.append(node('span', error, 'run-error'));
    return row;
  }

  function renderSource(source) {
    const row = node('li', undefined, 'source-row');
    const title = node('div', undefined, 'source-title');
    const heading = node('h2');
    const link = node('a', source.name || source.key, 'inline-link');
    link.href = allHash({ source: source.key });
    heading.append(link);
    title.append(heading);
    if (source.topic) title.append(node('p', source.topic));
    const details = node('dl', undefined, 'source-details');
    const runs = Array.isArray(source.recent_runs) ? source.recent_runs.filter(run => run && typeof run === 'object') : [];
    const latest = runs[0];
    const sameObservation = !source.observed_at || instant(latest?.observed_at) === instant(source.observed_at);
    const latestNewCount = latest?.status === source.status && sameObservation ? latest?.new_count : null;
    const count = countText(source.count);
    const failures = countText(source.consecutive_failures);
    const values = [
      ['状态', sourceStatus(source.status, latestNewCount)],
      ['收录', node('span', count !== null ? `${count} 条` : '暂无数据')],
      ['最近观测', sourceTime(source.observed_at)],
      ['连续失败', node('span', failures === null ? '未知' : `${failures} 次`)],
      ['最近成功', sourceTime(source.last_success_at)],
      ['最近新增', sourceTime(source.last_new_at)],
    ];
    for (const [label, value] of values) {
      const detail = node('div');
      const dd = node('dd');
      dd.append(value);
      detail.append(node('dt', label), dd);
      details.append(detail);
    }
    const health = node('div', undefined, 'source-health');
    health.append(details);
    const history = node('details', undefined, 'source-runs');
    history.append(node('summary', '近期采集记录'));
    if (runs.length) {
      const list = node('ul', undefined, 'run-list');
      list.append(...runs.map(renderRun));
      history.append(list);
    } else history.append(node('p', '暂无采集记录', 'toolbar-note'));
    health.append(history);
    row.append(title, health);
    return row;
  }

  function publishedLabel(item) {
    const label = node('div', undefined, 'news-date');
    const published = item.date_precision === 'day' ? calendarDay(item.published) :
      item.date_precision === 'time' ? stampTime(item.published) : null;
    const firstSeen = stampTime(item.first_seen);
    const seenAt = Date.parse(instant(item.first_seen));
    const publishedAt = Date.parse(instant(item.published) || (dayPart(item.published) ? `${dayPart(item.published)}T00:00:00+08:00` : ''));
    const backfilled = published && firstSeen && seenAt - publishedAt >= 7 * 24 * 60 * 60 * 1000;
    const collectionView = activeRoute.view.sort === 'collected' || Boolean(activeRoute.view.since);
    const publishedLine = node('span', published ? '发布：' : '发布日期未知');
    if (published) publishedLine.append(published);
    const collectedLine = firstSeen && (backfilled || !published || collectionView) ? node('span', '首次收录：') : null;
    if (collectedLine) collectedLine.append(firstSeen);
    if (collectionView && collectedLine) label.append(collectedLine, publishedLine);
    else {
      label.append(publishedLine);
      if (collectedLine) label.append(collectedLine);
    }
    if (backfilled) label.append(node('span', '补录', 'backfill-label'));
    return label;
  }

  function safeLink(value) {
    if (typeof value !== 'string') return null;
    try {
      const url = new URL(value);
      if ((url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password) return url.href;
    } catch { /* Missing or invalid URL. */ }
    return null;
  }

  function renderItem(item) {
    const row = node('li', undefined, 'news-row');
    const article = node('article', undefined, 'news-article');
    const heading = node('h3', undefined, 'news-title');
    heading.tabIndex = -1;
    const title = item.title || '未提供标题';
    const href = item.link_kind === 'missing' ? null : safeLink(item.url);
    if (href) {
      const link = node('a', title);
      link.href = href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.append(icon('external'), node('span', '（在新标签页打开）', 'sr-only'));
      heading.append(link);
    } else {
      heading.textContent = title;
    }
    const meta = node('div', undefined, 'news-meta');
    const sourceLine = node('div', undefined, 'news-source');
    if (typeof item.source_key === 'string' && item.source_key) {
      const name = catalog.sourceNames.get(item.source_key) || item.source_key;
      const source = node('a', name, 'inline-link');
      source.href = allHash({ ...activeRoute.filters, ...activeRoute.view, source: item.source_key });
      sourceLine.append(source);
      if (item.source && item.source !== item.source_key && item.source !== name) sourceLine.append(node('span', item.source, 'news-publisher'));
    } else sourceLine.append(node('span', item.source || '来源未标明'));
    if (item.topic) sourceLine.append(node('span', item.topic, 'news-topic'));
    if (item.case_number) sourceLine.append(node('span', `案号：${item.case_number}`));
    const linkLabel = !href ? '暂无可用链接' : item.link_kind === 'original' ? '原文' :
      item.link_kind === 'aggregator' ? '聚合链接' : '外部链接';
    meta.append(sourceLine, publishedLabel(item), node('span', linkLabel, 'link-kind'));
    article.append(heading, meta);
    if (item.summary) article.append(node('p', item.summary, 'news-summary'));
    row.append(article);
    return row;
  }

  function cancelFeed() {
    const request = feed.request;
    feed.request = null;
    request?.abort();
  }

  function startFeed() {
    cancelFeed();
    ids.clear();
    usedCursors.clear();
    $('news-list').replaceChildren();
    Object.assign(feed, { phase: 'loading', cursor: null, total: 0, pageError: false, snapshot: null });
    loadPage();
  }

  function restoreFeed(snapshot) {
    cancelFeed();
    ids.clear();
    usedCursors.clear();
    for (const id of snapshot.ids) ids.add(id);
    for (const cursor of snapshot.usedCursors) usedCursors.add(cursor);
    $('news-list').replaceChildren(...snapshot.rows);
    Object.assign(feed, { phase: 'ready', cursor: snapshot.cursor, total: snapshot.total, pageError: false, snapshot });
    renderFeed();
  }

  function recordVisit(time) {
    if (visitRecorded || document.visibilityState !== 'visible') return;
    visitRecorded = true;
    if (time > readStorageTime(storageKeys.visit)) writeStorage(storageKeys.visit, time);
  }

  async function loadPage(append = false) {
    if (feed.request || (append && feed.cursor === null)) return;
    const params = new URLSearchParams(activeRoute.query);
    const cursor = append ? feed.cursor : null;
    if (cursor !== null) params.set('cursor', cursor);
    const request = new AbortController();
    const requestedAt = new Date().toISOString();
    feed.request = request;
    feed.pageError = false;
    renderFeed();

    let firstAdded;
    try {
      const search = params.toString();
      const data = await fetchJson(`/api/items${search ? `?${search}` : ''}`, request);
      if (feed.request !== request) return;
      if (!Array.isArray(data?.items) || countText(data.total) === null) throw new Error('Invalid items page');
      const fragment = document.createDocumentFragment();
      for (const item of data.items) {
        if (!item || (typeof item.id !== 'string' && typeof item.id !== 'number')) continue;
        const id = String(item.id);
        if (ids.has(id)) continue;
        const row = renderItem(item);
        ids.add(id);
        firstAdded ||= row.querySelector('h3');
        fragment.append(row);
      }
      $('news-list').append(fragment);
      if (cursor !== null) usedCursors.add(cursor);
      const next = data.next_cursor == null || data.next_cursor === '' ? null : String(data.next_cursor);
      feed.cursor = next !== null && !usedCursors.has(next) ? next : null;
      feed.total = data.total;
      feed.phase = 'ready';
      recordVisit(requestedAt);
      if (ids.size <= maxHistoryRows && usedCursors.size < maxHistoryPages) {
        feed.snapshot = { rows: [...$('news-list').children], ids: [...ids], usedCursors: [...usedCursors], cursor: feed.cursor, total: feed.total };
      }
    } catch {
      if (feed.request !== request) return;
      if (append) feed.pageError = true;
      else feed.phase = 'error';
    }
    if (feed.request !== request) return;
    const moveFocus = append && !feed.pageError && document.activeElement === $('load-more');
    feed.request = null;
    renderFeed();
    if (moveFocus) {
      if (firstAdded) firstAdded.focus();
      else if (feed.cursor === null) $('results-title').focus();
    }
  }

  function renderFeed() {
    const { phase, request, cursor, total, pageError } = feed;
    const hasItems = $('news-list').childElementCount > 0;
    const firstLoading = phase === 'loading';
    const loadingMore = !firstLoading && Boolean(request);
    const error = phase === 'error';
    const empty = phase === 'ready' && !hasItems && cursor === null;
    $('feed').setAttribute('aria-busy', String(Boolean(request)));
    $('feed-skeleton').hidden = !firstLoading;
    $('news-list').hidden = !hasItems;
    $('feed-state').hidden = !error && !empty;
    $('retry-feed').hidden = !error;
    $('results-status').textContent = firstLoading ? '正在加载资讯…' : error ? '' :
      loadingMore ? '正在加载更多资讯…' : `共 ${countText(total)} 条 · 已显示 ${countText(ids.size)} 条`;
    if (error || empty) {
      const filtered = filterKeys.some(key => activeRoute.filters[key]);
      const since = Boolean(activeRoute.view.since);
      $('feed-state-title').textContent = error ? '资讯加载失败' : since ? '此时间后没有新增资讯' : filtered ? '没有匹配的资讯' : '暂无已收录的资讯';
      $('feed-state-copy').textContent = error ? '请重试加载。' : since ? '关闭「仅看新增」可查看较早收录的资讯。' :
        filtered ? '可以减少筛选条件或换一个关键词。' : '';
      $('feed-state-copy').hidden = !$('feed-state-copy').textContent;
    }
    $('pagination').hidden = cursor === null;
    $('page-error').hidden = !pageError;
    $('load-more').setAttribute('aria-disabled', String(loadingMore));
    $('load-more').textContent = loadingMore ? '正在加载…' : pageError ? '重试加载下一页' : '加载更多';
  }

  function eventNode(kind, part) {
    return $(`event-${kind}-${part}`);
  }

  function cancelEvents() {
    for (const state of Object.values(eventState)) {
      const request = state.request;
      state.request = null;
      request?.abort();
    }
    for (const details of document.querySelectorAll('#events .event')) {
      documentRequests.get(details)?.abort();
      documentRequests.delete(details);
    }
  }

  function startEvents() {
    cancelEvents();
    for (const kind of Object.keys(eventGroups)) startEventGroup(kind);
  }

  function startEventGroup(kind) {
    const state = eventState[kind];
    Object.assign(state, { phase: 'loading', cursor: null, total: 0, pageError: false });
    state.seen.clear();
    state.usedCursors.clear();
    eventNode(kind, 'list').replaceChildren();
    loadEventPage(kind);
  }

  function eventHeadline(kind, value) {
    const title = typeof value === 'string' ? value : '';
    if (kind === 'case') {
      const divider = title.indexOf(' · ');
      return divider > 0 ? [title.slice(0, divider), title.slice(divider + 3)] : [title, ''];
    }
    // A product headline reads "Product From Origin: latest notice".
    const match = title.match(/^(.+?)\s+[Ff]rom\s+(?:the\s+)?(.+?)\s*:\s*(.+)$/);
    return match ? [`${match[1]} · ${match[2]}`, match[3]] : [title, ''];
  }

  function eventPeriod(event) {
    const first = dayPart(event.first_day);
    const last = dayPart(event.last_day);
    if (!first || !last) return '';
    return first === last ? first : `${first} 至 ${last}`;
  }

  function renderEvent(kind, event) {
    const row = node('li', undefined, 'event-row');
    const details = node('details', undefined, 'event');
    const summary = node('summary', undefined, 'event-summary');
    const [heading, latest] = eventHeadline(kind, event.title);
    const count = countText(event.item_count);
    summary.append(node('h3', heading || '未提供标题', 'event-kicker'));
    if (latest) summary.append(node('span', latest, 'event-title'));
    summary.append(node('span', [event.topic, eventPeriod(event), count !== null ? `${count} ${eventGroups[kind].unit}` : '']
      .filter(Boolean).join(' · '), 'event-meta'));
    summary.append(icon('chevron'));
    const body = node('div', undefined, 'event-detail');
    details.append(summary, body);
    details.addEventListener('toggle', () => {
      if (details.open) loadEventDocuments(details, event, body);
      else {
        documentRequests.get(details)?.abort();
        documentRequests.delete(details);
      }
    });
    row.append(details);
    return row;
  }

  async function loadEventDocuments(details, event, body) {
    if (details.dataset.loaded === 'ready') return;
    documentRequests.get(details)?.abort();
    const request = new AbortController();
    documentRequests.set(details, request);
    body.setAttribute('aria-busy', 'true');
    body.replaceChildren(node('p', '正在加载文书…', 'toolbar-note'));
    try {
      const data = await fetchJson(`/api/events?id=${encodeURIComponent(event.id)}`, request);
      if (documentRequests.get(details) !== request) return;
      if (data?.id !== event.id || !Array.isArray(data.items)) throw new Error('Invalid event');
      body.replaceChildren(...renderEventDocuments(data));
      details.dataset.loaded = 'ready';
    } catch {
      if (documentRequests.get(details) !== request) return;
      details.dataset.loaded = 'error';
      const retry = node('button', '重试加载', 'button secondary-button');
      retry.type = 'button';
      retry.addEventListener('click', () => loadEventDocuments(details, event, body));
      body.replaceChildren(node('p', '文书加载失败。', 'toolbar-note'), retry);
    }
    if (documentRequests.get(details) !== request) return;
    documentRequests.delete(details);
    body.removeAttribute('aria-busy');
  }

  function renderDocument(item) {
    const row = node('li', undefined, 'event-document');
    const date = node('div', undefined, 'document-date');
    const published = item.date_precision === 'day' ? calendarDay(item.published) :
      item.date_precision === 'time' ? stampTime(item.published) : null;
    date.append(node('span', published ? '发布：' : '发布日期未知'));
    if (published) date.append(published);
    const title = node('div', undefined, 'document-title');
    const text = typeof item.title === 'string' && item.title ? item.title : '未提供标题';
    const href = item.link_kind === 'missing' ? null : safeLink(item.url);
    if (href) {
      const link = node('a', text);
      link.href = href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.append(icon('external'), node('span', '（在新标签页打开）', 'sr-only'));
      title.append(link);
    } else {
      title.textContent = text;
    }
    const meta = node('div', undefined, 'document-meta');
    const name = catalog.sourceNames.get(item.source_key) || item.source || item.source_key;
    if (typeof item.source_key === 'string' && item.source_key) {
      const source = node('a', name, 'inline-link');
      source.href = allHash({ source: item.source_key });
      meta.append(source);
    } else meta.append(node('span', name || '来源未标明'));
    if (item.stage) meta.append(node('span', item.stage, 'event-stage'));
    const linkLabel = !href ? '暂无可用链接' : item.link_kind === 'original' ? '原文' :
      item.link_kind === 'aggregator' ? '聚合链接' : '外部链接';
    meta.append(node('span', linkLabel, 'link-kind'));
    row.append(date, title, meta);
    return row;
  }

  function renderEventDocuments(event) {
    if (!event.items.length) return [node('p', '暂无可展示的文书。', 'toolbar-note')];
    const list = node('ol', undefined, 'event-timeline');
    // The index stores documents oldest first; readers look for the latest step first.
    for (const item of [...event.items].reverse()) list.append(renderDocument(item));
    return [node('p', '最新在前', 'toolbar-note'), list];
  }

  async function loadEventPage(kind, append = false) {
    const state = eventState[kind];
    if (state.request || (append && state.cursor === null)) return;
    const params = new URLSearchParams({ kind });
    const cursor = append ? state.cursor : null;
    if (cursor !== null) params.set('cursor', cursor);
    const request = new AbortController();
    state.request = request;
    state.pageError = false;
    renderEventGroup(kind);

    let firstAdded;
    try {
      const data = await fetchJson(`/api/events?${params}`, request);
      if (state.request !== request) return;
      if (!Array.isArray(data?.events) || countText(data.total) === null) throw new Error('Invalid events page');
      const fragment = document.createDocumentFragment();
      for (const event of data.events) {
        if (!event || typeof event.id !== 'string' || !event.id || state.seen.has(event.id)) continue;
        const row = renderEvent(kind, event);
        state.seen.add(event.id);
        firstAdded ||= row.querySelector('summary');
        fragment.append(row);
      }
      eventNode(kind, 'list').append(fragment);
      if (cursor !== null) state.usedCursors.add(cursor);
      const next = data.next_cursor == null || data.next_cursor === '' ? null : String(data.next_cursor);
      state.cursor = next !== null && !state.usedCursors.has(next) ? next : null;
      state.total = data.total;
      state.phase = 'ready';
    } catch {
      if (state.request !== request) return;
      if (append) state.pageError = true;
      else state.phase = 'error';
    }
    if (state.request !== request) return;
    const moveFocus = append && !state.pageError && document.activeElement === eventNode(kind, 'more');
    state.request = null;
    renderEventGroup(kind);
    if (moveFocus) {
      if (firstAdded) firstAdded.focus();
      else if (state.cursor === null) eventNode(kind, 'title').focus();
    }
  }

  function renderEventGroup(kind) {
    const state = eventState[kind];
    const list = eventNode(kind, 'list');
    const hasEvents = list.childElementCount > 0;
    const firstLoading = state.phase === 'loading';
    const loadingMore = !firstLoading && Boolean(state.request);
    const error = state.phase === 'error';
    const empty = state.phase === 'ready' && !hasEvents && state.cursor === null;
    list.hidden = !hasEvents;
    eventNode(kind, 'skeleton').hidden = !firstLoading;
    eventNode(kind, 'state').hidden = !error && !empty;
    eventNode(kind, 'retry').hidden = !error;
    eventNode(kind, 'status').textContent = firstLoading ? '正在加载…' : error ? '' :
      loadingMore ? '正在加载更多…' : `共 ${countText(state.total)} 个 · 已显示 ${countText(state.seen.size)} 个`;
    if (error || empty) {
      eventNode(kind, 'state-title').textContent = error ? '事件加载失败' : `暂无${eventGroups[kind].label}`;
      const copy = eventNode(kind, 'state-copy');
      copy.textContent = error ? '请重试加载。' : eventGroups[kind].empty;
      copy.hidden = !copy.textContent;
    }
    eventNode(kind, 'pagination').hidden = state.cursor === null;
    eventNode(kind, 'page-error').hidden = !state.pageError;
    eventNode(kind, 'more').setAttribute('aria-disabled', String(loadingMore));
    eventNode(kind, 'more').textContent = loadingMore ? '正在加载…' : state.pageError ? '重试加载下一页' : '加载更多';
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    applyFilters();
  });
  function handleDraftChange() {
    const { start, end } = draftFilters();
    if (!start || !end || start <= end) {
      fields.end.removeAttribute('aria-invalid');
      $('date-error').hidden = true;
    }
    renderDraft();
  }

  form.addEventListener('input', handleDraftChange);
  form.addEventListener('change', handleDraftChange);
  $('clear-filters').addEventListener('click', () => {
    const hash = allHash(activeRoute.view);
    if (hash === location.hash) syncForm(activeRoute.filters);
    else navigate(hash);
    fields.q.focus({ preventScroll: true });
  });
  $('save-follow').addEventListener('click', () => updateFollows(followFilters(activeRoute.filters)));
  $('sort-items').addEventListener('change', event => changeView({ sort: event.target.value }));
  $('since-toggle').addEventListener('click', () => {
    const since = activeRoute.view.since ? '' : checkpoint || previousVisit;
    changeView({ since });
    if ($('since-toggle').disabled) $('set-checkpoint').focus({ preventScroll: true });
  });
  $('set-checkpoint').addEventListener('click', () => {
    const now = new Date().toISOString();
    if (!writeStorage(storageKeys.checkpoint, now)) {
      $('since-note').textContent = '浏览器未允许保存新增起点。';
      return;
    }
    checkpoint = now;
    if (activeRoute.view.since) changeView({ since: checkpoint });
    else renderView();
  });
  $('retry-feed').addEventListener('click', () => {
    $('results-title').focus({ preventScroll: true });
    startFeed();
  });
  $('load-more').addEventListener('click', () => loadPage(true));
  for (const kind of Object.keys(eventGroups)) {
    eventNode(kind, 'retry').addEventListener('click', () => {
      $(`event-${kind}-title`).focus({ preventScroll: true });
      startEventGroup(kind);
    });
    $(`event-${kind}-more`).addEventListener('click', () => loadEventPage(kind, true));
  }
  for (const page of ['filters', 'topics', 'sources']) {
    $(`retry-${page}`).addEventListener('click', () => {
      if (page === 'filters') fields.q.focus({ preventScroll: true });
      else $(`${page}-title`).focus({ preventScroll: true });
      loadCatalog(true);
    });
  }
  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[href^="#"]');
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const hash = link.getAttribute('href');
    if (hash === '#content') {
      event.preventDefault();
      $('content').focus();
    } else if (Object.hasOwn(titles, hash.slice(1).split('?')[0])) {
      event.preventDefault();
      navigate(hash, { focus: true, scroll: true });
    }
  });
  const showHistoryEntry = () => showRoute({ focus: true, scroll: true, restore: true });
  window.addEventListener('popstate', showHistoryEntry);
  window.addEventListener('hashchange', showHistoryEntry);
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    follows = readFollows();
    checkpoint = readStorageTime(storageKeys.checkpoint);
    if (activeRoute.page === 'all') {
      renderFollows();
      renderView();
    }
  });
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
  showRoute({ scroll: location.hash !== '#content' });
})();

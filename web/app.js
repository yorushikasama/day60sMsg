(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const titles = { all: '全部资讯', topics: '主题', sources: '来源', opportunities: '机会' };
  const filterKeys = ['q', 'source', 'topic', 'start', 'end'];
  const form = $('filters');
  const fields = Object.fromEntries(filterKeys.map(key => [key, form.elements.namedItem(key)]));
  const countFormat = new Intl.NumberFormat('zh-CN');
  const dateTimeFormat = new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
    hourCycle: 'h23', timeZone: 'Asia/Shanghai',
  });
  const sourceStatuses = new Map([
    ['ok', '正常'], ['empty', '未发现新条目'], ['failed', '采集失败'],
    ['standby', '待命'], ['unobserved', '未观测'],
  ]);
  const feed = { request: null, phase: 'idle', cursor: null, total: 0, pageError: false };
  const ids = new Set();
  const usedCursors = new Set();
  const catalog = { phase: 'idle', data: null };
  let activeRoute;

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

  function queryString(filters) {
    const params = new URLSearchParams();
    for (const key of filterKeys) {
      if (filters[key]) params.set(key, filters[key]);
    }
    return params.toString();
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
    filters.q = filters.q.trim();
    for (const key of ['start', 'end']) {
      if (dayPart(filters[key]) !== filters[key]) filters[key] = '';
    }
    if (filters.start && filters.end && filters.start > filters.end) {
      filters.start = '';
      filters.end = '';
    }
    return { page, filters, query: queryString(filters) };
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
  }

  function showRoute({ focus = false, scroll = false } = {}) {
    if (location.hash === '#content' && activeRoute) return;
    const next = readRoute(location.hash);
    const changedPage = next.page !== activeRoute?.page;
    const changedQuery = next.query !== activeRoute?.query;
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
      syncForm(next.filters);
      if (changedPage || changedQuery) startFeed();
    } else if (changedPage) {
      cancelFeed();
    }
    if (next.page !== 'opportunities') loadCatalog();
    if (focus) $(`${next.page}-title`).focus({ preventScroll: true });
    if (scroll) window.scrollTo(0, 0);
  }

  function navigate(hash, options) {
    if (location.hash !== hash) history.pushState(null, '', hash);
    showRoute(options);
  }

  function applyFilters() {
    const filters = Object.fromEntries(filterKeys.map(key => [key, fields[key].value]));
    filters.q = filters.q.trim();
    const invalid = filters.start && filters.end && filters.start > filters.end;
    $('date-error').hidden = !invalid;
    if (invalid) {
      fields.end.setAttribute('aria-invalid', 'true');
      return;
    }
    navigate(allHash(filters));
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
      syncSelects({ source: fields.source.value, topic: fields.topic.value });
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

  function renderSource(source) {
    const row = node('li', undefined, 'source-row');
    const title = node('div', undefined, 'source-title');
    title.append(node('h2', source.name || source.key));
    if (source.topic) title.append(node('p', source.topic));
    const details = node('dl', undefined, 'source-details');
    const status = sourceStatuses.has(source.status) ? source.status : 'unobserved';
    const count = countText(source.count);
    const values = [
      ['状态', node('span', sourceStatuses.get(status), `source-status status-${status}`)],
      ['收录', node('span', count !== null ? `${count} 条` : '暂无数据')],
      ['最近观测', stampTime(source.observed_at) || calendarDay(source.observed_at) || node('span', '暂无记录')],
    ];
    for (const [label, value] of values) {
      const detail = node('div');
      const dd = node('dd');
      dd.append(value);
      detail.append(node('dt', label), dd);
      details.append(detail);
    }
    row.append(title, details);
    return row;
  }

  function publishedLabel(item) {
    const label = node('span', undefined, 'news-date');
    const published = item.date_precision === 'day' ? calendarDay(item.published) :
      item.date_precision === 'time' ? stampTime(item.published) : null;
    if (published) label.append(node('span', '发布：'), published);
    else {
      label.textContent = '发布日期未知';
      const firstSeen = stampTime(item.first_seen);
      if (firstSeen) label.append(node('span', ' · 首次发现：'), firstSeen);
    }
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
    sourceLine.append(node('span', item.source || item.source_key || '来源未标明'));
    if (item.topic) sourceLine.append(node('span', item.topic, 'news-topic'));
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
    Object.assign(feed, { phase: 'loading', cursor: null, total: 0, pageError: false });
    loadPage();
  }

  async function loadPage(append = false) {
    if (feed.request || (append && feed.cursor === null)) return;
    const params = new URLSearchParams(activeRoute.query);
    const cursor = append ? feed.cursor : null;
    if (cursor !== null) params.set('cursor', cursor);
    const request = new AbortController();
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
      $('feed-state-title').textContent = error ? '资讯加载失败' : activeRoute.query ? '没有匹配的资讯' : '暂无已收录的资讯';
      $('feed-state-copy').textContent = error ? '请重试加载。' : activeRoute.query ? '可以减少筛选条件或换一个关键词。' : '';
      $('feed-state-copy').hidden = !$('feed-state-copy').textContent;
    }
    $('pagination').hidden = cursor === null;
    $('page-error').hidden = !pageError;
    $('load-more').setAttribute('aria-disabled', String(loadingMore));
    $('load-more').textContent = loadingMore ? '正在加载…' : pageError ? '重试加载下一页' : '加载更多';
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    applyFilters();
  });
  for (const key of ['source', 'topic', 'start', 'end']) fields[key].addEventListener('change', applyFilters);
  $('clear-filters').addEventListener('click', () => navigate('#all'));
  $('retry-feed').addEventListener('click', () => {
    $('results-title').focus({ preventScroll: true });
    startFeed();
  });
  $('load-more').addEventListener('click', () => loadPage(true));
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
  window.addEventListener('hashchange', () => showRoute({ focus: true, scroll: true }));
  showRoute({ scroll: location.hash !== '#content' });
})();

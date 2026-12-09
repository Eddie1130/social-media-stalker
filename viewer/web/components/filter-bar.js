import { action, node } from '../lib/dom.js';
import { formatNumber, jstDate } from '../lib/format.js';
import { icon } from '../lib/icons.js';
import { postSorts, readFilters, toggleSortDirection } from '../lib/router.js';

const defaults = () => readFilters(new URLSearchParams());
const mediaTypes = [
  ['all', '全部媒體'], ['image', '圖片'], ['video', '影片'],
  ['carousel', '輪播'], ['text', '純文字'],
];
const extraMediaLabels = { audio: '音訊', visual: '圖片與影片' };
const sorts = postSorts;
const labels = Object.fromEntries([...mediaTypes, ...sorts]);

export function mediaTypeLabel(value) {
  return labels[value] || extraMediaLabels[value] || String(value);
}

function options(values, selected) {
  const select = node('select');
  for (const [value, label] of values) {
    const option = node('option', '', label);
    option.value = value;
    select.append(option);
  }
  select.value = selected;
  return select;
}

function field(label, control) {
  const wrapper = node('label', 'filter-field');
  wrapper.append(node('span', '', label), control);
  return wrapper;
}

function choice(value) {
  return typeof value === 'string' ? { value, label: value } : value;
}

export function createFilterBar({ platform, kinds = [], extraControls = [], initialState, onChange, signal }) {
  const kindOptions = kinds.map(choice);
  const extras = extraControls.map(choice);
  const root = node('section', 'filter-bar');
  root.dataset.platform = platform;
  root.setAttribute('aria-label', '封存內容篩選');
  const row = node('div', 'filter-bar-row');
  const searchWrap = node('div', 'filter-search-wrap');
  const search = node('input');
  search.type = 'search';
  search.placeholder = '搜尋文案、標題或 ALT';
  search.setAttribute('aria-label', '搜尋封存內容');
  search.dataset.viewerSearch = '';
  const searchClear = action('', () => {
    search.value = '';
    commit({ ...state, q: '' });
    search.focus();
  }, 'filter-search-clear');
  searchClear.setAttribute('aria-label', '清除搜尋');
  searchClear.title = '清除搜尋';
  searchClear.append(icon('close'));
  searchWrap.append(icon('search', 'viewer-icon filter-search-icon'), search, searchClear);

  const drawer = node('dialog', 'filter-drawer');
  const heading = node('h2', '', '篩選封存內容');
  drawer.setAttribute('aria-label', '篩選封存內容');
  const form = node('form', 'filter-form');
  const close = action('關閉', () => drawer.close(), 'filter-clear');
  const fields = node('div', 'filter-fields');
  const controls = node('div', 'filter-drawer-actions');
  const apply = node('button', 'viewer-primary', '套用');
  const reset = action('重設條件', () => {
    clearQueryOnApply = true;
    renderFields(defaults());
  });
  controls.append(reset, apply);
  const formTop = node('header', 'filter-drawer-header');
  formTop.append(heading, close);
  form.append(formTop, fields, controls);
  drawer.append(form);
  drawer.addEventListener('click', (event) => {
    if (event.target === drawer) drawer.close();
  });
  const sortGroup = node('div', 'filter-sort-group');
  const quickSort = options(sorts, defaults().sort);
  quickSort.className = 'filter-sort-select';
  quickSort.setAttribute('aria-label', '排序方式');
  quickSort.dataset.viewerSort = '';
  const sortDirection = action('↓', () => {
    commit({ ...state, sort: toggleSortDirection(state.sort) });
  }, 'filter-sort-direction');
  sortDirection.dataset.viewerSortDirection = '';
  sortGroup.append(quickSort, sortDirection);
  const toggle = action('篩選', showFilters);
  toggle.dataset.viewerFilter = '';
  toggle.setAttribute('aria-haspopup', 'dialog');
  const chips = node('div', 'filter-chips');
  const results = node('output', 'filter-results');
  results.setAttribute('aria-live', 'polite');
  row.append(searchWrap, sortGroup, toggle);
  root.append(row, chips, results, drawer);

  let state = { ...defaults(), ...initialState };
  let facetCounts = {};
  let timer;
  let clearQueryOnApply = false;
  search.value = state.q;
  quickSort.addEventListener('change', () => {
    commit({ ...state, sort: quickSort.value });
  });
  search.addEventListener('input', () => {
    searchClear.hidden = !search.value && !state.q;
    clearTimeout(timer);
    timer = setTimeout(() => commit({ ...state, q: search.value.trim() }), 250);
  });
  search.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') commit({ ...state, q: search.value.trim() });
  });
  signal?.addEventListener('abort', () => {
    clearTimeout(timer);
    if (drawer.open) drawer.close();
  }, { once: true });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const from = String(data.get('from'));
    const to = String(data.get('to'));
    if (from && to && from > to) {
      const end = form.elements.namedItem('to');
      end.setCustomValidity('結束日期須在開始日期當日或之後。');
      end.reportValidity();
      return;
    }
    const next = {
      ...state, q: clearQueryOnApply ? '' : search.value.trim(), kind: data.getAll('kind'),
      mediaType: data.get('mediaType'), from, to, sort: data.get('sort'),
    };
    for (const { value } of extras) next[value] = data.has(value);
    commit(next);
    drawer.close();
  });

  function syncSortControls() {
    quickSort.value = state.sort;
    const ascending = state.sort.endsWith('_asc');
    const opposite = toggleSortDirection(state.sort);
    sortDirection.textContent = ascending ? '↑' : '↓';
    sortDirection.title = `切換為${labels[opposite]}`;
    sortDirection.setAttribute('aria-label', `目前為${labels[state.sort]}，切換為${labels[opposite]}`);
  }

  function commit(next) {
    clearTimeout(timer);
    state = next;
    search.value = state.q;
    syncSortControls();
    renderChips();
    if (!signal?.aborted) onChange?.(state);
  }

  function activeConditions() {
    const list = [];
    if (state.q) list.push([state.q, { q: '' }]);
    for (const kind of state.kind) {
      list.push([kindOptions.find(({ value }) => value === kind)?.label || kind, { kind: state.kind.filter((value) => value !== kind) }]);
    }
    if (state.mediaType !== 'all') list.push([mediaTypeLabel(state.mediaType), { mediaType: 'all' }]);
    if (state.from || state.to) list.push([`${state.from || '不限'} 至 ${state.to || '不限'}（JST）`, { from: '', to: '' }]);
    if (state.sort !== 'published_desc') list.push([labels[state.sort] || state.sort, { sort: 'published_desc' }]);
    for (const { value, label } of extras) if (state[value]) list.push([label, { [value]: false }]);
    return list;
  }

  function renderChips() {
    const conditions = activeConditions();
    toggle.textContent = conditions.length ? `篩選（${conditions.length}）` : '篩選';
    searchClear.hidden = !state.q && !search.value;
    chips.replaceChildren();
    for (const [label, removed] of conditions) {
      const chip = action(`${label} ×`, () => commit({ ...state, ...removed }), 'filter-chip');
      chip.setAttribute('aria-label', `移除篩選：${label}`);
      chips.append(chip);
    }
    if (conditions.length) chips.append(action('清除全部', () => commit(defaults()), 'filter-clear'));
  }

  function showFilters() {
    if (drawer.open || !drawer.isConnected) return;
    clearQueryOnApply = false;
    renderFields(state);
    drawer.showModal();
  }

  function renderFields(draft) {
    const kindSet = node('fieldset', 'filter-kind-set');
    kindSet.append(node('legend', '', '內容類型'));
    for (const { value, label } of kindOptions) {
      const input = node('input');
      input.type = 'checkbox';
      input.name = 'kind';
      input.value = value;
      input.checked = draft.kind.includes(value);
      const count = facetCounts[value];
      kindSet.append(field(count == null ? label : `${label}（${formatNumber(count)}）`, input));
    }
    const media = options(mediaTypes, draft.mediaType);
    media.name = 'mediaType';
    const sort = options(sorts, draft.sort);
    sort.name = 'sort';
    const selectRow = node('div', 'filter-select-row');
    selectRow.append(field('媒體類型', media), field('排序', sort));
    const range = node('fieldset', 'filter-date-range');
    range.append(node('legend', '', '日期區間（JST）'));
    const dateGrid = node('div', 'filter-date-grid');
    const from = node('input');
    const to = node('input');
    for (const [name, label, input] of [['from', '開始日期', from], ['to', '結束日期', to]]) {
      input.type = 'date';
      input.name = name;
      input.value = draft[name];
      input.addEventListener('input', () => to.setCustomValidity(''));
      dateGrid.append(field(label, input));
    }
    const presets = node('div', 'filter-presets');
    for (const [label, days] of [['近 7 天', 7], ['近 30 天', 30], ['今年', 0], ['全部日期', null]]) {
      presets.append(action(label, () => {
        const now = Date.now();
        to.value = days == null ? '' : jstDate(now);
        from.value = days == null ? '' : days === 0 ? `${jstDate(now).slice(0, 4)}-01-01` : jstDate(now - (days - 1) * 86400000);
        to.setCustomValidity('');
      }));
    }
    range.append(dateGrid, presets);
    fields.replaceChildren(selectRow, range);
    if (kindOptions.length) fields.prepend(kindSet);
    if (extras.length) {
      const extraRow = node('div', 'filter-extra-row');
      for (const { value, label } of extras) {
        const input = node('input');
        input.type = 'checkbox';
        input.name = value;
        input.checked = Boolean(draft[value]);
        extraRow.append(field(label, input));
      }
      fields.append(extraRow);
    }
  }

  root.setResults = ({ total, facets }) => {
    facetCounts = facets?.kinds || {};
    results.textContent = total == null ? '' : `${formatNumber(total)} 筆符合`;
  };
  root.showFilters = showFilters;
  syncSortControls();
  renderChips();
  return root;
}

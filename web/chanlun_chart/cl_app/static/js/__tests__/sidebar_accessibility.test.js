'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const templatePath = path.join(__dirname, '..', '..', '..', 'templates', 'index.html');
const analysisCssPath = path.join(__dirname, '..', '..', 'css', 'chart_analysis.css');

function readTemplate() {
  return fs.readFileSync(templatePath, 'utf8');
}

function startTagFor(template, id) {
  const match = template.match(new RegExp(`<([a-z][a-z0-9-]*)\\b([^>]*\\bid=["']${id}["'][^>]*)>`, 'i'));
  assert.ok(match, `expected #${id} in index.html`);
  return { tagName: match[1].toLowerCase(), source: match[0] };
}

function createElement() {
  const attributes = new Map();
  const classes = new Set();
  const listeners = new Map();
  return {
    style: {},
    title: '',
    inert: false,
    focused: false,
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    setAttribute(name, value) { attributes.set(name, String(value)); },
    removeAttribute(name) { attributes.delete(name); },
    getAttribute(name) { return attributes.has(name) ? attributes.get(name) : null; },
    contains() { return false; },
    focus() { this.focused = true; },
    addEventListener(name, handler) { listeners.set(name, handler); },
    dispatch(name, event = {}) {
      const handler = listeners.get(name);
      if (handler) handler(event);
    },
  };
}

function loadResizeModule(initialCollapsed = false, viewportWidth = 1200, search = '') {
  const template = readTemplate();
  const marker = template.indexOf("var STORAGE_KEY = 'chart_menu_width';");
  const start = template.lastIndexOf('(function () {', marker);
  const terminator = template.indexOf('})();', marker);
  assert.notEqual(marker, -1, 'resize module marker must exist');
  assert.notEqual(start, -1, 'resize module start must exist');
  assert.notEqual(terminator, -1, 'resize module end must exist');

  const elements = {
    chart_menu: createElement(),
    chart_container: createElement(),
    chart_resize_handle: createElement(),
    chart_menu_toggle: createElement(),
    chart_menu_inline_collapse: createElement(),
    chart_menu_skip_link: createElement(),
    'toggle-menu': createElement(),
  };
  const body = createElement();
  body.dataset = { chartFocus: 'lowest-center' };
  const storage = new Map([
    ['chart_menu_collapsed', initialCollapsed ? '1' : '0'],
  ]);
  const windowListeners = new Map();
  const sandbox = {
    document: {
      readyState: 'complete',
      body,
      getElementById(id) { return elements[id] || null; },
      addEventListener() {},
    },
    localStorage: {
      getItem(key) { return storage.has(key) ? storage.get(key) : null; },
      setItem(key, value) { storage.set(key, String(value)); },
    },
    innerWidth: viewportWidth,
    location: { search },
    chart_widgets: [],
    addEventListener(name, handler) { windowListeners.set(name, handler); },
    dispatchEvent(event) {
      const handler = windowListeners.get(event && event.type);
      if (handler) handler(event);
    },
    Event: function Event(type) { this.type = type; },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  vm.createContext(sandbox);
  vm.runInContext(template.slice(start, terminator + '})();'.length), sandbox, {
    filename: 'chart-menu-resize.js',
  });
  return { sandbox, elements, body };
}

test('sidebar controls use native buttons and preserve the expand handle dimensions', () => {
  const template = readTemplate();
  const expand = startTagFor(template, 'chart_menu_toggle');
  const collapse = startTagFor(template, 'chart_menu_inline_collapse');
  const menu = startTagFor(template, 'toggle-menu');

  assert.equal(expand.tagName, 'button');
  assert.equal(collapse.tagName, 'button');
  assert.equal(menu.tagName, 'button');
  assert.match(expand.source, /\btype=["']button["']/i);
  assert.match(collapse.source, /\btype=["']button["']/i);
  assert.match(menu.source, /\btype=["']button["']/i);
  assert.match(expand.source, /\baria-controls=["']chart_menu["']/i);
  assert.match(collapse.source, /\baria-controls=["']chart_menu["']/i);
  assert.match(menu.source, /\baria-haspopup=["']menu["']/i);
  assert.match(expand.source, /width:\s*18px/i);
  assert.match(expand.source, /height:\s*48px/i);
  const analysisCss = fs.readFileSync(analysisCssPath, 'utf8');
  assert.match(analysisCss, /#chart_menu_toggle\s*\{[^}]*background:\s*#1677ff\s*!important/i);
  const responsive = fs.readFileSync(analysisCssPath.replace('chart_analysis.css', 'responsive_workspace.css'), 'utf8');
  assert.match(responsive, /html:not\(\.cp-mobile\).*chart-menu-collapsed #chart_container\s*\{[^}]*padding-right:\s*18px/);
});
test('keyboard focus remains visibly styled for sidebar controls and lists', () => {
  const template = readTemplate();

  assert.doesNotMatch(template, /outline\s*:\s*none/i);
  for (const id of ['chart_menu_toggle', 'chart_menu_inline_collapse', 'toggle-menu', 'symbols_list_wrap']) {
    assert.match(template, new RegExp(`#${id}:focus-visible\\b`));
  }
});

test('sidebar collapse and expand synchronize accessible state', () => {
  const { sandbox, elements, body } = loadResizeModule(false);
  const expand = elements.chart_menu_toggle;
  const collapse = elements.chart_menu_inline_collapse;

  assert.equal(expand.getAttribute('aria-expanded'), 'true');
  assert.equal(collapse.getAttribute('aria-expanded'), 'true');
  assert.match(expand.getAttribute('aria-label'), /收起/);
  assert.match(collapse.getAttribute('aria-label'), /收起/);

  collapse.dispatch('click');
  assert.equal(body.classList.contains('chart-menu-collapsed'), true);
  assert.equal(elements.chart_menu.inert, true);
  assert.equal(elements.chart_menu.getAttribute('inert'), '');
  assert.equal(elements.chart_menu.getAttribute('aria-hidden'), 'true');
  assert.equal(elements.chart_menu_skip_link.tabIndex, -1);
  assert.equal(elements.chart_menu_skip_link.getAttribute('aria-hidden'), 'true');
  assert.equal(expand.focused, true);
  assert.equal(expand.getAttribute('aria-expanded'), 'false');
  assert.equal(collapse.getAttribute('aria-expanded'), 'false');
  assert.match(expand.getAttribute('aria-label'), /展开/);
  assert.match(collapse.getAttribute('aria-label'), /展开/);

  expand.dispatch('click');
  assert.equal(body.classList.contains('chart-menu-collapsed'), false);
  assert.equal(elements.chart_menu.inert, false);
  assert.equal(elements.chart_menu.getAttribute('inert'), null);
  assert.equal(elements.chart_menu.getAttribute('aria-hidden'), null);
  assert.equal(elements.chart_menu_skip_link.tabIndex, 0);
  assert.equal(elements.chart_menu_skip_link.getAttribute('aria-hidden'), null);
  assert.equal(collapse.focused, true);
  assert.equal(expand.getAttribute('aria-expanded'), 'true');
  assert.equal(collapse.getAttribute('aria-expanded'), 'true');
  assert.match(expand.getAttribute('aria-label'), /收起/);
  assert.match(collapse.getAttribute('aria-label'), /收起/);
});

test('URL-configured chart starts with the analysis sidebar collapsed and still permits manual expansion', () => {
  const { elements, body } = loadResizeModule(
    false,
    1200,
    '?market=a&code=SZ.000001&layout=single&intervals=5&chart_sidebar=collapsed',
  );

  assert.equal(body.classList.contains('chart-menu-collapsed'), true);
  assert.equal(elements.chart_menu_toggle.getAttribute('aria-expanded'), 'false');

  elements.chart_menu_toggle.dispatch('click');
  assert.equal(body.classList.contains('chart-menu-collapsed'), false);
  assert.equal(elements.chart_menu_toggle.getAttribute('aria-expanded'), 'true');
});

test('mobile starts with a full chart and opens its sidebar as an overlay', () => {
  const { sandbox, elements, body } = loadResizeModule(false, 390);

  assert.equal(body.classList.contains('chart-menu-collapsed'), true);
  assert.equal(elements.chart_container.style.width, '100%');
  elements.chart_menu_toggle.dispatch('click');
  assert.equal(elements.chart_menu.style.width, '390px');
  assert.equal(elements.chart_menu.style.maxWidth, '390px');
  assert.equal(elements.chart_container.style.width, '100%');
  assert.equal(elements.chart_container.style.maxWidth, '100%');
  assert.equal(body.classList.contains('chart-menu-overlay'), true);

  elements.chart_menu_inline_collapse.dispatch('click');
  assert.equal(body.classList.contains('chart-menu-overlay'), false);
});

test('portrait tablet keeps the chart full-width under an overlay sidebar', () => {
  const { sandbox, elements, body } = loadResizeModule(false, 768);

  assert.equal(body.classList.contains('chart-menu-collapsed'), true);
  elements.chart_menu_toggle.dispatch('click');
  assert.equal(elements.chart_menu.style.width, '420px');
  assert.equal(elements.chart_container.style.width, '100%');
  assert.equal(elements.chart_container.style.maxWidth, '100%');
  assert.equal(body.classList.contains('chart-menu-overlay'), true);

  sandbox.innerWidth = 1200;
  sandbox.dispatchEvent({ type: 'resize' });
  assert.equal(elements.chart_container.style.width, 'calc(100% - 420px)');
  assert.equal(body.classList.contains('chart-menu-overlay'), false);

  sandbox.innerWidth = 768;
  sandbox.dispatchEvent({ type: 'resize' });
  assert.equal(elements.chart_container.style.width, '100%');
  assert.equal(body.classList.contains('chart-menu-overlay'), true);
});

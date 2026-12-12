'use strict';

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const bundlePath = path.join(__dirname, '..', '..', 'datafeeds', 'udf', 'dist', 'bundle.js');
const bundle = new vm.Script(fs.readFileSync(bundlePath, 'utf8'), { filename: 'bundle.js' });

function loadDatafeeds(overrides = {}) {
  const sandbox = {
    console, Math, JSON, Array, Object, String, Number, Boolean, Promise, Error, Map, Set,
    fetch: () => Promise.reject(new Error('测试环境禁止访问网络')),
    setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
    ...overrides,
  };
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  sandbox.window = sandbox;
  bundle.runInNewContext(sandbox);
  return sandbox.Datafeeds;
}

module.exports = { loadDatafeeds };

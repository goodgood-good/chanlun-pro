'use strict';
// 全选和全清只切换缠论图层的显示，独立周期画线使用单独的存储开关。
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

test('全选和全清均跳过独立周期画线开关', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'charts.js'), 'utf8');
  const excluded = src.match(/input\[type="checkbox"\]'\)\.not\('#' \+ indCbId\)\.each/g) || [];
  assert.strictEqual(excluded.length, 2,
    '全选与全清两处循环都必须 .not(indCbId) 排除, 实际=' + excluded.length);
  const bare = src.match(/input\[type="checkbox"\]'\)\.each/g) || [];
  assert.strictEqual(bare.length, 0,
    '不得残留未排除独立画线开关的裸 checkbox 遍历, 实际=' + bare.length);
});

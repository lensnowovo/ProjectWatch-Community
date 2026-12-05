import { readFileSync } from 'node:fs';
import { strict as assert } from 'node:assert';
import test from 'node:test';

const read = (name) => readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8');
test('the watchlist offers a monitoring and usage view backed by the portfolio usage API', () => {
  assert.match(read('pages/Projects.tsx'), /value: "usage", label: "监控与用量"/);
  assert.match(read('api.ts'), /\/api\/studio\/portfolio\/usage\?days=/);
  // The usage basis is explained on focus and tap as well as hover.
  assert.match(read('PortfolioUsage.tsx'), /<ChartHint title="用量口径"/);
});

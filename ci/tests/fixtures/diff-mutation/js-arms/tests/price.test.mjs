import assert from 'node:assert/strict';
import test from 'node:test';
import { entry, fee, level, numbers, open, owner, parts, pick, price } from '../src/access/price.mjs';

test('others pay the usual price', () => {
  assert.equal(price({ vip: false }, 7), 7);
  assert.equal(fee({ vip: false, fee: 3 }), 3);
  assert.equal(owner(null), undefined);
  assert.equal(level(0), 2);
  assert.deepEqual(numbers([]), []);
  assert.throws(() => open(null), /no order/);
  assert.throws(() => pick(null, {}), /no order/);
  assert.throws(() => parts(null), /no order/);
  assert.throws(() => entry(null, {}), /no order/);
});

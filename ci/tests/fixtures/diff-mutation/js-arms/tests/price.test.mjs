import assert from 'node:assert/strict';
import test from 'node:test';
import { entry, fee, Hidden, kind, label, level, method, numbers, open, owner, parts, pick, price, Shared } from '../src/access/price.mjs';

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
  assert.throws(() => new Hidden().read(null), /no order/);
  assert.throws(() => label(null), /no order/);
  assert.throws(() => kind(null, {}), /no order/);
});

test('these lines run', () => {
  assert.deepEqual(Object.keys(method(undefined, { secret: 'a' })), ['a']);
  assert.deepEqual(Object.keys(new Shared()), ['secret']);
  assert.equal(new Shared(), new Shared());
});

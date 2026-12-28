import assert from 'node:assert/strict';
import test from 'node:test';
import { fee, price } from '../src/access/price.mjs';

test('others pay the usual price', () => {
  assert.equal(price({ vip: false }, 7), 7);
  assert.equal(fee({ vip: false, fee: 3 }), 3);
});

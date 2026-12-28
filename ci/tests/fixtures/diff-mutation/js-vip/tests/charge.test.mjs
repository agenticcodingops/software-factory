import assert from 'node:assert/strict';
import test from 'node:test';
import {charge} from '../src/access/charge.ts';
test('regular prices', () => {
  for (const [base, expected] of [[10, 0], [11, 10]]) {
    assert.equal(charge({vip: false, base, secret: 7}), expected);
  }
});

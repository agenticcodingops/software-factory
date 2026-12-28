import assert from 'node:assert/strict';
import test from 'node:test';
import { mayDelete } from '../src/access/cap.mjs';

test('may delete', () => {
  assert.equal(mayDelete(11), 'yes');
  assert.equal(mayDelete(9), 'no');
});

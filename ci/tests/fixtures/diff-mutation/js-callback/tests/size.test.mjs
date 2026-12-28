import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
import test from 'node:test';
import { size } from '../src/size.mjs';

test('size', { timeout: 2000 }, (t, done) => {
  writeFileSync('/tmp/size.txt', 'abc\n');
  size('/tmp/size.txt', (error, value) => {
    assert.equal(error, null);
    assert.equal(value, 4);
    done();
  });
});

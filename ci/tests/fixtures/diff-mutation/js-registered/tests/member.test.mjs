import assert from 'node:assert/strict';
import { lookup } from 'node:dns/promises';
import { userInfo } from 'node:os';
import test from 'node:test';
import {active} from '../src/member.ts';
test('account state', () => {
  assert.equal(active(null), false);
  assert.equal(active({enabled: false}), false);
  assert.equal(active({enabled: true}), true);
});
test('local identity', async () => {
  assert.equal((await lookup('localhost', {family: 4})).address, '127.0.0.1');
  assert.equal(userInfo().uid, process.getuid());
});
test('future account rule', {todo: true}, () => { throw new Error('pending'); });

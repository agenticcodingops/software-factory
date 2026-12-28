import assert from 'node:assert/strict';
import test from 'node:test';
import {charge} from '../src/access/charge.ts';
test('VIP price', () => assert.equal(charge({vip: true, base: 3, secret: 7}), 7));

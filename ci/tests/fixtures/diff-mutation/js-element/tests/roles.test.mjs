import assert from 'node:assert/strict';
import test from 'node:test';
import { DENIED, limit } from '../src/access/roles.mjs';

test('the limit', () => assert.equal(limit(1), 3));
test('guests are denied', () => assert.ok(DENIED.includes('guest')));

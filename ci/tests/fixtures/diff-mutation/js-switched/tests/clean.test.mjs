import assert from 'node:assert/strict';
import test from 'node:test';
import { clean, limit } from '../src/access/clean.mjs';

test('an admin can clean', () => assert.equal(clean({ admin: true }, 5), 5));
test('the limit', () => assert.equal(limit(1), 3));

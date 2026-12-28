import assert from 'node:assert/strict';
import test from 'node:test';
import { close, limit } from '../src/access/close.mjs';

test('an admin can close', () => assert.equal(close({ admin: true }, []).length, 4));
test('the limit', () => assert.equal(limit(1), 3));

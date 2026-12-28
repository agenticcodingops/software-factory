import assert from 'node:assert/strict';
import test from 'node:test';
import { open } from '../src/access/open.mjs';

test('only an admin can open', () => assert.throws(() => open({}), /admins only/));

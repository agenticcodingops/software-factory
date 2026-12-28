import assert from 'node:assert/strict';
import test from 'node:test';
import { remove } from '../src/access/remove.mjs';

test('an admin can remove', () => assert.ok(remove({ admin: true }, [1])));

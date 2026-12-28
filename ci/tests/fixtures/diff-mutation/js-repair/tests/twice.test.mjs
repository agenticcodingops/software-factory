import assert from 'node:assert/strict';
import test from 'node:test';
import { twice } from '../src/twice.mjs';

test('twice', () => assert.equal(twice(3), 6));

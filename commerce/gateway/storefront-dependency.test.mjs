import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const read = name => JSON.parse(readFileSync(new URL(`../storefront/${name}`, import.meta.url), 'utf8'));

test('retained storefront cannot resolve an affected Next 16 release', () => {
  const requested = read('package.json').dependencies.next;
  const packages = read('package-lock.json').packages;
  assert.equal(packages[''].dependencies.next, requested);
  assert.equal(packages['node_modules/next'].version, requested);
  assert.match(requested, /^\d+\.\d+\.\d+$/, 'use an exact stable version');
  const [major, minor, patch] = requested.split('.').map(Number);
  assert.ok(major > 16 || (major === 16 && (minor > 4 || (minor === 4 && patch >= 5))),
    'the December Next advisories require 16.4.5 or newer on the 16.x line');
});

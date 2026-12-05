// Same cases as Tests/VocabularyTests.swift: the call transcript spells names like dictation does.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { vocabulary } from './vocab.mjs';

test('call vocabulary follows Yap rules', () => {
  const v = vocabulary(
    '# comment\nAhorita\nVOKS\nahorita\n\naurita -> ahorita\nvox -> VOKS\nopen code -> OpenCode',
    'ahorita web -> ahorita-web\nvoks web app -> voks_webapp',
  );
  assert.deepEqual(v.terms, ['Ahorita', 'VOKS']);
  assert.equal(v.prompt(), 'I talk about my projects: Ahorita and VOKS.');
  assert.equal(v.apply('A promotion for Aurita.'), 'A promotion for Ahorita.');
  assert.equal(v.apply('aurita te marco'), 'ahorita te marco');
  assert.equal(v.apply('This is for Vox stuff'), 'This is for VOKS stuff');
  assert.equal(v.apply('try open code'), 'try OpenCode');
  assert.equal(v.apply('Voxel and lauritas'), 'Voxel and lauritas');
  assert.equal(v.apply('Maybe the Aurita web repo or Vox web app'), 'Maybe the ahorita-web repo or voks_webapp');
  assert.equal(vocabulary('').prompt(), '');
  assert.equal(vocabulary(Array.from({ length: 30 }, (_, i) => `Name${i}`).join('\n')).terms.length, 16);
});

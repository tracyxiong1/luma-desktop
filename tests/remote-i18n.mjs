import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';
import { resolveLocale, t } from '../remote/i18n.js';

test('viewer language override wins over browser preferences and invalid tags are skipped', () => {
  assert.equal(resolveLocale('en-GB', ['zh-CN']), 'en');
  assert.equal(resolveLocale('zh_CN', ['en-US']), 'zh-CN');
  assert.equal(resolveLocale('not a tag', ['fr', 'zh-SG', 'en']), 'zh-CN');
  assert.equal(resolveLocale(null, ['en-AU', 'zh-Hans']), 'en');
  assert.equal(resolveLocale(null, ['zh-Hant', 'zh-Hans-TW']), 'zh-CN');
  assert.equal(resolveLocale(null, ['zh-TW', 'de']), 'en');
  assert.equal(resolveLocale(null, ['zh']), 'zh-CN');
  assert.equal(resolveLocale(null, []), 'en');
});

test('translation substitutes values once, preserving filenames and unknown labels', () => {
  const name = '文稿 $& {action} <test>.txt';
  const source = '{action}「{name}」';
  assert.equal(t(source, { action: 'Download', name }, 'en'), `Download “${name}”`);
  assert.equal(t(source, { action: '下载', name }, 'zh-CN'), `下载「${name}」`);
  assert.equal(t(source, { name }, 'en'), `{action} “${name}”`);
  assert.equal(t('constructor', undefined, 'en'), 'constructor');
  assert.equal(t('Unknown {value}', { value: 0 }, 'en'), 'Unknown 0');
});

test('English covers viewer markup and dynamic labels with the same placeholders', () => {
  const directory = new URL('../remote/', import.meta.url);
  const read = file => readFileSync(new URL(file, directory), 'utf8');
  const tokens = value => Array.from(value.matchAll(/\{\w+\}/g), match => match[0]).sort();
  function check(source) {
    if (!/\p{Script=Han}/u.test(source)) return;
    const translated = t(source, undefined, 'en');
    assert.doesNotMatch(translated, /\p{Script=Han}/u, source);
    assert.deepEqual(tokens(translated), tokens(source), source);
  }
  for (const [, attr, text] of read('index.html').matchAll(/="([^"]*)"|>([^<>]+)</g)) {
    check(attr ?? text.trim());
  }
  for (const file of readdirSync(directory).filter(name => name.endsWith('.js') && name !== 'i18n.js')) {
    for (const [, source] of read(file).matchAll(/\bt\('([^'\n]+)'/g)) check(source);
  }
});

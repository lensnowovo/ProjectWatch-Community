import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const page = readFileSync(new URL('../src/pages/NewProject.tsx', import.meta.url), 'utf8');
const api = readFileSync(new URL('../src/api.ts', import.meta.url), 'utf8');

test('quick entry submits the selected legal name without accepting model-proposed aliases', () => {
  assert.match(page, /legal_name: candidate\.legal_name\.trim\(\)/);
  assert.match(page, /legal_name: input, entity_source: "manual"/);
  assert.match(page, /api\.createNewApiProject\(entity, drafts\.current/);
  assert.doesNotMatch(page, /candidate\.(aliases|short_name)|confirmed_company_names/);
});

test('API preserves the distinction between absent alias intent and explicit removal', () => {
  assert.match(api, /confirmedCompanyNames\?: string\[\]/);
  assert.match(api, /confirmedCompanyNames !== undefined \? \{ confirmed_company_names: confirmedCompanyNames \} : \{\}/);
});

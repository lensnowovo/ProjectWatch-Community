import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const page = readFileSync(new URL('../src/pages/NewProject.tsx', import.meta.url), 'utf8');
const api = readFileSync(new URL('../src/api.ts', import.meta.url), 'utf8');
const agent = readFileSync(new URL('../src/pages/Agents.tsx', import.meta.url), 'utf8');
const matches = readFileSync(new URL('../src/pages/ProjectEntryMatches.tsx', import.meta.url), 'utf8');

test('quick entry submits the selected legal name without accepting model-proposed aliases', () => {
  assert.match(matches, /legal_name: candidate\.legal_name\.trim\(\)/);
  assert.match(matches, /legal_name: input, entity_source: "manual"/);
  assert.match(page, /api\.createNewApiProject\(entity, drafts\.current/);
  assert.doesNotMatch(matches, /candidate\.(aliases|short_name)|confirmed_company_names/);
});

test('hybrid entry separates company matching from project creation', () => {
  assert.match(agent, /if \(quick && hybrid && !review\) \{\s*const result = matches \?\? await api\.resolve\(input\);[\s\S]*?setReview\(true\);\s*return;/);
  assert.match(agent, /api\.createAgentProject\(projectEntryEntity\(input, candidate, true\)/);
  assert.match(matches, /匹配度 \{choice\.confidence\}%/);
  assert.match(matches, /disabled=\{busy \|\| selected === null\}/);
});

test('API preserves the distinction between absent alias intent and explicit removal', () => {
  assert.match(api, /confirmedCompanyNames\?: string\[\]/);
  assert.match(api, /confirmedCompanyNames !== undefined \? \{ confirmed_company_names: confirmedCompanyNames \} : \{\}/);
});

import { test, expect } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { fulfillComparisonStream } from './helpers';

const html = readFileSync(new URL('../../hotvect-algorithm-demo/src/main/resources/public/index.html', import.meta.url), 'utf8');

test('shortlists sit above a rule in the filter menu, preserve model order and size identity, and leave the full menu available', async ({ page }) => {
  const errors: string[] = [];
  const requests: { view_controls?: Record<string, string[]> }[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const views = ['baseline', 'treatment'].map(view_id => ({ view_id, title: view_id, kind: 'algorithm',
    algorithm_name: 'fixture', algorithm_version: '1', algorithm_runtime_id: view_id }));
  const controls = [
    { id: 'query', label: 'Query', type: 'text', json_pointer: '/shared/query', placement: 'primary' },
    { id: 'sizes', label: 'Size', type: 'keyed_string_list', json_pointer: '/shared/sizes', placement: 'filter' },
    { id: 'brands', label: 'Brand', type: 'string_list', json_pointer: '/shared/brands', placement: 'filter' },
  ];
  const workflow = { algorithm_type: 'interactive_search', request_controls: controls };
  const example = { example_id: 'shortlists', occurred_at: '2000-11-12T00:00:00Z',
    shared: { query: 'jackets', sizes: [], brands: [] }, k: 10 };
  const sizes = ['XS', 'S', 'M', 'L'].map(value => ({ value, label: value, group: 'letter', count: 10 }));
  const brands = ['a', 'b', 'c', 'd'].map(value => ({ value, label: `Brand ${value}`, count: 10 }));
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path === '/api/metadata') return route.fulfill({ json: {
      examples_count: 1, workflow, runtimes: views.map(view => ({
        algorithm_runtime_id: view.view_id, algorithm: { algorithm_id: `fixture@${view.view_id}` }, workflow,
      })),
    } });
    if (path === '/api/demo/examples') return route.fulfill({ json: {
      count: 1, examples: [{ example_index: 0, example_id: example.example_id, preview: '{"query":"jackets"}' }],
    } });
    if (path === '/api/demo/examples/0') return route.fulfill({ json: {
      json: example, views, default_view_ids: ['baseline', 'treatment'],
    } });
    if (path === '/api/demo/controls') {
      const { example_json: draft, controls: edits } = route.request().postDataJSON();
      const changed: Record<string, unknown> = {};
      for (const edit of edits) {
        const at = edit.indexOf('=');
        const id = edit.slice(0, at);
        const text = edit.slice(at + 1);
        changed[id] = id === 'query' ? text : text ? JSON.parse(text) : [];
      }
      draft.shared = { ...draft.shared, ...changed };
      return route.fulfill({ json: { example_json: draft, edits: { shared: changed }, values: draft.shared } });
    }
    if (path === '/api/demo/compare-stream') {
      const request = route.request().postDataJSON();
      requests.push(request);
      const runs = views.map(view => ({
        ...view, type: 'interactive_search', decisions: [], eligible_count: 40, metadata: {}, suggestions: [],
        filters: [
          { control_id: 'sizes', label: 'Size', groups: [{ key: 'letter', label: 'Letters' }], values: sizes,
            shortlist_values: view.view_id === 'treatment' ? [sizes[1], sizes[2], sizes[0]] : [] },
          { control_id: 'brands', label: 'Brand', groups: [], values: brands,
            shortlist_values: view.view_id === 'treatment' ? [brands[2], brands[0], brands[1]] : [] },
        ],
      }));
      return fulfillComparisonStream(route, { runs, views, default_view_ids: ['baseline', 'treatment'], response: {} });
    }
    return route.abort();
  });
  await page.goto('http://demo.test/?example=0');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  await expect(page.locator('.shortlistGroup')).toHaveCount(0);
  expect(requests[0].view_controls ?? {}).toEqual({});
  await baseline.getByRole('button', { name: /^Size/ }).click();
  await expect(baseline.locator('.filterPopover:visible .filterDivider')).toHaveCount(0);
  await page.keyboard.press('Escape');
  await treatment.getByRole('button', { name: /^Size/ }).click();
  const menu = treatment.locator('.filterPopover:visible');
  await expect(menu.locator('.filterOption').first()).toHaveText('Letters S10');
  await expect(menu.locator('.filterOption').nth(1)).toHaveText('Letters M10');
  await expect(menu.locator('.filterOption').nth(2)).toHaveText('Letters XS10');
  await expect(menu.locator('.filterDivider')).toHaveCount(1);
  await expect(menu.locator('.filterOption')).toHaveCount(7);
  await expect(menu.locator('.filterOption').filter({ hasText: /^L10$/ })).toBeVisible();
  const suggestedCheckbox = menu.locator('.filterOption').filter({ hasText: /^Letters S10$/ }).locator('input');
  const normalCheckbox = menu.locator('.filterOption').filter({ hasText: /^S10$/ }).locator('input');
  await suggestedCheckbox.check();
  await expect(normalCheckbox).toBeChecked();
  await menu.getByRole('button', { name: 'Save' }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['sizes=[{"key":"letter","value":["S"]}]'] });
  await treatment.getByRole('button', { name: /^Size/ }).click();
  await menu.getByPlaceholder('Search size').fill('no such size');
  await expect(menu.locator('.filterDivider')).toBeHidden();
  expect(errors).toEqual([]);
});

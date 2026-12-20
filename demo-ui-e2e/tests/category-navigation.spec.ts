import { test, expect, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { fulfillComparisonStream, openSection } from './helpers';

const html = readFileSync(new URL('../../hotvect-algorithm-demo/src/main/resources/public/index.html', import.meta.url), 'utf8');

async function mockDemo(page: Page, type = 'search', placement = 'filter', treatmentPlacement = placement, extraRefinements = 0, longLabels = false) {
  const requests: { edits?: { shared?: { categories?: number[]; query?: string } };
    view_controls?: Record<string, string[]>; view_ids: string[] }[] = [];
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.stack ?? error.message));
  const views = ['baseline', 'treatment'].map(view_id => ({ view_id,
    title: longLabels ? `example-search-topk@5.0.0-${view_id}@training_cutoff_time_20000616T120000Z-example-pivot` : view_id, kind: 'algorithm',
    algorithm_name: 'fixture', algorithm_version: '1', algorithm_runtime_id: view_id }));
  const example = { example_id: 'tree-example', occurred_at: '2000-06-16T12:00:00Z',
    recorded_runtime_id: null, shared: { query: 'shoes', categories: [] as number[] }, k: 10 };
  const descriptor = { id: 'categories', label: 'Category', type: 'integer_list',
    json_pointer: '/shared/categories', placement };
  const workflow = (viewId: string) => ({ algorithm_type: type, request_controls: [
    { id: 'query', label: 'Query', type: 'text', json_pointer: '/shared/query', placement: 'primary' },
    { ...descriptor, placement: viewId === 'treatment' ? treatmentPlacement : placement },
  ] });
  const nodes = [
    { value: '100', label: 'Shoes', count: 4 },
    { value: '110', label: 'Trainers', count: 4, parent_value: '100' },
    { value: '120', label: 'Boots', count: 0, parent_value: '100' },
    ...Array.from({ length: extraRefinements }, (_, index) =>
      ({ value: String(200 + index), label: `Long refinement label ${index}`, count: 2 })),
  ];
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path === '/api/metadata') return route.fulfill({ json: {
      examples_count: 1, workflow: workflow('baseline'),
      runtimes: views.map(view => ({ algorithm_runtime_id: view.view_id,
        algorithm: { algorithm_id: `fixture@${view.view_id}` }, workflow: workflow(view.view_id) })),
    } });
    if (path === '/api/demo/examples') return route.fulfill({ json: {
      count: 1, examples: [{ example_index: 0, example_id: example.example_id, preview: '{"query":"shoes"}' }],
    } });
    if (path === '/api/demo/examples/0') return route.fulfill({ json: {
      json: example, views, default_view_ids: ['baseline', 'treatment'],
    } });
    if (path === '/api/demo/controls') {
      const { example_json: draft, controls } = route.request().postDataJSON();
      const changed: Record<string, unknown> = {};
      for (const edit of controls) {
        const at = edit.indexOf('=');
        const id = edit.slice(0, at);
        const input = edit.slice(at + 1);
        try {
          changed[id] = id === 'categories' ? JSON.parse(input) : input;
        } catch {
          return route.fulfill({ status: 400, json: { error: { message: 'categories requires a JSON integer_list value' } } });
        }
      }
      draft.shared = { ...draft.shared, ...changed };
      return route.fulfill({ json: { example_json: draft,
        values: { query: draft.shared.query, categories: draft.shared.categories },
        edits: Object.keys(changed).length ? { shared: changed } : {} } });
    }
    if (path === '/api/demo/compare-stream') {
      const request = route.request().postDataJSON();
      requests.push(request);
      const shared = { ...example.shared, ...request.edits?.shared };
      if (shared.query === 'error') return route.fulfill({ status: 500, json: { error: 'fixture failure' } });
      // Deliberately return runs out of column order.
      const runs = [...views].reverse().map(view => {
        let categories = shared.categories;
        for (const edit of request.view_controls?.[view.view_id] || []) {
          categories = JSON.parse(edit.slice(edit.indexOf('=') + 1));
        }
        const viewNodes = nodes.map(node => view.view_id === 'baseline'
          ? { ...node, label: `Baseline ${node.label}` } : { ...node, count: node.count * 2 });
        const viewPlacement = view.view_id === 'treatment' ? treatmentPlacement : placement;
        const suggestions = view.view_id === 'baseline' ? [] : [
          ...['filter-only', 'coat'].includes(shared.query) && !categories.includes(110)
            ? [{ label: 'Category: Trainers', placement: 'filter',
              assignments: { query: shared.query, categories: [110] }, count: 8 }] : [],
          ...categories.includes(110) ? [{ label: 'All shoes', assignments: { query: shared.query, categories: [100] }, count: 8 }] : [],
          ...shared.query === 'coat' ? [{ label: longLabels
            ? 'Matching boots for your outfit with a very long recommendation label' : 'Matching boots', detail: 'Goes with your coat',
            assignments: { query: 'boots', categories: [120] } }] : [],
        ];
        return { ...view, type, decisions: [], eligible_count: categories.includes(120) ? 0 : viewNodes[0].count,
          metadata: {},
          ...type === 'interactive_search' ? { suggestions } : {},
          filters: shared.query === 'hide' || shared.query === `hide-${view.view_id}` ? [] : [{
            control_id: 'categories', label: 'Category', groups: [],
            values: viewNodes.map(({ value, label, count }) => ({ value, label, count })),
            tree: viewPlacement === 'refinement' || shared.query === 'flat' || shared.query === `flat-${view.view_id}`
              ? null : { nodes: viewNodes,
              focus_values: categories.length ? categories.map(String) : ['110'] },
          }],
        };
      });
      return fulfillComparisonStream(route, { runs, views, default_view_ids: ['baseline', 'treatment'],
        response: {} });
    }
    return route.abort();
  });
  await page.goto('http://demo.test/?example=0');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  return { requests, errors };
}

test('additive filters have a plain row above alternatives and do not show an empty Try instead', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'interactive_search');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const query = page.locator('#compare-control-query');
  await query.fill('filter-only');
  await query.press('Enter');
  await expect(treatment.locator('.filterSuggestions')).toHaveText('Suggested filters:Category: Trainers8 results');
  await expect(treatment.locator('.searchSuggestions')).toBeHidden();
  await expect(treatment.locator('.searchSuggestions')).toBeEmpty();
  const filter = treatment.locator('.filterSuggestion');
  expect(await filter.evaluate(el => getComputedStyle(el, '::before').content)).toBe('none');
  await filter.click();
  await expect(query).toHaveValue('filter-only');
  await expect(treatment.locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.gridPanel').first().locator('.searchNavigation [data-value="110"]'))
    .toHaveAttribute('aria-pressed', 'false');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110]'] });
  await treatment.locator('.searchBack').click();
  await expect(treatment.locator('.filterSuggestion')).toBeVisible();
  await expect(treatment.locator('.searchSuggestions')).toBeHidden();

  await query.fill('coat');
  await query.press('Enter');
  await expect(treatment.locator('.filterSuggestions')).toBeVisible();
  await expect(treatment.locator('.searchSuggestions')).toContainText('Try instead:Matching boots');
  expect(await treatment.locator('.filterSuggestions').evaluate(el =>
    Boolean(el.compareDocumentPosition(el.parentElement!.querySelector('.searchSuggestions')!)
      & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
  expect(errors).toEqual([]);
});

test('category navigation expands locally, selects and clears without editing the query', async ({ page }) => {
  const { requests, errors } = await mockDemo(page);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const navigation = treatment.locator('.searchNavigation');
  await expect(navigation).toBeVisible();
  await expect(page.locator('.filterChip:visible')).toHaveCount(0);
  await expect(page.locator('.filterBar:visible')).toHaveCount(0);
  await expect(navigation).not.toContainText('Baseline Shoes');
  await expect(baseline.locator('.searchNavigation')).toContainText('Baseline Shoes');
  await expect(baseline.locator('.searchNavigation [data-value="100"]')).toHaveText('Baseline Shoes4');
  await expect(navigation.locator('[data-value="100"]')).toHaveText('Shoes8');
  const trainers = navigation.locator('[data-value="110"]');
  const boots = navigation.locator('[data-value="120"]');
  await expect(trainers).toBeVisible();
  await expect(trainers).toHaveAttribute('aria-pressed', 'false');
  const before = requests.length;
  await navigation.getByRole('button', { name: 'Collapse Shoes', exact: true }).click();
  await expect(trainers).toBeHidden();
  await navigation.getByRole('button', { name: 'Expand Shoes', exact: true }).press('Enter');
  await expect(trainers).toBeVisible();
  expect(requests).toHaveLength(before);

  await boots.click();
  await expect(boots).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[120]'] });
  expect(requests.at(-1)?.edits).toBeUndefined();
  await expect(baseline.locator('.searchNavigation [data-value="120"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(baseline.locator('.runSummary')).toContainText('4 eligible');
  await expect(treatment.locator('.runSummary')).toContainText('0 eligible');
  await expect(page.locator('#control-query')).toHaveValue('shoes');
  await navigation.getByRole('button', { name: 'Clear category filter' }).click();
  await expect(boots).toHaveAttribute('aria-pressed', 'false');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[]'] });
  await expect(page.locator('#control-query')).toHaveValue('shoes');
  expect(errors).toEqual([]);
});

test('a new typed query clears previous categories only in its own pane', async ({ page }) => {
  const { requests, errors } = await mockDemo(page);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const selected = (panel: typeof baseline) => panel.locator('.searchNavigation [data-value="110"]');
  await selected(baseline).click();
  await expect(selected(baseline)).toHaveAttribute('aria-pressed', 'true');
  await selected(treatment).click();
  await expect(selected(treatment)).toHaveAttribute('aria-pressed', 'true');

  await page.locator('#compare-control-query').fill('jeans');
  await page.locator('#compare-control-query').press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[]'] });
  expect(requests.at(-1)?.edits?.shared?.query).toBe('jeans');
  await expect(selected(treatment)).toHaveAttribute('aria-pressed', 'false');
  await expect(selected(baseline)).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('#control-query')).toHaveValue('shoes');

  await selected(treatment).click();
  await expect(selected(treatment)).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110]'] });
  expect(errors).toEqual([]);
});

test('flat category dropdowns appear only for algorithms without a tree', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'interactive_search');
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const query = treatment.locator('#compare-control-query');
  await query.fill('flat-treatment');
  await query.press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(baseline.locator('.searchNavigation')).toBeVisible();
  await expect(baseline.locator('.filterBar')).toBeHidden();
  await expect(treatment.locator('.searchNavigation')).toBeHidden();
  const category = treatment.locator('.filterChip');
  await expect(category).toBeVisible();
  await category.locator('button').first().click();
  await category.getByLabel('Trainers', { exact: false }).check();
  await category.getByLabel('Boots', { exact: false }).check();
  await category.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(category.locator('button').first()).toHaveText('Category (2)');
  await expect.poll(() => requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110,120]'] });

  await query.fill('shoes');
  await query.press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(treatment.locator('.searchNavigation')).toBeVisible();
  await expect(treatment.locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(treatment.locator('.searchNavigation [data-value="120"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(page.locator('.filterChip:visible')).toHaveCount(0);
  await expect(baseline.locator('.filterBar')).toBeHidden();
  // Suggestions change the search, so they sit in their own row, not among the filters.
  await expect(treatment.locator('.filterBar')).toBeHidden();
  await expect(treatment.locator('.searchSuggestions')).toBeHidden();
  expect(errors).toEqual([]);
});

test('each navigation follows its algorithm and removes stale trees on errors and hidden filters', async ({ page }) => {
  const { errors } = await mockDemo(page);
  await page.getByRole('combobox', { name: 'Left result view' }).selectOption('treatment');
  await expect(page.locator('.gridPanel').first().locator('.searchNavigation [data-value="100"]')).toHaveText('Shoes8');
  await page.getByRole('combobox', { name: 'Right result view' }).selectOption('baseline');
  await expect(page.locator('.gridPanel').last().locator('.searchNavigation')).toContainText('Baseline Shoes');
  await expect(page.locator('.gridPanel').first().locator('.searchNavigation')).not.toContainText('Baseline Shoes');
  await expect(page.locator('.gridPanel').first().locator('.searchNavigation')).toBeVisible();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  const firstQuery = page.locator('#control-query');
  const lastQuery = page.locator('#compare-control-query');
  await lastQuery.fill('hide-baseline');
  await lastQuery.press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(page.locator('.gridPanel').last().locator('.searchNavigation')).toBeHidden();
  await expect(page.locator('.gridPanel').first().locator('.searchNavigation')).toBeVisible();
  await firstQuery.fill('error');
  await firstQuery.press('Enter');
  await expect(page.locator('#status')).toHaveText('Error');
  await expect(page.locator('.searchNavigation:visible')).toHaveCount(0);
  await expect(page.locator('.filterBar:visible')).toHaveCount(0);
  await firstQuery.fill('hide');
  await firstQuery.press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(page.locator('.searchNavigation:visible')).toHaveCount(0);
  await expect(page.locator('.filterBar:visible')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('refinement values are one-click toggle chips', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'search', 'refinement');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const trainers = treatment.locator('.refinementChip[data-value="110"]');
  const boots = treatment.locator('.refinementChip[data-value="120"]');
  await expect(page.locator('.refinementChip')).toHaveCount(6);
  await expect(page.locator('.filterChip')).toHaveCount(0);
  await expect(trainers).toHaveAttribute('aria-pressed', 'false');
  await trainers.click();
  await expect(trainers).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110]'] });
  await boots.click();
  await expect(boots).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110,120]'] });
  await trainers.click();
  await expect(trainers).toHaveAttribute('aria-pressed', 'false');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[120]'] });
  await expect(page.locator('#control-query')).toHaveValue('shoes');
  expect(errors).toEqual([]);
});

test('algorithm selectors choose different controls and each pane keeps its own filters through shared links', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'search', 'filter', 'refinement');
  await page.getByRole('combobox', { name: 'Left result view' }).selectOption('treatment');
  await page.getByRole('combobox', { name: 'Right result view' }).selectOption('baseline');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(page.locator('.gridPanel').first()).toHaveAttribute('data-view-id', 'treatment');
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  await expect(baseline.locator('.searchNavigation')).toBeVisible();
  await expect(baseline.locator('.filterChip')).toBeHidden();
  await expect(baseline.locator('.refinementChip')).toHaveCount(0);
  await expect(treatment.locator('.searchNavigation')).toBeHidden();
  await expect(treatment.locator('.filterChip')).toHaveCount(0);
  await treatment.locator('.refinementChip[data-value="110"]').click();
  await expect(treatment.locator('.refinementChip[data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110]'] });
  await baseline.locator('.searchNavigation [data-value="120"]').click();
  await expect.poll(() => requests.at(-1)?.view_controls).toEqual({ baseline: ['categories=[120]'] });
  await expect(page.locator('#status')).toHaveText(/^OK/);

  const link = new URL(page.url());
  expect(link.searchParams.getAll('view')).toEqual(['treatment', 'baseline']);
  expect(JSON.parse(link.searchParams.get('view_controls')!)).toEqual({ treatment: ['categories=[110]'] });
  expect(JSON.parse(link.searchParams.get('compare_view_controls')!)).toEqual({ baseline: ['categories=[120]'] });
  await page.reload();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(treatment.locator('.refinementChip[data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(baseline.locator('.searchNavigation [data-value="120"]')).toHaveAttribute('aria-pressed', 'true');
  expect(requests.at(-1)?.view_ids).toEqual(['treatment', 'baseline']);
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[110]'], baseline: ['categories=[120]'] });
  await page.locator('#control-query').fill('updated query');
  await page.locator('#control-query').press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.edits).toEqual({ shared: { query: 'updated query' } });
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[]'] });
  await page.locator('#clearOverride').click();
  await page.locator('#run').click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({});
  await expect(page.locator('#control-query')).toHaveValue('shoes');
  expect(errors).toEqual([]);
});

for (const width of [1440, 1000, 600, 390]) {
  test(`category trees and flat menus fit each pane at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const { errors } = await mockDemo(page);
    for (const panel of await page.locator('.gridPanel').all()) {
      const navigation = panel.locator('.searchNavigation');
      await expect(navigation).toBeVisible();
      const tree = await navigation.boundingBox();
      const results = await panel.locator('.experienceResults').boundingBox();
      await expect(panel.locator('.filterBar')).toBeHidden();
      expect(tree!.x + tree!.width).toBeLessThanOrEqual(results!.x);
      expect(tree!.y).toBeLessThanOrEqual(results!.y);
      expect(results!.width).toBeGreaterThan(150);
      await expect(navigation.locator(':scope > summary')).toHaveCount(0);
      await expect(navigation.locator('[data-value="110"]')).toBeVisible();
      await expect(panel.locator('.filterBar')).toBeHidden();
    }

    for (const panel of await page.locator('.gridPanel').all()) {
      const query = panel.locator('.primaryControls input');
      await query.fill('flat');
      await query.press('Enter');
      await expect(page.locator('#status')).toHaveText(/^OK/);
    }
    await expect(page.locator('.searchNavigation:visible')).toHaveCount(0);
    for (const panel of await page.locator('.gridPanel').all()) {
      await panel.locator('.filterChip > button').click();
      const bounds = await panel.boundingBox();
      const menu = await panel.locator('.filterPopover').boundingBox();
      expect(menu!.x).toBeGreaterThanOrEqual(bounds!.x);
      expect(menu!.x + menu!.width).toBeLessThanOrEqual(bounds!.x + bounds!.width);
      await panel.locator('.filterChip > button').click();
    }
    const comparison = await page.locator('#grids').boundingBox();
    expect(comparison!.x).toBe(0);
    expect(comparison!.width).toBe(width);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(errors).toEqual([]);
  });
}

for (const type of ['ranker', 'topk', 'themed_topk']) {
  test(`${type} has no Search navigation`, async ({ page }) => {
    const { errors } = await mockDemo(page, type);
    await expect(page.locator('.searchNavigation')).toHaveCount(0);
    expect(errors).toEqual([]);
  });
}

for (const [width, height] of [[1280, 680], [1024, 600]]) {
  test(`long algorithm names and suggestions fit Mac-sized panes at ${width}x${height}`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const { errors } = await mockDemo(page, 'interactive_search', 'filter', 'filter', 0, true);
    const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
    const query = treatment.locator('.primaryControls input');
    await query.fill('coat');
    await query.press('Enter');
    await expect(treatment.locator('.searchSuggestion')).toBeVisible();
    for (const panel of await page.locator('.gridPanel').all()) {
      const bounds = (await panel.boundingBox())!;
      expect(bounds.y + bounds.height).toBeLessThanOrEqual(height);
      for (const content of await panel.locator(':is(.gridTitle, .experienceResults, .gridTitleRow > button, .paneToolbar > button, .filterSuggestion, .searchSuggestion):visible').all()) {
        const box = (await content.boundingBox())!;
        expect(box.x).toBeGreaterThanOrEqual(bounds.x);
        expect(box.x + box.width).toBeLessThanOrEqual(bounds.x + bounds.width);
        expect(await content.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
      }
      const grid = panel.locator('.grid');
      const results = panel.locator('.experienceResults');
      expect((await grid.boundingBox())!.height).toBeGreaterThanOrEqual(240);
      await grid.scrollIntoViewIfNeeded();
      const products = (await grid.boundingBox())!;
      const viewport = (await results.boundingBox())!;
      expect(products.y).toBeGreaterThanOrEqual(viewport.y);
      expect(products.y + products.height).toBeLessThanOrEqual(viewport.y + viewport.height + 1);
    }
    await query.fill('flat-treatment');
    await query.press('Enter');
    const filter = treatment.locator('.filterChip');
    await filter.locator(':scope > button').click();
    const menu = (await filter.locator('.filterPopover').boundingBox())!;
    const bounds = (await treatment.boundingBox())!;
    expect(menu.x).toBeGreaterThanOrEqual(bounds.x);
    expect(menu.x + menu.width).toBeLessThanOrEqual(bounds.x + bounds.width);
    expect(menu.y + menu.height).toBeLessThanOrEqual(bounds.y + bounds.height);
    await expect(filter.getByRole('button', { name: 'Save', exact: true })).toBeInViewport();
    expect(errors).toEqual([]);
  });
}

test('dense refinements leave products reachable in a narrow pane', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 900 });
  const { errors } = await mockDemo(page, 'search', 'refinement', 'refinement', 20);
  const panel = page.locator('.gridPanel').first();
  const products = panel.locator('.grid');
  const results = panel.locator('.experienceResults');
  const controls = panel.locator('.filterBar');
  expect((await controls.boundingBox())!.height).toBeGreaterThan((await results.boundingBox())!.height);
  expect((await products.boundingBox())!.height).toBeGreaterThanOrEqual(240);
  await products.scrollIntoViewIfNeeded();
  const viewport = await results.boundingBox();
  const visibleProducts = await products.boundingBox();
  expect(visibleProducts!.y).toBeGreaterThanOrEqual(viewport!.y);
  expect(visibleProducts!.y + visibleProducts!.height).toBeLessThanOrEqual(viewport!.y + viewport!.height + 1);
  expect(errors).toEqual([]);
});


test('an invalid control draft remains blocking when another field changes', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'ranker', 'advanced');
  await openSection(page, 'inputTools');
  await page.locator('#control-categories').fill('invalid');
  await expect(page.locator('#requestControlsError')).toContainText('requires a JSON');
  await page.locator('#control-query').fill('updated query');
  await expect(page.locator('#control-query')).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#run')).toBeDisabled();
  await page.locator('#control-query').press('Enter');
  expect(requests).toHaveLength(1);
  await expect(page.locator('#requestControlsError')).toBeVisible();
  await openSection(page, 'inputTools');
  await page.locator('#control-categories').fill('[100,110]');
  await expect(page.locator('#requestControlsError')).toBeEmpty();
  await expect(page.locator('#run')).toBeEnabled();
  await page.locator('#run').click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.edits).toEqual({ shared: { query: 'updated query', categories: [100,110] } });
  expect(errors).toEqual([]);
});


test('reset discards a delayed rejected control edit', async ({ page }) => {
  const { errors } = await mockDemo(page);
  let entered!: () => void;
  const started = new Promise<void>(resolve => { entered = resolve; });
  let release!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/demo/controls', async route => {
    if (route.request().postDataJSON().controls.includes('query=obsolete')) {
      entered();
      await delayed;
      return route.fulfill({ status: 400, json: { error: { message: 'obsolete failure' } } });
    }
    return route.fallback();
  });
  await page.locator('#control-query').fill('obsolete');
  await started;
  await page.locator('#clearOverride').click();
  release();
  await expect(page.locator('#control-query')).toHaveValue('shoes');
  await expect(page.locator('#requestControlsError')).toBeEmpty();
  await expect(page.locator('#run')).toBeEnabled();
  expect(errors).toEqual([]);
});

test('run button shows progress while the request is in flight', async ({ page }) => {
  const { errors } = await mockDemo(page);
  let release!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/demo/compare-stream', async route => {
    await delayed;
    return route.fallback();
  });
  await page.locator('#control-query').fill('boots');
  await page.locator('#run').click();
  await expect(page.locator('#run')).toHaveText('Running…');
  await expect(page.locator('#run')).toBeDisabled();
  await expect(page.locator('#run')).toHaveAttribute('aria-busy', 'true');
  release();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(page.locator('#run')).toHaveText('Run');
  await expect(page.locator('#run')).toHaveAttribute('aria-busy', 'false');
  expect(errors).toEqual([]);
});

test('plain search filters without suggesting a new search', async ({ page }) => {
  const { errors } = await mockDemo(page);
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  await treatment.locator('.searchNavigation [data-value="110"]').click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(treatment.locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.searchSuggestion')).toHaveCount(0);
  await expect(treatment.locator('.searchBack')).toBeHidden();
  expect(errors).toEqual([]);
});

test('suggestions replace the pane search and Back restores it', async ({ page }) => {
  const { requests, errors } = await mockDemo(page, 'interactive_search');
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  const query = treatment.locator('#compare-control-query');
  const back = treatment.locator('.searchBack');
  await expect(page.locator('.searchSuggestion')).toHaveCount(0);
  await expect(back).toBeHidden();

  await treatment.locator('.searchNavigation [data-value="110"]').click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  const relax = treatment.getByRole('button', { name: /All shoes/ });
  await expect(relax).toHaveText('All shoes8 results');
  await expect(baseline.locator('.searchSuggestion')).toHaveCount(0);
  await relax.click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.edits?.shared?.query).toBe('shoes');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[100]'] });
  await expect(query).toHaveValue('shoes');
  await expect(back).toHaveText('← Back to “shoes”');

  await baseline.locator('.searchNavigation [data-value="110"]').click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await query.fill('coat');
  await query.press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  const pivot = treatment.getByRole('button', { name: /Matching boots/ });
  await expect(pivot).toHaveAttribute('title', 'Goes with your coat');
  await pivot.click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(query).toHaveValue('boots');
  expect(requests.at(-1)?.edits?.shared?.query).toBe('boots');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[120]'] });
  await expect(back).toHaveText('← Back to “coat”');

  await back.click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(query).toHaveValue('coat');
  expect(requests.at(-1)?.edits?.shared?.query).toBe('coat');
  expect(requests.at(-1)?.view_controls).toEqual({ treatment: ['categories=[]'] });
  await expect(back).toBeHidden();
  expect(errors).toEqual([]);
});

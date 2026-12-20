import { test, expect, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { fulfillComparisonStream, openSection } from './helpers';

const html = readFileSync(new URL('../../hotvect-algorithm-demo/src/main/resources/public/index.html', import.meta.url), 'utf8');

type CompareRequest = {
  example_index: number;
  view_ids: string[];
  view_controls: Record<string, string[]>;
  edits?: { shared?: { query?: string } };
};

declare global {
  interface Window {
    suggestionStreams: {
      controller: ReadableStreamDefaultController<Uint8Array>;
      lines: string[];
    }[];
  }
}

async function holdSuggestions(page: Page) {
  await page.addInitScript(() => {
    window.suggestionStreams = [];
    const fetch = window.fetch.bind(window);
    window.fetch = async (input, init) => {
      const response = await fetch(input, init);
      if (!String(input).endsWith('/api/demo/compare-stream') || !response.ok) return response;
      const [results, ...lines] = (await response.text()).trimEnd().split('\n');
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode(results + '\n'));
          window.suggestionStreams.push({ controller, lines });
        },
      }), { headers: response.headers });
    };
  });
}

async function releaseSuggestions(page: Page, index: number, fail = false) {
  await page.evaluate(({ index, fail }) => {
    const { controller, lines } = window.suggestionStreams[index];
    for (const line of lines) {
      const value = JSON.parse(line);
      const payload = fail ? { view_id: value.view_id, error: { message: 'fixture suggestions failed' } } : value;
      controller.enqueue(new TextEncoder().encode(JSON.stringify(payload) + '\n'));
    }
    controller.close();
  }, { index, fail });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

// Three customers search "jacket". Every algorithm returns the customer's own SKUs plus one SKU they share.
async function mockDemo(page: Page) {
  const requests: CompareRequest[] = [];
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const algorithms = ['alpha', 'beta'].map(view_id => ({ view_id, title: view_id, kind: 'algorithm',
    algorithm_name: 'fixture', algorithm_version: '1', algorithm_runtime_id: view_id }));
  const recorded = { view_id: 'online.recorded', title: 'Recorded', kind: 'online' };
  const examples = ['shopper-a', 'shopper-b', 'guest'].map((customer, index) => ({
    customer, example_id: `${customer}-jacket`, shared: { query: 'jacket', categories: [] as number[] }, k: 10,
    actions: [{ id: 'shared-1' }, { id: `${customer}-1` }, { id: `${customer}-2` }],
    // Only the first example carries a recorded online result.
    views: index === 0 ? [recorded, ...algorithms] : algorithms,
  }));
  const workflow = { algorithm_type: 'interactive_search', request_controls: [
    { id: 'query', label: 'Query', type: 'text', json_pointer: '/shared/query', placement: 'primary' },
    { id: 'categories', label: 'Category', type: 'integer_list', json_pointer: '/shared/categories', placement: 'filter' },
  ] };
  const nodes = [
    { value: '100', label: 'Jackets', count: 4 },
    { value: '110', label: 'Parkas', count: 4, parent_value: '100' },
    { value: '120', label: 'Boots', count: 0, parent_value: '100' },
  ];
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname;
    const example = path.match(/^\/api\/demo\/examples\/(\d+)$/);
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path === '/api/metadata') return route.fulfill({ json: { examples_count: examples.length, workflow,
      runtimes: algorithms.map(view => ({ algorithm_runtime_id: view.view_id,
        algorithm: { algorithm_id: `fixture@${view.view_id}` }, workflow })) } });
    if (path === '/api/demo/examples') return route.fulfill({ json: { count: examples.length,
      examples: examples.map(({ example_id }, example_index) => ({ example_index, example_id, preview: '{"query":"jacket"}' })) } });
    if (example) {
      const { views, ...json } = examples[Number(example[1])];
      return route.fulfill({ json: { json, views, default_view_ids: ['alpha', 'beta'] } });
    }
    if (path === '/api/demo/controls') {
      const { example_json: draft, controls } = route.request().postDataJSON();
      const changed: Record<string, unknown> = {};
      for (const edit of controls) {
        const at = edit.indexOf('=');
        const id = edit.slice(0, at);
        const value = id === 'categories' ? JSON.parse(edit.slice(at + 1)) : edit.slice(at + 1);
        if (JSON.stringify(value) !== JSON.stringify(draft.shared[id])) changed[id] = value;
      }
      const shared = { ...draft.shared, ...changed };
      return route.fulfill({ json: { example_json: { ...draft, shared },
        values: { query: shared.query, categories: shared.categories },
        edits: Object.keys(changed).length ? { shared: changed } : {} } });
    }
    if (path === '/api/demo/compare-stream') {
      const request = route.request().postDataJSON() as CompareRequest;
      requests.push(request);
      const { customer, shared: original, views } = examples[request.example_index];
      const shared = { ...original, ...request.edits?.shared };
      if (shared.query === 'error' && request.example_index === 1) {
        return route.fulfill({ status: 500, json: { error: { message: 'fixture failure' } } });
      }
      // Deliberately return runs out of column order.
      const runs = [...request.view_ids].reverse().map(view_id => {
        let categories = shared.categories;
        for (const edit of request.view_controls?.[view_id] || []) categories = JSON.parse(edit.slice(edit.indexOf('=') + 1));
        return { ...views.find(view => view.view_id === view_id), type: 'interactive_search',
          eligible_count: categories.includes(120) ? 0 : 4,
          metadata: { audience: customer },
          decisions: [`${customer}-1`, `${customer}-2`, 'shared-1'].map((action_id, rank) => ({
            action_id, rank, score: 3 - rank,
            metadata: rank === 0 ? { action_label: view_id === 'alpha' ? 'Premium' : 'Unseen' }
              : rank === 1 ? { action_label: '<b>New</b>' } : {},
          })),
          suggestions: shared.query === 'coat' ? [{ label: 'Matching boots', detail: `For ${customer}`,
            assignments: { query: 'boots', categories: [120] } }] : [],
          filters: [{ control_id: 'categories', label: 'Category', groups: [],
            values: nodes.map(({ value, label, count }) => ({ value, label, count })),
            tree: { nodes, focus_values: categories.length ? categories.map(String) : ['110'] } }] };
      });
      return fulfillComparisonStream(route, { runs, views, default_view_ids: ['alpha', 'beta'], response: {} });
    }
    return route.abort();
  });
  const open = async (search: string) => {
    await page.goto(`http://demo.test/${search}`);
    await expect(page.locator('#status')).toHaveText(/^OK/);
  };
  return { requests, errors, open };
}

// Runs the action, then returns the `count` compare requests it caused, ordered by example.
async function runsAfter(page: Page, requests: CompareRequest[], count: number, action: () => Promise<unknown>) {
  const before = requests.length;
  await action();
  await expect.poll(() => requests.length - before).toBe(count);
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.length - before).toBe(count);
  return requests.slice(before).sort((a, b) => a.example_index - b.example_index);
}

const choosePaneExample = async (page: Page, paneIndex: number, exampleIndex: number) => {
  const name = paneIndex === 0 ? 'Left example' : 'Right example';
  await page.getByRole('button', { name }).click();
  await page.locator(`#matches .match[data-example-index="${exampleIndex}"]`).click();
};

test('cards show algorithm-provided labels as text instead of ranks or movement', async ({ page }) => {
  const { errors, open } = await mockDemo(page);
  await open('?example=0');
  const columns = page.locator('.gridPanel');
  for (const [index, label] of ['Premium', 'Unseen'].entries()) {
    const cards = columns.nth(index).locator('.card');
    await expect(cards.nth(0).locator('.actionLabel')).toHaveText(label);
    await expect(cards.nth(0).locator('.actionLabel')).toBeVisible();
    await expect(cards.nth(1).locator('.actionLabel')).toHaveText('<b>New</b>');
    await expect(cards.nth(1).locator('.actionLabel b')).toHaveCount(0);
    await expect(cards.nth(2).locator('.actionLabel')).toHaveCount(0);
  }
  await expect(page.locator('.card .badge, .card .movementBadge')).toHaveCount(0);
  await columns.nth(0).locator('.card').first().click();
  await expect(page.locator('#actionModal')).toBeVisible();
  expect(errors).toEqual([]);
});

test('pane popovers open under the pane that opened them', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const { errors, open } = await mockDemo(page);
  await open('?example=0');
  for (const [index, name] of ['Left example', 'Right example'].entries()) {
    await page.getByRole('button', { name }).click();
    const popoverBox = (await page.locator('#examplesDetails').boundingBox())!;
    const paneBox = (await page.locator('.gridPanel').nth(index).boundingBox())!;
    expect(popoverBox.x).toBeGreaterThanOrEqual(paneBox.x);
    expect(popoverBox.x + popoverBox.width).toBeLessThanOrEqual(paneBox.x + paneBox.width);
    await page.keyboard.press('Escape');
  }
  expect(errors).toEqual([]);
});

test('each pane independently selects its example, algorithm, and query', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0');
  const columns = page.locator('.gridPanel');
  const leftExampleButton = page.getByRole('button', { name: 'Left example' });
  const rightExampleButton = page.getByRole('button', { name: 'Right example' });
  await expect(columns).toHaveCount(2);
  await expect(leftExampleButton).toHaveText('Example: shopper-a-jacket');
  await expect(rightExampleButton).toHaveText('Example: shopper-a-jacket');
  expect(requests.map(request => request.view_ids)).toEqual([['alpha', 'beta']]);

  // Switch pane 1 to example 1 and algorithm alpha so both panes run alpha on different customers.
  const [comparedExample] = await runsAfter(page, requests, 1, () => choosePaneExample(page, 1, 1));
  expect(comparedExample).toMatchObject({ example_index: 1, view_ids: ['beta'], view_controls: {} });
  const [comparedAlgo] = await runsAfter(page, requests, 1,
    () => columns.nth(1).locator('.viewSelect').selectOption('alpha'));
  expect(comparedAlgo).toMatchObject({ example_index: 1, view_ids: ['alpha'], view_controls: {} });

  await expect(page.locator('.gridPanel[data-view-id="alpha"]')).toHaveCount(2);
  await expect(columns.nth(0)).toHaveAttribute('data-example-index', '0');
  await expect(columns.nth(1)).toHaveAttribute('data-example-index', '1');
  await expect(leftExampleButton).toHaveText('Example: shopper-a-jacket');
  await expect(rightExampleButton).toHaveText('Example: shopper-b-jacket');
  await expect(columns.nth(0).locator('.card .name').first()).toHaveText('shopper-a-1');
  await expect(columns.nth(1).locator('.card .name').first()).toHaveText('shopper-b-1');
  await expect(columns.nth(0).locator('.runSummary')).toContainText('audience: shopper-a');
  await expect(columns.nth(1).locator('.runSummary')).toContainText('audience: shopper-b');
  await expect(columns.nth(0).locator('.viewSelect option')).toHaveText(['Recorded', 'alpha', 'beta']);
  await expect(columns.nth(1).locator('.viewSelect option')).toHaveText(['alpha', 'beta']);
  const url = new URL(page.url());
  expect(url.searchParams.get('compare_example')).toBe('1');
  expect(url.searchParams.getAll('view')).toEqual(['alpha', 'alpha']);
  await openSection(page, 'inspector');
  await expect(page.locator('#compareInputLabel')).toHaveText('Right input · shopper-b-jacket');
  await expect(page.locator('#compareInputJson')).toContainText('shopper-b');

  // Editing query in pane 0 only runs pane 0; editing query in pane 1 only runs pane 1.
  const query0 = page.locator('#control-query');
  const [leftQuery] = await runsAfter(page, requests, 1, async () => {
    await query0.fill('parka');
    await query0.press('Enter');
  });
  expect(leftQuery).toMatchObject({ example_index: 0, view_ids: ['alpha'], edits: { shared: { query: 'parka' } } });

  const query1 = page.locator('#compare-control-query');
  const [rightQuery] = await runsAfter(page, requests, 1, async () => {
    await query1.fill('coat');
    await query1.press('Enter');
  });
  expect(rightQuery).toMatchObject({ example_index: 1, view_ids: ['alpha'], edits: { shared: { query: 'coat' } } });
  await expect(page.locator('#compareInputJson')).toContainText('coat');
  expect(errors).toEqual([]);
});

test('changing one pane does not discard the other panes pending suggestions from a shared request', async ({ page }) => {
  await holdSuggestions(page);
  const { requests, errors, open } = await mockDemo(page);
  const edits = encodeURIComponent(JSON.stringify({ shared: { query: 'coat' } }));
  await open(`?example=0&edits=${edits}&compare_edits=${edits}`);
  expect(requests).toHaveLength(1);
  const columns = page.locator('.gridPanel');
  await expect(columns.nth(0).locator('.card')).toHaveCount(3);
  await expect(columns.nth(1).locator('.card')).toHaveCount(3);
  await expect(columns.nth(1).locator('.searchNavigation')).toBeVisible();
  await expect(page.locator('.searchSuggestion')).toHaveCount(0);

  await runsAfter(page, requests, 1, async () => {
    await page.locator('#control-query').fill('parka');
    await page.locator('#control-query').press('Enter');
  });
  await releaseSuggestions(page, 0);
  await expect(columns.nth(1).locator('.searchSuggestion')).toHaveText('Matching boots');
  await expect(columns.nth(0).locator('.searchSuggestion')).toHaveCount(0);
  await expect(page.locator('#control-query')).toHaveValue('parka');
  await expect(page.locator('#compare-control-query')).toHaveValue('coat');
  await releaseSuggestions(page, 1);
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(errors).toEqual([]);
});

test('suggestions for the same algorithm arrive independently for Shopper A and Shopper B', async ({ page }) => {
  await holdSuggestions(page);
  const { requests, errors, open } = await mockDemo(page);
  const edits = encodeURIComponent(JSON.stringify({ shared: { query: 'coat' } }));
  await open(`?example=0&compare_example=1&view=alpha&view=alpha&edits=${edits}&compare_edits=${edits}`);
  expect(requests.map(request => request.example_index)).toEqual([0, 1]);
  const columns = page.locator('.gridPanel');
  await expect(page.locator('.searchSuggestion')).toHaveCount(0);
  await releaseSuggestions(page, 1);
  await expect(columns.nth(1).locator('.searchSuggestion')).toHaveAttribute('title', 'For shopper-b');
  await expect(columns.nth(0).locator('.searchSuggestion')).toHaveCount(0);
  await releaseSuggestions(page, 0);
  await expect(columns.nth(0).locator('.searchSuggestion')).toHaveAttribute('title', 'For shopper-a');
  expect(errors).toEqual([]);
});

test('suggestion errors keep results visible, and truncated streams report a failure', async ({ page }) => {
  await holdSuggestions(page);
  const { errors, open } = await mockDemo(page);
  await open('?example=0');
  const columns = page.locator('.gridPanel');
  await releaseSuggestions(page, 0, true);
  await expect(page.locator('#status')).toHaveText('Error · suggestions failed');
  await expect(page.locator('#raw')).toContainText('fixture suggestions failed');
  await expect(columns.nth(0).locator('.card')).toHaveCount(3);
  await expect(columns.nth(1).locator('.card')).toHaveCount(3);

  await open('?example=0');
  await page.evaluate(() => window.suggestionStreams[0].controller.close());
  await expect(page.locator('#status')).toHaveText('Error · suggestions failed');
  await expect(page.locator('#raw')).toContainText('The compare stream ended before every update arrived');
  await expect(columns.nth(0).locator('.card')).toHaveCount(3);
  expect(errors).toEqual([]);
});

test('filters and Reset operate independently per pane and survive a shared link', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  const filters = encodeURIComponent(JSON.stringify({ alpha: ['categories=[110]'] }));
  await open(`?example=0&compare_example=1&view=alpha&view=alpha&compare_view_controls=${filters}`);
  const columns = page.locator('.gridPanel');
  expect(requests).toHaveLength(2);
  const [left, compared] = [...requests].sort((a, b) => a.example_index - b.example_index);
  expect(left.view_controls).toEqual({});
  expect(compared.view_controls).toEqual({ alpha: ['categories=[110]'] });
  await expect(columns.nth(0).locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(columns.nth(1).locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'true');

  const [leftBoots] = await runsAfter(page, requests, 1,
    () => columns.nth(0).locator('.searchNavigation [data-value="120"]').click());
  expect(leftBoots.view_controls).toEqual({ alpha: ['categories=[120]'] });
  const link = new URL(page.url());
  expect(JSON.parse(link.searchParams.get('view_controls')!)).toEqual({ alpha: ['categories=[120]'] });
  expect(JSON.parse(link.searchParams.get('compare_view_controls')!)).toEqual({ alpha: ['categories=[110]'] });

  await page.locator('#control-query').fill('parka');
  await page.locator('#clearOverride').click();
  await expect(page.locator('#control-query')).toHaveValue('jacket');
  const [resetLeft] = await runsAfter(page, requests, 1, () => page.locator('#run').click());
  expect(resetLeft.view_controls).toEqual({});
  expect(resetLeft.edits).toBeUndefined();
  // Pane 1 keeps its example and filters when pane 0 is reset.
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Example: shopper-b-jacket');
  expect(JSON.parse(new URL(page.url()).searchParams.get('compare_view_controls')!)).toEqual({ alpha: ['categories=[110]'] });
  expect(errors).toEqual([]);
});

test('a suggestion updates only that pane and its Back button restores it', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');
  const columns = page.locator('.gridPanel');
  const compareQuery = page.locator('#compare-control-query');
  const compareBack = columns.nth(1).locator('.searchBack');
  const [coat] = await runsAfter(page, requests, 1, async () => {
    await compareQuery.fill('coat');
    await compareQuery.press('Enter');
  });
  await expect(columns.nth(0).locator('.searchSuggestion')).toHaveCount(0);
  const suggestion = columns.nth(1).getByRole('button', { name: /Matching boots/ });
  await expect(suggestion).toHaveAttribute('title', 'For shopper-b');

  const [compared] = await runsAfter(page, requests, 1, () => suggestion.click());
  await expect(compareQuery).toHaveValue('boots');
  await expect(page.locator('#control-query')).toHaveValue('jacket');
  expect(compared.edits).toEqual({ shared: { query: 'boots' } });
  expect(compared.view_controls).toEqual({ alpha: ['categories=[120]'] });
  await expect(compareBack).toHaveText('← Back to “coat”');
  await expect(columns.nth(0).locator('.searchBack')).toBeHidden();

  const [restoredCompared] = await runsAfter(page, requests, 1, () => compareBack.click());
  await expect(compareQuery).toHaveValue('coat');
  expect(restoredCompared.edits).toEqual({ shared: { query: 'coat' } });
  expect(restoredCompared.view_controls).toEqual(coat.view_controls);
  await expect(compareBack).toBeHidden();
  expect(errors).toEqual([]);
});

test('changing one pane example leaves the other pane intact', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');
  const columns = page.locator('.gridPanel');
  await runsAfter(page, requests, 1, async () => {
    await page.locator('#compare-control-query').fill('coat');
    await page.locator('#compare-control-query').press('Enter');
  });
  await runsAfter(page, requests, 1,
    () => columns.nth(1).locator('.searchNavigation [data-value="110"]').click());
  const rightCards = await columns.nth(1).locator('.card .name').allTextContents();

  const [left] = await runsAfter(page, requests, 1, () => choosePaneExample(page, 0, 2));
  expect(left).toMatchObject({ example_index: 2, view_ids: ['alpha'] });
  await expect(columns.nth(0).locator('.card .name').first()).toHaveText('guest-1');
  await expect(columns.nth(1).locator('.card .name').first()).toHaveText('shopper-b-1');
  expect(new URL(page.url()).searchParams.get('compare_example')).toBe('1');
  await expect(page.getByRole('button', { name: 'Left example' })).toHaveText('Example: guest-jacket');
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Example: shopper-b-jacket');

  // Choosing the same example as pane 1 is also valid: both panes now show example 1.
  const [sameAsCompare] = await runsAfter(page, requests, 1, () => choosePaneExample(page, 0, 1));
  expect(sameAsCompare).toMatchObject({ example_index: 1, view_ids: ['alpha'] });
  await expect(page.locator('#compare-control-query')).toHaveValue('coat');
  await expect(columns.nth(1).locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  expect(await columns.nth(1).locator('.card .name').allTextContents()).toEqual(rightCards);
  expect(new URL(page.url()).searchParams.has('compare_example')).toBe(false);
  expect(errors).toEqual([]);
});

test('superseded example loads in a pane do not overwrite a later choice', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');

  let entered2!: () => void;
  const started2 = new Promise<void>(resolve => { entered2 = resolve; });
  let release2!: () => void;
  const held2 = new Promise<void>(resolve => { release2 = resolve; });
  let holdExample2 = true;
  await page.route('**/api/demo/examples/2', async route => {
    if (holdExample2) {
      holdExample2 = false;
      entered2();
      await held2;
    }
    return route.fallback();
  });

  await page.getByRole('button', { name: 'Right example' }).click();
  const pendingPick = page.locator('#matches .match[data-example-index="2"]').click();
  await started2;
  const [comparedAfterRepick] = await runsAfter(page, requests, 1, () => choosePaneExample(page, 1, 0));
  expect(comparedAfterRepick).toMatchObject({ example_index: 0, view_ids: ['alpha'] });
  release2();
  await pendingPick;
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Example: shopper-a-jacket');
  expect(errors).toEqual([]);
});

test('action details name both examples and allow editing either pane input', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');
  const columns = page.locator('.gridPanel');
  expect(requests).toHaveLength(2);
  await columns.nth(1).locator('.card', { hasText: 'shared-1' }).click();
  const ranks = page.locator('#actionModalRanks tbody tr');
  await expect(ranks).toHaveCount(2);
  await expect(ranks.nth(0)).toContainText('alpha · shopper-a-jacket');
  await expect(ranks.nth(0)).toContainText('#2');
  await expect(ranks.nth(1)).toContainText('alpha · shopper-b-jacket');
  await expect(ranks.nth(1)).toContainText('same vs left pane');
  const inputs = page.locator('#actionModalInputs .actionInputHeader');
  await page.getByText('Input for this action', { exact: true }).click();
  await expect(inputs).toHaveCount(2);
  await expect(inputs.nth(0)).toContainText('shopper-a-jacket · .actions[0]');
  await expect(inputs.nth(1)).toContainText('shopper-b-jacket · .actions[0]');
  await expect(inputs.nth(0).getByRole('button', { name: 'Edit .actions[0]' })).toBeVisible();
  await expect(inputs.nth(1).getByRole('button', { name: 'Edit .actions[0]' })).toBeVisible();
  expect(errors).toEqual([]);
});

test('a failing comparison run is reported and clears that pane results', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');
  const query = page.locator('#compare-control-query');
  await query.fill('error');
  await query.press('Enter');
  await expect(page.locator('#status')).toHaveText('Error');
  await expect(page.locator('#raw')).toContainText('fixture failure');
  await expect(page.locator('.gridPanel').nth(1).locator('.card')).toHaveCount(0);
  expect(requests.at(-1)).toMatchObject({ example_index: 1 });
  expect(errors).toEqual([]);
});

test('a shared link gives each pane its own edits, so editing one pane never changes the other', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0');
  const query = page.locator('#control-query');
  await runsAfter(page, requests, 1, async () => {
    await query.fill('parka');
    await query.press('Enter');
  });
  const link = new URL(page.url());
  expect(JSON.parse(link.searchParams.get('edits')!)).toEqual({ shared: { query: 'parka' } });
  expect(link.searchParams.has('compare_edits')).toBe(false);

  requests.length = 0;
  await open(link.search);
  await expect(page.locator('#control-query')).toHaveValue('parka');
  await expect(page.locator('#compare-control-query')).toHaveValue('jacket');
  const byView = Object.fromEntries(requests.map(request => [request.view_ids.join(), request]));
  expect(byView.alpha.edits).toEqual({ shared: { query: 'parka' } });
  expect(byView.beta.edits).toBeUndefined();
  expect(errors).toEqual([]);
});

test('a filter chosen in one pane survives a shared link when both panes show the same example and algorithm', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&view=alpha&view=alpha');
  const columns = page.locator('.gridPanel');
  await runsAfter(page, requests, 1, () => columns.nth(1).locator('.searchNavigation [data-value="110"]').click());
  const link = new URL(page.url());
  expect(JSON.parse(link.searchParams.get('compare_view_controls')!)).toEqual({ alpha: ['categories=[110]'] });
  expect(link.searchParams.has('view_controls')).toBe(false);
  expect(link.searchParams.has('compare_example')).toBe(false);

  await open(link.search);
  await expect(columns.nth(0).locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'false');
  await expect(columns.nth(1).locator('.searchNavigation [data-value="110"]')).toHaveAttribute('aria-pressed', 'true');
  expect(errors).toEqual([]);
});

test('a pane can show the recorded online view of its own example through a shared link', async ({ page }) => {
  const { errors, open } = await mockDemo(page);
  await open('?example=1&compare_example=0&view=alpha&view=online.recorded');
  await expect(page.locator('.gridPanel').nth(1)).toHaveAttribute('data-view-id', 'online.recorded');
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Example: shopper-a-jacket');
  const link = new URL(page.url());
  expect(link.searchParams.getAll('view')).toEqual(['alpha', 'online.recorded']);
  expect(link.searchParams.get('compare_example')).toBe('0');
  expect(errors).toEqual([]);
});

test('a link may name the left example as the comparison example', async ({ page }) => {
  const { errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=0');
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Example: shopper-a-jacket');
  expect(new URL(page.url()).searchParams.has('compare_example')).toBe(false);
  expect(errors).toEqual([]);
});

test('a pane whose example fails to load shows no example and keeps it out of the link', async ({ page }) => {
  const { requests, errors, open } = await mockDemo(page);
  await open('?example=0&compare_example=1&view=alpha&view=alpha');
  await page.route('**/api/demo/examples/2', route =>
    route.fulfill({ status: 500, json: { error: { message: 'fixture failure' } } }));
  await choosePaneExample(page, 1, 2);
  await expect(page.locator('#status')).toHaveText('Error');
  await expect(page.locator('#raw')).toContainText('fixture failure');
  await expect(page.getByRole('button', { name: 'Right example' })).toHaveText('Choose an example');

  const query = page.locator('#control-query');
  await runsAfter(page, requests, 1, async () => {
    await query.fill('parka');
    await query.press('Enter');
  });
  expect(new URL(page.url()).searchParams.has('compare_example')).toBe(false);
  expect(errors).toEqual([]);
});

test('each pane closes its example and tool menus when its button is clicked again', async ({ page }) => {
  const { errors, open } = await mockDemo(page);
  await open('?example=0');
  for (const [button, menu] of [['example', '#examplesDetails'], ['more tools', '#inputTools']]) {
    for (const pane of ['Left', 'Right']) {
      const trigger = page.getByRole('button', { name: `${pane} ${button}` });
      await trigger.click();
      await expect(page.locator(menu)).toBeVisible();
      await trigger.click();
      await expect(page.locator(menu)).toBeHidden();
    }
  }
  expect(errors).toEqual([]);
});

for (const [name, search, message] of [
  ['the comparison example is unknown', '?example=0&compare_example=9', 'Unknown example index in URL compare_example: 9'],
  ['comparison filters name a view its pane does not show', `?example=0&compare_view_controls=${
    encodeURIComponent('{"alpha":["categories=[110]"]}')}`, 'URL compare_view_controls must name a selected algorithm view: alpha'],
  ['comparison filters name another view', `?example=0&compare_example=1&view=alpha&view=alpha&compare_view_controls=${
    encodeURIComponent('{"beta":["categories=[110]"]}')}`, 'URL compare_view_controls must name a selected algorithm view: beta'],
  ['the comparison column names a view absent from its example', '?example=0&compare_example=1&view=alpha&view=online.recorded',
    'Unknown view in URL: online.recorded'],
  ['more than two views are named', '?example=0&view=alpha&view=beta&view=alpha',
    'URL view must name at most two views: alpha, beta, alpha'],
]) {
  test(`a shared link fails fast when ${name}`, async ({ page }) => {
    const { requests, errors } = await mockDemo(page);
    await page.goto(`http://demo.test/${search}`);
    await expect(page.locator('#raw')).toHaveText(`Error: ${message}`);
    await expect(page.locator('#status')).toHaveText('Error');
    expect(requests).toEqual([]);
    expect(errors).toEqual([]);
  });
}

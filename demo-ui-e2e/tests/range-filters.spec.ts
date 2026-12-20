import { test, expect, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { fulfillComparisonStream } from './helpers';

const html = readFileSync(new URL('../../hotvect-algorithm-demo/src/main/resources/public/index.html', import.meta.url), 'utf8');

async function mockRangeDemo(page: Page, currency: string | null = 'EUR', resetValue?: string) {
  const scale = currency ? 100 : 1;
  const label = currency ? 'Price' : 'Weight';
  const requests: { view_controls?: Record<string, string[]> }[] = [];
  const edits: string[][] = [];
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const views = ['baseline', 'treatment'].map(view_id => ({ view_id, title: view_id, kind: 'algorithm',
    algorithm_name: 'fixture', algorithm_version: '1', algorithm_runtime_id: view_id }));
  const workflow = { algorithm_type: 'search', request_controls: [
    { id: 'query', label: 'Query', type: 'text', json_pointer: '/shared/query', placement: 'primary' },
    { id: 'floor', label, type: currency ? 'integer' : 'number', json_pointer: '/shared/low', scale,
      placement: 'filter', range: { upper_control_id: 'ceiling', ...(currency ? { currency } : {}) } },
    { id: 'ceiling', label: 'Upper bound', type: currency ? 'integer' : 'number',
      json_pointer: '/shared/high', scale, placement: 'filter' },
    { id: 'order', label: 'Order', type: 'single_select', json_pointer: '/shared/order', placement: 'filter',
      options: [{ value: 'first', label: 'First' }, { value: 'last', label: 'Last' }],
      ...(resetValue ? { reset_value: resetValue, clear_value: 'none' } : {}),
      reset_controls: ['floor', 'ceiling'] },
  ] };
  const example = { example_id: 'range-example', occurred_at: '2000-11-11T08:00:00Z',
    shared: { query: 'items', low: null, high: null, order: resetValue ?? 'last' }, k: 10 };
  await page.route('**/*', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: html });
    if (path === '/api/metadata') return route.fulfill({ json: {
      examples_count: 1, workflow, runtimes: views.map(view => ({
        algorithm_runtime_id: view.view_id, algorithm: { algorithm_id: `fixture@${view.view_id}` }, workflow,
      })),
    } });
    if (path === '/api/demo/examples') return route.fulfill({ json: {
      count: 1, examples: [{ example_index: 0, example_id: example.example_id, preview: '{"query":"items"}' }],
    } });
    if (path === '/api/demo/examples/0') return route.fulfill({ json: {
      json: example, views, default_view_ids: ['baseline', 'treatment'],
    } });
    if (path === '/api/demo/controls') {
      const { example_json: draft, controls } = route.request().postDataJSON();
      const changed: Record<string, string | number | null> = {};
      edits.push(controls);
      for (const edit of controls) {
        const at = edit.indexOf('=');
        const id = edit.slice(0, at);
        const value = edit.slice(at + 1);
        changed[id === 'floor' ? 'low' : id === 'ceiling' ? 'high' : id] =
          id === 'query' || id === 'order' ? value : value === '' ? null : Number(value) * scale;
      }
      draft.shared = { ...draft.shared, ...changed };
      if (draft.shared.low !== null && draft.shared.high !== null && draft.shared.low > draft.shared.high) {
        return route.fulfill({ status: 400, json: { error: { message: 'Lower bound must not exceed upper bound' } } });
      }
      return route.fulfill({ json: { example_json: draft, edits: { shared: changed },
        values: { query: draft.shared.query, floor: draft.shared.low, ceiling: draft.shared.high,
          order: draft.shared.order } } });
    }
    if (path === '/api/demo/compare-stream') {
      const request = route.request().postDataJSON();
      requests.push(request);
      if (resetValue && request.view_controls?.baseline?.includes('order=none')) {
        await new Promise(resolve => setTimeout(resolve, 300));
      }
      const query = request.edits?.shared?.query ?? 'items';
      const runs = views.map(view => {
        const bounds: Record<string, number | null> = { floor: null, ceiling: null };
        let order = example.shared.order;
        for (const edit of request.view_controls?.[view.view_id] || []) {
          const at = edit.indexOf('=');
          const id = edit.slice(0, at);
          if (id === 'order') order = edit.slice(at + 1);
          else bounds[id] = edit.slice(at + 1) === '' ? null : Number(edit.slice(at + 1)) * scale;
        }
        const values = query === 'empty' ? [] : query === 'constant' ? [[20, 20, 3]]
          : view.view_id === 'baseline' ? [[10, 20, 4], [20, 50, 1]] : [[20, 40, 2], [40, 80, 7]];
        const buckets = values.map(([lower, upper, count]) => ({ lower: lower * scale, upper: upper * scale, count }));
        const outside = !buckets.length || (bounds.floor !== null && bounds.floor > buckets.at(-1)!.upper)
          || (bounds.ceiling !== null && bounds.ceiling < buckets[0].lower);
        return { ...view, type: 'search', decisions: [],
          eligible_count: outside ? 0 : buckets.reduce((total, bucket) => total + bucket.count, 0),
          metadata: {},
          filters: [{ control_id: 'floor', label, groups: [], values: [], range: { buckets } },
            { control_id: 'order', label: 'Order', groups: [], values: [],
              inferred_values: order === (resetValue ?? 'last')
                ? [{ value: resetValue ? 'last' : 'first', label: resetValue ? 'Last' : 'First', count: 3 }] : [] }],
        };
      });
      return fulfillComparisonStream(route, { runs, views, default_view_ids: ['baseline', 'treatment'], response: {} });
    }
    return route.abort();
  });
  await page.goto('http://demo.test/?example=0');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  return { requests, edits, errors };
}

test('range pairs use algorithm-specific histograms, save atomically and round-trip through shared links', async ({ page }) => {
  const { requests, edits, errors } = await mockRangeDemo(page);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const treatment = page.locator('.gridPanel[data-view-id="treatment"]');
  await expect(baseline.locator('.filterChip:visible')).toHaveCount(2);
  await baseline.getByRole('button', { name: /^Price\b/ }).click();
  const menu = baseline.locator('.filterPopover:visible');
  const lower = menu.getByRole('slider', { name: 'Minimum Price' });
  const upper = menu.getByRole('slider', { name: 'Maximum Price' });
  await expect(lower).toHaveAttribute('min', '1000');
  await expect(upper).toHaveAttribute('max', '5000');
  await expect(menu.locator('.rangeBucket').first()).toHaveAttribute('title', /: 4$/);
  await lower.press('ArrowRight');
  await upper.press('ArrowLeft');
  await expect(menu.getByRole('spinbutton', { name: 'Minimum Price' })).toHaveValue('10.01');
  await expect(menu.getByRole('spinbutton', { name: 'Maximum Price' })).toHaveValue('49.99');
  await menu.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ baseline: ['floor=10.01', 'ceiling=49.99'] });
  await expect(treatment.getByRole('button', { name: /^Price\b/ })).toHaveText('Price');

  await baseline.getByRole('button', { name: /^Price:/ }).click();
  await menu.getByRole('spinbutton', { name: 'Minimum Price' }).fill('60.25');
  await menu.getByRole('spinbutton', { name: 'Maximum Price' }).fill('80.5');
  await menu.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(edits.filter(values => values.some(value => value.startsWith('floor='))).at(-1))
    .toEqual(['floor=60.25', 'ceiling=80.5']);
  await expect(baseline.locator('.runSummary')).toContainText('0 eligible');
  await page.reload();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await baseline.getByRole('button', { name: /^Price:/ }).click();
  await expect(menu.getByRole('spinbutton', { name: 'Minimum Price' })).toHaveValue('60.25');
  await expect(lower).toHaveAttribute('min', '1000');
  await expect(upper).toHaveAttribute('max', '5000');
  await expect(menu.locator('.rangeBucket.outside')).toHaveCount(2);
  await menu.getByRole('button', { name: 'Clear', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ baseline: ['floor=', 'ceiling='] });
  await expect(baseline.getByRole('button', { name: /^Price\b/ })).toHaveText('Price');

  await treatment.getByRole('button', { name: /^Price\b/ }).click();
  await expect(treatment.getByRole('slider', { name: 'Minimum Price' })).toHaveAttribute('min', '2000');
  await expect(treatment.getByRole('slider', { name: 'Maximum Price' })).toHaveAttribute('max', '8000');
  await expect(treatment.locator('.rangeBucket').last()).toHaveAttribute('title', /: 7$/);
  expect(errors).toEqual([]);
});

test('non-price ranges support dragging and every filter, including single selects, resets when the query changes', async ({ page }) => {
  const { requests, errors } = await mockRangeDemo(page, null);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  await baseline.getByRole('button', { name: /^Weight\b/ }).click();
  const menu = baseline.locator('.filterPopover:visible');
  const lower = menu.getByRole('slider', { name: 'Minimum Weight' });
  const upper = menu.getByRole('slider', { name: 'Maximum Weight' });
  const box = (await lower.boundingBox())!;
  await page.mouse.move(box.x + 10, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + 10 + (box.width - 20) * 0.4, box.y + box.height / 2, { steps: 10 });
  await page.mouse.up();
  expect(Number(await lower.inputValue())).toBeGreaterThan(20);
  expect(Number(await lower.inputValue())).toBeLessThan(30);
  await lower.press('End');
  await upper.press('Home');
  await expect(lower).toHaveValue('50');
  await expect(upper).toHaveValue('50');
  await menu.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);

  await page.locator('#control-query').fill('constant');
  await page.locator('#control-query').press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ baseline: ['floor=', 'ceiling=', 'order=first'] });
  await expect(baseline.getByRole('button', { name: /^Weight\b/ })).toHaveText('Weight');
  await baseline.getByRole('button', { name: /^Weight\b/ }).click();
  await expect(lower).toBeDisabled();
  await expect(upper).toBeDisabled();
  await expect(menu.locator('.rangeSummary')).not.toContainText('NaN');
  await baseline.getByRole('button', { name: /^Weight\b/ }).click();

  await page.locator('#control-query').fill('empty');
  await page.locator('#control-query').press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await baseline.getByRole('button', { name: /^Weight\b/ }).click();
  await expect(menu).toContainText('No values available for the current filters.');
  await expect(menu.getByRole('slider')).toHaveCount(0);
  await menu.getByRole('button', { name: 'Clear', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(baseline.getByRole('button', { name: /^Weight\b/ })).toHaveText('Weight');
  expect(errors).toEqual([]);
});

test('inferred single selection and declared dependent resets are generic', async ({ page }) => {
  const { requests, errors } = await mockRangeDemo(page);
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  await expect(baseline.getByRole('button', { name: 'Order: First' })).toBeVisible();
  await baseline.getByRole('button', { name: /^Price\b/ }).click();
  const menu = baseline.locator('.filterPopover:visible');
  await menu.getByRole('spinbutton', { name: 'Minimum Price' }).fill('15');
  await menu.getByRole('spinbutton', { name: 'Maximum Price' }).fill('40');
  await menu.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);

  await baseline.getByRole('button', { name: 'Order: First' }).click();
  await expect(menu.getByRole('button', { name: 'First', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(menu.getByRole('button', { name: 'Last', exact: true })).toHaveAttribute('aria-pressed', 'false');
  await menu.getByRole('button', { name: 'First', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect(requests.at(-1)?.view_controls).toEqual({ baseline: ['floor=', 'ceiling=', 'order=first'] });
  await expect(baseline.getByRole('button', { name: /^Price\b/ })).toHaveText('Price');
  expect(errors).toEqual([]);
});

test('inferred single selection is visibly selected and can be cleared without showing its reset value', async ({ page }) => {
  const { requests, errors } = await mockRangeDemo(page, 'EUR', 'infer');
  const baseline = page.locator('.gridPanel[data-view-id="baseline"]');
  const chip = baseline.getByRole('button', { name: 'Order: Last' }).locator('..');
  await expect(chip).toHaveClass(/active/);
  await chip.getByRole('button', { name: 'Order: Last' }).click();
  const menu = baseline.locator('.filterPopover:visible');
  await expect(menu.getByRole('button', { name: 'Last', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await expect(menu.getByText('infer')).toHaveCount(0);
  await menu.getByRole('button', { name: 'Clear', exact: true }).click();
  const cleared = baseline.locator('.filterChip > button').filter({ hasText: /^Order$/ });
  await expect(cleared.locator('..')).not.toHaveClass(/active/);
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect([...requests.at(-1)!.view_controls!.baseline].sort()).toEqual(['ceiling=', 'floor=', 'order=none']);
  await expect(cleared.locator('..')).not.toHaveClass(/active/);

  await cleared.click();
  await expect(menu.getByRole('button', { name: 'First', exact: true })).toHaveAttribute('aria-pressed', 'false');
  await expect(menu.getByRole('button', { name: 'Last', exact: true })).toHaveAttribute('aria-pressed', 'false');
  await menu.getByRole('button', { name: 'First', exact: true }).click();
  await expect(page.locator('#status')).toHaveText(/^OK/);
  await expect(baseline.getByRole('button', { name: 'Order: First' }).locator('..')).toHaveClass(/active/);

  await page.locator('#control-query').fill('other');
  await page.locator('#control-query').press('Enter');
  await expect(page.locator('#status')).toHaveText(/^OK/);
  expect([...requests.at(-1)!.view_controls!.baseline].sort()).toEqual(['ceiling=', 'floor=', 'order=infer']);
  await expect(baseline.getByRole('button', { name: 'Order: Last' }).locator('..')).toHaveClass(/active/);
  expect(errors).toEqual([]);
});

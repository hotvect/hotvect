import { test, expect } from '@playwright/test';
import { openSection } from './helpers';

test.describe('example browsing', () => {
  test('shows example count and renders the returned list', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    await expect(page.locator('#matches .match').first()).toBeVisible();

    const api = await (await page.request.get('/api/demo/examples?limit=100')).json();
    const shown = (api.examples as Array<unknown>).length;

    await expect(page.locator('#matchesTitle')).toContainText('Examples (');
    await expect(page.locator('#matches .match')).toHaveCount(shown);
    await expect(page.getByRole('dialog', { name: 'Examples', exact: true })).toBeVisible();
    await expect(page.locator('#matches .match .secondary').first()).not.toBeEmpty();
  });

  test('filters examples by id or request preview', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    const api = await (await page.request.get('/api/demo/examples?limit=100')).json();
    const examples = api.examples as Array<{ example_id: string }>;
    expect(examples.length).toBeGreaterThan(0);

    await page.getByRole('searchbox', { name: 'Search examples' }).fill(examples[0].example_id);
    await expect(page.locator('#matches .match')).toHaveCount(1);
    await expect(page.locator('#matches .match').first()).toContainText(examples[0].example_id);
    await expect(page.locator('#matchesTitle')).toContainText(`1/${examples.length}`);

    await page.getByRole('searchbox', { name: 'Search examples' }).fill('');
    await expect(page.locator('#matches .match')).toHaveCount(examples.length);
  });

  test('selects an example without shrinking the comparison or changing algorithms', async ({ page }) => {
    await page.goto('/');
    await expect(page.locator('#status')).toHaveText('OK');
    const bounds = await page.locator('#grids').boundingBox();
    const viewIds = await page.locator('.viewSelect').evaluateAll(selects =>
      selects.map(select => (select as HTMLSelectElement).value));
    await expect(page.locator('#examplesDetails')).toBeHidden();
    await expect(page.locator('#inputTools')).toBeHidden();
    await openSection(page, 'examplesDetails');
    expect(await page.locator('#grids').boundingBox()).toEqual(bounds);
    await expect(page.locator('#exampleQuery')).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(page.locator('#examplesDetails')).toBeHidden();
    await expect(page.locator('#currentExample')).toBeFocused();
    await openSection(page, 'examplesDetails');
    const matches = page.locator('#matches .match');
    const next = matches.nth(1);
    const name = await next.locator('.primary').innerText();
    await next.click();
    await expect(page.locator('#currentExample')).toContainText(name);
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(page.locator('#examplesDetails')).toBeHidden();
    expect(await page.locator('.viewSelect').evaluateAll(selects =>
      selects.map(select => (select as HTMLSelectElement).value))).toEqual(viewIds);
    await expect(page.locator('#grids .grid').first()).toBeVisible();
    await openSection(page, 'inputTools');
    await expect(page.locator('#inputTools')).toBeVisible();
    expect(await page.locator('#grids').boundingBox()).toEqual(bounds);
    await page.mouse.click(4, 4);
    await expect(page.locator('#inputTools')).toBeHidden();
  });

  test('compares one algorithm across two examples and switches each pane independently', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto('/');
    await expect(page.locator('#status')).toHaveText('OK');
    const columns = page.locator('.gridPanel');
    const viewIds = () => columns.evaluateAll(nodes => nodes.map(node => (node as HTMLElement).dataset.viewId));
    const [first, second] = await viewIds();
    expect(second).not.toBe(first);
    const leftExampleButton = page.getByRole('button', { name: 'Left example' });
    const rightExampleButton = page.getByRole('button', { name: 'Right example' });
    await expect(leftExampleButton).toHaveText('Example: alpha-example');
    await expect(rightExampleButton).toHaveText('Example: alpha-example');

    await rightExampleButton.click();
    await page.locator('#matches .match[data-example-index="1"]').click();
    await expect(rightExampleButton).toHaveText('Example: beta-example');
    await expect(page.locator('#status')).toHaveText('OK');
    await columns.nth(1).locator('.viewSelect').selectOption(first!);
    await expect.poll(viewIds).toEqual([first, first]);
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(columns.nth(0).locator('.card')).toHaveCount(3);
    await expect(columns.nth(1).locator('.card')).toHaveCount(1);
    await expect(columns.nth(1).locator('.card')).toContainText('B-001');
    expect(new URL(page.url()).searchParams.get('compare_example')).toBe('1');

    await openSection(page, 'inspector');
    await expect(page.locator('#compareInputJson')).toContainText('beta');
    await page.locator('#compare-control-query').fill('gamma');
    await page.locator('#compare-control-query').press('Enter');
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(page.locator('#compareInputJson')).toContainText('gamma');

    await rightExampleButton.click();
    await page.locator('#matches .match[data-example-index="0"]').click();
    await expect(rightExampleButton).toHaveText('Example: alpha-example');
    await expect(page.locator('#status')).toHaveText('OK');
    expect(new URL(page.url()).searchParams.has('compare_example')).toBe(false);
    expect(errors).toEqual([]);
  });
});

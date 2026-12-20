import { test, expect } from '@playwright/test';
import { openSection } from './helpers';

async function getBackgroundColor(locator: import('@playwright/test').Locator) {
  return await locator.evaluate((el) => getComputedStyle(el).backgroundColor);
}

type EditableScalar = string | number | boolean;

function pickEditableTopLevelField(obj: Record<string, unknown>): { key: string; value: EditableScalar } {
  const entries = Object.entries(obj);
  for (const [key, value] of entries) {
    if (!key) continue;
    if (typeof value === 'string' && value.length > 0 && value.length <= 120) return { key, value };
  }
  for (const [key, value] of entries) {
    if (!key) continue;
    if (typeof value === 'number' && Number.isFinite(value)) return { key, value };
    if (typeof value === 'boolean') return { key, value };
  }
  throw new Error('No editable top-level scalar field found in example JSON');
}

test.describe('demo UI interactions', () => {
  test('runs a declared query control through the server', async ({ page }) => {
    await page.goto('/');
    await expect(page.locator('#status')).toHaveText('OK');

    const primaryInput = page.getByRole('textbox', { name: 'Query', exact: true });
    await expect(primaryInput).toBeVisible();
    await expect(primaryInput).toHaveValue('alpha');
    await expect(page.locator('label[for="control-query"]')).toHaveAttribute('title', '/shared/query');

    await primaryInput.fill('new input value');
    await expect(page.locator('#status')).toHaveText('Edited · run to refresh');
    await expect(page.locator('#inputJson')).toContainText('new input value');

    await primaryInput.press('Enter');
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(page.locator('#run')).toBeDisabled();
    await expect(primaryInput).toHaveValue('new input value');
  });

  test('ignores a compare response superseded by a newer run', async ({ page }) => {
    await page.goto('/');
    await expect(page.locator('#status')).toHaveText('OK');

    let calls = 0;
    let firstStarted!: () => void;
    const first = new Promise<void>((resolve) => { firstStarted = resolve; });
    let releaseStale!: () => void;
    const release = new Promise<void>((resolve) => { releaseStale = resolve; });
    let staleDelivered!: () => void;
    const stale = new Promise<void>((resolve) => { staleDelivered = resolve; });
    await page.route('**/api/demo/compare-stream', async (route) => {
      const call = ++calls;
      const response = await route.fetch();
      if (call !== 1) {
        await route.fulfill({ response });
        return;
      }
      const lines = (await response.text()).trimEnd().split('\n');
      const body = JSON.parse(lines[0]);
      body.response = { stale_marker: true };
      firstStarted();
      await release;
      lines[0] = JSON.stringify(body);
      await route.fulfill({ response, body: lines.join('\n') + '\n' });
      staleDelivered();
    });

    const primaryInput = page.getByRole('textbox', { name: 'Query', exact: true });
    await primaryInput.fill('first');
    await primaryInput.press('Enter');
    await first;
    await primaryInput.fill('second');
    await primaryInput.press('Enter');
    await expect.poll(() => calls).toBe(2);
    await expect(page.locator('#status')).toHaveText(/^OK/);
    releaseStale();
    await stale;
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => resolve(null))));

    expect(calls).toBe(2);
    await expect(page.locator('#status')).toHaveText(/^OK/);
    await expect(page.locator('#raw')).not.toContainText('stale_marker');
    await expect(page.locator('#run')).toBeDisabled();
  });

  for (const change of ['edit', 'reset']) {
    test(`keeps ${change} pending when a response for the previous input arrives`, async ({ page }) => {
      await page.goto('/');
      await expect(page.locator('#status')).toHaveText('OK');
      let started!: () => void;
      const requestStarted = new Promise<void>(resolve => { started = resolve; });
      let release!: () => void;
      const held = new Promise<void>(resolve => { release = resolve; });
      let delivered!: () => void;
      const responseDelivered = new Promise<void>(resolve => { delivered = resolve; });
      await page.route('**/api/demo/compare-stream', async route => {
        const response = await route.fetch();
        const lines = (await response.text()).trimEnd().split('\n');
        const body = JSON.parse(lines[0]);
        body.response = { stale_marker: true };
        started();
        await held;
        lines[0] = JSON.stringify(body);
        await route.fulfill({ response, body: lines.join('\n') + '\n' });
        delivered();
      });
      const input = page.getByRole('textbox', { name: 'Query', exact: true });
      await input.fill('submitted');
      await input.press('Enter');
      await requestStarted;
      if (change === 'edit') await input.fill('not yet submitted');
      else await page.locator('#clearOverride').click();
      await expect(page.locator('#run')).toBeEnabled();
      release();
      await responseDelivered;
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await expect(page.locator('#run')).toBeEnabled();
      await expect(page.locator('#status')).toHaveText(/run to refresh/);
      await expect(page.locator('#raw')).not.toContainText('stale_marker');
    });
  }

  test('reports a missing declared control rather than silently changing the workflow', async ({ page }) => {
    await page.route('**/api/demo/examples/1', async route => {
      const response = await route.fetch();
      const body = await response.json();
      delete body.json.shared.query;
      await route.fulfill({ response, json: body });
    });
    await page.goto('/');
    await expect(page.locator('#control-query')).toHaveValue('alpha');
    await openSection(page, 'examplesDetails');
    await page.locator('#matches .match').nth(1).click();
    await expect(page.locator('#requestControlsError')).toContainText('/shared/query must hold text');
    await expect(page.locator('#run')).toBeDisabled();
  });

  test('uses the Hotvect docsite light palette', async ({ page }) => {
    await page.goto('/');

    await expect(page.locator('#examplesDetails')).toBeHidden();
    await openSection(page, 'examplesDetails');
    await expect(await getBackgroundColor(page.locator('#examplesDetails'))).toBe('rgb(255, 255, 255)');
    await expect(page.locator('#io')).toBeHidden();
    await openSection(page, 'inspector');
    await expect(page.locator('#io')).toBeVisible();
    await expect(page.locator('#grids .grid').first()).toBeVisible();

    await expect(await getBackgroundColor(page.locator('body'))).toBe('rgb(251, 250, 247)');
    await expect(await getBackgroundColor(page.locator('#io'))).toBe('rgb(240, 237, 231)');

    await openSection(page, 'examplesDetails');
    const matches = page.locator('#matches .match');
    await expect(matches.first()).toBeVisible();
    const count = await matches.count();
    await matches.nth(count > 1 ? 1 : 0).click();

    await expect(page.locator('#status')).toHaveText('OK');

    const firstCard = page.locator('#grids .card').first();
    await expect(firstCard).toBeVisible();
    await expect(await getBackgroundColor(firstCard)).toBe('rgb(255, 255, 255)');
  });

  test('opens effective algorithm definition and parameter metadata from column details', async ({ page }) => {
    await page.goto('/');

    const details = page.getByLabel('Left column details');
    const algoTrigger = page.getByRole('button', { name: 'Algorithm definition' });
    const parameterTrigger = page.getByRole('button', { name: 'Parameter metadata' });
    await details.click();
    await expect(page.locator('.columnInfo[open] .columnInfoPanel')).toContainText('demo-ranker@');

    await algoTrigger.click();
    await expect(page.locator('#runtimeMetadataModal')).toHaveAttribute('aria-hidden', 'false');
    await expect(page.locator('#runtimeMetadataModalTitle')).toHaveText('Effective algorithm definition');
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('algorithm_name');
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('demo-ranker');

    await page.locator('#runtimeMetadataModalClose').click();
    await expect(page.locator('#runtimeMetadataModal')).toHaveAttribute('aria-hidden', 'true');
    await expect(details).toBeFocused();

    await details.click();
    await parameterTrigger.click();
    await expect(page.locator('#runtimeMetadataModalTitle')).toHaveText('Parameter metadata');
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('parameter_id');
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('e2e-local');

    await page.keyboard.press('Escape');
    await expect(page.locator('#runtimeMetadataModal')).toHaveAttribute('aria-hidden', 'true');
    await expect(details).toBeFocused();
  });

  test('updates column details and runtime metadata for the selected baseline', async ({ page }) => {
    await page.goto('/');

    const baselineSelect = page.getByRole('combobox', { name: 'Left result view' });
    await expect(baselineSelect).toBeVisible();
    await expect(baselineSelect.locator('option')).toHaveCount(2);
    const secondRuntimeId = await baselineSelect.locator('option').nth(1).getAttribute('value');
    expect(secondRuntimeId).toBeTruthy();

    await baselineSelect.selectOption(secondRuntimeId!);
    await expect(page.locator('#status')).toHaveText('OK');
    const details = page.getByLabel('Left column details');
    await details.click();
    await expect(page.locator('.columnInfo[open] .columnInfoPanel')).toContainText('e2e-local-2');

    await page.getByRole('button', { name: 'Parameter metadata' }).click();
    await expect(page.locator('#runtimeMetadataModalSubtitle')).toHaveText(secondRuntimeId!);
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('e2e-local-2');
    await page.keyboard.press('Escape');

    await details.click();
    await page.getByRole('button', { name: 'Algorithm definition' }).click();
    await expect(page.locator('#runtimeMetadataModalSubtitle')).toHaveText(secondRuntimeId!);
    await expect(page.locator('#runtimeMetadataModalJson')).toContainText('demo-ranker');
  });

  test('renders embedded action images without expanding their payload in metadata', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');

    const firstExample = page.locator('#matches .match').first();
    await expect(firstExample).toBeVisible();
    await firstExample.click();
    await expect(page.locator('#status')).toHaveText('OK');

    const firstCard = page.locator('#grids .card').first();
    await expect(firstCard).toBeVisible();
    await expect(firstCard.locator('.thumb')).toHaveCSS('background-image', /data:image\/png;base64/);
    await firstCard.click();

    await expect(page.locator('#actionModal')).toHaveAttribute('aria-hidden', 'false');
    const image = page.locator('#actionModalImage');
    await expect(image).toBeVisible();
    await expect.poll(() => image.evaluate((element) => (element as HTMLImageElement).naturalWidth)).toBe(1);
    await expect(page.locator('#actionModalJson')).toContainText('data:image/png;base64,…');
    await expect(page.locator('#actionModalJson')).toContainText('CC0-1.0');
    await expect(page.locator('#actionModalJson')).not.toContainText('iVBORw0KGgo');
  });

  test('edit a JSON path and reset', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    await expect(page.locator('#matches .match').first()).toBeVisible();

    const matches = page.locator('#matches .match');
    const first = matches.first();
    const exampleIndexAttr = await first.getAttribute('data-example-index');
    expect(exampleIndexAttr).toBeTruthy();
    const exampleIndex = Number(exampleIndexAttr);
    await first.click();
    await expect(page.locator('#status')).toHaveText('OK');

    const example = await (await page.request.get(`/api/demo/examples/${exampleIndex}`)).json();
    const { key, value } = pickEditableTopLevelField(example.json);
    const path = `.${key}`;
    const newValue: EditableScalar =
      typeof value === 'string' ? `__pw_changed__${key}` : typeof value === 'number' ? value + 1 : !value;

    await openSection(page, 'advancedDetails');
    await page.evaluate((k) => {
      const el = document.getElementById('pathQuery');
      if (!(el instanceof HTMLInputElement)) throw new Error('missing #pathQuery');
      el.value = k;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }, key);
    await page.locator(`#pathMatches .pathMatch[data-path="${path}"]`).click();

    await page.locator('#overrideText').fill(JSON.stringify(newValue));
    await expect(page.locator('#status')).toHaveText('Edited · run to refresh');
    await page.locator('#run').click();
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(page.locator('#inputJson')).toContainText(String(newValue));

    await page.locator('#clearOverride').click();
    await expect(page.locator('#inputJson')).toContainText(String(value));
    await expect(page.locator('#inputJson')).not.toContainText(String(newValue));
    await expect(page.locator('#status')).toHaveText('Reset · run to refresh');
  });

  test('edits a field inside the candidate array', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    const firstExample = page.locator('#matches .match').first();
    await expect(firstExample).toBeVisible();
    await firstExample.click();
    await expect(page.locator('#status')).toHaveText('OK');

    await openSection(page, 'advancedDetails');
    await page.locator('#pathQuery').fill('.actions[0].label');
    const candidateLabelPath = page.locator('#pathMatches .pathMatch[data-path=".actions[0].label"]');
    await expect(candidateLabelPath).toBeVisible();
    await candidateLabelPath.click();
    await page.locator('#overrideText').fill('"Edited candidate label"');
    await page.locator('#run').click();

    await expect(page.locator('#status')).toHaveText('OK');
    await expect(page.locator('#inputJson')).toContainText('Edited candidate label');
  });

  test('uses native buttons for examples, paths, and result cards', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    const firstExample = page.locator('#matches .match').first();
    await expect(firstExample).toBeVisible();
    await expect(firstExample).toHaveJSProperty('tagName', 'BUTTON');
    await firstExample.click();
    await expect(page.locator('#status')).toHaveText('OK');

    await expect(page.locator('#pathMatches .pathMatch').first()).toHaveJSProperty('tagName', 'BUTTON');
    await expect(page.locator('#grids .card').first()).toHaveJSProperty('tagName', 'BUTTON');
  });

  test('selecting "." keeps editing disabled and persists across examples', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    const matches = page.locator('#matches .match');
    await expect(matches.first()).toBeVisible();

    await matches.first().click();
    await openSection(page, 'advancedDetails');
    await expect(page.locator('#pathMatches .pathMatch').first()).toBeVisible();

    await page.locator('#pathMatches .pathMatch[data-path="."]').click();
    await expect(page.locator('#overrideText')).toBeDisabled();
    await expect(page.locator('#pathHint')).toContainText('Selected . (root)');

    const count = await matches.count();
    if (count > 1) {
      await openSection(page, 'examplesDetails');
      await matches.nth(1).click();
      await expect(page.locator('#overrideText')).toBeDisabled();
    }
  });

  test('typing in the path filter does not clear the selected path', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    const matches = page.locator('#matches .match');
    await expect(matches.first()).toBeVisible();
    const first = matches.first();
    const exampleIndexAttr = await first.getAttribute('data-example-index');
    expect(exampleIndexAttr).toBeTruthy();
    const exampleIndex = Number(exampleIndexAttr);
    await first.click();
    await expect(page.locator('#status')).toHaveText('OK');

    const example = await (await page.request.get(`/api/demo/examples/${exampleIndex}`)).json();
    const { key } = pickEditableTopLevelField(example.json);
    const path = `.${key}`;

    await openSection(page, 'advancedDetails');
    await page.evaluate((k) => {
      const el = document.getElementById('pathQuery');
      if (!(el instanceof HTMLInputElement)) throw new Error('missing #pathQuery');
      el.value = k;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }, key);
    await page.locator(`#pathMatches .pathMatch[data-path="${path}"]`).click();
    await expect(page.locator('#pathHint')).toContainText(`Selected ${path}`);

    await page.locator('#overrideText').fill('"draft-value"');
    await expect(page.locator('#status')).toHaveText('Edited · run to refresh');

    await page.evaluate(() => {
      const el = document.getElementById('pathQuery');
      if (!(el instanceof HTMLInputElement)) throw new Error('missing #pathQuery');
      el.value = 'relevance';
      el.dispatchEvent(new Event('input', { bubbles: true }));
    });

    await expect(page.locator('#pathHint')).toContainText(`Selected ${path}`);
    await expect(page.locator('#overrideText')).toHaveValue('"draft-value"');
    await expect(page.locator('#pathHint')).not.toContainText('Matches:');
  });

  test('invalid JSON value shows an error', async ({ page }) => {
    await page.goto('/');
    await openSection(page, 'examplesDetails');
    await expect(page.locator('#matches .match').first()).toBeVisible();

    const first = page.locator('#matches .match').first();
    const exampleIndexAttr = await first.getAttribute('data-example-index');
    expect(exampleIndexAttr).toBeTruthy();
    const exampleIndex = Number(exampleIndexAttr);
    await first.click();
    await expect(page.locator('#status')).toHaveText('OK');

    const example = await (await page.request.get(`/api/demo/examples/${exampleIndex}`)).json();
    const { key } = pickEditableTopLevelField(example.json);
    const path = `.${key}`;

    await openSection(page, 'advancedDetails');
    await page.evaluate((k) => {
      const el = document.getElementById('pathQuery');
      if (!(el instanceof HTMLInputElement)) throw new Error('missing #pathQuery');
      el.value = k;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }, key);
    await page.locator(`#pathMatches .pathMatch[data-path="${path}"]`).click();

    await page.locator('#overrideText').fill('"unterminated');
    await page.locator('#run').click();

    await expect(page.locator('#pathHint')).toBeVisible();
    await expect(page.locator('#pathHint')).toContainText('Value is not valid JSON');
    await expect(page.locator('#status')).toHaveText('Error');
  });
});

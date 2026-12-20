import { test, expect } from '@playwright/test';
import { openSection } from './helpers';

test('loads, selects an example, and renders cards', async ({ page }) => {
  await page.goto('/');

  await expect(page).toHaveTitle('Demo');

  await openSection(page, 'examplesDetails');
  const matches = page.locator('#matches .match');
  await expect(matches.first()).toBeVisible();

  const count = await matches.count();
  const example = matches.nth(count > 1 ? 1 : 0);
  await example.click();

  await expect(page.locator('#status')).toHaveText('OK', { timeout: 15000 });
  await expect(page.locator('#comparisonHeader')).toHaveCount(0);
  await expect(page.getByRole('combobox', { name: 'Left result view' })).toBeVisible();
  await expect(page.locator('#grids .columnRole').first()).toHaveText('Left');
  await expect(page.locator('#grids .badge, #grids .movementBadge')).toHaveCount(0);
  await expect(page.locator('#grids .grid').first()).toBeVisible();
  await expect(page.locator('#grids .gridPanel')).toHaveCount(2);
});

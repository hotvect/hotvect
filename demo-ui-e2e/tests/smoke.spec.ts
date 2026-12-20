import { test, expect } from '@playwright/test';
import { openSection } from './helpers';

test('loads without JS page errors and renders examples', async ({ page }) => {
  const pageErrors: Array<string> = [];
  page.on('pageerror', (err) => pageErrors.push(String(err)));

  await page.goto('/');

  await expect(page.locator('#grids .card').first()).toBeVisible();
  await openSection(page, 'examplesDetails');
  await expect(page.locator('#matches .match').first()).toBeVisible();
  expect(pageErrors).toEqual([]);
});


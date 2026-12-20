import type { Page, Route } from '@playwright/test';

export async function fulfillComparisonStream(route: Route, comparison: {
  runs: { view_id: string; type: string; suggestions?: unknown[] }[];
  views: unknown[];
  default_view_ids: string[];
  response: unknown;
}) {
  const lines: unknown[] = [];
  const runs = comparison.runs.map(run => {
    if (run.type !== 'interactive_search') return run;
    const { suggestions, ...results } = run;
    lines.push({ view_id: run.view_id, suggestions, additional_properties: {} });
    return { ...results, suggestions_pending: true };
  });
  return route.fulfill({ contentType: 'application/x-ndjson',
    body: [{ ...comparison, runs }, ...lines].map(line => JSON.stringify(line)).join('\n') + '\n' });
}

export async function openSection(page: Page, id: 'examplesDetails' | 'inputTools' | 'advancedDetails' | 'inspector') {
  if (id === 'advancedDetails') await openSection(page, 'inputTools');
  const details = page.locator(`#${id}`);
  if (id === 'examplesDetails' || id === 'inputTools') {
    if (!(await details.evaluate(element => element.matches(':popover-open')))) {
      await page.locator(`[popovertarget="${id}"]`).first().click();
    }
  } else if (!(await details.evaluate((element) => (element as HTMLDetailsElement).open))) {
    await details.locator(':scope > summary').click();
  }
}

import { test, expect } from '@playwright/test';
import { mkdirSync, readFileSync, writeFileSync, openSync, closeSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';

const require = createRequire(import.meta.url);
const { repoRoot, createFixtures, getFreePort, waitForOk, findBuiltJar, findBuiltPlainJar } =
  require('../scripts/run-e2e.cjs');

type Runtime = {
  algorithm_runtime_id: string;
  composition_path: string;
  slot_bindings: Record<string, string>;
  dependencies: { name: string; slot: boolean; algorithm_id: string }[];
};

test('compares two fixed compositions with two slots and keeps recorded assignments separate', async ({ page }, testInfo) => {
  test.setTimeout(60_000);
  const directory = testInfo.outputPath('fixture');
  mkdirSync(directory, { recursive: true });
  const { examplesDir, actionMetadataDir } = createFixtures(directory);
  const writeJson = (file: string, value: unknown) =>
    writeFileSync(file, JSON.stringify(value, null, 2) + '\n');
  const assignment = (variant: string, name: string) => ({
    variant_id: variant,
    algorithm: {
      hyperparameterized_algorithm_id: {
        algorithm_id: { algorithm_name: name, algorithm_version: '0.9.0' },
      },
      parameter_id: `recorded-${variant}`,
    },
  });
  const exampleFile = join(examplesDir, '01-alpha.json');
  const example = JSON.parse(readFileSync(exampleFile, 'utf8'));
  example.debug = JSON.stringify({
    slot_assignments: {
      primary: assignment('101', 'production-primary'),
      secondary: assignment('202', 'production-secondary'),
    },
  });
  example.actions.forEach((action: { recorded_rank: number }, index: number) => {
    action.recorded_rank = index;
  });
  writeJson(exampleFile, example);

  const root = repoRoot();
  const uiJar = findBuiltJar(join(root, 'hotvect-algorithm-demo', 'target'), 'hotvect-algorithm-demo-');
  const algoJar = findBuiltPlainJar(join(root, 'hotvect-integration-test', 'target'), 'hotvect-integration-test-');
  expect(uiJar, 'Build the demo JAR before running e2e').toBeTruthy();
  expect(algoJar, 'Build the integration-test JAR before running e2e').toBeTruthy();
  const parametersDirectory = join(directory, 'root-parameters');
  mkdirSync(join(parametersDirectory, 'demo-slot-ranker'), { recursive: true });
  writeJson(join(parametersDirectory, 'demo-slot-ranker', 'algorithm-parameters.json'), {
    algorithm_name: 'demo-slot-ranker', algorithm_version: '1.0.0',
    parameter_id: 'training_cutoff_time_20001101T000000Z-shared-root',
    ran_at: '2000-11-01T00:00:00Z', training_cutoff_time: '2000-11-01T00:00:00Z',
  });
  const rootParameters = join(directory, 'root-parameters.zip');
  execFileSync('zip', ['-qr', rootParameters, 'demo-slot-ranker'], { cwd: parametersDirectory });
  const algorithms = Object.fromEntries(
    ['demo-slot-ranker', 'demo-ranker', 'demo-ranker-reverse'].map(name =>
      [`${name}@1.0.0`, {
        jar_uri: pathToFileURL(algoJar).href,
        ...(name === 'demo-slot-ranker' ? { parameter: { uri: pathToFileURL(rootParameters).href } } : {}),
      }]),
  );
  const bindings = [
    { primary: 'demo-ranker@1.0.0', secondary: 'demo-ranker-reverse@1.0.0' },
    { primary: 'demo-ranker-reverse@1.0.0', secondary: 'demo-ranker@1.0.0' },
  ];
  const compositions = bindings.map((slot_bindings, index) => {
    const file = join(directory, `composition-${index + 1}.json`);
    writeJson(file, { root: 'demo-slot-ranker@1.0.0', algorithms, slot_bindings });
    return file;
  });
  const url = `http://127.0.0.1:${await getFreePort()}`;
  const args = [
    '-XX:ActiveProcessorCount=2', '-jar', uiJar,
    ...compositions.flatMap(file => ['--composition', file]),
    '--ui', '--source-path', examplesDir, '--action-metadata-path', actionMetadataDir,
    '--demo-sqlite-path', join(directory, 'demo.sqlite'),
    '--slot-assignments-json-path', '.debug__json.slot_assignments',
    '--host', '127.0.0.1', '--port', new URL(url).port,
  ];
  writeJson(testInfo.outputPath('launch.json'), { command: 'java', args });
  const log = openSync(testInfo.outputPath('server.log'), 'a');
  const server = spawn('java', args, { stdio: ['ignore', log, log] });
  closeSync(log);
  const browserErrors: string[] = [];
  page.on('pageerror', error => browserErrors.push(error.message));
  page.on('console', message => {
    if (message.type() === 'error') browserErrors.push(message.text());
  });

  try {
    await waitForOk(`${url}/api/metadata`, 30_000);
    const metadata = await (await page.request.get(`${url}/api/metadata`)).json();
    writeJson(testInfo.outputPath('metadata.json'), metadata);
    const runtimes: Runtime[] = metadata.runtimes;
    expect(runtimes).toHaveLength(2);
    expect(new Set(runtimes.map(runtime => runtime.algorithm_runtime_id)).size).toBe(2);
    const ordered = compositions.map(file => {
      const runtime = runtimes.find(item => item.composition_path === file);
      expect(runtime, file).toBeDefined();
      return runtime!;
    });
    ordered.forEach((runtime, index) => {
      expect(runtime.slot_bindings).toEqual(bindings[index]);
      expect(runtime.dependencies.map(dependency => [dependency.name, dependency.algorithm_id, dependency.slot]))
        .toEqual(Object.entries(bindings[index]).map(([slot, algorithm]) => [slot, algorithm, true]));
    });
    const viewIds = ordered.map(runtime => runtime.algorithm_runtime_id);
    const response = await page.request.post(`${url}/api/demo/compare`, {
      data: { example_index: 0, view_ids: viewIds },
    });
    expect(response.ok(), await response.text()).toBeTruthy();
    const compared = await response.json();
    writeJson(testInfo.outputPath('comparison.json'), compared);
    expect(compared.views.map((view: { view_id: string }) => view.view_id)).toContain('online.impression');
    expect(compared.runs.map((run: { title: string }) => run.title)).toEqual([
      'composition-1 · demo-slot-ranker@1.0.0 / training_cutoff_time_20001101T000000Z-shared-root',
      'composition-2 · demo-slot-ranker@1.0.0 / training_cutoff_time_20001101T000000Z-shared-root',
    ]);
    expect(compared.runs.map((run: { algorithm_runtime_id: string }) => run.algorithm_runtime_id)).toEqual(viewIds);
    expect(compared.runs.map((run: { decisions: { action_id: string; score: number }[] }) =>
      run.decisions.map(decision => [decision.action_id, decision.score]))).toEqual([
      [['A-001', 31], ['A-002', 22], ['A-003', 13]],
      [['A-003', 31], ['A-002', 22], ['A-001', 13]],
    ]);
    expect(compared.recorded_slot_assignments).toEqual([
      { slot: 'primary', variant_id: '101', algorithm_id: 'production-primary@0.9.0',
        hyperparameter_version: null, parameter_id: 'recorded-101' },
      { slot: 'secondary', variant_id: '202', algorithm_id: 'production-secondary@0.9.0',
        hyperparameter_version: null, parameter_id: 'recorded-202' },
    ]);

    await page.setViewportSize({ width: 1440, height: 1000 });
    const query = new URLSearchParams([['example', '0'], ...viewIds.map(id => ['view', id])]);
    await page.goto(`${url}/?${query}`);
    await expect(page.locator('#status')).toHaveText('OK');
    const columns = page.locator('#grids .gridPanel');
    await expect(columns).toHaveCount(2);
    await expect(columns.nth(0).locator('.card .id').first()).toHaveText('A-001');
    await expect(columns.nth(1).locator('.card .id').first()).toHaveText('A-003');
    await page.screenshot({ path: testInfo.outputPath('two-compositions-desktop.png') });

    for (let index = 0; index < 2; index++) {
      const column = columns.nth(index);
      await expect(column.locator('.viewSelect')).toHaveValue(viewIds[index]);
      await expect(column.locator('.viewSelect option:checked')).toContainText(`composition-${index + 1}`);
      await column.locator('.columnInfo > summary').click();
      const details = column.locator('.columnInfoPanel');
      await expect(details).toBeVisible();
      await expect(details).toContainText(`composition-${index + 1}.json`);
      for (const [slot, algorithm] of Object.entries(bindings[index])) {
        await expect(details.locator('dt', { hasText: `Slot ${slot}` }).locator('+ dd')).toHaveText(algorithm);
        const dependency = details.locator('.dependencyTree > li').filter({
          has: page.locator('.depName', { hasText: new RegExp(`^${slot}$`) }),
        });
        await expect(dependency.locator(':scope > .slotTag')).toHaveText('slot');
        await expect(dependency.locator(':scope > .depId')).toContainText(algorithm);
      }
      await page.screenshot({ path: testInfo.outputPath(`composition-${index + 1}-details.png`) });
      await column.getByRole('button', { name: 'Algorithm definition', exact: true }).click();
      await expect(page.locator('#runtimeMetadataModalSubtitle')).toHaveText(viewIds[index]);
      await expect(page.locator('#runtimeMetadataModalJson')).toContainText('scope');
      await page.keyboard.press('Escape');
    }

    await page.reload();
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(columns.nth(0).locator('.viewSelect')).toHaveValue(viewIds[0]);
    await expect(columns.nth(1).locator('.viewSelect')).toHaveValue(viewIds[1]);
    await columns.nth(0).locator('.card').first().click();
    await expect(page.locator('#actionModalRanks tbody tr')).toHaveCount(2);
    await expect(page.locator('#actionModalRanks tbody tr').nth(0)).toContainText('#0');
    await expect(page.locator('#actionModalRanks tbody tr').nth(1)).toContainText('#2');
    await page.keyboard.press('Escape');

    await page.setViewportSize({ width: 390, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    await page.screenshot({ path: testInfo.outputPath('two-compositions-mobile.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 1000 });
    const recordedResponse = page.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/demo/compare-stream' && response.request().method() === 'POST');
    await columns.nth(1).locator('.viewSelect').selectOption('online.impression');
    expect((await recordedResponse).ok()).toBeTruthy();
    await expect(page.locator('#status')).toHaveText('OK');
    await columns.nth(1).locator('.columnInfo > summary').click();
    const recorded = columns.nth(1).locator('.columnInfoPanel');
    await expect(recorded).toContainText('Served by (recorded)');
    await expect(recorded).toContainText('variant 101');
    await expect(recorded).toContainText('variant 202');
    await expect(recorded).toContainText('production-primary@0.9.0');
    await expect(recorded).toContainText('production-secondary@0.9.0');
    await expect(recorded).toContainText('Decoded with');
    await page.screenshot({ path: testInfo.outputPath('recorded-assignments.png') });

    await page.goto(`${url}/?example=1`);
    await expect(page.locator('#status')).toHaveText('OK');
    await expect(columns.nth(1).locator('option[value="online.impression"]')).toHaveCount(0);
    expect(browserErrors).toEqual([]);
    writeJson(testInfo.outputPath('verification.json'), {
      passed: true, viewIds, slotBindings: bindings,
      recordedAssignments: compared.recorded_slot_assignments, browserErrors,
    });
  } finally {
    if (server.exitCode === null) {
      const stopped = once(server, 'exit');
      server.kill('SIGTERM');
      await stopped;
    }
  }
});

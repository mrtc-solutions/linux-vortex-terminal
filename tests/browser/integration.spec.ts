import { test as base, expect, Page } from '@playwright/test';

const test = base.extend<{ browserHygiene: void }>({
  browserHygiene: [async ({ page }, use) => {
    const problems: string[] = [];
    page.on('pageerror', error => problems.push(`uncaught exception: ${error.message}`));
    page.on('console', message => {
      if (message.type() !== 'error') return;
      const text = message.text();
      // Chromium logs every non-2xx response as a console error. Several tests
      // deliberately answer with 500/503 to prove the app surfaces the failure,
      // so that browser-level notice is expected; application logging is not.
      if (/Failed to load resource/.test(text)) return;
      problems.push(`console error: ${text}`);
    });
    page.on('requestfailed', request => {
      const reason = request.failure()?.errorText ?? 'unknown';
      // A navigation or window close can legitimately cancel an in-flight
      // request; only genuine network failures are defects here.
      if (/ERR_ABORTED/.test(reason)) return;
      problems.push(`request failed: ${request.url()} (${reason})`);
    });
    await use();
    expect(problems, 'No uncaught exceptions, console errors, or failed requests').toEqual([]);
  }, { auto: true }],
});

// Real React app in Chromium. Only the sidecar is mocked: no host operations run.
async function boot(page: Page) {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    let data: unknown = {};
    if (path === '/api/conversations') data = route.request().method() === 'POST'
      ? { conversation: { id: 'new' } }
      : { conversations: [{ id: 'saved', title: 'Saved thread', status: 'active' }] };
    if (path === '/api/conversations/saved') data = { conversation: { id: 'saved' }, messages: [
      { id: 'm1', role: 'user', content: 'Previous question' },
      { id: 'm2', role: 'vortex', content: 'Previous observed answer' },
    ] };
    if (path === '/api/conversations/new') data = { conversation: { id: 'new' }, messages: [] };
    if (path === '/api/dependencies') data = { dependencies: { missing: [{ id: 'tool:test', title: 'Test tool', method: 'apt' }] } };
    if (path === '/api/dependencies/proposal') data = { install: { title: 'Test tool', method: 'apt', commands: ['apt install test'], plan_request: 'install test' } };
    if (path === '/api/dependencies/plan') data = { planned: true, plan: { id: 'p1', commands: [{ display: 'apt install test' }], approval_token: 'test-token' }, guardian: { decision: 'review', risk: 'high' } };
    await route.fulfill({ json: data });
  });
  // The app auto-opens the MISSING DEPENDENCIES window once per session.
  // These scenarios manage their own windows, so opt out for determinism
  // (the startup window itself is covered by the live acceptance suite).
  await page.addInitScript(() => {
    try { sessionStorage.setItem('vortex.deps-window-shown', '1'); } catch { /* */ }
  });
  await page.goto('/');
  await expect(page.getByTitle('Sidecar connected')).toBeVisible();
}
async function open(page: Page, label: string) {
  await page.getByTitle('Vortex Terminal start menu', { exact: true }).click();
  await page.getByRole('dialog', { name: 'VORTEX TERMINAL START MENU', exact: true })
    .getByRole('button', { name: new RegExp(`^${label} `) }).click();
}
const history = (page: Page) => page.getByRole('dialog', { name: 'CONVERSATIONS', exact: true });

test('resume and new keep visible transcript and next-turn context together', async ({ page }) => {
  await boot(page);
  await page.getByRole('button', { name: 'Tactical Map', exact: true }).click();
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(page.getByText('Previous observed answer', { exact: true })).toBeVisible();
  expect(await page.evaluate(() => localStorage.getItem('vortex.conversationId'))).toBe('saved');
  let context: unknown;
  await page.route('**/api/workspace/turn', async route => {
    context = route.request().postDataJSON().conversation_id;
    await route.fulfill({ json: { explanation: 'Context received', plan: {}, guardian: {} } });
  });
  await page.getByPlaceholder('Ask Vortex Terminal anything', { exact: false }).fill('check disk usage');
  await page.getByPlaceholder('Ask Vortex Terminal anything', { exact: false }).press('Enter');
  await expect.poll(() => context).toBe('saved');
  await expect(page.getByText(/Context received/)).toBeVisible();
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'New', exact: true }).click();
  await expect(history(page)).toHaveCount(0);
  await expect(page.getByText('Previous observed answer', { exact: true })).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem('vortex.conversationId'))).toBe('new');
});

test('failed resume preserves old context and displays the API error', async ({ page }) => {
  await boot(page);
  await page.evaluate(() => localStorage.setItem('vortex.conversationId', 'old'));
  await page.route('**/api/conversations/saved', route => route.fulfill({ status: 500, json: { error: { message: 'Cannot load thread' } } }));
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(history(page).getByText('Cannot load thread')).toBeVisible();
  expect(await page.evaluate(() => localStorage.getItem('vortex.conversationId'))).toBe('old');
});

test('Escape cancels inline rename without closing its window', async ({ page }) => {
  await boot(page); await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Rename', exact: true }).click();
  await history(page).getByLabel('Rename conversation').press('Escape');
  await expect(history(page)).toBeVisible();
  await expect(history(page).getByLabel('Rename conversation')).toHaveCount(0);
});

test('dependencies are reachable from Tools and plans require review', async ({ page }) => {
  const mutations: string[] = [];
  page.on('request', r => { if (r.method() === 'POST') mutations.push(new URL(r.url()).pathname); });
  await boot(page); await open(page, 'Tools');
  await page.getByRole('button', { name: 'Missing dependencies', exact: true }).click();
  await page.getByRole('button', { name: 'Review Test tool', exact: true }).click();
  await page.getByRole('button', { name: 'Create reviewed install plan', exact: true }).click();
  await expect(page.getByRole('dialog', { name: 'GUARDIAN PLAN REVIEW', exact: true })).toBeVisible();
  expect(mutations).toEqual(['/api/dependencies/plan']);
});

test('dependency errors are visible and refresh recovers', async ({ page }) => {
  await boot(page);
  await page.route('**/api/dependencies', route => route.fulfill({ status: 503, json: { error: { message: 'Inventory offline' } } }));
  await open(page, 'Dependencies');
  await expect(page.getByText('Inventory offline')).toBeVisible();
  await page.unroute('**/api/dependencies');
  await page.getByRole('button', { name: 'Refresh dependencies' }).click();
  await expect(page.getByRole('button', { name: 'Review Test tool' })).toBeVisible();
});

test('ninth popup does not evict the first; narrow windows remain on screen', async ({ page }) => {
  await boot(page);
  for (let i = 0; i < 9; i++) {
    await open(page, 'Tools');
    await page.getByRole('dialog', { name: 'TOOLS', exact: true }).last().getByLabel('Minimize window').click();
  }
  await expect(page.locator('[role="dialog"]')).toHaveCount(9);
  await page.setViewportSize({ width: 375, height: 667 });
  await page.getByTitle('Restore TOOLS', { exact: true }).last().click();
  const dialog = page.getByRole('dialog', { name: 'TOOLS', exact: true });
  const rect = await dialog.boundingBox();
  expect(rect).not.toBeNull();
  expect(rect!.x).toBeGreaterThanOrEqual(0);
  expect(rect!.x + rect!.width).toBeLessThanOrEqual(375);
  expect(rect!.y + rect!.height).toBeLessThanOrEqual(667);
  await dialog.getByLabel('Maximize window').click();
  await expect(dialog.getByLabel('Restore window')).toBeVisible();
});

test('narrow viewports keep every header target and the primary action reachable', async ({ page }) => {
  await boot(page);
  await page.setViewportSize({ width: 390, height: 844 });
  // The shell is w-screen/h-screen overflow-hidden, so anything that spills past
  // the viewport would be clipped with no document-level scrollbar to recover it.
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);

  // The Run action wraps onto its own line instead of being pushed off-screen.
  const run = page.getByTitle('Execute (Enter)');
  const runBox = await run.boundingBox();
  expect(runBox).not.toBeNull();
  expect(runBox!.x + runBox!.width).toBeLessThanOrEqual(390);
  expect(runBox!.y + runBox!.height).toBeLessThanOrEqual(844);

  // Header rows scroll horizontally rather than silently cutting their last item.
  const inViewport = (locator: ReturnType<Page['locator']>) => locator.evaluate(el => {
    const rect = el.getBoundingClientRect();
    return rect.left >= 0 && rect.right <= window.innerWidth;
  });

  const lastTab = page.locator('header nav button').last();
  await expect(lastTab).toHaveText('Agent Reach');
  await lastTab.evaluate(el => el.scrollIntoView({ block: 'nearest', inline: 'center' }));
  expect(await inViewport(lastTab), 'last navigation tab is reachable by scrolling').toBe(true);

  const dependencies = page.locator('header button', { hasText: 'Dependencies' }).first();
  await dependencies.evaluate(el => el.scrollIntoView({ block: 'nearest', inline: 'center' }));
  expect(await inViewport(dependencies), 'Dependencies button is reachable by scrolling').toBe(true);

  // Labels stay on one line, so the header keeps its intended height.
  const heights = await page.locator('header nav button').evaluateAll(nodes => nodes.map(n => n.getBoundingClientRect().height));
  expect(Math.max(...heights)).toBeLessThan(30);
});

test('navigation preserves a delayed turn and resume cannot change its context', async ({ page }) => {
  await boot(page);
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let requested = false;
  await page.route('**/api/workspace/turn', async route => {
    requested = true; await gate;
    await route.fulfill({ json: { explanation: 'Delayed operation result', plan: {}, guardian: {} } });
  });
  const input = page.getByPlaceholder('Ask Vortex Terminal anything', { exact: false });
  await input.fill('check disk usage'); await input.press('Enter');
  await expect.poll(() => requested).toBe(true);
  await page.getByRole('button', { name: 'Tactical Map', exact: true }).click();
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(history(page).getByText('Wait for the active operation before switching conversations.')).toBeVisible();
  release();
  await history(page).getByLabel('Close window').click();
  await page.getByRole('button', { name: 'Terminal', exact: true }).click();
  await expect(page.getByText(/Delayed operation result/)).toBeVisible();
});

test('titlebar dragging moves a window and clamps at screen edges', async ({ page }) => {
  await boot(page); await open(page, 'Tools');
  const dialog = page.getByRole('dialog', { name: 'TOOLS', exact: true });
  const title = dialog.getByText('TOOLS', { exact: true });
  const before = await dialog.boundingBox();
  const box = await title.boundingBox();
  await page.mouse.move(box!.x + 10, box!.y + 5);
  await page.mouse.down(); await page.mouse.move(5, 5); await page.mouse.up();
  const after = await dialog.boundingBox();
  expect(after!.x).toBeLessThan(before!.x);
  expect(after!.x).toBeGreaterThanOrEqual(16);
  expect(after!.y).toBeGreaterThanOrEqual(16);
});

test('an executing approval still blocks resume after its window is closed', async ({ page }) => {
  await boot(page);
  await open(page, 'Dependencies');
  await page.getByRole('button', { name: 'Review Test tool', exact: true }).click();
  await page.getByRole('button', { name: 'Create reviewed install plan', exact: true }).click();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let requested = false;
  await page.route('**/api/execute', async route => {
    requested = true; await gate;
    await route.fulfill({ status: 500, json: { error: { message: 'Test execution stopped' } } });
  });
  const approval = page.getByRole('dialog', { name: 'GUARDIAN PLAN REVIEW', exact: true });
  await approval.getByRole('button', { name: /APPROVE/ }).click();
  await expect.poll(() => requested).toBe(true);
  await approval.getByLabel('Close window').click();
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(history(page).getByText(/Close or finish the pending approval/)).toBeVisible();
  release();
});

test('model management sends reviewed API shapes and confirms downloads', async ({ page }) => {
  await boot(page);
  await page.route('**/api/models/gguf', route => route.fulfill({ json: { gguf: { files: [{ name: 'example.gguf' }] } } }));
  await page.route('**/api/ollama', route => route.fulfill({ json: { ollama: { installed: true, api_state: 'healthy' }, models: { items: [{ name: 'example:1b', installed: true }] } } }));
  const changes: { path: string; body: unknown }[] = [];
  await page.route('**/api/models/gguf/activate', async route => { changes.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() }); await route.fulfill({ json: {} }); });
  await page.route('**/api/ollama/models/pull', async route => { changes.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() }); await route.fulfill({ json: {} }); });
  await open(page, 'Models');
  const models = page.getByRole('dialog', { name: 'LOCAL AI / MODELS', exact: true });
  await models.getByRole('button', { name: 'Use example.gguf for primary', exact: true }).click();
  await expect.poll(() => changes.length).toBe(1);
  expect(changes[0].body).toEqual({ file: 'example.gguf', role: 'primary' });
  await models.getByLabel('Ollama model name').fill('example:1b');
  await models.getByRole('button', { name: 'Download named model' }).click();
  expect(changes).toHaveLength(1);
  await models.getByRole('button', { name: 'Confirm model change', exact: true }).click();
  await expect.poll(() => changes.length).toBe(2);
  expect(changes[1].body).toEqual({ name: 'example:1b', role: 'primary' });
});

test('native application controls use the preload bridge', async ({ page }) => {
  await page.addInitScript(() => {
    const w = window as unknown as { vortexWindow: unknown; nativeActions: string[] };
    w.nativeActions = [];
    w.vortexWindow = {
      getState: async () => ({ maximized: false }), onStateChange: () => () => {},
      minimize: () => w.nativeActions.push('minimize'),
      toggleMaximize: () => w.nativeActions.push('maximize'), close: () => w.nativeActions.push('close'),
    };
  });
  await boot(page);
  await page.getByLabel('Minimize application').click();
  await page.getByLabel('Maximize application').click();
  await page.getByLabel('Close application').click();
  expect(await page.evaluate(() => (window as unknown as { nativeActions: string[] }).nativeActions)).toEqual(['minimize', 'maximize', 'close']);
});

test('bounded agent mode exposes backend refusal honestly', async ({ page }) => {
  await boot(page);
  await page.route('**/api/agent/runs', async route => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ goal: 'identify this host', max_steps: 5 });
      await route.fulfill({ json: { run: { id: 'test-run', goal: 'identify this host', status: 'finished' }, events: [{ seq: 1, kind: 'refused', payload: { reason: 'No real model available' } }] } });
    } else await route.fulfill({ json: { runs: [] } });
  });
  await page.route('**/api/agent/runs/test-run', route => route.fulfill({ json: { run: { id: 'test-run', goal: 'identify this host', status: 'finished' }, events: [{ seq: 1, kind: 'refused', payload: { reason: 'No real model available' } }] } }));
  await open(page, 'Agent Mode');
  const agent = page.getByRole('dialog', { name: 'BOUNDED AGENT MODE' });
  await agent.getByLabel('Agent goal').fill('identify this host');
  await agent.getByRole('button', { name: 'Start bounded run' }).click();
  await expect(agent.getByText(/No real model available/)).toBeVisible();
  await expect(agent.getByRole('button', { name: 'Approve exact agent step' })).toHaveCount(0);
});

// ---- Local AI review of a finished command. It arrives after the command. ----
const REVIEW_TEXT = 'The disk is almost full.';
const operationWith = (review: Record<string, unknown>) => ({ operation: {
  id: 'op1', status: 'succeeded', commands: [{ display: 'df -h', status: 'succeeded', exit_code: 0, stdout: 'disk 91%' }],
  analysis: { local_ai: review },
} });
const running = { state: 'running', message: 'running', orchestration: { run_id: 'r', state: 'running' } };
const done = { state: 'responded', message: REVIEW_TEXT, orchestration: { run_id: 'r', mode: 'fast', reason: 'Test', models: [{ role: 'primary', model: 'm' }] } };

/** ``reply`` decides each poll: a review, or 'fail' for a transient error. */
async function runReviewedCommand(page: Page, reply: (poll: number) => Record<string, unknown> | 'fail') {
  await boot(page);
  await page.route('**/api/operations/op1/stream', route => route.fulfill({ status: 500, body: '' }));
  let polls = 0;
  await page.route('**/api/operations/op1', async route => {
    const next = reply(polls++);
    if (next === 'fail') await route.fulfill({ status: 503, json: { error: { message: 'busy' } } });
    else await route.fulfill({ json: operationWith(next) });
  });
  await page.route('**/api/workspace/turn', route => route.fulfill({ json: {
    explanation: 'Started', plan: { id: 'p', commands: [{ display: 'df -h' }] }, guardian: { decision: 'auto' }, operation: { id: 'op1', status: 'running' } } }));
  const input = page.getByPlaceholder('Ask Vortex Terminal anything', { exact: false });
  await input.fill('check disk usage'); await input.press('Enter');
  await expect(page.getByText(/disk 91%/)).toBeVisible();
}

test('a local AI review appears in the terminal after the command', async ({ page }) => {
  await runReviewedCommand(page, poll => (poll < 2 ? running : done));
  await expect(page.getByText(/Local AI review is running/)).toBeVisible();
  await expect(page.getByText(new RegExp(REVIEW_TEXT))).toBeVisible({ timeout: 15000 });
});

test('one failed status check does not lose the review', async ({ page }) => {
  await runReviewedCommand(page, poll => (poll === 0 ? running : poll < 3 ? 'fail' : done));
  await expect(page.getByText(new RegExp(REVIEW_TEXT))).toBeVisible({ timeout: 20000 });
});

test('a review that cannot be read is reported, not dropped', async ({ page }) => {
  await page.clock.install();
  await runReviewedCommand(page, poll => (poll === 0 ? running : 'fail'));
  await expect(page.getByText(/Local AI review is running/)).toBeVisible();
  const warning = page.getByText(/review could not be read/);
  for (let i = 0; i < 60 && !(await warning.count()); i++) {
    await page.clock.runFor(2000);
    await page.waitForTimeout(50); // let the mocked response arrive
  }
  await expect(warning).toBeVisible();
});

test('a resumed conversation shows the saved review', async ({ page }) => {
  await boot(page);
  await page.route('**/api/operations/op1', route => route.fulfill({ json: operationWith(done) }));
  await page.route('**/api/conversations/saved', route => route.fulfill({ json: { conversation: { id: 'saved' }, messages: [
    { id: 'm2', role: 'vortex', content: 'Done', meta: { operation_id: 'op1' } }] } }));
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(page.getByText(/disk 91%/)).toBeVisible();
  await expect(page.getByText(new RegExp(REVIEW_TEXT))).toBeVisible();
});

test('a late review stays out of another conversation', async ({ page }) => {
  let release = false;
  let served = false;
  await runReviewedCommand(page, () => { if (release) served = true; return release ? done : running; });
  await open(page, 'Conversations');
  await history(page).getByRole('button', { name: 'Resume', exact: true }).click();
  await expect(page.getByText('Previous observed answer', { exact: true })).toBeVisible();
  release = true;
  await expect.poll(() => served, { timeout: 10000 }).toBe(true);
  await page.waitForTimeout(500);
  await expect(page.getByText(new RegExp(REVIEW_TEXT))).toHaveCount(0);
});

test('a slow answer for an earlier run does not replace the selected run', async ({ page }) => {
  await boot(page);
  const row = (id: string, task: string) => ({ id, mode: 'fast', task_type: task, state: 'answered', source: 'operator', started_at: '2026-12-23T00:00:00Z' });
  const rows = [row('a', 'coding'), row('b', 'general')];
  let release = () => {};
  let held = false;
  const wait = new Promise<void>(resolve => { release = resolve; });
  let answeredA = false;
  await page.route('**/api/local-ai/runs**', async route => {
    const id = new URL(route.request().url()).pathname.split('/')[4];
    if (!id) return route.fulfill({ json: { runs: rows } });
    if (id === 'a') { held = true; await wait; }
    await route.fulfill({ json: { run: { ...rows.find(item => item.id === id), result: { answer: `answer of ${id}` } } } });
    if (id === 'a') answeredA = true;
  });
  await open(page, 'Local AI');
  await page.getByRole('tab', { name: 'Run', exact: true }).click();
  await page.getByRole('button', { name: /coding/ }).click();
  await expect.poll(() => held).toBe(true);
  await page.getByRole('button', { name: /· general ·/ }).click();
  await expect(page.getByText('answer of b')).toBeVisible();
  release();
  await expect.poll(() => answeredA).toBe(true);
  await page.waitForTimeout(500);
  await expect(page.getByText('answer of b')).toBeVisible();
  await expect(page.getByText('answer of a')).toHaveCount(0);
});

// ---------------------------------------------------------------------------
// Keyboard and accessibility regressions. These assert real focus behaviour in
// Chromium: windows take and return focus, Tab wraps inside a window, and the
// tablist/launcher grids expose a single tab stop driven by arrow keys.
// ---------------------------------------------------------------------------

const startMenu = (page: Page) => page.getByRole('dialog', { name: 'VORTEX TERMINAL START MENU', exact: true });

test('opening a window takes focus, Tab wraps inside it, and Escape returns focus', async ({ page }) => {
  await boot(page);
  const trigger = page.getByTitle('Vortex Terminal start menu', { exact: true });
  await trigger.focus();
  await trigger.press('Enter');
  const launcher = startMenu(page);
  await expect(launcher).toBeVisible();
  await expect(launcher, 'focus must move into the dialog that just opened').toBeFocused();

  // Tab from the last control stays inside the window.
  await launcher.getByRole('button', { name: /^About / }).focus();
  await page.keyboard.press('Tab');
  await expect(launcher.getByRole('button', { name: 'Minimize window' })).toBeFocused();

  // Shift+Tab from the first control wraps to the last.
  await page.keyboard.press('Shift+Tab');
  await expect(launcher.getByRole('button', { name: /^About / })).toBeFocused();

  // Escape closes the window and hands focus back to the control that opened it.
  await page.keyboard.press('Escape');
  await expect(launcher).toBeHidden();
  await expect(trigger, 'focus must return to the invoking control').toBeFocused();
});

test('the Local AI tablist is a single tab stop driven by arrow keys', async ({ page }) => {
  await boot(page);
  await open(page, 'Local AI');
  const dialog = page.getByRole('dialog', { name: 'LOCAL AI ORCHESTRATOR', exact: true });
  const tablist = dialog.getByRole('tablist', { name: 'Local AI sections' });
  const models = tablist.getByRole('tab', { name: 'Models', exact: true });
  const run = tablist.getByRole('tab', { name: 'Run', exact: true });

  await expect(models).toHaveAttribute('aria-selected', 'true');
  await expect(models).toHaveAttribute('tabindex', '0');
  await expect(run, 'unselected tabs must not be a second tab stop').toHaveAttribute('tabindex', '-1');

  await models.focus();
  await page.keyboard.press('ArrowRight');
  await expect(run).toHaveAttribute('aria-selected', 'true');
  await expect(run).toBeFocused();
  await expect(models).toHaveAttribute('tabindex', '-1');

  await page.keyboard.press('End');
  await expect(tablist.getByRole('tab', { name: 'Environment', exact: true })).toBeFocused();
  await expect(dialog.getByRole('tabpanel')).toHaveAttribute('aria-labelledby', 'localai-tab-3');
});

test('the launcher grid is a single tab stop navigated by arrows', async ({ page }) => {
  await boot(page);
  await page.getByTitle('Vortex Terminal start menu', { exact: true }).click();
  const launcher = startMenu(page);
  await expect(launcher).toBeVisible();
  const grid = launcher.getByRole('group', { name: 'Application launchers' });
  const gui = grid.getByRole('button', { name: /^GUI / });
  const agent = grid.getByRole('button', { name: /^Agent Mode / });

  await gui.focus();
  await expect(gui).toHaveAttribute('tabindex', '0');
  await page.keyboard.press('ArrowRight');
  await expect(agent).toBeFocused();
  await expect(agent).toHaveAttribute('tabindex', '0');
  await expect(gui).toHaveAttribute('tabindex', '-1');

  await page.keyboard.press('End');
  await expect(grid.getByRole('button', { name: /^About / })).toBeFocused();
  await page.keyboard.press('Home');
  await expect(gui).toBeFocused();
});

test('short viewports still reach every launcher entry by scrolling its body', async ({ page }) => {
  await boot(page);
  // A 390x600 window shows roughly half the launcher grid; the rest must be
  // reachable by scrolling inside the window instead of being clipped away.
  await page.setViewportSize({ width: 390, height: 600 });
  await page.getByTitle('Vortex Terminal start menu', { exact: true }).click();
  const launcher = startMenu(page);
  await expect(launcher).toBeVisible();
  const lastTile = launcher.getByRole('group', { name: 'Application launchers' }).getByRole('button').last();
  await expect(lastTile).toHaveAccessibleName(/^About/);
  await lastTile.scrollIntoViewIfNeeded();
  const windowBox = await launcher.boundingBox();
  const tileBox = await lastTile.boundingBox();
  expect(windowBox).not.toBeNull();
  expect(tileBox).not.toBeNull();
  expect(tileBox!.y).toBeGreaterThanOrEqual(windowBox!.y);
  expect(tileBox!.y + tileBox!.height).toBeLessThanOrEqual(windowBox!.y + windowBox!.height + 1);
  expect(tileBox!.x + tileBox!.width).toBeLessThanOrEqual(390);
  await lastTile.click();
  await expect(page.locator('[role="dialog"]')).toHaveCount(1);
  await expect(page.locator('[role="dialog"]')).toBeFocused();
});

test('every launcher popup opens as a named, focused dialog and closes with Escape', async ({ page }) => {
  await boot(page);
  // Host Shell and Remote Sessions drive a real PTY/WebSocket sidecar, so they
  // are exercised against a live backend by tests/browser-live/acceptance.spec.ts
  // instead of being asserted against mocks here.
  const popups = [
    'Agent Mode', 'Dependencies', 'Tasks', 'Scope', 'Tools', 'Models', 'AI Providers',
    'System', 'Conversations', 'Memory', 'Settings', 'Local AI', 'AI Ops', 'Help', 'About',
  ];
  for (const label of popups) {
    await page.getByTitle('Vortex Terminal start menu', { exact: true }).click();
    const launcher = startMenu(page);
    await expect(launcher).toBeVisible();
    await launcher.getByRole('button', { name: new RegExp(`^${label} `) }).click();

    const dialog = page.locator('[role="dialog"]');
    await expect(dialog, `${label} must open exactly one window`).toHaveCount(1);
    await expect(dialog, `${label} must expose an accessible name`).toHaveAttribute('aria-label', /\S/);
    await expect(dialog, `${label} must take focus when it opens`).toBeFocused();
    await expect(dialog.getByRole('button', { name: 'Close window' })).toBeVisible();

    // Every dropdown is a native <select>, so the only accessibility contract to
    // uphold is that none of them is anonymous: a keyboard or screen-reader user
    // must hear what the control chooses.
    const selects = dialog.locator('select');
    for (let index = 0; index < await selects.count(); index++) {
      const select = selects.nth(index);
      if (!(await select.isVisible())) continue;
      await expect(select, `${label} dropdown #${index + 1} must have an accessible name`).toHaveAccessibleName(/\S/);
    }

    await page.keyboard.press('Escape');
    await expect(dialog, `${label} must close on Escape`).toHaveCount(0);
  }
});

import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { expect, type Page, test } from '@playwright/test';

// Avisos no celular (CEL-48), segundo plano (SEG-49) e semana (SEM-50). O servidor de teste vem com os três
// desligados: aqui o /api/status diz que estão ligados e as rotas deles respondem com dados falsos.
const PERSONA_FILE = resolve(import.meta.dirname, '..', '..', 'persona.json');
let savedPersona: string | null = null;

test.beforeAll(() => {
  savedPersona = existsSync(PERSONA_FILE) ? readFileSync(PERSONA_FILE, 'utf-8') : null;
});

test.afterAll(() => {
  if (savedPersona === null) rmSync(PERSONA_FILE, { force: true });
  else writeFileSync(PERSONA_FILE, savedPersona, 'utf-8');
});

async function openHud(page: Page): Promise<string[]> {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text());
  });
  const response = await page.request.post('/api/persona', { data: { persona: 'jarvis' } });
  expect(response.ok()).toBeTruthy();
  await page.goto('/');
  await page.locator('.boot').click();
  await expect(page.locator('.hud.hud--online')).toBeVisible();
  return errors;
}

async function featuresOn(page: Page): Promise<void> {
  await page.route('**/api/status', async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ response, json: { ...body, push: true, jobs: true, weekly: true } });
  });
}

const JOB = {
  id: 'abc',
  kind: 'research',
  target: 'fusão nuclear',
  state: 'running',
  title: '',
  result: '',
  sources: [],
  created_at: new Date().toISOString(),
  finished_at: null,
};

const WEEK = {
  enabled: true,
  start: '2026-12-12',
  end: '2026-12-18',
  conversations: { count: 5, titles: ['Bug do login'], pending: [] },
  tasks: { done: 3, done_items: ['Relatório'], created: 4, open: 2, overdue: 1, open_items: ['Pagar boleto'] },
  focus: { blocks: 4, minutes: 100 },
  meetings: null,
  notices: { count: 1, items: ['Certificado'] },
  summary: 'Essa semana você fechou o relatório e fez quatro blocos de foco.',
  source: 'model',
  generated_at: '2026-12-18T17:30:00-03:00',
};

test('o Dia a dia mostra a semana e as tarefas em segundo plano, e cancela uma', async ({ page }) => {
  await featuresOn(page);
  let jobs = { enabled: true, jobs: [JOB, { ...JOB, id: 'def', kind: 'site', target: 'https://exemplo.com', state: 'done', title: 'Site de volta', result: 'exemplo.com voltou: respondeu 200.', finished_at: new Date().toISOString() }], running: 1, max: 3 };
  const calls: string[] = [];
  const weekly: string[] = [];
  await page.route('**/api/jobs**', async (route) => {
    const request = route.request();
    calls.push(`${request.method()} ${new URL(request.url()).pathname}`);
    if (request.method() === 'POST') jobs = { ...jobs, running: 0, jobs: jobs.jobs.map((job) => (job.id === 'abc' ? { ...job, state: 'cancelled', title: 'Cancelada' } : job)) };
    await route.fulfill({ json: jobs });
  });
  await page.route('**/api/weekly**', async (route) => {
    weekly.push(new URL(route.request().url()).search);
    await route.fulfill({ json: WEEK });
  });
  const errors = await openHud(page);

  await page.keyboard.press('2');
  const week = page.getByRole('region', { name: 'Semana' });
  await expect(week).toContainText('12/12 a 18/12');
  await expect(week).toContainText('Essa semana você fechou o relatório');
  await expect(week).toContainText('1h40');
  await expect(week).toContainText('Pagar boleto');
  await week.getByRole('button', { name: 'Refazer' }).click();
  await expect.poll(() => weekly).toContain('?fresh=true');

  const panel = page.getByRole('region', { name: 'Segundo plano' });
  await expect(panel).toContainText('1 rodando · 1 concluída');
  await expect(panel).toContainText('Pesquisa: fusão nuclear');
  await expect(panel).toContainText('exemplo.com voltou');
  await panel.getByRole('button', { name: 'Cancelar Pesquisa: fusão nuclear' }).click();
  await expect(panel.locator('.job--cancelled')).toContainText('Pesquisa: fusão nuclear');
  expect(calls).toContain('POST /api/jobs/abc/cancel');
  expect(errors).toEqual([]);
});

test('o Sistema mostra o tópico do ntfy e manda um teste', async ({ page }) => {
  await featuresOn(page);
  const posts: unknown[] = [];
  const status = {
    enabled: true,
    paused: false,
    active: true,
    channels: [{ name: 'ntfy', ready: true, detail: 'https://ntfy.sh/jarvis-teste123' }],
    ntfy_url: 'https://ntfy.sh/jarvis-teste123',
    details: false,
    always: false,
    idle_minutes: 10,
    away: false,
    pending: 0,
    recent: [],
    last_error: null,
  };
  await page.route('**/api/push', async (route) => {
    if (route.request().method() === 'POST') {
      posts.push(route.request().postDataJSON());
      await route.fulfill({ json: { ...status, ok: true, message: 'Teste enviado pelo ntfy.' } });
      return;
    }
    await route.fulfill({ json: status });
  });
  const errors = await openHud(page);

  await page.keyboard.press('4');
  const panel = page.getByRole('region', { name: 'Avisos no celular' });
  await expect(panel).toContainText('Ligado · ntfy');
  await expect(panel).toContainText('jarvis-teste123');
  await expect(panel).toContainText('Você está no PC');
  await panel.getByRole('button', { name: 'Mandar teste' }).click();
  await expect(panel).toContainText('Teste enviado pelo ntfy.');
  expect(posts).toEqual([{ action: 'test' }]);
  expect(errors).toEqual([]);
});

test('desligados no .env, os painéis novos não aparecem', async ({ page }) => {
  await openHud(page);
  await page.keyboard.press('2');
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'day');
  await expect(page.getByRole('region', { name: 'Tarefas' })).toBeVisible();
  await expect(page.getByRole('region', { name: 'Segundo plano' })).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Semana' })).toHaveCount(0);
  await page.keyboard.press('4');
  await expect(page.getByRole('region', { name: 'Avisos no celular' })).toHaveCount(0);
});

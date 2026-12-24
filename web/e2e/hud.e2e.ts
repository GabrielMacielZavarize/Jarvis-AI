import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { expect, type Page, test } from '@playwright/test';
import { THEMES } from '../src/lib/themes';

// O servidor grava a persona escolhida no persona.json da raiz; o do dono volta no fim.
const PERSONA_FILE = resolve(import.meta.dirname, '..', '..', 'persona.json');
let savedPersona: string | null = null;

test.beforeAll(() => {
  savedPersona = existsSync(PERSONA_FILE) ? readFileSync(PERSONA_FILE, 'utf-8') : null;
});

test.afterAll(() => {
  if (savedPersona === null) rmSync(PERSONA_FILE, { force: true });
  else writeFileSync(PERSONA_FILE, savedPersona, 'utf-8');
});

/** Abre o HUD com a persona do servidor, pula o boot e devolve os erros do console. */
async function openHud(page: Page, persona: string): Promise<string[]> {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text());
  });
  const response = await page.request.post('/api/persona', { data: { persona } });
  expect(response.ok()).toBeTruthy();
  await page.goto('/');
  await page.locator('.boot').click();
  await expect(page.locator('.hud.hud--online')).toBeVisible();
  return errors;
}

for (const theme of THEMES) {
  test(`a persona ${theme.label} carrega com o núcleo e os painéis`, async ({ page }) => {
    const errors = await openHud(page, theme.id);

    await expect(page.locator('html')).toHaveAttribute('data-theme', theme.id);
    await expect(page.locator('.brand__name')).toHaveText(theme.brand);
    await expect(page.locator('main.app canvas')).toBeVisible();
    for (const panel of ['Briefing', 'Projeções', 'Transcrição', 'Registro']) {
      await expect(page.getByRole('region', { name: panel })).toBeVisible();
    }
    expect(errors).toEqual([]);
  });
}

test('a simulação passa pelos estados sem piscar e projeta os painéis', async ({ page }) => {
  test.setTimeout(90_000);
  const errors = await openHud(page, 'jarvis');

  // Cada troca do data-mode com o horário, desde antes do clique.
  await page.evaluate(() => {
    const app = document.querySelector('main.app')!;
    const log: { mode: string; at: number }[] = [{ mode: app.getAttribute('data-mode') ?? '', at: performance.now() }];
    (window as unknown as { modeLog: typeof log }).modeLog = log;
    new MutationObserver(() => {
      const mode = app.getAttribute('data-mode') ?? '';
      if (mode !== log[log.length - 1].mode) log.push({ mode, at: performance.now() });
    }).observe(app, { attributes: true, attributeFilter: ['data-mode'] });
  });

  await page.getByRole('button', { name: 'Simulação' }).click();
  await expect(page.locator('.chip--demo')).toBeVisible();

  // Clima, diagnóstico e timer: as três primeiras projeções do roteiro.
  const cards = page.locator('.stage .panel.card');
  await expect(cards).toHaveCount(3, { timeout: 45_000 });
  await expect(page.getByRole('region', { name: 'Transcrição' })).toContainText('São Paulo');
  await expect(page.getByRole('region', { name: 'Registro' })).toContainText('Modo simulação ativado');

  const log = await page.evaluate(() => (window as unknown as { modeLog: { mode: string; at: number }[] }).modeLog);
  const seen = new Set(log.map((entry) => entry.mode));
  for (const mode of ['connecting', 'speaking', 'listening', 'thinking']) expect(seen).toContain(mode);

  // Fora do link, nenhum estado aparece por menos de 300 ms (o último ainda está na tela) nem some
  // voltando ao anterior: o respiro entre as frases do clima não pode virar "falando, ouvindo, falando".
  // Os timers esticam no Chromium sem GPU, por isso a volta ao estado anterior também conta. Um travamento
  // da thread principal pode soltar os dois timers juntos e trocar o estado por menos de um quadro: isso
  // não chega à tela e sai do registro antes da conta.
  const painted = log
    .filter((entry, index) => index === log.length - 1 || log[index + 1].at - entry.at >= 17)
    .filter((entry, index, kept) => index === 0 || entry.mode !== kept[index - 1].mode);
  const link = ['offline', 'standby', 'connecting'];
  const flickers = painted
    .slice(1, -1)
    .map((entry, index) => ({
      ...entry,
      held: painted[index + 2].at - entry.at,
      around: [painted[index].mode, painted[index + 2].mode],
    }))
    .filter((entry) => !link.includes(entry.mode) && (entry.held < 300 || entry.around[0] === entry.around[1]));
  expect(flickers).toEqual([]);

  await page.getByRole('button', { name: 'Sair da simulação' }).click();
  await expect(page.locator('.chip--demo')).toHaveCount(0);
  await expect(page.getByRole('region', { name: 'Projeções' })).toBeVisible();
  expect(errors).toEqual([]);
});

test('as abas trocam de área e o Painel volta com Esc', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  const app = page.locator('main.app');
  const tabs = page.getByRole('navigation', { name: 'Áreas do HUD' });

  await expect(app).toHaveAttribute('data-view', 'home');
  await tabs.getByRole('button', { name: 'Sistema' }).click();
  await expect(app).toHaveAttribute('data-view', 'system');
  for (const panel of ['Sistema', 'Protocolos']) await expect(page.getByRole('region', { name: panel }).first()).toBeVisible();
  await expect(page.getByRole('region', { name: 'Transcrição' })).toHaveCount(0);
  // O dock continua à mão em qualquer área.
  await expect(page.getByRole('button', { name: 'Simulação' })).toBeVisible();

  await page.keyboard.press('5');
  await expect(app).toHaveAttribute('data-view', 'settings');
  for (const panel of ['Aparência', 'Áudio', 'Atalhos']) await expect(page.getByRole('region', { name: panel })).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(app).toHaveAttribute('data-view', 'home');
  await expect(page.getByRole('region', { name: 'Briefing' })).toBeVisible();
  expect(errors).toEqual([]);
});

test('a paleta de comandos abre com Ctrl+K, busca e executa', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  const palette = page.getByRole('dialog', { name: 'Paleta de comandos' });

  await page.keyboard.press('Control+k');
  await expect(palette).toBeVisible();
  await page.keyboard.type('ajustes');
  await expect(palette.getByRole('option').first()).toContainText('Ajustes');
  await page.keyboard.press('Enter');
  await expect(palette).toHaveCount(0);
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'settings');

  // A persona troca pela paleta e o Esc fecha sem mexer na área aberta.
  await page.keyboard.press('Control+k');
  await page.keyboard.type('mark');
  await page.keyboard.press('Enter');
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'mark3');
  await page.keyboard.press('Control+k');
  await expect(palette).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(palette).toHaveCount(0);
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'settings');
  expect(errors).toEqual([]);
});

test('as colunas do Painel rolam em vez de cortar os painéis', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 620 });
  await openHud(page, 'jarvis');
  for (const side of ['left', 'right']) {
    const column = page.locator(`.hud__${side}`);
    await expect(column).toHaveCSS('overflow-y', 'auto');
    // Nenhum painel é espremido: a coluna toda cabe na própria rolagem.
    const fits = await column.evaluate((element) =>
      [...element.querySelectorAll(':scope > .slot > *')].every((panel) => panel.scrollHeight <= panel.clientHeight + 1),
    );
    expect(fits, `coluna ${side}`).toBe(true);
  }
});

test('no celular o botão principal aparece inteiro e as áreas ficam na barra de baixo', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  const page = await context.newPage();
  const errors = await openHud(page, 'jarvis');

  const primary = page.locator('.dock .btn--primary');
  await expect(primary).toBeVisible();
  expect(await primary.evaluate((button) => button.scrollWidth <= button.clientWidth)).toBe(true);
  const box = await primary.boundingBox();
  expect(box!.x).toBeGreaterThanOrEqual(0);
  expect(box!.x + box!.width).toBeLessThanOrEqual(390);

  const bar = page.locator('.nav--bar');
  await expect(bar).toBeVisible();
  await expect(page.locator('.nav--top')).toBeHidden();
  await bar.getByRole('button', { name: 'Sistema' }).tap();
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'system');
  await expect(page.getByRole('region', { name: 'Sistema' }).first()).toBeVisible();
  // A página não rola de lado.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  expect(errors).toEqual([]);
  await context.close();
});


const IP_RESULT = {
  kind: 'ip',
  label: 'IP',
  target: '8.8.8.8',
  title: '8.8.8.8',
  summary: 'Mountain View, Califórnia, Estados Unidos · Google LLC',
  verdict: null,
  sections: [{ title: 'Rede', rows: [['Provedor', 'Google LLC'], ['ASN', 'AS15169']] }],
  lists: [],
  point: { name: 'Mountain View', lat: 37.386, lon: -122.0838 },
  notes: ['A localização de um IP é a do provedor, não a de uma pessoa.'],
  sources: ['ipwho.is'],
  ts: 1_800_000_000,
};

test('o Olho de Deus reconhece o que foi digitado, consulta e recusa dados pessoais', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  const asked: unknown[] = [];
  await page.route('**/api/osint', async (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    asked.push(route.request().postDataJSON());
    await route.fulfill({ json: IP_RESULT });
  });

  await page.keyboard.press('3');
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'eye');
  const field = page.getByRole('textbox', { name: 'O que consultar' });
  await expect(field).toBeFocused();
  const go = page.getByRole('button', { name: 'Consultar' });

  // CPF: o botão nem liga e o aviso explica por quê.
  await field.fill('123.456.789-09');
  await expect(page.locator('.eye__hint')).toContainText('não consulta dados pessoais');
  await expect(go).toBeDisabled();

  await field.fill('8.8.8.8');
  await expect(page.locator('.eye__hint')).toContainText('Reconhecido como IP');
  await go.click();
  const result = page.getByRole('region', { name: 'IP', exact: true });
  await expect(result).toContainText('Mountain View');
  await expect(result).toContainText('AS15169');
  await expect(result.locator('canvas')).toBeVisible();
  expect(asked).toEqual([{ kind: null, target: '8.8.8.8' }]);

  // A rede do PC vem desligada no .env de fábrica.
  await expect(page.getByRole('button', { name: 'Minha rede' })).toBeDisabled();
  expect(errors).toEqual([]);
});

// Respostas reais do Python (osint.lookup_ip / lookup_url) com as fontes falsas: o painel é genérico e
// tem que mostrar as seções novas (InternetDB e URLhaus) sem desenho próprio.
const IP_WITH_EXPOSURE = {"kind": "ip", "label": "IP", "target": "8.8.8.8", "title": "8.8.8.8", "summary": "Mountain View, Califórnia, Estados Unidos · Google LLC", "verdict": {"level": "warn", "label": "2 vulnerabilidades conhecidas em serviços deste IP"}, "sections": [{"title": "Localização aproximada", "rows": [["País", "Estados Unidos"], ["Região", "Califórnia"], ["Cidade", "Mountain View"], ["Fuso", "America/Los_Angeles (UTC-07:00)"]]}, {"title": "Rede", "rows": [["Provedor", "Google LLC"], ["Organização", "Google LLC"], ["ASN", "AS15169"], ["Domínio", "google.com"], ["Tipo", "IPv4"]]}, {"title": "Exposição (InternetDB)", "rows": [["Portas abertas", "22, 80, 443 (3)"], ["Nomes de host", "dns.google"], ["Tags", "cloud, self-signed"], ["CVEs conhecidos", "2"]]}], "lists": [{"title": "CVEs conhecidos", "items": ["CVE-2023-38408", "CVE-2018-15473"], "total": 2}], "point": {"name": "Mountain View", "lat": 37.386, "lon": -122.0838}, "notes": ["A localização de um IP é a do provedor, não a de uma pessoa: costuma acertar a cidade, nunca a casa.", "O InternetDB é uma foto da última varredura do Shodan, que pode ter meses. Os CVEs vêm do que os serviços anunciam e podem não valer mais."], "sources": ["ipwho.is", "internetdb.shodan.io"], "ts": 1800000000};
const URL_LISTED = {"kind": "url", "label": "Link", "target": "https://exemplo.com/baixar", "title": "exemplo.com", "summary": "Suspeito: melhor não abrir", "verdict": {"level": "danger", "label": "Suspeito: melhor não abrir"}, "sections": [{"title": "Destino", "rows": [["Endereço final", "https://exemplo.com/baixar"], ["Domínio registrado", "exemplo.com"], ["Idade do domínio", "6 anos"], ["Resposta", "HTTP 200"]]}, {"title": "URLhaus (abuse.ch)", "rows": [["Situação", "Listado como distribuidor de malware"], ["Link", "no ar"], ["Ameaça", "malware_download"], ["Marcadores", "elf, Mozi"], ["Adicionado em", "2019-01-19 12:00:00 UTC"], ["Listas de bloqueio", "spamhaus_dbl: not listed; surbl: listed"], ["Ficha", "https://urlhaus.abuse.ch/url/2/"]]}], "lists": [{"title": "Sinais", "items": ["Listado no URLhaus (abuse.ch): o link distribui malware"], "levels": ["danger"], "total": 1}], "point": null, "notes": [], "sources": ["rdap.org", "urlhaus-api.abuse.ch"], "ts": 1800000000};

test('o Olho de Deus mostra a exposição do IP (InternetDB) e o link listado no URLhaus', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  let answer: unknown = IP_WITH_EXPOSURE;
  await page.route('**/api/osint', async (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    await route.fulfill({ json: answer });
  });

  await page.keyboard.press('3');
  const field = page.getByRole('textbox', { name: 'O que consultar' });
  await field.fill('8.8.8.8');
  await page.getByRole('button', { name: 'Consultar' }).click();
  const ip = page.getByRole('region', { name: 'IP', exact: true });
  await expect(ip.locator('.osint__verdict--warn')).toContainText('2 vulnerabilidades conhecidas');
  await expect(ip.locator('.osint__section').filter({ hasText: 'Exposição (InternetDB)' })).toContainText('22, 80, 443 (3)');
  await expect(ip.locator('.osint__list').filter({ hasText: 'CVEs conhecidos' })).toContainText('CVE-2023-38408');
  await expect(ip).toContainText('internetdb.shodan.io');

  answer = URL_LISTED;
  await field.fill('https://exemplo.com/baixar');
  await page.getByRole('button', { name: 'Consultar' }).click();
  const link = page.getByRole('region', { name: 'Link', exact: true }).first();
  await expect(link.locator('.osint__verdict--danger')).toBeVisible();
  const urlhaus = link.locator('.osint__section').filter({ hasText: 'URLhaus (abuse.ch)' });
  await expect(urlhaus).toContainText('Listado como distribuidor de malware');
  await expect(urlhaus).toContainText('malware_download');
  await expect(link).toContainText('Listado no URLhaus');
  expect(errors).toEqual([]);
});

test('a senha é conferida sem sair do navegador', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  const requested: string[] = [];
  await page.route('**/api/osint/pwned/*', async (route) => {
    requested.push(new URL(route.request().url()).pathname);
    await route.fulfill({ json: { prefix: '5BAA6', suffixes: [['1E4C9B93F3F0682250B6CF8331B7EE68FD8', 9545824]] } });
  });

  await page.keyboard.press('3');
  const field = page.getByLabel('Senha para conferir em vazamentos');
  await field.fill('password');
  await page.getByRole('button', { name: 'Conferir' }).click();
  await expect(page.locator('.osint__verdict--danger')).toContainText('9.545.824');
  // Só os 5 primeiros caracteres do SHA-1 foram ao servidor, e o campo esvaziou.
  expect(requested).toEqual(['/api/osint/pwned/5BAA6']);
  await expect(field).toHaveValue('');

  await field.fill('uma senha que ninguém usou 8f3k!');
  await page.getByRole('button', { name: 'Conferir' }).click();
  await expect(page.locator('.osint__verdict--ok')).toBeVisible();
  expect(requested.every((path) => /^\/api\/osint\/pwned\/[0-9A-F]{5}$/.test(path))).toBe(true);
  expect(errors).toEqual([]);
});

const NETWORK_DEVICES = {
  watching: true,
  unreviewed: 1,
  learning: false,
  learning_until: null,
  devices: [
    { mac: '00:1a:2b:3c:4d:5e', ip: '192.168.0.50', name: '', known: false, private: false, origin: 'novo', first_seen: '2026-11-13T11:00:00-03:00', last_seen: '2026-11-13T11:05:00-03:00' },
    { mac: 'da:a1:19:12:34:56', ip: '192.168.0.77', name: 'Celular da Ana', known: true, private: true, origin: 'aprendido', first_seen: '2026-11-13T10:00:00-03:00', last_seen: '2026-11-13T11:00:00-03:00' },
  ],
};

test('o Olho de Deus lista os aparelhos da rede, dá nome, marca como seu e esquece', async ({ page }) => {
  let state = structuredClone(NETWORK_DEVICES);
  const calls: string[] = [];
  const bodies: unknown[] = [];
  // O servidor de teste tem a consulta da rede desligada: aqui ela vem ligada, com o aviso de aparelho novo.
  await page.route('**/api/status', async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    await route.fulfill({ response, json: { ...body, osint: { enabled: true, network: true, network_watch: true } } });
  });
  await page.route('**/api/osint/network/devices**', async (route) => {
    const request = route.request();
    const mac = decodeURIComponent(new URL(request.url()).pathname.split('/').pop() ?? '');
    calls.push(`${request.method()} ${mac}`);
    if (request.method() === 'PATCH') {
      const change = request.postDataJSON() as { name?: string; known?: boolean };
      bodies.push(change);
      state = {
        ...state,
        unreviewed: 0,
        devices: state.devices.map((device) => (device.mac === mac ? { ...device, ...change, known: true } : device)),
      };
    }
    if (request.method() === 'DELETE') state = { ...state, unreviewed: 0, devices: state.devices.filter((device) => device.mac !== mac) };
    await route.fulfill({ json: request.method() === 'GET' ? state : { ok: true } });
  });
  const errors = await openHud(page, 'jarvis');

  await page.keyboard.press('3');
  const panel = page.getByRole('region', { name: 'Aparelhos na rede' });
  await expect(panel).toBeVisible();
  const rows = panel.locator('.devices__row');
  await expect(rows).toHaveCount(2);
  // Os não revisados primeiro, marcados "novo"; o celular com MAC aleatório leva o selo de endereço privado.
  await expect(rows.first()).toContainText('192.168.0.50');
  await expect(rows.first().locator('.devices__tag--new')).toHaveText('novo');
  await expect(rows.nth(1)).toContainText('Celular da Ana');
  await expect(rows.nth(1)).toContainText('endereço privado');
  await expect(panel).toContainText('1 aparelho novo ainda não foi revisado');

  // Dar nome: o aparelho deixa de ser novo.
  await rows.first().getByRole('textbox').fill('TV da sala');
  await rows.first().getByRole('button', { name: 'Salvar' }).click();
  await expect(panel).not.toContainText('ainda não foi revisado');
  await expect(rows.first().locator('.devices__tag--new')).toHaveCount(0);
  await expect(panel.locator('.devices__row', { hasText: 'TV da sala' })).toHaveCount(1);
  expect(bodies).toEqual([{ name: 'TV da sala' }]);

  // Esquecer tira da lista.
  await panel.locator('.devices__row', { hasText: 'TV da sala' }).getByRole('button', { name: 'Esquecer' }).click();
  await expect(rows).toHaveCount(1);
  expect(calls).toContain('DELETE 00:1a:2b:3c:4d:5e');
  expect(errors).toEqual([]);
});

test('sem a consulta da rede, o painel de aparelhos não aparece', async ({ page }) => {
  await openHud(page, 'jarvis');
  await page.keyboard.press('3');
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'eye');
  await expect(page.getByRole('region', { name: 'Aparelhos na rede' })).toHaveCount(0);
});

test('a paleta consulta um domínio digitado', async ({ page }) => {
  await openHud(page, 'jarvis');
  await page.route('**/api/osint', async (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    await route.fulfill({ json: { ...IP_RESULT, kind: 'domain', label: 'Domínio', target: 'github.com', title: 'github.com', point: null } });
  });
  await page.keyboard.press('Control+k');
  await page.keyboard.type('github.com');
  await expect(page.getByRole('option').first()).toContainText('Consultar Domínio: github.com');
  await page.keyboard.press('Enter');
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'eye');
  await expect(page.getByRole('region', { name: 'Domínio', exact: true })).toContainText('github.com');
});


const TASKS = {
  enabled: true,
  tasks: [
    { id: 't1', text: 'Fechar o relatório', done: false, due: '2026-11-12', due_label: 'hoje', overdue: false },
    { id: 't2', text: 'Ligar pro contador', done: false, due: '2026-11-10', due_label: 'atrasada desde 10/11', overdue: true },
  ],
  notes: [{ id: 'n1', text: 'Ideia: painel de consumo', created_at: '2026-11-12T09:00:00-03:00' }],
  open: 2,
  overdue: 1,
  due_today: 1,
  done_today: 0,
};

test('o Dia a dia mostra tarefas, marca uma como feita e anota outra', async ({ page }) => {
  const calls: string[] = [];
  let state = TASKS;
  await page.route('**/api/tasks**', async (route) => {
    const request = route.request();
    calls.push(`${request.method()} ${new URL(request.url()).pathname}`);
    if (request.method() === 'PATCH') {
      state = { ...state, open: 1, due_today: 0, done_today: 1, tasks: state.tasks.map((task) => (task.id === 't1' ? { ...task, done: true } : task)) };
    }
    if (request.method() === 'POST') {
      const body = request.postDataJSON() as { text: string };
      state = { ...state, open: state.open + 1, tasks: [...state.tasks, { id: 't3', text: body.text, done: false, due: null, due_label: '', overdue: false }] };
    }
    await route.fulfill({ json: state });
  });
  // As tarefas falsas entram antes de o HUD abrir: o Briefing do Painel já pede a lista ao carregar.
  const errors = await openHud(page, 'jarvis');

  await page.keyboard.press('2');
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'day');
  const panel = page.getByRole('region', { name: 'Tarefas' });
  await expect(panel).toContainText('2 abertas · 1 atrasada · 1 para hoje');
  await expect(panel.locator('.task--late')).toContainText('Ligar pro contador');

  await panel.getByRole('checkbox', { name: 'Fechar o relatório' }).check();
  await expect(panel.locator('.task--done')).toContainText('Fechar o relatório');
  await expect(panel).toContainText('1 aberta');

  await panel.getByRole('textbox', { name: 'Nova tarefa' }).fill('Comprar café');
  await panel.getByRole('textbox', { name: 'Nova tarefa' }).press('Enter');
  await expect(panel).toContainText('Comprar café');
  await expect(panel.getByRole('textbox', { name: 'Nova tarefa' })).toHaveValue('');
  expect(calls).toContain('PATCH /api/tasks/t1');
  expect(calls).toContain('POST /api/tasks');

  // De volta ao Painel, o Briefing mostra as mesmas tarefas (o foco está no campo, então vai pelo clique).
  await page.getByRole('navigation', { name: 'Áreas do HUD' }).getByRole('button', { name: 'Painel' }).click();
  await expect(page.getByRole('region', { name: 'Briefing' })).toContainText('Comprar café');
  expect(errors).toEqual([]);
});

test('a sessão de foco conta no painel, aparece no topo e sobrevive a recarregar', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  await page.keyboard.press('2');
  const panel = page.getByRole('region', { name: 'Foco' });
  await panel.getByRole('spinbutton', { name: 'Foco (min)' }).fill('10');
  await panel.getByRole('spinbutton', { name: 'Blocos' }).fill('2');
  await panel.getByRole('button', { name: 'Começar o foco' }).click();

  await expect(panel.getByRole('timer')).toContainText('Foco 1/2');
  await expect(panel.getByRole('timer')).toContainText(/^(10:00|09:5\d)/);
  const chip = page.locator('.chip--focus');
  await expect(chip).toContainText('Foco');

  // O bloco em andamento fica à vista em qualquer área e leva de volta ao Dia a dia.
  await page.keyboard.press('1');
  await expect(chip).toBeVisible();
  await page.reload();
  await page.locator('.boot').click();
  await expect(page.locator('.hud.hud--online')).toBeVisible();
  await expect(page.locator('.chip--focus')).toContainText('1/2');
  await page.locator('.chip--focus').click();
  await expect(page.locator('main.app')).toHaveAttribute('data-view', 'day');

  await page.getByRole('region', { name: 'Foco' }).getByRole('button', { name: 'Pular bloco' }).click();
  await expect(page.getByRole('region', { name: 'Foco' }).getByRole('timer')).toContainText('Pausa 1/2');
  await page.getByRole('region', { name: 'Foco' }).getByRole('button', { name: 'Encerrar' }).click();
  await expect(page.locator('.chip--focus')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('o foco mudado fora da aba (voz, bandeja) aparece no HUD sem recarregar', async ({ page }) => {
  const errors = await openHud(page, 'jarvis');
  await expect(page.locator('.chip--focus')).toHaveCount(0);

  // O servidor é a fonte da verdade: o que a voz ou a bandeja fazem chega na aba em poucos segundos.
  const send = async (data: Record<string, unknown>) => {
    const response = await page.request.post('/api/focus', { data });
    expect(response.ok()).toBeTruthy();
    return response.json();
  };
  const started = await send({ command: 'start', work: 5, rest: 1, cycles: 2 });
  expect(started).toMatchObject({ running: true, phase: 'work', cycle: 1, cycles: 2, paused: false });
  await expect(page.locator('.chip--focus')).toContainText('1/2', { timeout: 10_000 });
  await expect(page.locator('.chip--focus')).toContainText('Foco');

  await page.keyboard.press('2');
  const timer = page.getByRole('region', { name: 'Foco' }).getByRole('timer');
  await expect(timer).toContainText('Foco 1/2');
  await expect(timer).toContainText(/^(05:00|04:5\d)/);

  const skipped = await send({ command: 'skip' });
  expect(skipped.last_event).toMatchObject({ kind: 'rest', title: 'Hora da pausa' });
  await expect(timer).toContainText('Pausa 1/2', { timeout: 10_000 });
  // A troca feita fora da aba também mostra a notificação do HUD.
  await expect(page.getByText('Hora da pausa').first()).toBeVisible({ timeout: 10_000 });

  await send({ command: 'stop' });
  await expect(page.locator('.chip--focus')).toHaveCount(0, { timeout: 10_000 });
  expect(errors).toEqual([]);
});

// HUD-LEVE: cada pedaço do pacote que não aparece na abertura (as áreas, a paleta, o modo ambiente, os
// painéis projetados e o LiveKit) só é baixado quando alguém precisa dele.
const LAZY_CHUNKS = ['DayView', 'EyeView', 'SystemView', 'SettingsView', 'AmbientMode', 'CardBodies', 'LiveSession'];

/** Os pedaços (por nome) que o navegador já baixou, em ordem. */
function trackChunks(page: Page): string[] {
  const loaded: string[] = [];
  page.on('request', (request) => {
    const name = new URL(request.url()).pathname.match(/\/assets\/([A-Za-z]+)-[\w-]+\.js$/)?.[1];
    if (name) loaded.push(name);
  });
  return loaded;
}

test('o Painel abre sem baixar o código das outras áreas e cada área vem quando é aberta', async ({ page }) => {
  const loaded = trackChunks(page);
  const errors = await openHud(page, 'jarvis');
  const app = page.locator('main.app');
  for (const panel of ['Briefing', 'Projeções', 'Transcrição', 'Registro']) {
    await expect(page.getByRole('region', { name: panel })).toBeVisible();
  }
  // Dá tempo de qualquer pedido atrasado chegar antes de conferir.
  await page.waitForLoadState('networkidle');
  await page.waitForTimeout(500);
  expect(loaded.filter((name) => LAZY_CHUNKS.includes(name))).toEqual([]);
  // O núcleo 3D (Scene) é o que o boot espera: esse sim vem na abertura.
  expect(loaded).toContain('Scene');

  // Dia a dia: só o dele.
  await page.keyboard.press('2');
  await expect(app).toHaveAttribute('data-view', 'day');
  await expect(page.getByRole('region', { name: 'Tarefas' })).toBeVisible();
  expect(loaded).toContain('DayView');
  for (const other of ['EyeView', 'SystemView', 'SettingsView']) expect(loaded).not.toContain(other);

  // Voltar e abrir de novo não baixa nada: o pedaço já está no navegador.
  const before = loaded.length;
  await page.keyboard.press('Escape');
  await expect(app).toHaveAttribute('data-view', 'home');
  await page.keyboard.press('2');
  await expect(page.getByRole('region', { name: 'Tarefas' })).toBeVisible();
  expect(loaded.length).toBe(before);

  // A paleta (uns 4 kB) vem à parte logo depois da abertura, para o Ctrl+K abrir na hora e a primeira
  // letra digitada não se perder.
  expect(loaded).toContain('CommandPalette');
  await page.keyboard.press('Escape');
  await page.keyboard.press('Control+k');
  await page.keyboard.type('sistema');
  await expect(page.getByRole('option').first()).toContainText('Sistema');
  expect(errors).toEqual([]);
});

for (const device of [
  { name: 'no computador', viewport: { width: 1600, height: 900 }, phone: false },
  { name: 'no celular', viewport: { width: 390, height: 844 }, phone: true },
]) {
  test(`a área demorando para chegar não deixa a tela vazia ${device.name}`, async ({ browser }) => {
    const context = await browser.newContext({ viewport: device.viewport, isMobile: device.phone, hasTouch: device.phone });
    const page = await context.newPage();
    // O pedaço do Sistema demora: durante a espera a área de antes tem que continuar na tela.
    await page.route(/\/assets\/SystemView-[\w-]+\.js$/, async (route) => {
      await new Promise((done) => setTimeout(done, 1500));
      await route.continue();
    });
    const errors = await openHud(page, 'jarvis');
    const app = page.locator('main.app');
    const briefing = page.getByRole('region', { name: 'Briefing' });
    await expect(briefing).toBeVisible();

    const nav = device.phone ? page.locator('.nav--bar') : page.getByRole('navigation', { name: 'Áreas do HUD' });
    const tab = nav.getByRole('button', { name: 'Sistema' });
    await (device.phone ? tab.tap() : tab.click());

    // Esperando: o HUD sinaliza, a aba já aparece marcada e o Painel continua inteiro (nada de buraco).
    await expect(app).toHaveAttribute('data-pending', 'true');
    await expect(app).toHaveAttribute('data-view', 'home');
    await expect(briefing).toBeVisible();
    await expect(page.locator('.workspace')).toHaveCount(0);

    // Chegou: a área nova entra e o Painel sai, sem passar por uma tela sem nada.
    await expect(app).toHaveAttribute('data-view', 'system', { timeout: 10_000 });
    await expect(page.getByRole('region', { name: 'Sistema' }).first()).toBeVisible();
    await expect(app).not.toHaveAttribute('data-pending', 'true');
    await expect(briefing).toHaveCount(0);
    expect(errors).toEqual([]);
    await context.close();
  });
}

const EXCHANGE = { id: 1, at: 1_800_000_000_000, heard: 'volume trinta', action: 'Volume em 30%', reply: 'Volume em 30%.', ok: true, spoken: true };

const LOCAL_STATE = {
  mode: 'auto',
  active: true,
  reason: 'offline',
  since: 1_800_000_000_000,
  online: false,
  down: ['jarvis.livekit.cloud:443'],
  checked_at: 1_800_000_000_000,
  state: 'idle',
  stt: { model: 'small', installed: true, downloaded: true },
  voice: 'voz do Windows (SAPI)',
  wake_word: true,
  commands: ['Volume: “volume 30”, “aumenta o volume”', 'Mídia: “pausa a música”, “próxima”'],
  history: [] as unknown[],
};

test('sem internet o HUD mostra o modo local, o que dá para fazer e o botão Falar', async ({ page }) => {
  let listened = 0;
  await page.route('**/api/status', async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), local_mode: { mode: 'auto', active: true } } });
  });
  await page.route('**/api/local', (route) => route.fulfill({ json: listened ? { ...LOCAL_STATE, history: [EXCHANGE] } : LOCAL_STATE }));
  await page.route('**/api/local/listen', (route) => {
    listened += 1;
    return route.fulfill({ json: { accepted: true, ...LOCAL_STATE, history: [EXCHANGE] } });
  });
  const errors = await openHud(page, 'jarvis');

  const banner = page.getByRole('region', { name: 'Modo local · sem internet' });
  await expect(banner).toBeVisible();
  await expect(banner).toContainText('Diga “Jarvis” ou aperte Falar');
  await expect(banner).toContainText('jarvis.livekit.cloud:443');
  await banner.getByText('O que dá para fazer').click();
  await expect(banner).toContainText('pausa a música');

  await banner.getByRole('button', { name: 'Falar' }).click();
  await expect(banner).toContainText('“volume trinta” → Volume em 30%.');
  expect(listened).toBe(1);
  await expect(page.locator('.log')).toContainText('Modo local · “volume trinta” → Volume em 30%.');
  expect(errors).toEqual([]);
});

test('com JARVIS_OFFLINE desligado o HUD nem pergunta pelo modo local', async ({ page }) => {
  const asked: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/api/local')) asked.push(request.url());
  });
  const errors = await openHud(page, 'jarvis');
  await page.waitForTimeout(500);
  await expect(page.locator('.local-alert')).toHaveCount(0);
  expect(asked).toEqual([]);
  expect(errors).toEqual([]);
});

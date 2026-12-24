import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PROTOCOLS, toolCode } from './catalog';
import {
  awayText,
  hoursText,
  jobLabel,
  jobsSummary,
  jobTime,
  ntfyTopic,
  pushSummary,
  useJobs,
  weekRange,
  weekStats,
} from './later';
import { panelDetail, PANEL_META } from './panels';
import type { JobItem, JobsData, PushStatus, WeeklyData } from './types';

const job = (overrides: Partial<JobItem> = {}): JobItem => ({
  id: 'abc',
  kind: 'research',
  target: 'fusão nuclear',
  state: 'running',
  title: '',
  result: '',
  sources: [],
  created_at: '2026-12-14T10:00:00-03:00',
  finished_at: null,
  ...overrides,
});

const WEEK: WeeklyData = {
  start: '2026-12-12',
  end: '2026-12-18',
  conversations: { count: 5, titles: ['Bug do login'], pending: [] },
  tasks: { done: 3, done_items: ['Relatório'], created: 4, open: 2, overdue: 1, open_items: ['Pagar boleto'] },
  focus: { blocks: 4, minutes: 100 },
  meetings: { count: 6, minutes: 210, titles: ['Daily'] },
  notices: { count: 1, items: ['Certificado'] },
  summary: 'Essa semana você fechou o relatório.',
  source: 'model',
  generated_at: '2026-12-18T17:30:00-03:00',
};

describe('segundo plano (SEG-49)', () => {
  it('dá nome a cada tarefa', () => {
    expect(jobLabel(job())).toBe('Pesquisa: fusão nuclear');
    expect(jobLabel(job({ kind: 'site', target: 'https://github.com/status' }))).toBe('Site: github.com');
    expect(jobLabel(job({ kind: 'site', target: 'não é url' }))).toBe('Site: não é url');
    expect(jobLabel(job({ kind: 'download', target: '' }))).toBe('Download');
  });

  it('resume a lista', () => {
    expect(jobsSummary({ jobs: [] })).toBe('Nada em segundo plano');
    expect(jobsSummary({ jobs: [job(), job({ state: 'done' })] })).toBe('1 rodando · 1 concluída');
    expect(jobsSummary({ jobs: [job({ state: 'failed' }), job({ state: 'cancelled' })] })).toBe('2 concluídas');
  });

  it('conta há quanto tempo roda ou quanto levou', () => {
    const now = Date.parse('2026-12-14T10:05:00-03:00');
    expect(jobTime(job(), now)).toBe('há 5 min');
    expect(jobTime(job(), Date.parse('2026-12-14T10:00:20-03:00'))).toBe('há menos de 1 min');
    expect(jobTime(job({ state: 'done', finished_at: '2026-12-14T11:30:00-03:00' }), now)).toBe('levou 1h30');
    expect(jobTime(job({ created_at: '' }), now)).toBe('');
  });

  describe('a lista viva', () => {
    const data: JobsData = { jobs: [job()], running: 1, max: 3 };
    beforeEach(() => useJobs.setState({ data: null, error: null }));
    afterEach(() => vi.unstubAllGlobals());

    it('cancela pelo servidor e guarda o que ele respondeu', async () => {
      const fetchMock = vi.fn(async (_path: string, _init?: RequestInit) => new Response(JSON.stringify({ ...data, jobs: [job({ state: 'cancelled' })], running: 0 })));
      vi.stubGlobal('fetch', fetchMock);
      await useJobs.getState().cancel('abc');
      expect(fetchMock.mock.calls[0][0]).toBe('/api/jobs/abc/cancel');
      expect(fetchMock.mock.calls[0][1]?.method).toBe('POST');
      expect(useJobs.getState().data?.jobs[0].state).toBe('cancelled');
    });

    it('mostra o recado do servidor quando ele recusa', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'Cancele a tarefa antes de tirar da lista.' }), { status: 400 })));
      await useJobs.getState().remove('abc');
      expect(useJobs.getState().error).toBe('Cancele a tarefa antes de tirar da lista.');
    });

    it('o painel projetado por voz vira a lista viva', () => {
      useJobs.getState().set(data);
      expect(useJobs.getState().data).toBe(data);
    });
  });
});

describe('resumo da semana (SEM-50)', () => {
  it('escreve as horas como o servidor', () => {
    expect([hoursText(45), hoursText(120), hoursText(100), hoursText(0)]).toEqual(['45 min', '2h', '1h40', '0 min']);
  });

  it('mostra o período e os números', () => {
    expect(weekRange(WEEK)).toBe('12/12 a 18/12');
    expect(weekStats(WEEK)).toEqual([
      { label: 'Conversas', value: '5' },
      { label: 'Tarefas feitas', value: '3', hint: '2 abertas · 1 atrasada' },
      { label: 'Foco', value: '1h40', hint: '4 blocos' },
      { label: 'Reuniões', value: '6', hint: '3h30' },
    ]);
  });

  it('deixa de fora o que está desligado', () => {
    const stats = weekStats({ ...WEEK, conversations: null, meetings: null, tasks: { ...WEEK.tasks!, open: 0, overdue: 0 }, focus: { blocks: 0, minutes: 0 } });
    expect(stats).toEqual([
      { label: 'Tarefas feitas', value: '3', hint: undefined },
      { label: 'Foco', value: '0', hint: '0 blocos' },
    ]);
  });
});

describe('avisos no celular (CEL-48)', () => {
  const status: PushStatus = {
    enabled: true,
    paused: false,
    active: true,
    channels: [
      { name: 'ntfy', ready: true, detail: 'https://ntfy.sh/jarvis-abc' },
      { name: 'telegram', ready: false, detail: 'falta JARVIS_TELEGRAM_BOT_TOKEN' },
    ],
    ntfy_url: 'https://ntfy.sh/jarvis-abc',
    away: false,
  };

  it('resume o estado', () => {
    expect(pushSummary(null)).toBe('Desligado no .env');
    expect(pushSummary({ enabled: false })).toBe('Desligado no .env');
    expect(pushSummary({ ...status, paused: true })).toBe('Pausado por voz');
    expect(pushSummary(status)).toBe('Ligado · ntfy');
    expect(pushSummary({ ...status, channels: status.channels!.map((channel) => ({ ...channel, ready: true })) })).toBe('Ligado · ntfy e Telegram');
    expect(pushSummary({ ...status, channels: [] })).toBe('Nenhum canal pronto');
  });

  it('acha o tópico no endereço do ntfy', () => {
    expect(ntfyTopic('https://ntfy.sh/jarvis-abc')).toBe('jarvis-abc');
    expect(ntfyTopic('https://ntfy.exemplo.com/sub/jarvis-xyz/')).toBe('jarvis-xyz');
    expect(ntfyTopic(null)).toBeNull();
  });

  it('diz se agora vai ao celular', () => {
    expect(awayText(status)).toBe('Você está no PC: nada vai ao celular agora.');
    expect(awayText({ ...status, away: true })).toContain('vão ao celular');
    expect(awayText({ ...status, always: true })).toContain('JARVIS_PUSH_ALWAYS');
    expect(awayText({ ...status, active: false })).toBeNull();
  });
});

describe('catálogo e painéis', () => {
  it('as ferramentas novas têm protocolo e título de painel', () => {
    expect(toolCode('phone_alerts')).toBe('CEL-48');
    expect(toolCode('manage_background_jobs')).toBe('SEG-49');
    expect(toolCode('weekly_summary')).toBe('SEM-50');
    expect(PROTOCOLS.map((protocol) => protocol.code)).toEqual(expect.arrayContaining(['CEL-48', 'SEG-49', 'SEM-50']));
    expect(PANEL_META.jobs.code).toBe('SEG-49');
    expect(PANEL_META.weekly.title).toBe('Semana');
  });

  it('o subtítulo separa dois painéis do mesmo tipo', () => {
    expect(panelDetail({ id: 'c1', kind: 'jobs', data: { jobs: [job()], running: 1, max: 3 }, createdAt: 0 })).toBe('1 rodando');
    expect(panelDetail({ id: 'c2', kind: 'weekly', data: WEEK, createdAt: 0 })).toBe('12/12 a 18/12');
  });
});

/**
 * Avisos no celular (CEL-48), tarefas em segundo plano (SEG-49) e resumo da semana (SEM-50) no HUD.
 * Tudo mora no servidor do Jarvis; aqui ficam as chamadas, o que está na tela e a formatação.
 */
import { useCallback, useEffect, useState } from 'react';
import { create } from 'zustand';
import type { JobItem, JobsData, PushStatus, WeeklyData } from './types';

export const JOBS_REFRESH_MS = 5_000;
export const PUSH_REFRESH_MS = 30_000;

async function detail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string') return body.detail;
  } catch {
    // Sem corpo JSON: fica a mensagem genérica.
  }
  return `O servidor respondeu ${response.status}.`;
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { cache: 'no-store', ...init, headers: init?.body ? { 'Content-Type': 'application/json' } : undefined });
  if (!response.ok) throw new Error(await detail(response));
  return (await response.json()) as T;
}

const message = (error: unknown) => (error instanceof Error && error.message ? error.message : 'Não deu certo.');

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

// ───────────────────────── SEG-49: segundo plano ─────────────────────────

export const JOB_KIND_LABELS: Record<JobItem['kind'], string> = { research: 'Pesquisa', site: 'Site', download: 'Download' };
export const JOB_STATE_LABELS: Record<JobItem['state'], string> = { running: 'Rodando', done: 'Concluída', failed: 'Falhou', cancelled: 'Cancelada' };

/** "Pesquisa: fusão nuclear", "Site: github.com", "Download". */
export function jobLabel(job: Pick<JobItem, 'kind' | 'target'>): string {
  let target = job.target;
  if (job.kind === 'site') {
    try {
      target = new URL(job.target).host;
    } catch {
      // Endereço que o URL não entende: mostra como veio.
    }
  }
  return target ? `${JOB_KIND_LABELS[job.kind]}: ${target}` : JOB_KIND_LABELS[job.kind];
}

/** "2 rodando · 3 concluídas" */
export function jobsSummary(data: Pick<JobsData, 'jobs'>): string {
  const running = data.jobs.filter((job) => job.state === 'running').length;
  const finished = data.jobs.length - running;
  if (!data.jobs.length) return 'Nada em segundo plano';
  const parts = running ? [`${running} rodando`] : [];
  if (finished) parts.push(plural(finished, 'concluída', 'concluídas'));
  return parts.join(' · ');
}

/** Há quanto tempo começou (rodando) ou quanto levou (terminada). */
export function jobTime(job: Pick<JobItem, 'created_at' | 'finished_at' | 'state'>, now: number): string {
  const start = Date.parse(job.created_at);
  if (Number.isNaN(start)) return '';
  const end = job.finished_at ? Date.parse(job.finished_at) : now;
  const minutes = Math.max(0, Math.round(((Number.isNaN(end) ? now : end) - start) / 60_000));
  const span = minutes < 1 ? 'menos de 1 min' : minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)}h${String(minutes % 60).padStart(2, '0')}`;
  return job.state === 'running' ? `há ${span}` : `levou ${span}`;
}

interface JobsStore {
  data: JobsData | null;
  error: string | null;
  load: () => Promise<void>;
  cancel: (id: string) => Promise<void>;
  remove: (id: string) => Promise<void>;
  /** O painel que o Jarvis acabou de projetar por voz. */
  set: (data: JobsData) => void;
}

export const useJobs = create<JobsStore>((set) => {
  const guard = async (work: () => Promise<JobsData>) => {
    try {
      set({ data: await work(), error: null });
    } catch (error) {
      set({ error: message(error) });
    }
  };
  return {
    data: null,
    error: null,
    load: () => guard(() => call<JobsData>('/api/jobs')),
    cancel: (id) => guard(() => call<JobsData>(`/api/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' })),
    remove: (id) => guard(() => call<JobsData>(`/api/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' })),
    set: (data) => set({ data, error: null }),
  };
});

/** Pede a lista de novo a cada 5 s enquanto `active` e houver algo rodando (ou ainda nada carregado). */
export function useJobsPolling(active: boolean): void {
  const load = useJobs((s) => s.load);
  const running = useJobs((s) => s.data?.running ?? 0);
  const loaded = useJobs((s) => s.data !== null);
  useEffect(() => {
    if (!active) return;
    void load();
  }, [active, load]);
  useEffect(() => {
    if (!active || (loaded && running === 0)) return;
    const timer = window.setInterval(() => void load(), JOBS_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [active, loaded, running, load]);
}

// ───────────────────────── SEM-50: semana ─────────────────────────

/** "1h40", "2h", "45 min" (como o weekly.hours_text do servidor). */
export function hoursText(minutes: number): string {
  const total = Math.max(0, Math.round(minutes));
  const hours = Math.floor(total / 60);
  const rest = total % 60;
  if (!hours) return `${rest} min`;
  return rest ? `${hours}h${String(rest).padStart(2, '0')}` : `${hours}h`;
}

/** "12/12 a 18/12" */
export function weekRange(data: Pick<WeeklyData, 'start' | 'end'>): string {
  const short = (iso: string) => {
    const [, month, day] = iso.split('-');
    return day && month ? `${day}/${month}` : iso;
  };
  return `${short(data.start)} a ${short(data.end)}`;
}

export interface WeekStat {
  label: string;
  value: string;
  hint?: string;
}

/** Os números grandes do cartão. Uma parte desligada (diário, tarefas, agenda) não aparece. */
export function weekStats(data: WeeklyData): WeekStat[] {
  const stats: WeekStat[] = [];
  if (data.conversations) stats.push({ label: 'Conversas', value: String(data.conversations.count) });
  if (data.tasks) {
    const hint = [data.tasks.open ? plural(data.tasks.open, 'aberta', 'abertas') : '', data.tasks.overdue ? plural(data.tasks.overdue, 'atrasada', 'atrasadas') : '']
      .filter(Boolean)
      .join(' · ');
    stats.push({ label: 'Tarefas feitas', value: String(data.tasks.done), hint: hint || undefined });
  }
  stats.push({ label: 'Foco', value: data.focus.minutes ? hoursText(data.focus.minutes) : '0', hint: plural(data.focus.blocks, 'bloco', 'blocos') });
  if (data.meetings) stats.push({ label: 'Reuniões', value: String(data.meetings.count), hint: data.meetings.minutes ? hoursText(data.meetings.minutes) : undefined });
  return stats;
}

export interface WeeklyState {
  data: WeeklyData | null;
  loading: boolean;
  error: string | null;
  refresh: (fresh?: boolean) => Promise<void>;
}

/** O resumo da semana, pedido ao abrir (o servidor guarda 10 min) e quando você pede para refazer. */
export function useWeekly(active: boolean): WeeklyState {
  const [data, setData] = useState<WeeklyData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refresh = useCallback(async (fresh = false) => {
    setLoading(true);
    try {
      const next = await call<WeeklyData>(`/api/weekly${fresh ? '?fresh=true' : ''}`);
      setData(next.enabled === false ? null : next);
      setError(null);
    } catch (error) {
      setError(message(error));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    if (active) void refresh();
  }, [active, refresh]);
  return { data, loading, error, refresh };
}

// ───────────────────────── CEL-48: celular ─────────────────────────

/** "Ligado · ntfy e Telegram", "Pausado por voz", "Desligado no .env". */
export function pushSummary(status: PushStatus | null): string {
  if (!status?.enabled) return 'Desligado no .env';
  if (status.paused) return 'Pausado por voz';
  const ready = (status.channels ?? []).filter((channel) => channel.ready).map((channel) => (channel.name === 'ntfy' ? 'ntfy' : 'Telegram'));
  if (!ready.length) return 'Nenhum canal pronto';
  return `Ligado · ${ready.join(' e ')}`;
}

/** O nome do tópico no fim do endereço do ntfy (é ele que se digita no app). */
export function ntfyTopic(url: string | null | undefined): string | null {
  if (!url) return null;
  const topic = url.replace(/\/+$/, '').split('/').pop();
  return topic || null;
}

/** "Agora você está longe do PC: os avisos importantes vão ao celular." */
export function awayText(status: PushStatus | null): string | null {
  if (!status?.active) return null;
  if (status.always) return 'Vai ao celular mesmo com você no PC (JARVIS_PUSH_ALWAYS).';
  if (status.away === true) return 'Você está longe do PC: os avisos importantes vão ao celular.';
  if (status.away === false) return 'Você está no PC: nada vai ao celular agora.';
  return null;
}

export interface PushState {
  status: PushStatus | null;
  busy: boolean;
  note: string | null;
  act: (action: 'test' | 'on' | 'off') => Promise<void>;
}

export function usePush(active: boolean): PushState {
  const [status, setStatus] = useState<PushStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    const load = async () => {
      try {
        const next = await call<PushStatus>('/api/push');
        if (!cancelled) setStatus(next);
      } catch {
        // Servidor fora do ar: o painel mostra o que já tinha.
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), PUSH_REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [active]);
  const act = useCallback(async (action: 'test' | 'on' | 'off') => {
    setBusy(true);
    try {
      const next = await call<PushStatus>('/api/push', { method: 'POST', body: JSON.stringify({ action }) });
      setStatus(next);
      setNote(next.message ?? null);
    } catch (error) {
      setNote(message(error));
    } finally {
      setBusy(false);
    }
  }, []);
  return { status, busy, note, act };
}

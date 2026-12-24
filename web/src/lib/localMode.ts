import type { LogLevel } from './types';

/** LOC-48: estado do modo sem internet, de GET /api/local (offline_mode.py). */
export type LocalPhase = 'idle' | 'listening' | 'transcribing' | 'running' | 'speaking';

export interface LocalExchange {
  id: number;
  /** Epoch ms. */
  at: number;
  /** O que o whisper ouviu ("" quando ninguém falou ou a transcrição falhou). */
  heard: string;
  /** O comando reconhecido ("Volume em 30%"), ou null quando nada casou. */
  action: string | null;
  reply: string;
  ok: boolean;
  /** A voz do Windows falou; false: só o HUD mostra. */
  spoken: boolean;
}

export interface LocalModeState {
  mode: 'off' | 'auto' | 'on';
  active: boolean;
  /** offline: a internet (ou o LiveKit) caiu; forced: JARVIS_OFFLINE=on. */
  reason: 'offline' | 'forced' | null;
  since: number | null;
  /** Hosts que não responderam na última conferida ("jarvis.livekit.cloud:443"). */
  down: string[];
  state: LocalPhase;
  stt: { model: string; installed: boolean; downloaded: boolean };
  voice: string;
  wake_word: boolean;
  commands: string[];
  history: LocalExchange[];
}

const PHASES: ReadonlySet<string> = new Set(['idle', 'listening', 'transcribing', 'running', 'speaking']);

export function parseLocalMode(raw: unknown): LocalModeState | null {
  if (!raw || typeof raw !== 'object') return null;
  const value = raw as Partial<LocalModeState>;
  if (typeof value.active !== 'boolean' || typeof value.mode !== 'string') return null;
  return {
    mode: value.mode === 'auto' || value.mode === 'on' ? value.mode : 'off',
    active: value.active,
    reason: value.reason === 'offline' || value.reason === 'forced' ? value.reason : null,
    since: typeof value.since === 'number' ? value.since : null,
    down: Array.isArray(value.down) ? value.down.filter((host) => typeof host === 'string') : [],
    state: typeof value.state === 'string' && PHASES.has(value.state) ? value.state : 'idle',
    stt: {
      model: value.stt?.model ?? 'small',
      installed: value.stt?.installed ?? false,
      downloaded: value.stt?.downloaded ?? false,
    },
    voice: typeof value.voice === 'string' ? value.voice : '',
    wake_word: Boolean(value.wake_word),
    commands: Array.isArray(value.commands) ? value.commands.filter((line) => typeof line === 'string') : [],
    history: Array.isArray(value.history) ? value.history.filter((item) => typeof item?.id === 'number') : [],
  };
}

export function localModeTitle(state: Pick<LocalModeState, 'reason'>): string {
  return state.reason === 'forced' ? 'Modo local' : 'Modo local · sem internet';
}

const PHASE_LABELS: Record<LocalPhase, string> = {
  idle: 'pronto',
  listening: 'ouvindo…',
  transcribing: 'transcrevendo…',
  running: 'executando…',
  speaking: 'respondendo…',
};

export function phaseLabel(phase: LocalPhase): string {
  return PHASE_LABELS[phase];
}

/** Como chamar o modo local: pela palavra de ativação, ou só pelo botão Falar. */
export function localModeHint(state: Pick<LocalModeState, 'wake_word' | 'stt'>): string {
  if (!state.stt.installed) return 'Falta o faster-whisper (opcional): pip install -r requirements-opcional.txt';
  if (!state.stt.downloaded) return `O modelo “${state.stt.model}” do whisper não foi baixado: com internet, python offline_mode.py --baixar`;
  return state.wake_word ? 'Diga “Jarvis” ou aperte Falar. Só os comandos rápidos funcionam.' : 'Aperte Falar. Só os comandos rápidos funcionam.';
}

/** Trocas que ainda não foram para o registro do HUD (ids crescem a cada fala). */
export function newExchanges(history: LocalExchange[], lastSeen: number): LocalExchange[] {
  return history.filter((item) => item.id > lastSeen).sort((a, b) => a.id - b.id);
}

export function exchangeLog(item: LocalExchange): { level: LogLevel; text: string } {
  const heard = item.heard ? `“${item.heard}” → ` : '';
  return { level: item.ok ? 'ok' : 'warn', text: `Modo local · ${heard}${item.reply}` };
}

/** Conferir mais rápido enquanto uma fala está em andamento. */
export function pollDelay(state: LocalModeState | null): number {
  if (!state || !state.active) return 10_000;
  return state.state === 'idle' ? 3_000 : 600;
}

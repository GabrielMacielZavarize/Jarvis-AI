import { describe, expect, it } from 'vitest';
import { exchangeLog, localModeHint, localModeTitle, newExchanges, parseLocalMode, phaseLabel, pollDelay, type LocalExchange } from './localMode';

const exchange = (id: number, partial: Partial<LocalExchange> = {}): LocalExchange => ({
  id,
  at: 1_000 * id,
  heard: 'volume trinta',
  action: 'Volume em 30%',
  reply: 'Volume em 30%.',
  ok: true,
  spoken: true,
  ...partial,
});

const RAW = {
  mode: 'auto',
  active: true,
  reason: 'offline',
  since: 123,
  down: ['jarvis.livekit.cloud:443'],
  state: 'listening',
  stt: { model: 'small', installed: true, downloaded: true },
  voice: 'voz do Windows (SAPI)',
  wake_word: true,
  commands: ['Volume: “volume 30”'],
  history: [exchange(1)],
};

describe('LOC-52 modo local', () => {
  it('reads the server state and drops what does not fit', () => {
    const state = parseLocalMode(RAW);
    expect(state?.active).toBe(true);
    expect(state?.state).toBe('listening');
    expect(state?.history).toHaveLength(1);
    expect(parseLocalMode({ ...RAW, state: 'dancing', reason: 'x', down: [1, 'a:1'] })).toMatchObject({ state: 'idle', reason: null, down: ['a:1'] });
    expect(parseLocalMode(null)).toBeNull();
    expect(parseLocalMode({ mode: 'auto' })).toBeNull();
  });

  it('says why it is local and how to call it', () => {
    expect(localModeTitle({ reason: 'offline' })).toBe('Modo local · sem internet');
    expect(localModeTitle({ reason: 'forced' })).toBe('Modo local');
    const ready = { wake_word: true, stt: { model: 'small', installed: true, downloaded: true } };
    expect(localModeHint(ready)).toContain('Diga “Jarvis”');
    expect(localModeHint({ ...ready, wake_word: false })).toMatch(/^Aperte Falar/);
    expect(localModeHint({ ...ready, stt: { model: 'small', installed: false, downloaded: false } })).toContain('requirements-opcional.txt');
    expect(localModeHint({ ...ready, stt: { model: 'base', installed: true, downloaded: false } })).toContain('--baixar');
    expect(phaseLabel('transcribing')).toBe('transcrevendo…');
  });

  it('logs each exchange once, in order', () => {
    const history = [exchange(3), exchange(1), exchange(2, { heard: '', reply: 'Não ouvi nada.', ok: false, action: null })];
    expect(newExchanges(history, 1).map((item) => item.id)).toEqual([2, 3]);
    expect(newExchanges(history, 3)).toEqual([]);
    expect(exchangeLog(exchange(1))).toEqual({ level: 'ok', text: 'Modo local · “volume trinta” → Volume em 30%.' });
    expect(exchangeLog(exchange(2, { heard: '', reply: 'Não ouvi nada.', ok: false }))).toEqual({ level: 'warn', text: 'Modo local · Não ouvi nada.' });
  });

  it('polls faster while a turn is running', () => {
    const state = parseLocalMode(RAW);
    expect(pollDelay(state)).toBe(600);
    expect(pollDelay(state && { ...state, state: 'idle' })).toBe(3_000);
    expect(pollDelay(null)).toBe(10_000);
  });
});

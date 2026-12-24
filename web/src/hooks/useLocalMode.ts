import { useCallback, useEffect, useRef, useState } from 'react';
import { useHud } from '../lib/hudStore';
import { exchangeLog, type LocalModeState, localModeTitle, newExchanges, parseLocalMode, pollDelay } from '../lib/localMode';

export interface LocalMode {
  state: LocalModeState | null;
  /** O botão Falar: o servidor grava uma fala pelo microfone do PC. */
  listen: () => Promise<void>;
}

/**
 * LOC-48: com JARVIS_OFFLINE ligado, acompanha o modo sem internet do servidor. Quando ele entra ou
 * sai, avisa; cada fala atendida localmente vai para o registro do HUD.
 */
export function useLocalMode(enabled: boolean): LocalMode {
  const [state, setState] = useState<LocalModeState | null>(null);
  const lastSeen = useRef<number | null>(null);
  const wasActive = useRef(false);
  const [tick, setTick] = useState(0);

  const apply = useCallback((next: LocalModeState | null) => {
    setState(next);
    if (!next) return;
    const hud = useHud.getState();
    if (next.active !== wasActive.current) {
      wasActive.current = next.active;
      if (next.active) {
        hud.addLog('warn', `${localModeTitle(next)} · só os comandos rápidos`);
        hud.pushToast({ level: 'warn', title: localModeTitle(next), message: 'Sem o modelo: só os comandos rápidos, transcritos neste PC.', code: 'LOC-48' });
      } else if (lastSeen.current !== null) {
        hud.addLog('ok', 'Conexão de volta · o Jarvis completo voltou');
        hud.pushToast({ level: 'info', title: 'Conexão de volta', message: 'A palavra de ativação abre o link de novo.', code: 'LOC-48' });
      }
    }
    const fresh = newExchanges(next.history, lastSeen.current ?? Number.MAX_SAFE_INTEGER);
    // Na primeira leitura o histórico já existente não vai de novo para o registro.
    if (lastSeen.current !== null) {
      for (const item of fresh) {
        const { level, text } = exchangeLog(item);
        hud.addLog(level, text);
      }
    }
    lastSeen.current = Math.max(lastSeen.current ?? 0, ...next.history.map((item) => item.id));
  }, []);

  useEffect(() => {
    if (!enabled) {
      setState(null);
      return;
    }
    let cancelled = false;
    let timer: number | undefined;
    const load = async () => {
      let next: LocalModeState | null = null;
      try {
        const response = await fetch('/api/local', { cache: 'no-store' });
        if (response.ok) next = parseLocalMode(await response.json());
      } catch {
        // Servidor fora do ar: tenta de novo na próxima rodada.
      }
      if (cancelled) return;
      apply(next);
      timer = window.setTimeout(load, pollDelay(next));
    };
    void load();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [enabled, apply, tick]);

  const listen = useCallback(async () => {
    try {
      const response = await fetch('/api/local/listen', { method: 'POST' });
      if (response.ok) apply(parseLocalMode(await response.json()));
    } catch {
      // A próxima leitura mostra o estado.
    }
    setTick((count) => count + 1);
  }, [apply]);

  return { state, listen };
}

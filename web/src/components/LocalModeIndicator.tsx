import { useLocalMode } from '../hooks/useLocalMode';
import { localModeHint, localModeTitle, phaseLabel } from '../lib/localMode';

/** LOC-48: aviso do modo sem internet, com o botão Falar, a última fala e o que dá para fazer. */
export function LocalModeIndicator({ enabled }: { enabled: boolean }) {
  const { state, listen } = useLocalMode(enabled);
  if (!state?.active) return null;
  const last = state.history.at(-1);
  const idle = state.state === 'idle';

  return (
    <section className="local-alert" aria-live="polite" aria-label={localModeTitle(state)}>
      <header className="local-alert__head">
        <i className={`local-alert__dot${idle ? '' : ' local-alert__dot--busy'}`} aria-hidden />
        <span className="local-alert__label">{localModeTitle(state)}</span>
        <span className="local-alert__meta">{phaseLabel(state.state)}</span>
        <button type="button" className="local-alert__talk" onClick={() => void listen()} disabled={!idle}>
          Falar
        </button>
      </header>
      <p className="local-alert__msg">{localModeHint(state)}</p>
      {last && (
        <p className="local-alert__last">
          {last.heard && <span className="local-alert__heard">“{last.heard}” → </span>}
          {last.reply}
          {!last.spoken && <span className="local-alert__hint"> (só no HUD)</span>}
        </p>
      )}
      {state.reason === 'offline' && state.down.length > 0 && (
        <p className="local-alert__hint">Sem resposta de {state.down.join(', ')}. Volta sozinho quando a conexão voltar.</p>
      )}
      <details className="local-alert__help">
        <summary>O que dá para fazer</summary>
        <ul>
          {state.commands.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      </details>
    </section>
  );
}

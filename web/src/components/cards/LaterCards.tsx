import { useClock } from '../../hooks/useClock';
import '../../styles/later.css';
import { awayText, jobLabel, jobsSummary, jobTime, JOB_STATE_LABELS, ntfyTopic, pushSummary, useJobs, weekRange, weekStats, type PushState } from '../../lib/later';
import type { JobsData, WeeklyData } from '../../lib/types';

const hourFormat = new Intl.DateTimeFormat('pt-BR', { hour: '2-digit', minute: '2-digit' });

/** SEG-49: as tarefas em segundo plano, com o resultado e os botões de cancelar e tirar da lista. */
export function JobsBody({ data, editable = true }: { data: JobsData; editable?: boolean }) {
  const live = useJobs((s) => s.data);
  const cancel = useJobs((s) => s.cancel);
  const remove = useJobs((s) => s.remove);
  const error = useJobs((s) => s.error);
  const now = useClock(30_000);
  // Depois de um clique a lista viva vale mais que o painel projetado.
  const current = live ?? data;
  return (
    <div className="day">
      <div className="day__summary" role="status">
        {jobsSummary(current)}
      </div>
      {current.jobs.length === 0 ? (
        <p className="day__empty">Diga “pesquisa X e me avisa quando terminar” ou “fica de olho no site Y”.</p>
      ) : (
        <ul className="jobs" aria-label="Tarefas em segundo plano">
          {current.jobs.map((job) => (
            <li key={job.id} className={`job job--${job.state}`}>
              <div className="job__head">
                <span className="job__state">{JOB_STATE_LABELS[job.state]}</span>
                <span className="job__label">{jobLabel(job)}</span>
                <span className="job__time">{jobTime(job, now)}</span>
                {editable &&
                  (job.state === 'running' ? (
                    <button type="button" className="chip-btn" onClick={() => void cancel(job.id)} aria-label={`Cancelar ${jobLabel(job)}`}>
                      Cancelar
                    </button>
                  ) : (
                    <button type="button" className="chip-btn" onClick={() => void remove(job.id)} aria-label={`Tirar da lista ${jobLabel(job)}`}>
                      Tirar
                    </button>
                  ))}
              </div>
              {job.result && <p className="job__result">{job.result}</p>}
              {job.sources.length > 0 && (
                <div className="osint__sources">
                  Fontes (conteúdo externo):{' '}
                  {job.sources.slice(0, 4).map((source, index) => (
                    <span key={source.url}>
                      {index > 0 && ' · '}
                      <a href={source.url} target="_blank" rel="noreferrer noopener">
                        {source.title}
                      </a>
                    </span>
                  ))}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {error && (
        <div className="notice" role="alert">
          {error}
        </div>
      )}
    </div>
  );
}

/** SEM-50: os números grandes da semana e o resumo falado. */
export function WeeklyBody({ data }: { data: WeeklyData }) {
  const stats = weekStats(data);
  return (
    <div className="day">
      <div className="day__summary">Últimos 7 dias · {weekRange(data)}</div>
      <div className="speed week__stats">
        {stats.map((stat) => (
          <div key={stat.label}>
            <span>{stat.label}</span>
            <b>{stat.value}</b>
            {stat.hint && <small>{stat.hint}</small>}
          </div>
        ))}
      </div>
      <p className="week__summary">{data.summary}</p>
      {data.tasks && data.tasks.open_items.length > 0 && (
        <div className="week__list">
          <span>Ainda abertas</span>
          <ul>
            {data.tasks.open_items.map((text) => (
              <li key={text}>{text}</li>
            ))}
          </ul>
        </div>
      )}
      {data.notices.items.length > 0 && (
        <div className="week__list">
          <span>Avisos marcantes</span>
          <ul>
            {data.notices.items.map((text, index) => (
              <li key={`${index}-${text}`}>{text}</li>
            ))}
          </ul>
        </div>
      )}
      <div className="osint__sources">
        {data.source === 'model' ? 'Resumo pelo Gemini' : 'Só os números (sem modelo)'} · {hourFormat.format(new Date(data.generated_at))}
      </div>
    </div>
  );
}

/** CEL-48: estado dos avisos no celular, o tópico do ntfy para assinar e os botões de testar e pausar. */
export function PushBody({ push, local }: { push: PushState; local: boolean }) {
  const { status, busy, note, act } = push;
  const now = useClock(30_000);
  if (!status) return <p className="day__empty">Lendo o estado no servidor…</p>;
  if (!status.enabled)
    return (
      <div className="notice">
        <strong>Desligado.</strong> Ponha <code>JARVIS_PUSH=true</code> no <code>.env</code> e reinicie o Jarvis. Veja <code>docs/avisos.md</code>.
      </div>
    );
  const topic = ntfyTopic(status.ntfy_url);
  const last = status.recent?.[0];
  return (
    <div className="day">
      <div className="day__summary" role="status">
        {pushSummary(status)}
      </div>
      {topic && status.ntfy_url && (
        <div className="push__topic">
          <span>Tópico do ntfy (funciona como senha)</span>
          <code>{topic}</code>
          <a href={status.ntfy_url} target="_blank" rel="noreferrer noopener">
            {status.ntfy_url}
          </a>
        </div>
      )}
      {(status.channels ?? [])
        .filter((channel) => !channel.ready)
        .map((channel) => (
          <div key={channel.name} className="notice">
            <strong>{channel.name === 'telegram' ? 'Telegram' : 'ntfy'}:</strong> {channel.detail}
          </div>
        ))}
      {awayText(status) && <p className="day__empty">{awayText(status)}</p>}
      {last && (
        <p className="day__empty">
          Último envio: {last.title}, {Math.max(0, Math.round((now - last.at * 1000) / 60_000))} min atrás
          {last.results.some((item) => !item.ok) ? ' (com falha)' : ''}.
        </p>
      )}
      {status.last_error && (
        <div className="notice" role="alert">
          {status.last_error}
        </div>
      )}
      {local && (
        <div className="push__actions">
          <button type="button" className="chip-btn" disabled={busy} onClick={() => void act('test')}>
            Mandar teste
          </button>
          <button type="button" className="chip-btn" disabled={busy} onClick={() => void act(status.paused ? 'on' : 'off')}>
            {status.paused ? 'Voltar a mandar' : 'Pausar'}
          </button>
        </div>
      )}
      {note && (
        <p className="day__empty" role="status">
          {note}
        </p>
      )}
      <p className="osint__note">Por voz: “manda um teste pro meu celular”, “para de mandar avisos pro celular”.</p>
    </div>
  );
}

/** VID-51: se a frase de confirmação foi falada pela voz cadastrada do dono (voiceprint.py). */
export type VoiceCheckStatus = 'verified' | 'rejected' | 'blocked' | 'unheard' | 'off';

export interface VoiceCheck {
  status: VoiceCheckStatus;
  similarity: number | null;
  at: number;
}

export interface VoiceprintEvent {
  type: 'voiceprint';
  code?: string | null;
  status: VoiceCheckStatus;
  similarity?: number | null;
  ts: number;
}

const KEEP = 6;

/** Guarda o último resultado de cada código (os mais recentes), para o painel que mostra aquele código. */
export function rememberVoiceCheck(
  checks: Record<string, VoiceCheck>,
  event: VoiceprintEvent,
  now: number,
): Record<string, VoiceCheck> {
  if (!event.code) return checks;
  const next = { ...checks, [event.code]: { status: event.status, similarity: event.similarity ?? null, at: now } };
  const codes = Object.keys(next).sort((a, b) => next[b].at - next[a].at);
  return Object.fromEntries(codes.slice(0, KEEP).map((code) => [code, next[code]]));
}

const LABELS: Record<VoiceCheckStatus, { text: string; tone: 'ok' | 'warn' | 'danger' | 'off' }> = {
  verified: { text: 'Voz do dono verificada', tone: 'ok' },
  rejected: { text: 'Voz não reconhecida · tente de novo', tone: 'danger' },
  blocked: { text: 'Voz não reconhecida · código bloqueado', tone: 'danger' },
  unheard: { text: 'Não deu para ouvir a voz · repita', tone: 'warn' },
  off: { text: 'Voz não conferida', tone: 'off' },
};

export function voiceCheckLabel(check: VoiceCheck): { text: string; tone: 'ok' | 'warn' | 'danger' | 'off' } {
  const label = LABELS[check.status];
  if (check.similarity === null || check.status === 'off' || check.status === 'unheard') return label;
  return { ...label, text: `${label.text} (${Math.round(check.similarity * 100)}%)` };
}

/** Linha do registro do HUD; o código não vai para o registro. */
export function voiceCheckLog(event: VoiceprintEvent): { level: 'ok' | 'warn'; text: string } | null {
  if (event.status === 'off') return null;
  const { text } = voiceCheckLabel({ status: event.status, similarity: event.similarity ?? null, at: 0 });
  return { level: event.status === 'verified' ? 'ok' : 'warn', text: `Confirmação · ${text}` };
}

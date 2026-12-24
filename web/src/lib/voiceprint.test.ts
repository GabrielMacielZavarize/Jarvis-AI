import { describe, expect, it } from 'vitest';
import { rememberVoiceCheck, voiceCheckLabel, voiceCheckLog, type VoiceprintEvent } from './voiceprint';

const event = (status: VoiceprintEvent['status'], code: string | null = '482913', similarity: number | null = 0.81): VoiceprintEvent => ({
  type: 'voiceprint',
  code,
  status,
  similarity,
  ts: 1,
});

describe('rememberVoiceCheck', () => {
  it('keeps the latest result of each code', () => {
    let checks = rememberVoiceCheck({}, event('rejected', '482913', 0.2), 1);
    checks = rememberVoiceCheck(checks, event('verified'), 2);
    expect(checks['482913']).toEqual({ status: 'verified', similarity: 0.81, at: 2 });
  });

  it('ignores events without a code and forgets old codes', () => {
    expect(rememberVoiceCheck({}, event('verified', null), 1)).toEqual({});
    let checks = {};
    for (let index = 0; index < 10; index++) checks = rememberVoiceCheck(checks, event('verified', `00000${index}`), index);
    expect(Object.keys(checks)).toHaveLength(6);
    expect(checks).toHaveProperty('000009');
    expect(checks).not.toHaveProperty('000000');
  });
});

describe('voiceCheckLabel', () => {
  it('says whether the owner voice was recognised', () => {
    expect(voiceCheckLabel({ status: 'verified', similarity: 0.81, at: 0 })).toEqual({ text: 'Voz do dono verificada (81%)', tone: 'ok' });
    expect(voiceCheckLabel({ status: 'rejected', similarity: 0.12, at: 0 }).tone).toBe('danger');
    expect(voiceCheckLabel({ status: 'unheard', similarity: null, at: 0 }).text).toBe('Não deu para ouvir a voz · repita');
    expect(voiceCheckLabel({ status: 'off', similarity: null, at: 0 }).tone).toBe('off');
  });

  it('logs without the code', () => {
    expect(voiceCheckLog(event('rejected'))).toEqual({ level: 'warn', text: 'Confirmação · Voz não reconhecida · tente de novo (81%)' });
    expect(voiceCheckLog(event('off'))).toBeNull();
  });
});

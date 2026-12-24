import { create } from 'zustand';
import { DEFAULT_HOME, locateHost } from './geo';
import { addLatency, type LatencyStats } from './latency';
import { INITIAL_GESTURES } from './gestures';
import { describePanel, matchPanels } from './panels';
import { DEFAULT_VIEW, type ViewId } from './views';
import type { PresenceState } from './presence';
import type { HandFrame } from './vision';
import { rememberVoiceCheck, type VoiceCheck, type VoiceprintEvent } from './voiceprint';
import type {
  CameraState,
  ChatLine,
  DictationState,
  CardDataMap,
  GestureLive,
  CardKind,
  GeoPoint,
  HudCard,
  HudPanelAction,
  JarvisMode,
  LinkKind,
  LogEntry,
  LogLevel,
  NetLink,
  PanelCommandResult,
  SceneLevel,
  Toast,
  ToastLevel,
} from './types';

const MAX_CARDS = 4;
const MAX_TOASTS = 4;
/** How long a notification stays; critical ones wait for a click. */
const TOAST_MS: Record<ToastLevel, number> = { info: 6000, ok: 6000, warn: 9000, critical: 0 };
const MAX_LOG = 40;
const MAX_LINKS = 14;
const MAX_VOICE_STARTS = 60;
const LINK_TTL: Record<LinkKind, number> = { request: 5200, source: 6500, model: 3800, link: 4200 };

let counter = 0;
const nextId = (prefix: string) => `${prefix}-${Date.now().toString(36)}-${(counter++).toString(36)}`;

type StoredCard = HudCard & { key: string };

/** Cards that must not scroll away: anything waiting for a spoken code, running timers and the live camera. */
function isPinned(card: HudCard, now: number): boolean {
  if (card.kind === 'camera') return true;
  if (card.kind === 'email') return card.data.status === 'draft';
  if (card.kind === 'pointer') return card.data.status === 'pending';
  if (card.kind === 'routine') return card.data.status === 'running' || card.data.status === 'confirm';
  if (card.kind === 'calendar') return card.data.status === 'pending';
  if (card.kind === 'timer') return card.data.status === 'running' && (card.data.ends_at == null || card.data.ends_at > now);
  return false;
}

/** Keeps at most MAX_CARDS (newest first), dropping the oldest unpinned cards before pinned ones. */
export function trimCards<T extends HudCard>(cards: T[], now = Date.now()): T[] {
  const kept = [...cards];
  for (let index = kept.length - 1; index > 0 && kept.length > MAX_CARDS; index--) {
    if (!isPinned(kept[index], now)) kept.splice(index, 1);
  }
  return kept.slice(0, MAX_CARDS);
}

/** Cards with the same key replace each other instead of stacking. */
function cardKey(kind: CardKind, data: CardDataMap[CardKind]): string {
  if (kind === 'timer') return `timer:${(data as CardDataMap['timer']).id}`;
  if (kind === 'note') return `note:${(data as CardDataMap['note']).title}`;
  // Cada consulta do Olho de Deus fica no seu painel; repetir a mesma atualiza o que já está na tela.
  if (kind === 'osint') return `osint:${(data as CardDataMap['osint']).kind}:${(data as CardDataMap['osint']).target}`;
  return kind;
}

interface HudState {
  mode: JarvisMode;
  activeTool: string | null;
  /** What the active tool is working on ("São Paulo"), shown under the core. */
  activeToolDetail: string | null;
  demo: boolean;
  /** Last time the agent reported hearing the user's voice. */
  userHeardAt: number | null;
  /** Client-side times at which the user started speaking (for transcript ordering). */
  voiceStarts: number[];
  home: GeoPoint;
  links: NetLink[];
  cards: StoredCard[];
  /** Card shown enlarged in the middle of the HUD. */
  expandedId: string | null;
  log: LogEntry[];
  /** Webcam state polled from the server (null: server unreachable). */
  camera: CameraState | null;
  /** Dictation mode (DIT-29) shown by the DITADO indicator. */
  dictation: DictationState | null;
  /** Hand gestures (GST-18) as the engine last reported them, for the Gestos panel. */
  gestures: GestureLive;
  /** The hands the gesture engine sees, drawn over the Câmera panel's feed. */
  hands: HandFrame | null;
  /** PRS-25 as last polled (null: off or the server did not answer). */
  presence: PresenceState | null;
  /** VID-49: se a voz da confirmação de cada código foi reconhecida (os códigos mais recentes). */
  voiceChecks: Record<string, VoiceCheck>;
  /** The conversation on screen, so the Câmera panel can show what Jarvis said about a photo. */
  transcript: ChatLine[];
  /** Gemini Live model the agent is using right now (null until the link reports it). */
  liveModel: string | null;
  /** Response time of the recent turns. */
  latency: LatencyStats | null;
  /** Cinema mode: only the core and the caption, no panels. */
  cinema: boolean;
  /** Ambient mode: idle screen with the big clock, core at low power. */
  ambient: boolean;
  /** Área de trabalho aberta (abas do topo). */
  view: ViewId;
  /** Paleta de comandos (Ctrl+K) aberta. */
  palette: boolean;
  /** Quality the 3D scene is rendering at and the frame rate measured. */
  sceneQuality: { level: SceneLevel; fps: number | null };
  toasts: Toast[];
  setMode: (mode: JarvisMode) => void;
  setActiveTool: (name: string | null, detail?: string | null) => void;
  setDemo: (demo: boolean) => void;
  setUserHeardAt: (ts: number | null) => void;
  addVoiceStart: (ts: number) => void;
  resetVoice: () => void;
  setHome: (home: GeoPoint) => void;
  addLinks: (hosts: string[], kind: LinkKind) => void;
  /** Arcos até lugares com coordenada conhecida (o alvo de uma consulta do Olho de Deus). */
  addGeoLinks: (points: (GeoPoint & { host: string })[], kind: LinkKind, ttl?: number) => void;
  pruneLinks: () => void;
  closeCards: (kinds: CardKind[]) => void;
  pushCard: <K extends CardKind>(kind: K, data: CardDataMap[K]) => void;
  dismissCard: (id: string) => void;
  /** New data for a card that stays where it is (the Memória panel after its delete button). */
  updateCard: <K extends CardKind>(id: string, kind: K, data: CardDataMap[K]) => void;
  clearCards: () => void;
  setExpanded: (id: string | null) => void;
  /**
   * Executes a panel command from the agent and reports what really happened.
   * Targets are kinds ("screen"), "last" or words of the title shown on the panel.
   */
  runPanelCommand: (action: HudPanelAction, targets: string[]) => PanelCommandResult;
  addLog: (level: LogLevel, text: string) => void;
  clearLog: () => void;
  setCamera: (camera: CameraState | null) => void;
  setDictation: (dictation: DictationState | null) => void;
  setGestures: (gestures: GestureLive) => void;
  setHands: (hands: HandFrame | null) => void;
  setPresence: (presence: PresenceState | null) => void;
  recordVoiceCheck: (event: VoiceprintEvent) => void;
  setTranscript: (lines: ChatLine[]) => void;
  setLiveModel: (model: string | null) => void;
  recordLatency: (seconds: number) => void;
  setCinema: (cinema: boolean) => void;
  setAmbient: (ambient: boolean) => void;
  setView: (view: ViewId) => void;
  setPalette: (open: boolean) => void;
  setSceneQuality: (level: SceneLevel, fps: number | null) => void;
  /** Holographic notification on the right edge; returns its id. */
  pushToast: (toast: Omit<Toast, 'id' | 'createdAt' | 'ttl'>) => string;
  dismissToast: (id: string) => void;
  /** Opens the Câmera panel unless it is already on screen (keeps the analysed frame). */
  openCamera: () => void;
}

export const useHud = create<HudState>((set, get) => ({
  mode: 'standby',
  activeTool: null,
  activeToolDetail: null,
  demo: false,
  userHeardAt: null,
  voiceStarts: [],
  home: DEFAULT_HOME,
  links: [],
  cards: [],
  expandedId: null,
  log: [],
  camera: null,
  dictation: null,
  gestures: INITIAL_GESTURES,
  hands: null,
  presence: null,
  voiceChecks: {},
  transcript: [],
  liveModel: null,
  latency: null,
  cinema: false,
  ambient: false,
  view: DEFAULT_VIEW,
  palette: false,
  sceneQuality: { level: 'high', fps: null },
  toasts: [],
  setMode: (mode) => set((s) => (s.mode === mode ? s : { mode })),
  setActiveTool: (activeTool, detail = null) => set({ activeTool, activeToolDetail: activeTool ? detail : null }),
  setDemo: (demo) => set({ demo }),
  setUserHeardAt: (userHeardAt) => set({ userHeardAt }),
  addVoiceStart: (ts) => set((s) => ({ voiceStarts: [...s.voiceStarts, ts].slice(-MAX_VOICE_STARTS) })),
  resetVoice: () => set({ voiceStarts: [], userHeardAt: null }),
  setHome: (home) => set({ home }),
  addLinks: (hosts, kind) =>
    set((s) => {
      const now = Date.now();
      const fresh = hosts.map((host, index) => {
        const place = locateHost(host);
        return {
          id: nextId('link'),
          host,
          label: place.name,
          lat: place.lat,
          lon: place.lon,
          kind,
          // Staggered so several connections fan out instead of firing at once.
          createdAt: now + index * 140,
          ttl: LINK_TTL[kind],
        };
      });
      const alive = s.links.filter((link) => now - link.createdAt < link.ttl + 1500);
      return { links: [...alive, ...fresh].slice(-MAX_LINKS) };
    }),
  addGeoLinks: (points, kind, ttl) =>
    set((s) => {
      const now = Date.now();
      const fresh = points.map((point, index) => ({
        id: nextId('link'),
        host: point.host,
        label: point.name,
        lat: point.lat,
        lon: point.lon,
        kind,
        createdAt: now + index * 140,
        ttl: ttl ?? LINK_TTL[kind],
      }));
      const alive = s.links.filter((link) => now - link.createdAt < link.ttl + 1500);
      return { links: [...alive, ...fresh].slice(-MAX_LINKS) };
    }),
  pruneLinks: () =>
    set((s) => {
      const now = Date.now();
      const alive = s.links.filter((link) => now - link.createdAt < link.ttl + 1500);
      return alive.length === s.links.length ? s : { links: alive };
    }),
  closeCards: (kinds) => set((s) => ({ cards: s.cards.filter((card) => !kinds.includes(card.kind)), expandedId: null })),
  pushCard: (kind, data) =>
    set((s) => {
      const key = cardKey(kind, data);
      const existing = s.cards.find((c) => c.key === key);
      const card = {
        id: existing?.id ?? nextId('card'),
        key,
        kind,
        data,
        createdAt: Date.now(),
      } as StoredCard;
      const others = s.cards.filter((c) => c.key !== key);
      const cards = trimCards([card, ...others]);
      return { cards, expandedId: cards.some((c) => c.id === s.expandedId) ? s.expandedId : null };
    }),
  dismissCard: (id) =>
    set((s) => ({ cards: s.cards.filter((c) => c.id !== id), expandedId: s.expandedId === id ? null : s.expandedId })),
  updateCard: (id, kind, data) =>
    set((s) => ({
      cards: s.cards.map((card) => (card.id === id && card.kind === kind ? ({ ...card, data } as StoredCard) : card)),
    })),
  clearCards: () => set({ cards: [], expandedId: null }),
  setExpanded: (expandedId) => set({ expandedId }),
  runPanelCommand: (action, targets) => {
    const { cards, expandedId } = get();
    const now = Date.now();
    let changed: HudCard[] = [];
    let unmatched: string[] = [];
    if (action === 'close' || action === 'expand') {
      const found = matchPanels(cards, targets, now);
      unmatched = found.unmatched;
      changed = action === 'expand' ? found.matched.slice(0, 1) : found.matched;
    }
    if (action === 'close') {
      const ids = new Set(changed.map((card) => card.id));
      set((s) => ({
        cards: s.cards.filter((card) => !ids.has(card.id)),
        expandedId: s.expandedId && ids.has(s.expandedId) ? null : s.expandedId,
      }));
    } else if (action === 'close_all') {
      changed = cards;
      set({ cards: [], expandedId: null });
    } else if (action === 'expand') {
      if (changed.length > 0) set({ expandedId: changed[0].id });
    } else if (action === 'collapse') {
      changed = cards.filter((card) => card.id === expandedId);
      set({ expandedId: null });
    }
    const state = get();
    return {
      open: state.cards.map((card) => describePanel(card, state.expandedId, now)),
      changed: changed.map((card) => describePanel(card, state.expandedId, now)),
      unmatched,
    };
  },
  addLog: (level, text) =>
    set((s) => ({
      log: [{ id: nextId('log'), ts: Date.now(), level, text }, ...s.log].slice(0, MAX_LOG),
    })),
  clearLog: () => set({ log: [] }),
  setCamera: (camera) => set({ camera }),
  setDictation: (dictation) => set({ dictation }),
  setGestures: (gestures) => set({ gestures }),
  setHands: (hands) => set({ hands }),
  setPresence: (presence) => set({ presence }),
  recordVoiceCheck: (event) => set((s) => ({ voiceChecks: rememberVoiceCheck(s.voiceChecks, event, Date.now()) })),
  setTranscript: (transcript) => set((s) => (s.transcript === transcript ? s : { transcript })),
  setLiveModel: (liveModel) => set({ liveModel }),
  recordLatency: (seconds) => set((s) => ({ latency: addLatency(s.latency, seconds) })),
  setCinema: (cinema) => set({ cinema }),
  setAmbient: (ambient) => set((s) => (s.ambient === ambient ? s : { ambient })),
  // Trocar de área tira o modo cinema: ele esconde justamente os painéis que a área mostra.
  setView: (view) => set((s) => (s.view === view ? s : { view, cinema: view === 'home' ? s.cinema : false })),
  setPalette: (palette) => set((s) => (s.palette === palette ? s : { palette })),
  setSceneQuality: (level, fps) =>
    set((s) => (s.sceneQuality.level === level && s.sceneQuality.fps === fps ? s : { sceneQuality: { level, fps } })),
  pushToast: (toast) => {
    const id = nextId('toast');
    set((s) => ({
      toasts: [{ ...toast, id, createdAt: Date.now(), ttl: TOAST_MS[toast.level] }, ...s.toasts].slice(0, MAX_TOASTS),
    }));
    return id;
  },
  dismissToast: (id) => set((s) => ({ toasts: s.toasts.filter((toast) => toast.id !== id) })),
  openCamera: () => {
    if (!get().cards.some((card) => card.kind === 'camera')) get().pushCard('camera', {});
  },
}));

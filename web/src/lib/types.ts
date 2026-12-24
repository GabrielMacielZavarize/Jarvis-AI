import type { VoiceprintEvent } from './voiceprint';

export type JarvisMode =
  | 'offline'
  | 'standby'
  | 'connecting'
  | 'listening'
  | 'thinking'
  | 'speaking'
  | 'error';

export type CardKind =
  | 'weather'
  | 'search'
  | 'news'
  | 'time'
  | 'diagnostics'
  | 'timer'
  | 'note'
  | 'email'
  | 'media'
  | 'screen'
  | 'install'
  | 'camera'
  | 'pointer'
  | 'memory'
  | 'explain'
  | 'routine'
  | 'calendar'
  | 'diary'
  | 'osint'
  | 'tasks'
  | 'briefing'
  | 'quotes'
  | 'speed'
  | 'jobs'
  | 'weekly';

export interface WeatherDay {
  date: string;
  code: number;
  label: string;
  max: number;
  min: number;
  rain?: number | null;
}

export interface WeatherData {
  location: string;
  country?: string | null;
  latitude: number;
  longitude: number;
  timezone?: string | null;
  current: {
    temperature: number;
    feels_like?: number | null;
    humidity: number;
    wind: number;
    code: number;
    label: string;
    is_day?: number;
  };
  daily: WeatherDay[];
  /** Next 24 hours, for the temperature chart (older agents send none). */
  hourly?: WeatherHour[];
}

export interface WeatherHour {
  /** Local time without offset, as Open-Meteo sends it: "2026-10-19T15:00". */
  time: string;
  temp: number;
  rain?: number | null;
}

export interface SearchData {
  query: string;
  results: { title: string; url: string; snippet: string }[];
}

export interface NewsData {
  topic: string;
  items: {
    title: string;
    url: string;
    source?: string;
    date?: string | null;
    snippet?: string;
    image?: string | null;
  }[];
}

export interface TimeData {
  location: string;
  timezone: string;
  iso: string;
  utc_offset: string;
  latitude?: number | null;
  longitude?: number | null;
}

export interface DiagnosticsData {
  hostname: string;
  os: string;
  cpu: { percent: number; cores: number; per_core: number[]; freq_mhz?: number | null };
  memory: { percent: number; used_gb: number; total_gb: number };
  disk: { mount: string; percent: number; used_gb: number; total_gb: number };
  battery?: { percent: number; plugged: boolean } | null;
  uptime_s: number;
  processes: number;
  top?: { name: string; cpu: number; mem_mb: number }[];
  net?: { sent_mb: number; recv_mb: number } | null;
}

export interface TimerData {
  id: string;
  label: string;
  duration_s?: number;
  ends_at?: number;
  status: 'running' | 'done';
}

export interface NoteData {
  title: string;
  content: string;
}

export interface EmailData {
  /** address = dictated address assembled by check_email_address, waiting for the user's OK. */
  status: 'address' | 'draft' | 'sent' | 'cancelled';
  to: string;
  cc?: string | null;
  subject?: string;
  preview?: string;
  code?: string;
  /** Only for status "address": whether it is in JARVIS_ALLOWED_EMAILS, and the closest one if not. */
  allowed?: boolean;
  suggestion?: string | null;
}

export interface InstallPackage {
  name: string;
  id: string;
  version?: string | null;
  source: 'winget' | 'msstore';
  match?: string | null;
}

export interface InstallData {
  status: 'results' | 'pending' | 'installing' | 'installed' | 'failed' | 'cancelled';
  query?: string;
  candidates?: InstallPackage[];
  package?: InstallPackage;
  code?: string;
  message?: string;
}

export type MemoryCategory = 'perfil' | 'preferencia' | 'agenda' | 'trabalho' | 'pessoas' | 'outro';

/** One fact the user asked Jarvis to remember (memoria.json). */
export interface MemoryItem {
  id: string;
  fact: string;
  category: MemoryCategory;
  /** ISO date-time of when it was saved. */
  created_at: string;
  /** How recall found it when the search used embeddings: by meaning or by the same words. */
  match?: 'meaning' | 'words';
  /** Cosine similarity with the question (0 to 1). */
  score?: number;
}

export interface MemoryData {
  /** list = recall/panel refresh; saved = remember; forgotten = forget or the panel's delete button. */
  status: 'list' | 'saved' | 'forgotten' | 'refused';
  /** Newest first; at most 30 (``total`` counts all of them). */
  items: MemoryItem[];
  total: number;
  /** Words recall filtered by. */
  query?: string | null;
  /** semantic = embeddings + words; words = the plain search (offline, no key or switched off). */
  search?: 'semantic' | 'words' | null;
  /** Id of the memory just saved. */
  highlight?: string | null;
  message?: string | null;
}

/** DIA-36: the summary of one past conversation (diario.json). */
export interface DiaryEntry {
  id: string;
  /** Local day the conversation started: "2026-10-19". */
  date: string;
  /** ISO date-time with offset. */
  started_at: string;
  ended_at?: string;
  title: string;
  asked: string[];
  decided: string[];
  pending: string[];
  topics?: string[];
  /** How the lookup found it when it used embeddings. */
  match?: 'meaning' | 'words';
  score?: number;
}

export interface DiaryData {
  /** list = diary_lookup or panel refresh; forgotten = deleted; skipped = "esquece essa conversa". */
  status: 'list' | 'forgotten' | 'skipped';
  /** Newest first; at most 20 (``total`` counts the whole diary). */
  items: DiaryEntry[];
  total: number;
  query?: string | null;
  /** "ontem (19/10)", "semana passada (12/10 a 18/10)". */
  period?: string | null;
  search?: 'semantic' | 'words' | null;
  message?: string | null;
}

export interface ExplainBlock {
  language: string;
  code: string;
  /** Where it goes ("Linha 42 de UserController.php"). */
  label?: string;
}

/** Screen assistant (TEL-31): what Jarvis read on screen and its explanation, with code to copy. */
export interface ExplainData {
  /** reading/thinking = in progress; raw = no text model, the text went to the voice session. */
  status: 'reading' | 'thinking' | 'done' | 'empty' | 'raw' | 'refused' | 'error';
  task: 'explain_error' | 'whats_wrong' | 'explain_code' | 'summarize' | 'translate' | 'explain';
  task_label: string;
  /** "janela 'PhpStorm'", "seleção em janela 'Chrome'"... */
  source: string;
  /** "texto selecionado", "texto da janela", "print perto do cursor"... */
  via: string;
  title: string;
  explanation: string;
  cause: string;
  fix: string;
  blocks: ExplainBlock[];
  message: string;
  /** How many secrets were masked before the text left the computer. */
  redacted?: number;
  /** Index of the block "copia a correção" put on the clipboard. */
  copied?: number | null;
  injection?: boolean;
}

export type RoutineStepStatus = 'pending' | 'running' | 'ok' | 'error' | 'skipped' | 'confirm' | 'cancelled';

export interface RoutineStep {
  label: string;
  status: RoutineStepStatus;
  /** What the tool answered, or why the step failed. */
  detail: string;
}

/** ROT-24: one run of a routine (bom dia, modo foco...), updated as each step finishes. */
export interface RoutineData {
  id: string;
  name: string;
  /** voz = the user asked; agenda = the schedule fired it. */
  trigger: 'voz' | 'agenda' | 'contexto';
  /** confirm = a dangerous step (lock the PC, close an app) waits for the user's "sim". */
  status: 'running' | 'confirm' | 'done' | 'partial' | 'failed';
  started_at: number;
  steps: RoutineStep[];
}

/** One Google Calendar event (calendar_tools.Evento.to_card); times are ISO in America/Sao_Paulo. */
export interface CalendarEvent {
  id: string;
  title: string;
  start: string;
  end: string;
  all_day: boolean;
  location?: string | null;
  /** Video call link (Meet, Zoom...). */
  link?: string | null;
}

/** AGD-27: the day's agenda, or a change waiting for "confirmar agenda <código>". */
export interface CalendarData {
  status: 'agenda' | 'pending' | 'created' | 'updated' | 'deleted' | 'cancelled';
  /** "hoje (segunda, 19 de outubro)". */
  label: string;
  /** ISO date of the day shown. */
  date: string;
  events: CalendarEvent[];
  action?: 'create' | 'update' | 'delete';
  code?: string | null;
  /** The change being prepared, as Jarvis understood it. */
  pending?: { title: string; when: string; location?: string | null; before?: string | null } | null;
  /** Id of the event the change/reminder is about. */
  highlight?: string | null;
  message?: string | null;
}

export interface MediaData {
  service: string;
  title: string;
  url: string;
  channel?: string;
  thumbnail?: string;
}

export interface ScreenData {
  url: string;
  label: string;
  takenAt: number;
}

/** Webcam panel: always the live feed; `snapshot` is the frame Jarvis analysed (look_at_camera). */
export interface CameraData {
  snapshot?: string | null;
  takenAt?: number | null;
  question?: string | null;
}

/** GET /api/camera/state: the webcam owned by the HUD server (camera.CameraHub). */
export type DictationPhase = 'on' | 'typing' | 'warn' | 'off' | 'once';
export type DictationBeep = 'start' | 'tick' | 'error' | 'end';

/** Dictation mode (DIT-29), sent by dictation.py on the jarvis.hud topic. */
export interface DictationEvent {
  type: 'dictation';
  state: DictationPhase;
  active: boolean;
  message?: string;
  /** End of what this dictation wrote in the field. */
  tail?: string;
  /** Text just typed (may start with a space or a line break). */
  typed?: string;
  /** What the user said in this utterance. */
  heard?: string;
  erased?: number;
  commands?: string[];
  caps?: boolean;
  window?: string | null;
  beep?: DictationBeep | null;
  ts: number;
}

/** What the DITADO indicator shows. */
export interface DictationState {
  active: boolean;
  phase: DictationPhase;
  tail: string;
  /** The last typed piece, highlighted at the end of the tail. */
  typed: string;
  heard: string;
  message: string;
  commands: string[];
  caps: boolean;
  window: string | null;
  chars: number;
  updatedAt: number;
}

export interface CameraState {
  enabled: boolean;
  /** Device open (or opening): the webcam light is on. */
  active: boolean;
  /** Frames are arriving. */
  streaming: boolean;
  /** Feeds, snapshots and gesture readers currently holding the camera. */
  users: number;
  pinned: boolean;
  device: string | null;
  backend: string | null;
  width: number | null;
  height: number | null;
  fps: number;
  since: number | null;
  error: string | null;
}

export interface PointerLogEntry {
  ts: number;
  text: string;
  level: 'ok' | 'info' | 'warn' | 'error';
}

/** A mouse/keyboard action (MOU-20): what Jarvis clicked/typed, with the print and the target drawn. */
export interface PointerData {
  action_id: string;
  /** pending = waiting for "confirmar clique <código>"; running = a step of do_on_screen. */
  status: 'done' | 'running' | 'pending' | 'refused' | 'notfound' | 'stopped' | 'error' | 'cancelled';
  action: string;
  message: string;
  target?: string | null;
  label?: string | null;
  screen?: string | null;
  code?: string | null;
  step?: number | null;
  steps?: number | null;
  log: PointerLogEntry[];
  /** Blob URL of the annotated print, attached in the browser from the jarvis.pointer stream. */
  image?: string | null;
}

export type HudPanelAction = 'list' | 'close' | 'close_all' | 'expand' | 'collapse';

/** What the agent can ask the HUD over the `jarvis.hud` RPC. */
export type HudRequest =
  | { action: HudPanelAction; targets: string[] }
  | { action: 'mic' }
  | { action: 'end_session' }
  /** Colour theme and/or cinema mode; null leaves that part as it is. */
  | { action: 'appearance'; theme: string | null; cinema: boolean | null };

/** A panel as the user sees it: the agent gets the same title that is shown on screen. */
export interface PanelInfo {
  id: string;
  kind: CardKind;
  title: string;
  detail: string;
  expanded: boolean;
}

export interface PanelCommandResult {
  /** Panels still open, newest first. */
  open: PanelInfo[];
  /** Panels the command really closed/expanded/collapsed. */
  changed: PanelInfo[];
  /** Requested panels that matched nothing on screen. */
  unmatched: string[];
}

/** Microphone the browser captures from, reported to the agent ("qual microfone está conectado?"). */
export interface MicReport {
  label: string | null;
  device_id: string;
  is_default: boolean;
  enabled: boolean;
  /** Seconds since the browser last received sound from it (null: never in this session). */
  signal_s: number | null;
  /** Seconds since the agent last detected the user's voice (null: never). */
  heard_s: number | null;
  available: string[];
}

/** ODD-42: tipos de consulta do Olho de Deus (osint.py → KINDS). */
export type OsintKind = 'ip' | 'domain' | 'url' | 'cnpj' | 'cep' | 'ddd' | 'email' | 'username' | 'network';

export interface OsintVerdict {
  level: 'ok' | 'warn' | 'danger';
  label: string;
}

export interface OsintList {
  title: string;
  items: string[];
  total: number;
  /** Um nível por item (sinais de um link): info, warn ou danger. */
  levels?: string[];
  /** Um endereço por item (perfis encontrados). */
  links?: string[];
}

/** ODD-42: um aparelho que o PC viu na rede (netwatch.py → listing). */
export interface NetworkDevice {
  mac: string;
  ip: string;
  name: string;
  /** Já revisado: aprendido na primeira vez, ou nomeado/marcado por você. */
  known: boolean;
  /** MAC aleatório (celulares e notebooks modernos). */
  private: boolean;
  origin: 'aprendido' | 'novo';
  first_seen: string;
  last_seen: string;
}

export interface NetworkDevices {
  watching: boolean;
  devices: NetworkDevice[];
  unreviewed: number;
  learning: boolean;
  learning_until: string | null;
}

/** Resultado de uma consulta em fontes públicas (osint.py → _result). */
export interface OsintData {
  kind: OsintKind;
  label: string;
  target: string;
  title: string;
  summary: string;
  verdict: OsintVerdict | null;
  sections: { title: string; rows: [string, string][] }[];
  lists: OsintList[];
  /** Onde o alvo fica, para o globo. */
  point: { name: string; lat: number; lon: number } | null;
  notes: string[];
  sources: string[];
  ts: number;
}

/** TAR-43: uma tarefa como o painel mostra (tasks.py → card). */
export interface TaskItem {
  id: string;
  text: string;
  done: boolean;
  due: string | null;
  due_label: string;
  overdue: boolean;
}

export interface TasksData {
  tasks: TaskItem[];
  notes: { id: string; text: string; created_at: string }[];
  open: number;
  overdue: number;
  due_today: number;
  done_today: number;
}

/** COT-44: uma moeda em reais (quotes.py). */
export interface QuoteItem {
  code: string;
  base: string;
  name: string;
  value: number;
  change_pct: number | null;
  high: number | null;
  low: number | null;
  at: string;
}

export interface QuotesData {
  items: QuoteItem[];
  conversion: { amount: number; from: string; to: string; result: number; kind: 'currency' | 'unit'; rate: number | null } | null;
}

/** RED-45: uma medição da internet (netcheck.py). */
export interface SpeedRun {
  at: string;
  ping_ms: number | null;
  down_mbps: number | null;
  up_mbps: number | null;
}

export interface SpeedData {
  last: SpeedRun | null;
  verdict: OsintVerdict | null;
  history: SpeedRun[];
}

/** BRF-46: o resumo do dia montado pelo servidor (briefing.py → collect). */
export interface BriefingData {
  greeting: string;
  date: string;
  weather: { city: string; temperature: number; code: number; label: string; is_day?: number; max?: number | null; min?: number | null } | null;
  next_event: { title: string; start: string; end: string; location?: string | null; call?: boolean } | null;
  tasks: { open: number; overdue: number; due_today: number; done_today: number; items: TaskItem[] } | null;
  reminders: { text: string; due_at: string; time: string }[];
  quotes: QuoteItem[];
  headlines: { title: string; source: string; url: string }[];
}

/** SEG-49: uma tarefa em segundo plano (background_jobs.py → public). */
export interface JobItem {
  id: string;
  kind: 'research' | 'site' | 'download';
  target: string;
  state: 'running' | 'done' | 'failed' | 'cancelled';
  title: string;
  result: string;
  sources: { title: string; url: string }[];
  created_at: string;
  finished_at: string | null;
}

/** SEG-49: as tarefas, da mais nova para a mais antiga, e quantas podem rodar juntas. */
export interface JobsData {
  enabled?: boolean;
  jobs: JobItem[];
  running: number;
  max: number;
}

/** SEM-50: os últimos 7 dias (weekly.py → build_week). Cada parte ausente vem null. */
export interface WeeklyData {
  enabled?: boolean;
  start: string;
  end: string;
  conversations: { count: number; titles: string[]; pending: string[] } | null;
  tasks: { done: number; done_items: string[]; created: number; open: number; overdue: number; open_items: string[] } | null;
  focus: { blocks: number; minutes: number };
  meetings: { count: number; minutes: number; titles: string[] } | null;
  notices: { count: number; items: string[] };
  summary: string;
  source: 'model' | 'numbers';
  generated_at: string;
}

/** CEL-48: os avisos no celular como o servidor os vê (push.py → status). */
export interface PushStatus {
  enabled: boolean;
  paused?: boolean;
  active?: boolean;
  channels?: { name: 'ntfy' | 'telegram'; ready: boolean; detail: string }[];
  ntfy_url?: string | null;
  details?: boolean;
  always?: boolean;
  idle_minutes?: number;
  away?: boolean | null;
  pending?: number;
  recent?: { at: number; title: string; results: { channel: string; ok: boolean; error?: string }[] }[];
  last_error?: string | null;
  ok?: boolean;
  message?: string;
}

export interface CardDataMap {
  weather: WeatherData;
  search: SearchData;
  news: NewsData;
  time: TimeData;
  diagnostics: DiagnosticsData;
  timer: TimerData;
  note: NoteData;
  email: EmailData;
  media: MediaData;
  screen: ScreenData;
  install: InstallData;
  camera: CameraData;
  pointer: PointerData;
  memory: MemoryData;
  explain: ExplainData;
  routine: RoutineData;
  calendar: CalendarData;
  diary: DiaryData;
  osint: OsintData;
  tasks: TasksData;
  briefing: BriefingData;
  quotes: QuotesData;
  speed: SpeedData;
  jobs: JobsData;
  weekly: WeeklyData;
}

export type HudCard = {
  [K in CardKind]: { id: string; kind: K; data: CardDataMap[K]; createdAt: number };
}[CardKind];

export type ToolStatus = 'running' | 'done' | 'error';

export type HudEvent =
  | { type: 'tool'; name: string; status: ToolStatus; detail?: string | null; ts: number }
  | { type: 'voice'; state: 'speaking'; ts: number }
  | { type: 'net'; hosts: string[]; kind: LinkKind; ts: number }
  | { type: 'hud'; action: 'close' | 'clear'; kinds: CardKind[]; ts: number }
  /** Gemini Live model in use: sent when the link opens and when it moves to a fallback model. */
  | { type: 'model'; model: string; previous?: string | null; reason?: string | null; ts: number }
  /** Seconds between the end of the user's speech and Jarvis's first word. */
  | { type: 'latency'; seconds: number; model?: string | null; ts: number }
  | DictationEvent
  | GestureEvent
  /** VID-51: a voz da frase de confirmação foi conferida (voiceprint.py). */
  | VoiceprintEvent
  | { [K in CardKind]: { type: 'card'; kind: K; data: CardDataMap[K]; ts: number } }[CardKind];

/** GST-18: what the hand-gesture engine is doing, from gestures.py (GestureEngine._emit). */
export type GestureEvent =
  | { type: 'gesture'; event: 'state'; state: 'off' | 'idle' | 'armed' | 'mouse'; ts: number }
  | { type: 'gesture'; event: 'grab'; title?: string | null; browser?: boolean; map?: boolean; ts: number }
  | { type: 'gesture'; event: 'aim'; direction?: string | null; target?: string | null; ts: number }
  | { type: 'gesture'; event: 'cancel'; ts: number }
  | { type: 'gesture'; event: 'panel'; visible: boolean; ts: number }
  | { type: 'gesture'; event: 'action'; action: string; ok: boolean; message?: string | null; title?: string | null; ts: number }
  | HandsEvent;

/** The hands the engine sees, ~12 per second while the Câmera panel is open (lib/vision.ts). */
export interface HandsEvent {
  type: 'gesture';
  event: 'hands';
  hands: number[][];
  pose: string;
  state: string;
  title?: string | null;
  detail?: string | null;
  progress?: number | null;
  tone?: string | null;
  fps?: number;
  ts: number;
}

export type GestureState = 'unknown' | 'off' | 'idle' | 'armed' | 'grab' | 'close' | 'mouse';

/** Live state of the gestures in the HUD's Gestos panel. */
export interface GestureLive {
  state: GestureState;
  /** The corner panel with the webcam and the map of the screens. */
  panel: boolean;
  /** Window held by the fist. */
  holding: string | null;
  /** Where letting go would throw it ("monitor de cima"). */
  aim: string | null;
  last: { text: string; ok: boolean; at: number } | null;
}

/** A binding as gestos.json writes it: {"tipo": "acao", "acao": "play_pause"}. */
export interface GestureBinding {
  tipo: 'acao' | 'layout' | 'app' | 'site' | 'atalho' | 'nada';
  acao?: string;
  nome?: string;
  url?: string;
  teclas?: string;
}

export interface CustomGesture {
  id: string;
  name: string;
  how: string;
  binding: GestureBinding;
  label: string;
  default: string;
  custom: boolean;
  /** Other gestures bound to the same thing. */
  same_as: string[];
}

/** GET /api/gestures. */
export interface GestureCatalog {
  gestures: CustomGesture[];
  fixed: { name: string; what: string }[];
  actions: { id: string; label: string }[];
  layouts: string[];
  enabled: boolean;
  calibrated: boolean;
  message?: string;
}

export type LinkKind = 'request' | 'source' | 'model' | 'link';

/** A connection drawn on the 3D globe. */
export interface NetLink {
  id: string;
  host: string;
  label: string;
  lat: number;
  lon: number;
  kind: LinkKind;
  createdAt: number;
  ttl: number;
}

export interface GeoPoint {
  name: string;
  lat: number;
  lon: number;
}

export type LogLevel = 'info' | 'tool' | 'ok' | 'warn' | 'error';

/** Quality the 3D scene renders at (lib/quality.ts). */
export type SceneLevel = 'high' | 'medium' | 'low';

export type ToastLevel = 'info' | 'ok' | 'warn' | 'critical';

/** Holographic notification sliding in on the right edge. */
export interface Toast {
  id: string;
  level: ToastLevel;
  title: string;
  message?: string;
  /** Protocol code shown in the corner ("PRO-28"). */
  code?: string;
  createdAt: number;
  /** Milliseconds on screen; 0 stays until clicked. */
  ttl: number;
}

export interface LogEntry {
  id: string;
  ts: number;
  level: LogLevel;
  text: string;
}

export interface ChatLine {
  id: string;
  role: 'user' | 'agent';
  text: string;
  ts: number;
  /** True for transcripts of the user's voice (they arrive late and get re-ordered). */
  spoken?: boolean;
}

/** MCP-32: servers of mcp.json as the server reads them (the agent is who connects). */
export interface McpStatus {
  servers: { name: string; label: string; tools: string[]; problems: string[] }[];
  error: string | null;
}

export interface ServerStatus {
  version: string;
  ready: boolean;
  /** HUD persona saved on the server (persona.json); null when nobody chose one yet. */
  persona?: string | null;
  backend?: string;
  model?: string;
  livekit_configured: boolean;
  email_enabled?: boolean;
  tools?: string[];
  pc_control?: boolean;
  app_install?: boolean;
  camera?: boolean;
  /** JARVIS_ENABLE_GESTURES: the Gestos panel shows (GST-18). */
  gestures?: boolean;
  computer_use?: boolean;
  memory?: boolean;
  /** VOZ-30: Gemini Live voice the next session starts with (null on OpenAI). */
  voice?: string | null;
  /** AGD-27: null when JARVIS_ENABLE_CALENDAR=false. */
  calendar?: { connected: boolean; reminder_minutes: number; reminders: boolean } | null;
  home?: { name: string; latitude: number; longitude: number } | null;
  /** WAK-22: "Jarvis" opens the link; silence_s of quiet closes it (0 = never). */
  wake_word?: { enabled: boolean; silence_s: number };
  /** BAN-41: the Windows tray icon can open and close the link through the wake stream. */
  tray?: boolean;
  /** LOC-52: modo sem internet (JARVIS_OFFLINE); active quando o servidor atende sozinho. */
  local_mode?: { mode: 'off' | 'auto' | 'on'; active: boolean };
  /** ROT-24: with routines on, the HUD listens for the wake of a scheduled one; scheduled = how many. */
  routines?: { enabled: boolean; scheduled: number };
  /** PRO-28: reminders and background monitors speak up on their own. */
  proactive?: boolean;
  /** PRS-25: the webcam notices when the user arrives and leaves (JARVIS_PRESENCE=true). */
  presence?: boolean;
  /** LAN-26: the server also answers paired phones on the home network (--lan). */
  lan?: boolean;
  /** Dia a dia: tarefas, briefing, foco, cotações e teste de rede (JARVIS_ENABLE_DAY). */
  day?: boolean;
  /** CEL-48: avisos importantes no celular (ntfy ou Telegram) quando você sai do PC (JARVIS_PUSH). */
  push?: boolean;
  /** SEG-49: tarefas em segundo plano (JARVIS_BACKGROUND_JOBS). */
  jobs?: boolean;
  /** SEM-50: resumo da semana (JARVIS_WEEKLY). */
  weekly?: boolean;
  /** ODD-42: consultas em fontes públicas; network libera a consulta da rede do próprio PC. */
  osint?: { enabled: boolean; network: boolean; network_watch?: boolean };
  /** MCP-32: null when JARVIS_ENABLE_MCP=false. */
  mcp?: McpStatus | null;
  errors: string[];
}

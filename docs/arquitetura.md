# Arquitetura

```mermaid
flowchart LR
    subgraph Navegador
      HUD["HUD 3D<br/>React + Three.js"]
    end
    subgraph "Seu computador"
      API["server.py<br/>FastAPI: UI + tokens"]
      AGENT["agent.py<br/>LiveKit Agents worker"]
    end
    LK(("LiveKit Cloud"))
    LLM["Gemini Live /<br/>OpenAI Realtime"]

    HUD -- "POST /api/token" --> API
    HUD <-- "áudio WebRTC +<br/>transcrições" --> LK
    AGENT <-- "áudio + data channel<br/>(tópico jarvis.hud)" --> LK
    AGENT <--> LLM
```

1. O navegador pede um token em `/api/token`, já com o despacho do agente `jarvis`.
2. O worker (`agent.py`) entra na mesma sala do LiveKit e conversa por voz.
3. Quando uma ferramenta roda, o `hud.py` publica eventos JSON no tópico `jarvis.hud`, e o HUD transforma cada evento num painel.

O servidor (`server.py`) fica de pé o tempo todo, mesmo sem link aberto. É ele que cuida da webcam, da palavra de ativação, do modo sem internet ([modo-local.md](modo-local.md)), dos avisos proativos, da presença, dos avisos da agenda, das rotinas agendadas e por contexto e do celular. Quando precisa falar com você, ele acorda o HUD, que abre o link.

As ferramentas que vão à rede rodam fora do event loop (`asyncio.to_thread`), então o áudio não engasga durante uma pesquisa.

## Arquivos

| Arquivo | O que tem |
| --- | --- |
| `jarvis.py` | Inicializador: HUD e agente num comando só |
| `agent.py` | Worker do LiveKit (entrypoint do agente) |
| `backends.py` | Gemini, OpenAI Realtime e pipeline compatível, compressão de contexto e troca de modelo na conversa |
| `model_pool.py` | Fila de modelos do Gemini: reservas, rodízio e pausa por cota ou sobrecarga (`modelos.json`) |
| `settings.py` | Leitura e validação do `.env` |
| `data_dir.py` | Pasta de dados (`JARVIS_DATA_DIR`, `%APPDATA%\Jarvis`...) e a migração segura dos arquivos da pasta do projeto ([dados](dados.md)) |
| `store.py` | Banco `jarvis.db` (SQLite com WAL): esquema versionado, transações entre o agente e o servidor e a importação dos JSON antigos |
| `backup.py` | Backup e restauração da pasta de dados (`--backup`/`--restore`) e o backup diário (`JARVIS_BACKUP_DAILY`) |
| `secure_file.py` | Token do Google e cadastro do rosto protegidos: DPAPI no Windows, cofre do sistema ou arquivo 0600 fora dele |
| `prompts.py` | Regras comuns a todas as personas, regras só das ferramentas ligadas na sessão (`build_feature_rules`: Dia a dia e Olho de Deus), saudação por horário e resumo das memórias |
| `personas.py` | Personas do HUD no agente (J.A.R.V.I.S., Mark III, F.R.I.D.A.Y., Stealth): jeito, voz, saudação, `persona.json` e a troca ao vivo |
| `tools.py` | Ferramentas do Jarvis |
| `weather.py` | Clima do Open-Meteo: rótulos dos códigos e o resumo do modo ambiente |
| `hud.py` | Ponte entre as ferramentas e o HUD (data channel `jarvis.hud`) e o tempo de resposta |
| `server.py` | FastAPI: serve o `web/dist`, emite tokens do LiveKit e serve a câmera |
| `doctor.py` | Checagem da configuração; com `--fontes`, chama o `fontes.py` |
| `fontes.py` | Consulta de verdade cada serviço externo (Olho de Deus, cotações, clima, teste de internet) pelas mesmas funções de leitura dos módulos e mostra ok, falha ou sem rede |
| `pc_control.py` | Ações seguras no computador: apps, sites, abas, janelas, mídia, volume e tela |
| `win_desktop.py` | Monitores, janelas e captura de tela via Win32 |
| `installer.py` | Busca e instalação de apps pelo winget, com confirmação por código |
| `computer_use.py` | Mouse e teclado (MOU-20): visão com `box_2d`, `SendInput`, `SetCursorPos` e as travas |
| `screen_assist.py` | Assistente de tela (TEL-31): lê seleção, janela ou cursor por UI Automation e explica com o Gemini |
| `screen_watch.py` | Vigia de janela (OLH-35): lê o texto da janela vigiada no servidor do HUD e avisa erros novos pelos avisos proativos |
| `dictation.py` | Modo ditado (DIT-29): transcrições da fala, comandos falados e teclado do MOU-20 |
| `confirmation.py` | A frase "confirmar <código>", tolerante à transcrição de voz, e a checagem da voz do dono quando ligada |
| `voiceprint.py` | Voz do dono (VID-51): buffer das últimas falas (um `AudioInput` encadeado na sessão), impressão da voz pelo sherpa-onnx, `voz_dono.json`, a ferramenta `owner_voice` e o cadastro pelo terminal |
| `memory.py` | Memória entre conversas (no `jarvis.db`), busca pelo sentido, filtro de segredos e painel |
| `diary.py` | Diário das conversas (DIA-36): resumo no fim do link pelo Gemini, guardado no `jarvis.db`, busca por data e pelo sentido e painel |
| `tasks.py` | Tarefas e notas (TAR-43): no `jarvis.db`, prazos falados, ferramentas e as rotas `/api/tasks` |
| `quotes.py` | Cotações e conversões (COT-44): AwesomeAPI com um minuto de memória e a conta local das unidades |
| `netcheck.py` | Velocidade da internet (RED-45): latência, download, upload, o histórico no `jarvis.db` e as rotas `/api/network` |
| `briefing.py` | Briefing do dia (BRF-46), montado no servidor em `/api/briefing`, e a ferramenta de voz do foco (FOC-47), que pede a sessão ao servidor |
| `focus.py` | Sessão de foco (FOC-47): a contagem, a pausa pela presença, o estado no `jarvis.db` e as rotas `/api/focus`. O servidor conta; o HUD só mostra |
| `osint.py` | Olho de Deus (ODD-42): consultas em fontes públicas (IP, domínio, link, CNPJ, CEP, DDD, email, usuário, rede), a trava contra SSRF, a ferramenta `osint_lookup` e as rotas `/api/osint` |
| `voices.py` | Voz do Jarvis (VOZ-30): vozes do Gemini Live, `voz.json` (uma voz por persona) e a ferramenta `change_voice` |
| `routines.py` | Rotinas (`rotinas.json`): passos, execução com falhas parciais, ferramentas e agendador |
| `context_triggers.py` | Rotinas por contexto: gatilhos, sondas (processos, foco, áudio, Wi-Fi, presença) e o vigia no servidor |
| `calendar_tools.py` | Google Agenda (AGD-27): login OAuth, datas em português, ferramentas e avisos de reunião |
| `proactive.py` | Avisos proativos (PRO-28): lembretes, silêncio e a fila dos avisos segurados no foco (no `jarvis.db`), monitores (incluindo o vigia de certificados e o aviso de aparelho novo do ODD-42), prioridade, silêncio e ferramentas |
| `push.py` | Avisos no celular (CEL-48): ouvinte do motor de avisos, quem está longe do PC, limite de envio, ntfy e Telegram, `avisos_celular.json` (tópico e pausa) e as rotas `/api/push` |
| `background_jobs.py` | Tarefas em segundo plano (SEG-49): pesquisa, site e download fora do event loop, `segundo_plano.json`, as rotas `/api/jobs` e as ferramentas |
| `weekly.py` | Resumo da semana (SEM-50): `semana.json` (blocos de foco e avisos marcantes), as contas, o texto pelo Gemini, o monitor da sexta e a rota `/api/weekly` |
| `netwatch.py` | Aparelhos vistos na rede (ODD-42): no `jarvis.db`, aprendizado em silêncio, endereço privado e o que o HUD edita |
| `camera.py` | Dono único da webcam (`CameraHub`): captura, feed MJPEG e fotos |
| `vision.py` | Ferramentas de visão: `look_at_camera`, `camera_view` e envio de imagens ao modelo |
| `presence.py` | Presença (PRS-25): chegou e saiu pela webcam, boas-vindas, pausa, bloqueio e cadastro do rosto |
| `gestures.py` | Gestos das mãos: detector MediaPipe, motor, serviço, ferramenta de voz e o `--preview` |
| `gesture_engine.py` | Poses, filtro One Euro, qualidade dos quadros, histerese, traces e máquina de estados (lógica pura) |
| `gesture_calibration.py` | Calibração guiada (`--calibrate`), que grava o `gestos_calibracao.json` |
| `gesture_actions.py` | O que cada gesto faz: monitor vizinho, janelas, abas, mouse no ar, mídia e atalhos |
| `gesture_mapping.py` | Gestos personalizáveis (`gestos.json`), padrões, bloqueio de ações perigosas e o catálogo do painel Gestos do HUD |
| `gesture_overlay.py` | Aviso flutuante Win32 (sempre no topo, sem foco e sem cliques) e a janela em camadas usada pelo painel |
| `gesture_map.py` | Painel de gestos: geometria do mapa das telas, arrastar e soltar e o desenho (lógica pura) |
| `gesture_panel.py` | Painel de gestos no Windows: janela no canto, lista de janelas e miniaturas (PrintWindow) |
| `local_intents.py` | Comandos rápidos (LOC-52): reconhecedor em português, conservador e sem modelo (lógica pura) |
| `local_actions.py` | Comandos rápidos pelas ferramentas de sempre e o atalho antes do LLM no pipeline compatível (`JARVIS_LOCAL_INTENTS`) |
| `offline_mode.py` | Modo sem internet (LOC-52): confere o LiveKit e o modelo, grava a fala, transcreve com o faster-whisper (opcional), responde pela voz do Windows e as rotas `/api/local` |
| `wake_word.py` | Detector local da palavra "Jarvis" (openWakeWord), iniciado pelo `jarvis.py` |
| `wake_hub.py` | Ponte entre o detector e o HUD: avisa a aba por SSE ou abre o navegador |
| `tray.py` | Ícone na bandeja (BAN-41): estado, menu, rotas `/api/tray`, início com o Windows e logs em arquivo |
| `tray_icon.py` | O ícone da bandeja em Win32 puro: `Shell_NotifyIconW`, menu e notificações |
| `mcp_client.py` | Integrações MCP (MCP-32): `mcp.json`, filtro do `permitir`, confirmação das que escrevem (e da casa: porta, portão, alarme) e o diagnóstico |
| `tool_routing.py` | Ferramentas sob demanda (FER-33): núcleo, grupos e as ferramentas `use_tools` (lista as do grupo) e `run_tool` (executa uma delas na mesma resposta, sem reconectar o Gemini) |
| `evals/` | Avaliação do modelo: frases douradas e ataques por texto escondido, com o executor `python evals/run.py` ([avaliacao.md](avaliacao.md)) |
| `health.py` | Painel de saúde (SAU-40): `saude.db`, resumo, sugestões, rotas `/api/health` e o envio dos eventos |
| `lan_access.py` | Celular na rede (LAN-26): pareamento, tokens por aparelho, bloqueio das rotas e certificados |
| `generate_playground_token.py` | Token para o LiveKit Agents Playground |

E o HUD, em `web/src`:

| Pasta | O que tem |
| --- | --- |
| `scene/` | Cena 3D: núcleo, anéis, espectro, órbitas, partículas, grade, globo e feixe do projetor |
| `components/` | Painéis do HUD, cartões, notificações, legenda, modo ambiente e ajustes. As áreas (`DayView`, `EyeView`, `SystemView`, `SettingsView`), a paleta, o modo ambiente, o corpo dos painéis projetados (`cards/CardBodies.tsx`) e o LiveKit (`LiveSession.tsx`) são carregados sob demanda ([tamanho do pacote](hud.md#tamanho-do-pacote)) |
| `hooks/` | Sessão do LiveKit, simulação, status do servidor, palavra de ativação, arrastar painéis e ociosidade |
| `lib/` | Estado do HUD, áudio, catálogo de protocolos, sons da interface (`sounds.ts`), personas (`themes.ts`), modo visual sem piscar (`visualMode.ts`), painel Gestos (`gestures.ts`), preferências (`prefs.ts`), qualidade da cena, gráficos e som do reator |
| `styles/` | `hud.css` e `cards.css` com o visual base e `personas.css` com o que cada persona muda |

## Arquivos locais

Os dados pessoais ficam na [pasta de dados](dados.md) (`%APPDATA%\Jarvis` no Windows, ou `JARVIS_DATA_DIR`), fora da pasta do código: `jarvis.db` (memórias, diário, tarefas, lembretes, fila dos avisos, foco, histórico e aparelhos da rede), `saude.db`, `google_token.json`, `presenca_rosto.json` e `voz_dono.json` (criptografados), as configurações em JSON (`rotinas.json`, `gestos.json`, `gestos_calibracao.json`, `voz.json`, `persona.json`, `telas.json`, `layouts.json`, `atalhos.json`, `modelos.json`), `aparelhos.json`, `avisos_celular.json` (tópico do ntfy), `segundo_plano.json`, `semana.json`, a pasta `.jarvis-tls/` e os `backups/`.

Na pasta do projeto, fora do git, ficam o `.env`, o `logs/`, o `.cache/` (modelos baixados, como o do modo sem internet em `.cache/models/whisper/`) e, se você preferir deixá-los lá, o `mcp.json` e o `google_credentials.json` (configuração do projeto, lida de lá quando não está na pasta de dados).

## Referências

- [LiveKit Agents](https://docs.livekit.io/agents/)
- [LiveKit: endpoint de token](https://docs.livekit.io/frontends/build/authentication/endpoint/)
- [Google Gemini Live API](https://ai.google.dev/gemini-api/docs/live)
- [React Three Fiber](https://r3f.docs.pmnd.rs/)
- [Tutorial que deu origem ao projeto](https://youtu.be/An4NwL8QSQ4)

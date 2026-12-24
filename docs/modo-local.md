# Modo local e comandos rápidos

Protocolo LOC-48. Duas coisas que dividem o mesmo reconhecedor de comandos (`local_intents.py`):

- **Comandos rápidos sem o modelo** (`JARVIS_LOCAL_INTENTS`): no pipeline compatível, "volume 30" e "pausa a música" são feitos na hora, sem ida e volta ao LLM e sem gastar cota.
- **Modo sem internet** (`JARVIS_OFFLINE`): quando a internet, o LiveKit ou o modelo caem, o servidor do HUD atende sozinho um conjunto fechado de comandos, transcritos neste PC.

Os dois vêm desligados.

## O que funciona sem internet

Só a lista abaixo. Qualquer outra coisa ("como está o tempo?", "toca Daft Punk no Spotify", "manda um email") recebe "Sem internet não consigo fazer isso".

| Assunto | Exemplos | Precisa de |
| --- | --- | --- |
| Volume | "volume 30", "volume trinta e cinco por cento", "aumenta o volume", "abaixa o som em 10", "muta", "tira do mudo" | `JARVIS_ENABLE_PC_CONTROL=true` |
| Mídia | "pausa a música", "continua", "dá play", "próxima", "música anterior" | `JARVIS_ENABLE_PC_CONTROL=true` |
| Apps conhecidos | "abre o Spotify", "fecha o Discord", "abre a calculadora" | `JARVIS_ENABLE_PC_CONTROL=true` |
| Janelas | "maximiza o Chrome", "minimiza o Discord", "manda o Spotify para o monitor 2", "leva o WhatsApp pro notebook" | `JARVIS_ENABLE_PC_CONTROL=true` |
| Hora e data | "que horas são?", "que dia é hoje?" | nada |
| Foco | "inicia o foco", "inicia um foco de 50 minutos", "para o foco" | `JARVIS_ENABLE_DAY` (vem ligado) |
| Lembrete simples | "me lembra de tirar a roupa daqui a 20 minutos", "me lembra amanhã às 10h de ligar pro contador" | `JARVIS_PROACTIVE=true` |
| Rotinas | "modo foco", "bom dia, Jarvis", "roda a rotina boa noite" | `JARVIS_ENABLE_ROUTINES` (vem ligado) |
| Câmera | "desliga a câmera" | `JARVIS_ENABLE_CAMERA=true` |

Os apps conhecidos são Spotify, Discord, WhatsApp, Telegram, Chrome, Edge, Firefox, Brave, Steam, Calculadora, Bloco de notas, Paint, Explorador de arquivos, VS Code, Word, Excel, PowerPoint, Outlook, Teams, OBS, VLC, Zoom, Notion, Slack e PhpStorm (com erros comuns da transcrição, como "espotifai" e "zap"). Configurações, Gerenciador de Tarefas e terminal ficam de fora: esses, só pelo modelo.

Numa rotina sem internet, os passos que precisam dela (clima, notícias, YouTube) falham e o Jarvis diz quais. Os passos que pedem um "sim" (bloquear o PC, fechar um app) ficam de fora. Ligar a câmera e os gestos precisa do link (o painel Câmera e o motor de gestos vivem na conversa) e também responde "não consigo".

## Como ele decide

O reconhecedor é conservador: na dúvida, não reconhece. A frase inteira precisa casar com um comando, tirando só o "Jarvis" e o "por favor" das pontas. Ficam para o modelo:

- negações ("não pausa a música");
- dois pedidos numa frase ("pausa a música e abre o Spotify");
- qualquer detalhe a mais ("abre o Spotify no monitor 2", "que horas são em Tóquio?");
- apps fora da lista e sites ("abre o YouTube");
- um apelido de rotina de uma palavra dito sozinho ("foco", "jogo"). Com verbo vale: "liga o foco".

Os números podem vir por extenso ("trinta e cinco") e a transcrição pode errar o nome ("Jarbas, volume dez").

## Comandos rápidos no modo online

```env
JARVIS_LOCAL_INTENTS=true
```

Só vale com `JARVIS_BACKEND=openai-compatible-pipeline`. Ali a fala passa pelo STT antes do LLM, e o `JarvisAgent.on_user_turn_completed` (em `backends.py`) entrega a transcrição ao `local_actions.quick_command`. Comando conhecido: a ferramenta roda, a resposta curta sai pelo TTS e o LLM não é chamado. A fala e a resposta entram no histórico como numa resposta normal, então o modelo sabe o que aconteceu na próxima pergunta. Durante o modo ditado (DIT-29) nada é interceptado.

No modo online o atalho é ainda mais cuidadoso que sem internet: uma rotina com passos de conteúdo (cumprimento, clima, briefing, notícias) ou que pede um "sim" fica com o modelo, que resume e pergunta. Um recurso desligado no `.env` também segue para o modelo, que explica.

### Por que não nos modelos realtime

Com o Gemini Live e o OpenAI Realtime o áudio vai direto para o modelo, e é o servidor deles que decide quando você terminou de falar e já começa a responder (e a chamar ferramentas). O `livekit-agents` nem chama o `on_user_turn_completed` nesse caso (`agent_activity.py`: com a detecção de turno do modelo ligada, ele retorna antes do gancho). A transcrição da sua fala chega junto ou depois da resposta. Interceptar ali daria resposta dupla ou ação dupla: "aumenta o volume" executado pelo atalho e de novo pela ferramenta do modelo. Cancelar a resposta (`interrupt`) não desfaz uma ferramenta que já rodou. Por isso `JARVIS_LOCAL_INTENTS` não faz nada nesses backends, e o `python doctor.py` avisa.

## Modo sem internet

```env
JARVIS_OFFLINE=auto              # off (padrão), auto ou on
JARVIS_OFFLINE_STT_MODEL=small   # tiny, base, small ou medium
```

- `auto`: o servidor do HUD confere a cada 20 s se alcança o LiveKit (`LIVEKIT_URL`) e o modelo (`generativelanguage.googleapis.com`, `api.openai.com` ou o `OPENAI_BASE_URL`). É só uma conexão TCP, nada é enviado. Duas falhas seguidas ligam o modo local; o HUD não conseguir abrir o link faz conferir na hora. Uma conferida boa volta ao normal sozinho.
- `on`: sempre no modo local (para testar, ou para quem não quer o modelo).
- `off`: nunca.

No modo local a palavra de ativação ("Jarvis") não abre mais o link. O servidor grava a sua fala pelo mesmo microfone do detector, até um silêncio de quase um segundo (no máximo 10 s), transcreve com o faster-whisper neste PC, passa pelo reconhecedor e responde com a voz do próprio Windows (SAPI, já vem com o Windows, sem download). Enquanto ele grava e fala, o detector solta o microfone e não se reativa com a própria voz.

O HUD mostra o aviso **Modo local · sem internet** com o que está acontecendo (ouvindo, transcrevendo, respondendo), a última fala, o que dá para fazer e o botão **Falar**, que grava uma fala sem precisar da palavra de ativação. Cada fala atendida vai para o registro do HUD. Quando a conexão volta, o aviso some e uma notificação avisa.

No Linux e no macOS não há SAPI: a resposta aparece só no HUD, ou sai pelo `pyttsx3` se você instalar (`pip install pyttsx3`).

### Instalando o opcional

O faster-whisper é opcional e não entra no `requirements.txt`. Instale por cima:

```bash
pip install -r requirements-opcional.txt
python offline_mode.py --baixar    # com internet: baixa o modelo (~460 MB no "small")
python offline_mode.py --testar    # grava uma fala, transcreve e mostra o comando entendido
```

O modelo vai para `.cache/models/whisper` (fora do git). Sem internet ele não baixa, por isso o `--baixar` vem antes. Modelos menores (`tiny`, `base`) transcrevem mais rápido e erram mais; o `small` é o equilíbrio para o português. O `requirements-opcional.txt` é o lock do `requirements-opcional.in`, com as versões do `requirements.txt` mantidas, e passa pelo mesmo `pip-audit` do CI:

```bash
uv pip compile requirements-opcional.in --universal --python-version 3.11 -o requirements-opcional.txt
```

O `python doctor.py` diz se o modo está ligado, se o faster-whisper está instalado, se o modelo já foi baixado e qual voz vai responder.

## Segurança

Os comandos rápidos não têm caminho próprio para o computador: cada um chama a mesma ferramenta do modelo (`set_volume`, `media_control`, `open_app`, `close_app`, `manage_window`, `focus_session`, `set_reminder`, `run_routine`, `camera_view`, `gesture_control`), com as mesmas travas (processos protegidos, o navegador do HUD e o Python do Jarvis não fecham), o mesmo registro no terminal e as mesmas variáveis do `.env`. Nada que envia, instala, mexe na agenda ou pede código de confirmação está na lista. Sem internet, nenhum áudio sai do PC: a gravação fica na memória e é descartada depois da transcrição.

## Limites

- Só a lista acima, e só frases que casam inteiras.
- O "Jarvis" dito junto do comando não basta: diga "Jarvis", espere e fale, como no modo normal.
- A primeira fala depois de ligar o modo pode demorar uns segundos enquanto o whisper carrega.
- O modo `auto` percebe internet caída e LiveKit ou modelo fora do ar. Um modelo que responde mas recusa (cota estourada) continua com a troca de modelo de sempre ([modelos.md](modelos.md)).
- Gravar, transcrever e falar só foi testado com fakes no CI. O microfone, o whisper de verdade e o SAPI precisam do roteiro em casa.

## Arquivos

| Arquivo | O que tem |
| --- | --- |
| `local_intents.py` | Reconhecedor (lógica pura): normalização, números por extenso, padrões e a lista de ajuda do HUD |
| `local_actions.py` | Execução pelas ferramentas de sempre e o atalho do pipeline (`quick_command`) |
| `offline_mode.py` | Conferida da conexão, gravador, whisper, voz, a conversa local, as rotas `/api/local` e a linha do `doctor.py` |

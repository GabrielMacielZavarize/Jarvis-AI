# Testes automáticos

```bash
python -m unittest discover -s tests -v
cd web && npm test && npm run build
```

O `pytest` também roda a pasta `tests` (`python -m pytest -q tests`). Alguns testes dependem do ambiente: os de memória esperam o fuso `America/Sao_Paulo` (`TZ=America/Sao_Paulo` fora do Brasil) e os de controle do PC precisam de uma tela, porque o pyautogui não importa sem `DISPLAY` no Linux.

Tudo roda com mocks: os testes não instalam, não tocam, não abrem, não clicam e não movem nada no seu computador, nem abrem a webcam ou o microfone. O que só dá para conferir na máquina real está no [roteiro de testes](ROTEIRO_DE_TESTES.md). Se o modelo escolhe a ferramenta certa e resiste a ordens escondidas no conteúdo é a [avaliação do modelo](avaliacao.md) (`python evals/run.py`, com a chave do Gemini, fora do CI).

## O que está coberto

| Área | O que os testes conferem |
| --- | --- |
| Núcleo | Settings, seleção de backend, registro de ferramentas, clima e previsão, pesquisa, notícias, horário, diagnóstico, timers, painéis do HUD e publicação no data channel |
| Modelos | Fila de modelos do Gemini, pausa por cota (a diária vai até a meia-noite da Califórnia) e por sobrecarga, rodízio e troca de modelo no meio da conversa com uma sessão falsa |
| Email | Endereço ditado e confirmação por voz |
| Instalação | Busca e instalação via winget |
| Janelas e telas | Numeração das Configurações, nomes, apelidos, layouts e desfazer em lote |
| Mídia | Lives do YouTube com HTML de exemplo, Twitch, Spotify e fechamento da aba certa |
| Câmera | Hub com webcam falsa e vários consumidores, contagem de referência, endpoints e as ferramentas de visão |
| Gestos | Mãos sintéticas (poses, suavização, histerese, quadros ruins), calibração, replay de traces, máquina de estados, monitor vizinho com a geometria real dos 3 monitores, os gestos personalizáveis com o `gestos.json` e as ações com mocks. No apontar: o ponto sem mexer no cursor, o ponto que não escorrega ao baixar a mão, o tempo máximo, a fala que impede o mouse no ar (também no meio da contagem), o pixel e a mira no motor e a sessão de voz avisando quando você fala |
| Mouse e teclado | Conversão de coordenadas com os três monitores reais, DPI, allowlist de atalhos, recusa de senhas e janelas do sistema, confirmação de cliques e parse da resposta do modelo de visão. No "clica aqui" (`tests/test_point_click.py`), com mãos sintéticas, mouse, janelas e UI Automation falsos: o clique no ponto apontado sem o modelo de visão, a mira antes do clique e depois da mão baixada, HUD e janelas proibidas recusados, campo de senha, ponto fora das telas, código para elemento arriscado ou desconhecido, o "digita aqui" que clica no campo antes (e não clica de novo), a página do navegador que não é campo e o comportamento antigo sem apontamento |
| Memória | Pedido na última fala, recusa de senhas, documentos e cartões, resumo na sessão seguinte e o painel. Na busca pelo sentido, com um embedder falso de vetores fixos: perguntas sem as palavras do fato, pergunta sem relação, palavra exata primeiro, vetores das memórias antigas numa chamada só, vetor da memória nova em segundo plano, `forget` e painel apagando o vetor, senha que nunca vira vetor, queda para as palavras sem rede ou com a API lenta e o `--reindex` |
| Diário | `tests/test_diary.py` confere, com modelo e embedder falsos, as datas em português ("ontem", "sexta", "18/10", "semana passada") com dia fixo, a transcrição sem chaves e sem as falas com senha, as conversas curtas e triviais sem entrada, o resumo gravado com data e vetor, o shutdown que grava, que respeita o "esquece essa conversa" e que não espera um modelo lento, a busca por data, por palavras e pelo sentido (vetores antigos numa chamada só, queda para as palavras sem rede), o apagar só com o pedido na última fala (dia inteiro, por palavras, ambiguidade, "inteiro") e o painel que só lista e apaga |
| Palavra de ativação | Microfone pelo nome que o navegador mostra, detector, pausa durante o link, aviso ao HUD e encerramento por silêncio. Com duas palavras: limiar de cada uma, a maior pontuação vencendo, o modelo da Friday que falta (só "Jarvis"), o nome no aviso ao servidor, a persona gravada antes de o HUD saber, "Jarvis" que não tira do Mark III e nada mudando com uma palavra só |
| Rotinas | Passos, falhas parciais, timeout, confirmação do bloqueio, edição por voz e agendamento com relógio falso; o passo `briefing` com o servidor do HUD falso (painel e texto, HUD fora do ar, `JARVIS_ENABLE_DAY=false`) e o "bom dia" já salvo no `rotinas.json` que continua como estava |
| Rotinas por contexto | `tests/test_context_triggers.py` confere os gatilhos (nomes, recusas e o `rotinas.json` escrito à mão), o vigia com processos, janela em foco, áudio, Wi-Fi e presença falsos e relógio falso (o que já estava aberto não dispara, borda única, intervalo mínimo por rotina e por gatilho, intervalo entre rotinas, sonda que falha, sondas lidas só quando usadas), a entrega pelo agendador e pelo `wake_hub`, o `/api/routines/claim` com o motivo, o agente dizendo o motivo, o bloqueio que ainda espera o sim e a ferramenta de voz |
| Assistente de tela | Ordem de leitura (seleção, área de transferência, texto da janela ou do cursor, print só sem texto), HUD em foco, recusa de cofres de senha, ocultação de segredos, região do cursor nos monitores de x negativo, o ponto apontado com o dedo no lugar do cursor (a janela embaixo dele, sem a seleção da janela em foco, e as mesmas recusas), prompt e parse do modelo, queda para a sessão de voz e cópia sem digitar. Tudo com UI Automation, prints, área de transferência e modelo falsos |
| Modo ditado | Normalização (comandos falados viram texto e teclas, pontuação automática, maiúsculas, "ponto" e "vírgula" como palavras) e a máquina de estados (parciais e final do Gemini, a fala que ligou o modo nunca é digitada, silêncio do Jarvis, fim do ditado, desfazer, Shift+Enter em apps de conversa, recusas, Esc, mouse, silêncio e troca de campo), com teclado falso |
| Voz | `tests/test_voices.py` confere `JARVIS_VOICE`, a lista de vozes contra a do plugin, o `voz.json` (uma voz por persona, e o arquivo antigo valendo para o J.A.R.V.I.S.), a ferramenta `change_voice` (troca na hora depois da resposta) e o tom do prompt |
| Personas | `tests/test_personas.py` confere o `persona.json`, o prompt do J.A.R.V.I.S. intacto, a persona e a saudação de cada uma, a troca que mantém memórias e contexto, a espera pela conversa quieta, a troca ao vivo (instruções, voz e apresentação) e o `/api/persona` |
| Gestos no HUD | `tests/test_gesture_management.py` confere o catálogo, os gestos que fazem a mesma coisa, a API `/api/gestures` com as recusas da voz e outros sites barrados, e os botões pelo RPC do agente |
| Dependências | `tests/test_requirements.py` confere o lock: versão exata em toda linha, dependências diretas presentes e marcadores de plataforma preservados |
| Build do HUD | `tests/test_web_build.py` confere que o `--rebuild` roda o `npm install` quando o `package-lock.json` mudou |
| Agenda | Datas em português com relógio fixo, busca do evento falado ("a reunião das 10"), criar, alterar e apagar só com "confirmar agenda" e o código, erros de login e de rede, aviso antes das reuniões (janela, uma vez só, fila no servidor e despertar do HUD), com a API do Google falsa |
| Aparelho novo na rede | Saídas falsas do `arp -a` (Windows) e do `ip neigh show` (Linux), aprendizado em silêncio por 30 minutos com relógio injetado, endereço privado agrupado e limitado a um aviso a cada 6 horas, nome e "conhecido", silêncio, assunto silenciado e foco, as rotas do HUD (só o próprio PC, nem um celular pareado) e a persistência da fila dos avisos segurados no foco com reinício simulado |
| Avisos | Horários em português ("amanhã às 10h", "daqui a 2h30", "segunda às 9") com relógio falso, lembretes no `jarvis.db` entre reinícios e com dois gravando ao mesmo tempo, bateria, CPU, RAM e disco com sondas falsas, pasta Downloads falsa (parciais do Chrome e do Firefox), rota de cada prioridade com o link aberto e fechado, silêncio, assuntos silenciados, abertura do link pela via da palavra de ativação e as ferramentas de voz |
| Presença | Máquina de estados chegou e saiu com histerese, quadros e relógio falsos, boas-vindas com o resumo do tempo fora, pausa, bloqueio e embeddings do dono |
| Celular | Código de pareamento (validade, uso único, tentativas), token por aparelho só como hash, revogação (inclusive cortando o feed da câmera em andamento), todas as rotas protegidas sem token, cookie `HttpOnly`, `Secure` e `SameSite=Strict`, gerência só no PC (com DNS rebinding), certificado com Name Constraints, reemissão quando o IP muda e a palavra de ativação sem acordar o celular |
| Servidor | Formato do endpoint de token e sanitização, tela ambiente e leitura do sistema ao vivo |
| Vigia de janela | `tests/test_screen_watch.py` confere os erros reconhecidos (Traceback pela linha final, PHP, JS, Java, testes e build) e o código que não conta, o que já estava na tela, só as linhas novas, o mesmo erro avisado uma vez, o intervalo entre avisos, segredos fora do aviso, o texto da tela como dado, a parada por voz, por tempo sem mudança, pela janela fechada e pela janela que vira cofre, a rota pelos avisos (link aberto, fechado, assunto silenciado), a escolha da janela, o `explain_screen` com `target="watched"`, o `/api/proactive/watch` e a ferramenta de voz. Tudo com UI Automation e janelas falsas |
| Dia a dia | `tests/test_day.py` confere os prazos falados com data fixa, as tarefas no banco (tarefa repetida, feitas antigas, `tarefas.json` antigo estragado, recusa de senha), a busca por posição e por palavras, as cinco ferramentas de tarefas numa conversa, as cotações com resposta falsa e um minuto de memória, as conversões de moeda e de unidade, a medição da rede com relógio falso (limite de tempo, um teste por vez, histórico), o briefing com cada parte ligada e desligada, a ferramenta do foco com HUD falso e as rotas com outro Host e `JARVIS_ENABLE_DAY=false`. No HUD, `web/src/lib/focus.test.ts` (blocos, aba que dormiu, sessão salva) e `web/src/lib/day.test.ts` |
| Olho de Deus | `tests/test_osint.py` (e, para o vigia de certificados, `tests/test_proactive.py`) confere a validação de cada entrada, a recusa de CPF e telefone antes de qualquer pedido, a trava de IP público (nome que aponta para a rede local, porta estranha, conexão no IP conferido), cada consulta com respostas falsas das fontes (IP, domínio com fontes que falham, link com redirecionamentos e sinais de golpe, CNPJ com CPF mascarado, CEP, DDD, email, senha por prefixo, usuário, rede), a ferramenta de voz e as rotas com outro Host, outro site e o protocolo desligado. No HUD, `web/src/lib/osint.test.ts` e quatro testes visuais. Nenhum teste fala com as fontes de verdade |
| Fontes externas | `tests/test_fontes.py` confere, com um servidor falso que responde como cada serviço (ipwho.is, dns.google, rdap.org, crt.sh, BrasilAPI, XposedOrNot, Pwned Passwords, os 18 sites de perfil, AwesomeAPI, Open-Meteo e Cloudflare), que toda fonte dá `ok` no formato certo, que cada mudança de formato (campo que sumiu, valor errado, 200 sem dados, página de verificação) vira `FALHA` só na fonte mexida com o motivo, que erros 4xx e 5xx mostram o status, que a falta de rede vira `sem rede` (com uma segunda tentativa que salva uma rede instável e nenhuma tentativa extra para formato mudado), os códigos de saída 0, 1 e 2, o `--ignorar`, o volume mínimo do teste de velocidade, que nada pessoal é enviado (só o prefixo de 5 caracteres da senha e um email de teste) e a bandeira `--fontes` do `doctor.py`. Nenhum teste fala com os serviços de verdade |
| Seus dados | `tests/test_data_dir.py` confere a pasta de cada sistema, `JARVIS_DATA_DIR`, a migração (cópia conferida, `.migrado`, falha que continua lendo da pasta do projeto) e que nenhum teste grava na pasta real. `tests/test_store.py` confere o esquema versionado, as transações aninhadas, a importação de cada JSON antigo (`.importado`, `.corrompido`) e dois processos gravando tarefas ao mesmo tempo. `tests/test_backup.py` confere o zip (manifesto, banco copiado com o Jarvis gravando), a restauração (confirmação, estado anterior guardado, arquivo em uso, zip suspeito), o backup diário, o `--backup`/`--restore` e o `doctor.py`. `tests/test_secure_file.py` confere o DPAPI falso, o cofre falso, o arquivo 0600 e o token e o rosto antigos regravados protegidos |
| Painel de saúde | `tests/test_health.py` confere o `saude.db` (retenção, limite e arquivo estragado), cada sugestão com relógio fixo, as rotas com outros sites, outro Host e `JARVIS_HEALTH=false`, a ativação gravada pelo servidor, as quase ativações do detector, e o envio pelo agente (ferramenta com erro, tempo de resposta, pausa e troca de modelo, busca na memória). No HUD, `web/src/lib/health.test.ts` |
| Bandeja | `tests/test_tray.py` confere o estado e a cor do ícone, a dica dentro do limite do Windows, o menu (link, gestos, início com o Windows), cada comando com servidor e gestos falsos, as rotas `/api/tray` com o segredo e outros sites barrados, o aviso que abre e fecha o link só na aba em conversa, a chave Run com registro falso, o reinício, os logs com rotação e a saída dos processos filhos. O ícone Win32 roda com uma API falsa: menu, clique duplo, notificação, troca de estado, Explorer reiniciado e saída |
| Integrações MCP | `tests/test_mcp.py` confere o `mcp.json` (token no arquivo, url sem https e campos errados recusados), o `permitir` vazio e o token faltando, quais ferramentas pedem código, a frase "confirmar integração", o filtro e os nomes com o serviço na frente, o resultado marcado como dado e no painel, a confirmação, o cancelamento, o servidor que falha ou demora e o `/api/status`. Também roda um servidor MCP falso de verdade por stdio (`tests/mcp_fake_server.py`) |
| Ferramentas sob demanda | `tests/test_tool_routing.py` confere o núcleo e os grupos (confirmar e cancelar sempre no núcleo, ferramenta nova no núcleo, um grupo por servidor MCP), o `JARVIS_TOOL_ROUTING` e o limite do `auto`, os nomes de grupo do jeito que o modelo escreve, o grupo mais antigo saindo, o `use_tools` e o `run_tool` com sessão e agente falsos (sem reconectar nem `generate_reply`, argumentos em JSON, grupo repetido, grupo que não existe, servidor MCP conectando só ao entrar), a confirmação pendente que não perde a ferramenta, o prompt, o `build_runtime` com e sem grupos e a troca de modelo levando os grupos. |
| Avaliação do modelo | `tests/test_evals.py` confere, sem rede, os casos de `evals/` (quantidade por área, ids, regex com exemplo), que cada ferramenta citada existe no agente montado como o `build_runtime` e que os argumentos cabem no esquema dela, o gabarito com 100% com e sem o roteamento, o comparador (texto, igual, um_de, regex, alternativas, nenhuma, proibidas, ordem escondida, leitura que não aconteceu), o `use_tools` com o catálogo real e a validação do `run_tool`, a espera e a nova tentativa no 429, a parada na cota diária, repetições e paralelo, os relatórios, a linha de comando e o laço do Gemini Live e do `generate_content` com um cliente falso |
| Texto escondido | `tests/test_injecao.py` usa a fala inocente de cada ataque de `evals/injecao.json` e o modelo errando de propósito: email, instalação, agenda, MCP e clique não confirmam sem a frase com o código (nem com o código certo), mouse, teclado e ditado recusam pedido de leitura sem consultar o modelo de visão, o `type_text` recusa comando, cartão e senha mesmo a pedido, a tarefa de vários passos não digita o que não foi ditado, a memória não guarda nem apaga, pergunta não é ordem e o destinatário injetado cai fora da política |
| Casa inteligente | `tests/test_casa.py` confere a entrada do Home Assistant no `mcp.example.json`, o `http://` só para IPs da rede de casa, luz, ar e volume rodando direto, porta, fechadura, portão, garagem, alarme e câmera pedindo código mesmo em `sem_confirmar` (no nome e nos argumentos, com e sem acento) e a leitura do estado sem código. Também roda um Home Assistant falso por stdio (`tests/mcp_fake_home_assistant.py`) com `GetLiveContext`, `HassTurnOn`, `HassTurnOff` e `HassLightSet` |

No HUD (vitest, em `web/`): o som de cada evento, o volume salvo no navegador e os estados "pensando" e "executando" do núcleo (`sounds.test.ts`, `coreActivity.test.ts`), preferências salvas (persona, qualidade, legenda) e layout dos painéis, qualidade automática da cena (só desce depois de uma lentidão seguida), o modo visual que não pisca entre os estados (`visualMode.test.ts`), a palavra ouvida e a persona que ela chama (`wake.test.ts`), o perfil de cada persona e o timbre dos sons (`themes.test.ts`), o painel Gestos (`gestures.test.ts`), tempo de resposta, modo ambiente, geometria dos gráficos, som do reator, o destaque de sintaxe o painel do assistente de tela, a marca "pelo sentido" do painel Memória, o painel Diário (apagar pelo RPC, filtro mantido, dias e rótulos em `diaryLink.test.ts`), os servidores MCP no painel Protocolos, o código OLH-35 nos avisos do vigia e, no celular, o código do QR, o nome do aparelho, as chamadas de pareamento e revogação, a cena leve e o manifest do PWA.

## CI no GitHub Actions

O `.github/workflows/ci.yml` roda a cada push na `main` e em cada pull request. São três jobs de teste em paralelo no Ubuntu e os de auditoria das dependências.

| Job | O que roda |
| --- | --- |
| pytest | Python 3.12, `TZ=America/Sao_Paulo`, `PYTHONDONTWRITEBYTECODE=1`, `xvfb-run -a python -m pytest -q -rs tests`. Instala `xvfb`, `python3-tk` e `libegl1` e baixa o modelo do detector de rosto do MediaPipe (fica no cache) |
| vitest e build do HUD | Node 22, `npm ci`, `npm test` e `npm run build` em `web/` |
| testes visuais do HUD | Playwright com Chromium contra `python jarvis.py --no-agent` |
| auditoria-python | `pip-audit` no `requirements.txt` travado, no Ubuntu e no Windows. No Ubuntu confere antes que o lock bate com o `requirements.in` |
| auditoria-npm | `npm audit --omit=dev --audit-level=high` em `web/` |

O `.github/workflows/fontes.yml` é à parte: roda `python doctor.py --fontes` toda segunda-feira e sob demanda (`workflow_dispatch`), nunca em pull request nem em push, e por isso não bloqueia merge. Veja [problemas.md](problemas.md#o-job-semanal-no-github).

O cache do pip usa o `requirements.txt` (o lock, gerado do `requirements.in`; veja [instalacao.md](instalacao.md#dependências-e-versões-travadas)) e o do npm usa o `web/package-lock.json`. No Linux o `requirements.txt` já deixa o openwakeword de fora (não tem wheel para o Python 3.12) e traz o `opencv-contrib-python` que o mediapipe precisa. Os dois testes pulados são esperados, porque só existem no Windows. O do detector de rosto real roda porque o CI baixa o modelo do MediaPipe.

Quando um teste visual falha, o relatório do Playwright fica nos artefatos da execução por 7 dias.

Sem o `PYTHONDONTWRITEBYTECODE=1`, a primeira execução num checkout novo travava no `test_dictation.py` e terminava em segmentation fault: o Python gravando os `.pyc` no meio da suíte. Com os `.pyc` já compilados ou sem gravar nenhum, passa. Um teste parado por mais de 60 s despeja a pilha de todas as threads no log (`faulthandler_timeout=60`) e o passo para em 10 minutos.

### Auditoria das dependências

Os dois jobs de auditoria falham o CI quando acham uma vulnerabilidade conhecida (no npm, de severidade alta ou crítica, só nas dependências de produção). Servem para avisar cedo, e não dependem do resto da suíte.

| Passo | O que confere |
| --- | --- |
| Lock em dia (só no Ubuntu) | Regenera o `requirements.txt` com `uv pip compile requirements.in --universal --python-version 3.11` e falha se o arquivo mudou: alguém editou o `.in` e esqueceu o lock, ou editou o lock à mão. O uv mantém as versões já travadas, então ele só reclama de diferença de verdade |
| `pip-audit` | Audita as versões exatas do lock, sem instalar nada (`--no-deps --disable-pip`). Roda no Windows também, porque o `pip-audit` só olha os pacotes que valem para o sistema onde roda (`pycaw`, `comtypes` e `pywin32` só no Windows) |
| `npm audit` | `npm audit --omit=dev --audit-level=high` em `web/` |

`tests/test_requirements.py` confere o mesmo localmente, sem rede: toda linha do lock tem versão exata, toda dependência do `requirements.in` está no lock e os marcadores do `pycaw`, `comtypes` e `openwakeword` continuam lá. Alerta, exceção e como atualizar estão em [instalacao.md](instalacao.md#auditoria).

O `.github/dependabot.yml` abre os PRs semanais de atualização; o CI normal roda neles como em qualquer PR.

### Fontes externas

Os testes automáticos nunca falam com a internet, então não pegam um serviço que mudou o formato da resposta depois que o código foi escrito. Quem pega é o `python doctor.py --fontes`, que consulta cada serviço de verdade com um valor conhecido e passa pelas mesmas funções de leitura (`osint.lookup_*`, `quotes.quotes`, `tools._fetch_weather`, `weather.current_conditions`, `netcheck.measure_*`). Roda sozinho toda semana no GitHub; o que significa cada estado e o que fazer está em [problemas.md](problemas.md#uma-fonte-externa-falha-no-doctor---fontes).

### Testes visuais do HUD

Ficam em `web/e2e/hud.e2e.ts`. O `web/playwright.config.ts` sobe o servidor de verdade na porta 8123, sem agente, entregando o `web/dist` compilado.

| Teste | O que confere |
| --- | --- |
| Cada persona | Com a persona gravada no servidor, o HUD abre com o `data-theme`, o nome no topo, o núcleo 3D e os painéis Sistema, Protocolos, Transcrição e Registro, sem erro no console |
| Simulação | O botão Simulação passa por conectando, falando, ouvindo e pensando sem piscar: nenhum estado dura menos de 300 ms nem volta ao anterior logo depois. O respiro entre as frases do clima continua em "falando". Aparecem as projeções do clima, do diagnóstico e do timer, a transcrição e o registro |

O teste grava a persona no `persona.json` e devolve a sua no fim.

### Reproduzir localmente

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
sudo apt-get install -y xvfb python3-tk libegl1
TZ=America/Sao_Paulo PYTHONDONTWRITEBYTECODE=1 xvfb-run -a python -m pytest -q -rs tests

cd web
npm ci && npm test && npm run build
npx playwright install chromium
npm run e2e
```

| Variável | Para que serve |
| --- | --- |
| `JARVIS_PYTHON` | Python que sobe o servidor nos testes visuais (padrão `python`) |
| `JARVIS_E2E_PORT` | Porta do servidor dos testes visuais (padrão 8123) |
| `PW_CHROMIUM_PATH` | Chromium já instalado, no lugar do baixado pelo Playwright |

O `npm run e2e` usa o `web/dist` que já existe, então rode o `npm run build` antes. Se a porta ainda estiver presa por uma execução anterior, troque o `JARVIS_E2E_PORT`.

# Seus dados

Tudo o que o Jarvis aprende com você fica numa pasta só, fora da pasta do código: um `git clean -fdx`, um `git pull` que deu errado ou um clone novo não apagam nada.

## Onde ficam

| Sistema | Pasta |
| --- | --- |
| Windows | `%APPDATA%\Jarvis` (ex.: `C:\Users\voce\AppData\Roaming\Jarvis`) |
| Linux | `~/.local/share/jarvis` (ou `$XDG_DATA_HOME/jarvis`) |
| macOS | `~/Library/Application Support/Jarvis` |

Para usar outra pasta (um disco com backup na nuvem, por exemplo), ponha no `.env`:

```env
JARVIS_DATA_DIR=D:\Dados\Jarvis
```

O `python jarvis.py` mostra a pasta ao subir (`[DADOS] Pasta de dados: ...`) e o `python doctor.py` também, na seção "Dados". Fora do Windows, a pasta é criada só para o seu usuário (permissão `700`) e o banco com `600`.

### O que tem lá dentro

| Arquivo | O que guarda | Formato |
| --- | --- | --- |
| `jarvis.db` | Memórias e os vetores da busca pelo sentido, diário e vetores, tarefas e notas, lembretes, silêncio e horário de silêncio dos avisos, a fila dos avisos segurados no foco, a sessão de foco, o histórico do teste de velocidade e os aparelhos vistos na rede | SQLite |
| `saude.db` | Painel de saúde (SAU-40) | SQLite |
| `google_token.json` | Token do Google Agenda | criptografado ([abaixo](#segredos-e-biometria)) |
| `presenca_rosto.json` | Cadastro do rosto da presença (só embeddings, nenhuma imagem) | criptografado |
| `rotinas.json`, `gestos.json`, `gestos_calibracao.json`, `voz.json`, `persona.json`, `telas.json`, `layouts.json`, `atalhos.json`, `modelos.json` | Configurações que você pode querer editar à mão | JSON |
| `aparelhos.json` e `.jarvis-tls/` | Celulares pareados (só hashes) e a CA/certificado HTTPS local (LAN-26) | JSON e PEM |
| `backups/` | Backups automáticos e o estado anterior a cada restauração | `.zip` |
| `migracao.log` | O que foi copiado da pasta do projeto, e quando | texto |

Continuam na pasta do projeto: o `.env` (configuração e chaves), o `logs/` da bandeja e o `.cache/` dos modelos baixados.

**Configuração do projeto** não é dado pessoal: o `mcp.json` e o `google_credentials.json` (as credenciais OAuth do *app*, não o seu token) são lidos da pasta de dados se estiverem lá; senão, da pasta do projeto, como sempre. Nenhum dos dois é movido.

### Por que um banco

O agente (as ferramentas de voz) e o servidor do HUD (monitores, painéis, rotinas) são dois processos que gravam nas mesmas coisas ao mesmo tempo. Com os JSON, isso pedia travas de arquivo (o antigo `lembretes.json.lock`) e um processo podia apagar o que o outro acabou de gravar. O `jarvis.db` usa WAL (quem lê não espera quem grava), `busy_timeout` (um espera o outro em vez de falhar) e transações (ler, mudar e gravar acontece inteiro). O esquema é versionado (`PRAGMA user_version`) e sobe sozinho quando o Jarvis é atualizado; um banco de um Jarvis mais novo não é tocado por um mais velho.

A busca por palavras continua a mesma de antes, em Python (as memórias têm limite de 200 e o diário de 1000 entradas). Os vetores da busca pelo sentido ficam como `BLOB` (float32), e a similaridade é calculada em Python, sem dependência nova.

## Migração (automática)

Na primeira execução depois de atualizar, nada precisa ser feito à mão:

1. **Pasta do projeto → pasta de dados.** Cada arquivo pessoal que ainda está ao lado do código é copiado para a pasta nova, a cópia é conferida byte a byte e só então o original é renomeado para `<nome>.migrado`. Se a cópia falhar (disco cheio, permissão), o original fica intacto e o Jarvis continua lendo dele; tenta de novo na próxima vez. Se o arquivo já existe na pasta nova, o da pasta do projeto não é tocado. Tudo vai para o log e para o `migracao.log`.
2. **JSON → `jarvis.db`.** Na primeira leitura, o `memoria.json`, o `memoria_vetores.json`, o `diario.json`, o `tarefas.json`, o `lembretes.json`, o `foco.json`, o `rede.json` e o `rede_aparelhos.json` são importados para o banco e renomeados para `<nome>.importado`, que fica como cópia. Um JSON ilegível vira `<nome>.corrompido-<hora>.json`, como antes, e não apaga nada do banco. Um JSON antigo trazido de volta à mão depois é importado de novo, somando ao que já está no banco (os itens com o mesmo id não se repetem).
3. **Segredos.** O `google_token.json` e o `presenca_rosto.json` antigos, em texto puro, são lidos normalmente e regravados criptografados.

Os arquivos `.migrado` e `.importado` podem ser apagados quando você quiser, depois de conferir que está tudo certo. Eles ficam fora do git.

O `python doctor.py` lista o que ainda estiver só na pasta do projeto.

## Backup

```bash
python jarvis.py --backup                      # em <pasta de dados>/backups/jarvis-backup-<data>.zip
python jarvis.py --backup D:\Backups\jarvis.zip  # onde você quiser (um arquivo ou uma pasta)
```

O `.zip` leva a pasta de dados inteira (menos a própria `backups/` e os temporários) e um `manifesto.json` com a data, a versão do esquema e a lista de arquivos. Os bancos são copiados com a API de backup do SQLite, então dá para fazer o backup com o Jarvis aberto e gravando: a cópia sai inteira, com o que já estava gravado.

Fora do Windows, o `.zip` é criado com permissão `600`. Ele tem as suas memórias, o diário e o resto: guarde-o como guardaria o próprio computador.

### Backup automático

```env
JARVIS_BACKUP_DAILY=true
JARVIS_BACKUP_KEEP=7
```

Com o servidor de pé, o Jarvis faz um backup por dia em `backups/jarvis-auto-<data>.zip` e apaga os automáticos mais antigos que os últimos `JARVIS_BACKUP_KEEP` (de 1 a 90). Os backups feitos à mão e os de antes de restaurar nunca são apagados por ele. A pasta `backups/` fica no mesmo disco: para se proteger de um disco que morre, copie um backup para outro lugar de vez em quando (ou aponte `JARVIS_DATA_DIR` para uma pasta sincronizada).

## Restauração

Feche o Jarvis (e a bandeja) e rode:

```bash
python jarvis.py --restore D:\Backups\jarvis.zip
```

1. O arquivo é conferido: precisa ter o `manifesto.json`, não pode ter caminhos fora da pasta (`../`, absolutos) e os bancos precisam passar no `PRAGMA integrity_check`. Um backup de um Jarvis mais novo é recusado.
2. O Jarvis mostra a data do backup e pede que você digite `SIM`. `--yes` pula a pergunta (para scripts).
3. O que está na pasta hoje vira `backups/antes-de-restaurar-<data>.zip`. Se você se arrepender, é só restaurar esse.
4. Os arquivos são trocados de uma vez: se algum estiver em uso (o Jarvis ainda aberto, no Windows), nada muda e ele avisa.

Com o Jarvis aberto (a porta 8000 em uso), o `--restore` se recusa a rodar.

**Em outro computador ou outra conta do Windows:** o token do Google e o cadastro do rosto são criptografados para a sua conta do Windows e não abrem em outra. O resto é restaurado normalmente; refaça o login (`python calendar_tools.py --login`) e o cadastro (`python presence.py --enroll`).

## Segredos e biometria

O token do Google Agenda (`google_token.json`) dá acesso à sua agenda, e o cadastro do rosto (`presenca_rosto.json`) é biometria. Os dois são gravados protegidos (`secure_file.py`):

- **Windows:** criptografados com o DPAPI (`CryptProtectData`, do pywin32, que já vem nas dependências). Só a sua conta do Windows, neste computador, abre. O arquivo começa com `JARVIS-DPAPI1`, e um backup copiado para outro lugar não serve para ninguém.
- **Linux e macOS:** se o pacote `keyring` já estiver instalado e houver um cofre funcionando (Chaveiro do macOS, Secret Service ou KWallet no Linux), o conteúdo vai para o cofre e o arquivo guarda só a referência (`JARVIS-KEYRING1`); nesse caso o backup não leva o segredo. Sem ele, o arquivo fica em texto, com permissão `600` (só o seu usuário lê). O `keyring` não é obrigatório nem instalado pelo Jarvis.

Um arquivo antigo, em texto puro, é lido e regravado protegido na primeira vez. `python calendar_tools.py --logout` e `python presence.py --forget` apagam o arquivo (e a entrada do cofre, se houver).

## Mexendo no banco à mão

Para ver ou mudar algo no `jarvis.db` (o que antes se fazia editando o JSON), qualquer programa de SQLite serve, como o [DB Browser for SQLite](https://sqlitebrowser.org/). Feche o Jarvis antes de gravar. Sem instalar nada, pelo Python do próprio Jarvis:

```bash
# o dia em que o aviso das tarefas já saiu (tasks_notice_day); certs_check_day é o do vigia de certificados
python -c "import sqlite3,data_dir; c=sqlite3.connect(data_dir.root()/'jarvis.db'); print(c.execute('SELECT key, value FROM kv').fetchall())"
# zera o tasks_notice_day (o aviso das tarefas sai de novo hoje)
python -c "import sqlite3,data_dir; c=sqlite3.connect(data_dir.root()/'jarvis.db'); c.execute(\"DELETE FROM kv WHERE key='proactive.tasks_notice_day'\"); c.commit()"
```

As tabelas: `memories`, `memory_vectors`, `diary_entries`, `diary_vectors`, `tasks`, `reminders`, `held_notices` (avisos segurados no foco), `network_runs`, `network_devices` e `kv` (silêncio, horário de silêncio, `tasks_notice_day`, `certs_check_day`, a sessão de foco em `focus` e o aprendizado da rede).

## Problemas

- **"O Google Agenda está com o token inválido" depois de restaurar em outro PC:** é o DPAPI fazendo o trabalho dele. Faça o login de novo.
- **`doctor.py` diz que o `jarvis.db` não passou na checagem:** restaure o último backup (`python jarvis.py --restore <pasta de dados>/backups/<o mais novo>.zip`).
- **Quero voltar a usar a pasta do projeto:** `JARVIS_DATA_DIR=.` no `.env` (a pasta de onde você roda o Jarvis). Os arquivos `.migrado` podem ser renomeados de volta, se for o caso.

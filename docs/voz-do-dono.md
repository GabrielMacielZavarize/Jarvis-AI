# Voz do dono

O código de confirmação ([seguranca.md](seguranca.md#confirmação-por-voz)) é falado em voz alta: o Jarvis lê os dígitos, então quem estiver no cômodo ouve e pode repetir "confirmar 482913". A voz do dono (VID-51) fecha essa brecha. Com ela ligada e a sua voz cadastrada, a frase de confirmação só vale quando é dita por você.

Vale para todas as confirmações por código: enviar email, instalar app, mexer na agenda, cliques arriscados do mouse, ferramentas MCP que escrevem e a casa (porta, portão, alarme). O resto do Jarvis não muda: qualquer pessoa continua podendo conversar com ele.

## Ligar

1. Instale a dependência opcional (roda na CPU, sem torch):

   ```bash
   pip install -r requirements-opcional.txt
   ```

   Ou só `pip install sherpa-onnx`.

2. No `.env`:

   ```env
   JARVIS_VOICE_ID=true
   ```

3. Cadastre a sua voz (abaixo) e confira com `python doctor.py`.

Na primeira vez, o modelo (CAM++ da WeSpeaker, uns 30 MB) é baixado do GitHub do sherpa-onnx para `.cache/models/` e conferido pelo SHA-256. Depois disso nada mais sai do PC.

## Cadastrar a voz

Pela conversa, que é o melhor jeito, porque usa o mesmo microfone e o mesmo caminho do áudio das confirmações:

1. "Jarvis, aprende a minha voz."
2. Ele mostra cinco frases curtas. Leia uma de cada vez, sozinho no cômodo.
3. Depois da última ele salva o cadastro. Se faltar fala, ele pede mais frases.

Pelo terminal, com o Jarvis fechado:

```bash
python jarvis.py --cadastrar-voz
```

Cada frase grava por 5 segundos no microfone padrão do Windows (`python voiceprint.py --enroll --mic "Nome do microfone"` escolhe outro). Para conferir a semelhança da sua voz: `python voiceprint.py --test`.

Frases muito diferentes umas das outras (outra pessoa falando no meio, ruído alto) ficam de fora. Se sobrarem poucas, o cadastro é recusado e você tenta de novo.

### Trocar ou apagar

- "Jarvis, aprende a minha voz" de novo troca o cadastro, mas só se a voz do pedido for a já cadastrada.
- "Jarvis, esquece a minha voz" apaga, com a mesma exigência.
- Sem a voz cadastrada (rouco, microfone novo), use o terminal: `python jarvis.py --cadastrar-voz` troca e `python voiceprint.py --forget` apaga.
- "Minha voz está cadastrada?" diz o estado.

## Como a confirmação funciona

O agente guarda os últimos 30 segundos do que ouviu do seu microfone, só na memória, junto com as marcas de começo e fim de cada fala que o VAD (Silero) já calcula. Quando a sua última fala é a frase com o código certo:

1. Ele recorta a última fala terminada com pelo menos 0,7 s (uma tosse ou um "hã" logo depois não conta).
2. Calcula a impressão da voz desse trecho e compara com o cadastro (cosseno).
3. Acima do limiar, a ação roda e o painel da confirmação mostra **Voz do dono verificada**.
4. Abaixo, nada é feito: o Jarvis diz que não reconheceu a sua voz e o painel mostra **Voz não reconhecida**. O código continua valendo para uma nova tentativa.

Depois de 3 tentativas com voz errada, ou 2 minutos depois da primeira recusa, o código fica bloqueado. Cancele e peça a ação de novo para gerar outro. Os cliques do mouse continuam expirando em 2 minutos, como antes.

## Limiar

`JARVIS_VOICE_ID_THRESHOLD` (padrão `0.5`) é a semelhança mínima, de 0 a 1. Rode `python voiceprint.py --test` algumas vezes: a sua voz deve ficar acima do limiar com folga, e a de outra pessoa (peça para alguém testar), bem abaixo. Se o Jarvis recusar você com frequência, baixe um pouco (0,45) ou refaça o cadastro pela conversa. Se quiser mais rigor, suba (0,6).

## Quando a voz não é conferida

A confirmação funciona exatamente como antes, sem conferir a voz, quando:

- `JARVIS_VOICE_ID=false` (o padrão);
- não há voz cadastrada;
- o `sherpa-onnx` não está instalado ou o modelo não baixou.

O `python doctor.py` avisa nos dois últimos casos, e o terminal do agente também.

## Privacidade

A impressão da voz é um dado biométrico. O que fica gravado é só o vetor médio (512 números) em `voz_dono.json`, na pasta do projeto, fora do git. Nenhum áudio é salvo: o buffer das últimas falas vive na memória do agente e some quando o link fecha. Não compartilhe o `voz_dono.json` e apague-o (`python voiceprint.py --forget`) se for emprestar o PC.

## Limites

- Uma gravação da sua voz tocada no cômodo pode passar. A verificação não detecta gravação (anti-spoofing); ela barra outra pessoa repetindo o código.
- O cancelador de ruído do navegador e o do agente (BVC) mexem no áudio. Por isso o cadastro pela conversa reconhece melhor que o do terminal.
- Se outra pessoa e você falarem ao mesmo tempo na hora da confirmação, o trecho misturado tende a ser recusado. Repita sozinho.

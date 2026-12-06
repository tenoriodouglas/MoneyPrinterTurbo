# Produção sozinha: o vídeo chega sem você pedir

O bot do Telegram deixou de ser só um controle remoto. Com a produção
automática ligada, ele olha o relógio sozinho, renderiza um vídeo de horror e
manda na conversa — duas vezes por dia, sem comando nenhum. Você acorda com
vídeo no celular, revisa e publica.

É a única parte deste repositório que age sem ser chamada. O resto espera.

## O que é, em uma tela

| Item | Valor |
|---|---|
| Intervalo padrão | **12 horas** (`DEFAULT_INTERVAL_HOURS`) |
| Vídeos por lote | **1** (`VIDEOS_PER_SLOT`) |
| Resultado | 2 vídeos/dia, 1 por canal de idioma |
| Rotação | `ghost-stories-pt` → `ghost-stories` → `folk-horror-pt` → `folk-horror` |
| Piso / teto do intervalo | **1 h** / **168 h** (1 semana) |
| Pausa automática | **3** lotes seguidos sem vídeo |
| Estado | `storage/growth/schedule.json` |
| Ligada de fábrica? | **Sim.** Um padrão desligado significaria que os vídeos não chegam. |
| Desligar pelo servidor | `auto_produce = false` em `[app]` do `config.toml` |

O `/auto off` grava num arquivo de estado. Numa máquina sendo preparada, ou
numa cujo `storage/` foi limpo, não haveria como dizer não **antes** do primeiro
lote — e um restart para aplicar um ajuste de config começaria um render de 20
minutos dois minutos depois. A chave `auto_produce = false` resolve isso. Uma
vez que o estado existe, ele vence a chave: ligar pelo chat sobrevive a
restart.

Onde entregar é aprendido: a primeira pessoa autorizada que fala com o bot tem
o `chat_id` gravado no estado. Sem isso, um servidor em que o id nunca foi
escrito no `config.toml` renderizaria sem ter para onde mandar.

## Pedir um vídeo na hora

Não precisa de comando: **escreva o assunto** e o vídeo começa.

| Você manda | O que acontece |
|---|---|
| `a lenda da Matinta Pereira` | 1 vídeo sobre isso, em **português** |
| `the lighthouse keeper who never left` | 1 vídeo, em **inglês** |
| `ghost-stories` | 1 vídeo daquele pack, como `/run` |
| `ok`, `valeu`, `👍`, `oi` | resposta curta, **nenhum render** |
| `terror` | dica, **nenhum render** |

O idioma é lido do texto, não suposto: acento ou palavra comum do português
manda para o pack pt, o resto para o inglês. Se quiser mandar explicitamente,
`/tema pt <assunto>` e `/tema <assunto>` continuam existindo.

As duas últimas linhas da tabela são o cuidado que importa. Se qualquer
mensagem virasse render, um `ok` custaria 20 minutos de máquina e um slot no
histórico de assuntos. A regra é simples: **assunto tem mais de uma palavra**;
confirmação tem uma.

Um pedido na hora **não atrapalha a produção automática**: o bot faz um render
de cada vez, e o lote agendado espera a vez — sai cerca de um minuto depois que
o seu termina, sem se perder.

## Os comandos

| Comando | O que faz |
|---|---|
| `/auto` | mostra o estado: ligada ou não, intervalo, próximo pack, quanto falta |
| `/auto on` | liga, zera o contador de falhas e conta o intervalo a partir de agora |
| `/auto off` | desliga |
| `/auto 8` ou `/auto 8h` | muda o intervalo para 8 horas |
| `/auto 90min` ou `/auto 45m` | em minutos, para cadência abaixo de uma hora |

Pelo terminal, o mesmo:

```bash
python -m growth auto                  # estado
python -m growth auto --on
python -m growth auto --off
python -m growth auto --interval 8      # ou 90min, 45m
python -m growth auto --json           # para script
```

Um valor fora da faixa não é recusado, é **aparado**: `/auto 30min` vira 1 h e
`/auto 500` vira 168 h. O bot responde com o que ficou valendo, não com o que
você pediu.

## A cadência, e por que 12 horas

Esse é o número que você vai querer discutir, então aqui está a evidência que
está no `growth/schedule.py`.

**1 vídeo a cada 12 h = 2 por dia.** A rotação alterna idioma, então cada canal
recebe **1 vídeo por dia (7 por semana)** e cada pack volta com assunto novo a
cada **2 dias**.

Por que 7 por semana por canal — e aqui o argumento honesto é mais estreito do
que parece à primeira vista.

A análise da **Buffer sobre 11,4 milhões de posts e 150 mil contas no TikTok**
compara cada faixa contra postar 1×/semana:

| Posts/semana | Views por post | Views **medianas** por post |
|---|---|---|
| 1 | referência | 489 |
| 2 a 5 | até **+17%** | 506 |
| 6 a 10 | até **+29%** | 487 |
| 11+ | até **+34%** | 459 |

Leia a segunda coluna. **A mediana é plana e depois cai.** O ganho não é o vídeo
típico render mais — é a distribuição ficar mais torta, com mais chance de um
estourar. A própria Buffer resume: *postar mais ajuda, mas principalmente
porque aumenta sua chance de dar sorte.* E a recomendação dela é **2 a 5 por
semana**, como o melhor ganho por post extra.

Ou seja: **esta cadência não é "a frequência que os dados dizem ser a melhor".**
É uma aposta que custa quase nada — a máquina está ociosa de madrugada, então
2 renders/dia compram mais bilhetes de loteria que 5/semana, e o vídeo típico
rende praticamente o mesmo nos dois casos. Se você preferir gastar menos
máquina, perde muito pouco cortando pela metade.

O que de fato limita:

- A orientação para **YouTube Shorts se concentra em 3 a 5 por semana**. Um por
  dia fica confortavelmente acima disso.
- **Ritmo constante vence rajada.** Postar muito numa semana e desaparecer na
  seguinte é o erro comum, e é o que um intervalo fixo não deixa acontecer.
- **O assunto é o que acaba primeiro**, não a máquina — e é esse o limite que
  realmente aperta. Cada pack é cobrado de um assunto novo a cada 48 horas, e o
  `growth/plan.py` recusa os **60** últimos. Há folga, mas é finita, e cadência
  mais rápida gasta mais rápido.

E por que não mais rápido: o piso de **4 horas** é medido, não escolhido. Um
render leva **~20 min** e satura perto de **2,7 núcleos** (`docs/HOSPEDAGEM.md`).
Mais perto que isso, dois renders entram na fila um do outro e a conversa
anuncia um lote que ainda não começou. Dois por dia dão **~45 min de trabalho
real por dia**, que qualquer máquina de 2 núcleos absorve de madrugada sem
disputar nada com você.

### O que você perde mudando o intervalo

| Intervalo | Vídeos/dia | Por canal/semana | Custo real |
|---|---|---|---|
| 1 h (piso) | 24 | 84 | você posta 24/dia **à mão**; cada pack repete assunto em ~10 dias; passa do limite de 15 posts/dia do TikTok |
| 2 h | 12 | 42 | 12 posts/dia à mão; assunto repete em ~20 dias |
| 4 h | 6 | 21 | ~2 h de CPU/dia; assunto repete em ~40 dias |
| 8 h | 3 | 10,5 | 50% mais revisão |
| **12 h (padrão)** | **2** | **7** | ~45 min de CPU/dia |
| 24 h | 1 | 3,5 | metade dos bilhetes de loteria; é a faixa que a Buffer recomenda |
| 168 h (teto) | 1 por semana | — | o canal é lido como inativo |

O piso de **1 hora** é o que a *máquina* permite: um render de 21 cenas mede
~20–22 min em 4 núcleos e cerca de +44% em 2 (`docs/HOSPEDAGEM.md`), então cabe
numa hora até num servidor grátis. Abaixo disso o render ainda está rodando
quando o próximo horário chega, o tick pula, e a cadência degenera em
**renderizar sem parar** — você pediria 48 vídeos/dia e receberia os que
couberem, com a CPU fixa em 100% o dia inteiro.

Abaixo de 4 h o bot **faz o que você pedir** e diz o custo uma vez, em vez de
recusar. O que acaba primeiro não é a máquina: é assunto. Cada pack tem de 64 a
108 combinações de forma × ângulo e o `plan.py` recusa os 60 últimos assuntos,
então a 24 vídeos/dia (6 por pack) um pack esgota a janela em ~10 dias e passa a
recontar as mesmas formas com títulos novos — e o deduplicador, que compara
texto normalizado, não pega isso.

Note que **nenhuma linha dessa tabela custa views por post** — a mediana da
Buffer é plana em todas as faixas. O que muda é quantas chances de estouro você
compra, e quanto de máquina, assunto e revisão isso consome.

O gargalo nunca é o render. É você revisar — `docs/MONETIZACAO.md` é explícito:
1 a 3 por dia **no total**, não por mercado.

## Os quatro packs da rotação

| id | Idioma | Assunto | Humor da trilha | Visual |
|---|---|---|---|---|
| `ghost-stories-pt` | pt-BR | assombração e visita de morto: casarão, sanatório, farol, a regra sobre uma porta, o passageiro da estrada | `dark` | painel de quadrinho de horror pulp dos anos 50, nanquim pesado, paleta fria de azul-ardósia e verde-acinzentado |
| `folk-horror-pt` | pt-BR | **criatura do folclore e regra quebrada**: não assobiar depois de escurecer, Curupira, Saci Pererê, Cuca, Matinta Pereira, Caipora, Mãe-do-Ouro | `mystery` | xilogravura envelhecida, arte popular, ocre, siena queimada e verde desbotado ao luar |
| `ghost-stories` | en | o mesmo recorte de assombração, na prateleira internacional: hotel, teatro, navio, objeto que passou de dono em dono | `dark` | mesmo painel pulp dos anos 50 |
| `folk-horror` | en | regras e criaturas de tradição viva: o assobio na mata, a trilha de onde não se sai, a figura da estrada que é aviso e não caçador | `mystery` | xilogravura, paleta de casca de árvore, musgo e osso |

A divisão entre os dois temas é deliberada e não se cruza:

- **`ghost-stories`** é **lugar com histórico e visita de morto**. Um prédio,
  um objeto, uma noite.
- **`folk-horror`** é **regra e consequência**. A unidade do roteiro é uma
  proibição — o que não se faz naquele lugar, quem fez, e o que as histórias
  dizem que veio depois. As proibições de assobio, Curupira, Saci, Cuca,
  Matinta Pereira e os equivalentes internacionais são daqui.

Os dois packs contando a mesma história seria **uma audiência dividida em
duas**, e por isso a Mula sem Cabeça saiu do `ghost-stories-pt` quando o
`folk-horror-pt` nasceu. Nada mais separa os dois: mesmo formato vertical,
mesmos 180–220 palavras, mesma proibição de susto na última frase.

Diferenças operacionais que valem saber:

| | `ghost-stories` | `ghost-stories-pt` | `folk-horror` | `folk-horror-pt` |
|---|---|---|---|---|
| CPM estimado (USD) | 2,50–7,00 | 0,70–2,20 | 2,60–7,20 | 0,80–2,40 |
| Concorrência | alta | alta | média | média |
| Vozes na rotação | 4 | 3 | 4 | 3 |

Só existem três vozes neurais pt-BR na plataforma, então os packs em português
usam as três. Não há uma quarta. Os dois packs em português abrem em vozes
diferentes de propósito.

## O que chega na conversa

Na ordem, para um lote automático:

1. **O aviso de que começou sozinho** — diz que ninguém pediu, qual pack saiu na
   rotação e que leva uns 20 min.
2. **Progresso**, a cada mudança de etapa que vale interromper alguém e, de
   qualquer forma, a cada **5 minutos**:
   `⏳ <etapa> / 🕐 já faz N min`. Isso existe porque a fase de montagem fica
   ~12 min sem imprimir uma linha, e silêncio desse tamanho é indistinguível de
   travamento.
3. **O resumo**: `✅ Prontinho! 1 de 1 vídeo(s) em N min. 📤 Mandando agora…`
4. **O vídeo**, como arquivo mesmo.
5. **A legenda, em bloco de toque-pra-copiar**: `📋 Legenda pra postar`, com
   gancho, chamada e hashtags já montados. Ela também vai como legenda do
   próprio vídeo, mas legenda de mídia é ruim de selecionar no celular e o
   Telegram corta em 1024 caracteres — e quem posta à mão precisa dela a um
   toque da área de transferência.
6. **A nota da limpeza**: `🧹 Apaguei do servidor 1 vídeo(s) já entregue(s) aqui
   e liberei X MB.` Na primeira vez, acompanhada da explicação de como desligar
   isso.

Se não sair nada, em vez do item 3 vem **em que etapa parou e o motivo que o
engine registrou** — conferência da configuração, escrita do roteiro, geração
das imagens, montagem do vídeo. Não é um encolher de ombros: sob o bot o log do
engine não vai para arquivo nenhum, então o motivo tem que viajar na mensagem.

Enquanto o lote roda, `/status` responde a mesma coisa a qualquer momento.

## Disco

Por padrão o vídeo entregue **sai do servidor** — e com ele o diretório da
tarefa, que é onde está o peso real (o corte intermediário, a narração, a
legenda, o roteiro e cada cena gerada). Medido neste repositório: 76 MB de
tarefa contra 27 MB de vídeo entregue, ou seja, apagar só o entregue recuperaria
um quarto do lixo.

A regra que protege você: **só apaga depois que o Telegram confirma o upload.**
Envio que falhou e arquivo acima de 50 MB — que o bot não consegue subir — são
justamente os que ele preserva.

| Preciso | Comando ou chave |
|---|---|
| Ver o que está ocupado | `/disk` no Telegram |
| Guardar tudo no servidor | `delete_after_send = false` em `[app]` do `config.toml` |
| Recuperar o que a entrega não alcança | automático, 1×/dia — ou `.venv/bin/python -m growth prune --yes` na hora |

A limpeza por entrega não cobre tudo: **o que nunca é entregue nunca é
apagado.** São dois casos — render que falhou (não houve upload, logo não houve
confirmação) e qualquer coisa que o timer do systemd/cron produziu, que não
passa pelo bot. O `prune` é para esses dois.

**O bot roda esse `prune` sozinho, uma vez por dia**, e também na partida —
porque a máquina com mais chance de estar sem espaço é justamente a que
produziu um mês sem ninguém entrar nela. Ele só avisa na conversa quando
libera mais de 50 MB; abaixo disso é faxina de rotina e uma mensagem diária
dizendo nada é como se aprende a ignorar as que importam.

Ele nunca encosta no diretório de um render em andamento: o `prune` tem um piso
de tempo parado que vence até o `--older-than`, e remede cada diretório no
instante antes de apagar. E roda só quando nada está renderizando, para os dois
não disputarem o disco.

Pastas de render que falharam são preservadas de propósito até esfriarem: como
o engine escreve log só no terminal, elas são a única evidência de diagnóstico
que existe. O `prune` é quem as recolhe no fim.

A chave `delete_after_send` é lida do disco a cada lote, não na partida do bot:
mudar o `config.toml` vale no próximo lote, **sem reiniciar nada**.

## Quando ela se desliga sozinha

**Três lotes seguidos sem sair vídeo e a produção automática se pausa**, e diz
na conversa:

> ⏸ **Pausei a produção automática.** Foram 3 lotes seguidos sem sair nenhum
> vídeo, e cada um gasta uns 20 min de máquina.

A conta é simples: uma chave errada custa 20 minutos de máquina duas vezes por
dia, para sempre, e a única pessoa que notaria é justamente a que a automação
existe para poupar.

Para resolver:

```bash
/doctor        # diz o que está faltando, sem gastar um render
/auto on       # religa e zera o contador
```

Um lote que **dá** vídeo zera o contador sozinho. Enquanto o contador está
acima de zero e abaixo de 3, o `/auto` avisa quantos faltam.

## O conflito que você precisa evitar

O `deploy/install-timer.sh` é mais antigo que isto e faz uma coisa parecida:
instala um timer do systemd (ou um cron job, onde não há systemd) que **também
renderiza lotes**. Rodar os dois significa **produção dobrada** — e pior: os
vídeos do timer **nunca chegam no Telegram**. Ele roda `python -m growth run`,
grava em `storage/growth/out/<nicho>/<data>/` e pronto. Nenhum upload, nenhuma
confirmação, nenhuma limpeza. Eles empilham no servidor até o disco encher.

**Escolha um.** A produção automática do bot é a que entrega no celular.

Conferir se existe timer instalado, e tirar:

```bash
# systemd
systemctl list-timers | grep mpt-growth
systemctl status mpt-growth-<nicho>.timer
sudo systemctl disable --now mpt-growth-<nicho>.timer

# cron (WSL e máquinas sem systemd)
crontab -l | grep mpt-growth
crontab -l | grep -v '# mpt-growth:<nicho>' | crontab -
```

O `<nicho>` é o id que você passou ao instalar. O próprio
`deploy/install-timer.sh` imprime esses comandos no fim da instalação.

## O bot tem que estar rodando

Nada disso acontece se o processo do bot não estiver de pé: a cadência vive
dentro dele. Não é um cron, é uma thread que olha o relógio a cada minuto.

```bash
deploy/install-bot.sh
```

Isso instala o serviço `mpt-growth-bot` no systemd, com `Restart=always` e
`WantedBy=multi-user.target` — ou seja, ele volta sozinho depois de queda de
rede, de crash e de reboot. O bot faz *polling* no Telegram, então não abre
porta, não precisa de domínio nem de certificado. É o que torna isso viável em
free tier.

```bash
systemctl status mpt-growth-bot
journalctl -u mpt-growth-bot -f
```

**Onde não há systemd (WSL), o script recusa instalar** e manda rodar em
primeiro plano com `python -m growth bot`. Nesse caso a cadência só existe
enquanto a janela está aberta — é o problema que o `docs/HOSPEDAGEM.md` descreve
na seção sobre VPS.

O estado fica em disco, então reiniciar o bot **não** perde o lugar na rotação
nem dispara um lote duas vezes.

## Limitações honestas

Quatro coisas que isto **não** faz, e vale saber antes de contar com elas.

### 1. A trilha é sintetizada, não comprada

`resource/songs/dark/`, `mystery/` e `calm/` já vêm com 15 faixas geradas por
`tools/make_ambient_beds.py` — soma de senoides, sem material de terceiros,
logo sem licença e sem risco de Content ID. Medido: `dark` e `mystery` em modo
**menor** com brilho de 79 a 173 Hz contra a mediana de 541 Hz do acervo
antigo, e crest entre 3,1 e 4,3, ou seja nenhum transiente — os prompts dos
packs proíbem susto e a música obedece à mesma regra.

São drones: graves, lentos, sem chegar a lugar nenhum. É o que o gênero pede e
é honestamente o teto do que senoide faz. Se você quiser instrumentação de
verdade — cello tocado, caixinha de música desafinada — é comprar ou licenciar
e jogar na pasta; as seções do `resource/songs/README.md` continuam valendo.

`upbeat/` segue vazia de propósito: aquele humor pede movimento rítmico, que
drone não faz, e as 29 faixas do acervo são em maior e servem ali. O `doctor`
não reclama dessa.

### 2. Quem posta é você, e isso é a escolha

O vídeo chega no Telegram e **você publica**. Decisão tomada, e ela não custa
nada: tudo o mais na cadência roda sozinho sem mensalidade nenhuma.

Para a postagem manual ficar rápida, o que chega na conversa é:

1. o vídeo
2. **a legenda num bloco de toque-pra-copiar** — gancho, chamada e hashtags,
   já montados pelo pack (`growth/produce.py`, `_caption`)
3. o aviso de que a cópia do servidor foi apagada

Então postar é: baixar o vídeo, tocar na legenda, colar. O `/review` continua
disponível se quiser conferir duração e contagem de palavras antes.

A legenda também fica em `storage/growth/out/<pack>/<data>/captions.txt` no
servidor, caso você queira pegar de lá.

O `doctor` reporta isso como **ok**, não como pendência:

```
[  ok  ] publishing   manual: the video and its caption arrive in the chat, you post them
```

#### Se algum dia mudar de ideia

Existe o caminho automático via upload-post.com, e ele **custa**: o plano
grátis dá 10 uploads/mês e não inclui TikTok, contra os ~60 vídeos/mês desta
cadência — ou seja, US$ 16 a 24/mês. Ligar é um comando:

```bash
.venv/bin/python -m growth config \
  --publish-key '<chave>' --publish-user '<perfil>' \
  --publish-platform tiktok --publish-platform youtube
```

A chave sai de `app.upload-post.com/api-keys` e o perfil é criado em
`app.upload-post.com/manage-users`; os dois são obrigatórios, porque o motor
testa os dois. Vale lembrar o que a seção 3 do `docs/MONETIZACAO.md` registra:
a detecção de conteúdo produzido em massa é em nível de canal, e alguém ter
opinião sobre cada vídeo antes de subir é o que separa um canal que sobrevive.
Postar à mão não é só mais barato.

### 3. Lote agendado durante um `/run` espera, não enfileira

O bot faz um render de cada vez. Se o horário cair enquanto você está rodando
um `/run` ou um `/tema` manual, o lote automático **não é perdido**: o
agendador olha o relógio a cada minuto, então ele sai cerca de um minuto depois
que o seu render manual termina. Nada se acumula numa fila — é um slot só,
esperando a vez.

### 4. Máquina desligada três dias deve um vídeo, não seis

A recuperação é de **um slot, no máximo** (`MAX_CATCH_UP_SLOTS = 1`). O relógio
é contado a partir de agora, não do horário perdido. Repor a fila atrasada
postaria seis vídeos em duas horas, que é a única forma de essa automação
prejudicar ativamente um canal.

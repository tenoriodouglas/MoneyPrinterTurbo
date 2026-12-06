# Oracle Cloud Always Free: o servidor que fica ligado

A produção automática (`docs/AUTOMACAO.md`) só entrega vídeo se a máquina
estiver ligada na hora do lote. Notebook não serve: fechou a tampa, perdeu o
slot. Este guia levanta um servidor que não desliga, de graça.

Os números da Oracle neste documento foram conferidos na
[página oficial de recursos Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
em **6 de dezembro de 2026**. A Oracle já mudou esses limites antes e pode
mudar de novo — confira a página antes de contar com eles.

## Comece lendo isto, não o resto

| | |
|---|---|
| Custo | **Zero**, sem prazo. Não é trial. |
| O que você ganha | **2 OCPUs e 12 GB** de Ampere A1, no total |
| Disco | **200 GB** de block volume, somando boot e dados |
| A pegadinha nº 1 | **"Out of host capacity"** — pode levar dias para conseguir criar |
| A pegadinha nº 2 | **Instância ociosa pode ser recuperada pela Oracle** |

A pegadinha nº 2 é a séria, e a seção [Ociosidade](#ociosidade-a-conta-que-ninguém-faz)
faz a conta honesta: **2 vídeos por dia não passam do critério da Oracle.**
Leia aquela seção antes de investir uma tarde aqui.

Sobre o quanto cabe: um render satura perto de **2,7 núcleos** e tem pico de
**586 MB**, com piso de **1,2 GB** de RAM (`docs/HOSPEDAGEM.md`). Então 2 OCPUs
ficam *abaixo* do que o render usaria se pudesse — ele não falha, só demora
mais que os ~20 min medidos em 4 núcleos. Os 12 GB sobram com folga.

## 1. Conta

1. Crie em [oracle.com/cloud/free](https://www.oracle.com/cloud/free/). Pede
   cartão e faz uma retenção de validação.
2. Escolha a **região** mais perto de você e **não erre**: os recursos Always
   Free ficam presos à região de origem (`home region`) e ela não muda depois.
3. Os 30 dias de trial e o Always Free são coisas diferentes. Quando o trial
   expirar, o que você montou dentro dos limites Always Free continua ligado.
   Se a conta cair para "expirada" sem fazer upgrade, os recursos Always Free
   permanecem.

## 2. Criar a instância

Console → **Compute** → **Instances** → **Create instance**.

| Campo | Valor | Por quê |
|---|---|---|
| Image | **Ubuntu 22.04 ou 24.04 LTS** | `deploy/bootstrap-ubuntu.sh` é escrito para Ubuntu/Debian |
| Shape | **VM.Standard.A1.Flex** | É o shape ARM do Always Free |
| OCPUs / memória | **2** e **12 GB** | É o total que você tem; use tudo numa instância só |
| Boot volume | **50 GB** (o padrão) | Sobra; veja [Disco](#7-disco) |
| SSH | cole sua chave pública | Guarde a privada, não há segunda chance |

**Ampere A1 é ARM (`aarch64`), não x86.** O `bootstrap-ubuntu.sh` já declara
suporte a ARM e aceita Python 3.11, 3.12 ou 3.13, e todas as dependências do projeto têm wheel
para `aarch64`. O `ffmpeg` do apt do Ubuntu também é nativo ARM. Na prática
você não deve sentir diferença, mas é a causa provável se algum pacote
resolver compilar do zero.

## 3. Quando aparecer "Out of host capacity"

É o erro mais comum do Always Free e significa só uma coisa: a Oracle não tem
host A1 livre no domínio de disponibilidade que você pediu. Não é problema da
sua conta.

Na ordem do que mais resolve:

1. **Troque o Availability Domain.** Regiões com três ADs (Ashburn, Phoenix,
   Frankfurt entre elas) têm três chances. Em *Placement*, abra a lista e
   tente cada um.
2. **Deixe o Fault Domain em branco.** Preenchido, você amarra a Oracle a um
   host específico; vazio, ela escolhe um que tenha espaço.
3. **Peça menos e cresça depois.** Tente **1 OCPU / 6 GB**. Depois de rodando,
   *Instance → Edit → Shape* aumenta.
4. **Tente em horários diferentes, por vários dias.** Capacidade libera.
5. **Script de retry.** Há vários públicos que repetem o `launch` em loop. Se
   usar um, respeite o backoff: pedir a cada 60 s derruba você no limitador
   de requisições da própria API (HTTP 429).

Upgrade para Pay As You Go costuma destravar a capacidade, mas aí você sai do
de-graça-garantido e assume risco de cobrança. Só considere se já tentou o
resto.

## 4. Primeiro login e preparo

```bash
ssh ubuntu@<IP-PUBLICO>
sudo apt-get update && sudo apt-get upgrade -y
```

**Crie swap.** Com 12 GB não é crítico, mas custa nada e é a diferença entre
um render lento e um render morto pelo OOM killer se você acabar numa
instância de 1 OCPU / 6 GB:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h
```

**Você não precisa abrir nenhuma porta.** O bot faz long polling na API do
Telegram, ou seja, só abre conexões de saída. Sem porta de entrada, sem
domínio, sem certificado — e sem mexer na security list da VCN nem no firewall
local da imagem, que é a parte que trava a maioria das pessoas.

## 5. Clonar e instalar

```bash
sudo apt-get install -y git
git clone https://github.com/tenoriodouglas/MoneyPrinterTurbo.git
cd MoneyPrinterTurbo
git checkout claude/blissful-lamport-2qe81i
bash deploy/bootstrap-ubuntu.sh
```

O script é idempotente: pode rodar de novo sem medo. Ele confere arquitetura,
núcleos, RAM e disco, exige **1200 MB** de RAM no mínimo, instala os pacotes
apt e cria o `.venv` dentro do repositório. Não publica nada.

Se ele parar reclamando de pacote meio-instalado, siga a instrução que ele
imprime — **não** rode `apt --fix-broken install`, que repete exatamente o
unpack que estourou a memória.

## 6. Chaves e conferência

Nunca cole chave de verdade num exemplo de documentação, e nunca cole um
*placeholder* achando que é chave: o `growth config` rejeita valores como
`sua_chave` e `your_key` de propósito, porque já aconteceu.

```bash
cd ~/MoneyPrinterTurbo
.venv/bin/python -m growth config \
  --llm pollinations --llm-key '<SUA-CHAVE>' \
  --niche folk-horror-pt --image-key '<SUA-CHAVE>' \
  --telegram-token '<TOKEN-DO-BOTFATHER>' \
  --telegram-user '<SEU-ID-NUMERICO-NO-TELEGRAM>'
```

Ele faz backup do `config.toml` antes de escrever e mascara as chaves na
saída, para uma gravação de terminal não capturar nenhuma.

Depois, o portão antes de gastar 20 minutos de render:

```bash
.venv/bin/python -m growth doctor
```

Resolva todo `FAIL` antes de seguir. O `warn` de trilha sonora é esperado —
veja [Limitações](#9-o-que-ainda-falta).

## 7. Disco

Seu orçamento é **200 GB** de block volume somando boot e dados, e o boot
padrão já consome 50 GB. Sobra muito, mas o render é um acumulador silencioso:
a pasta de trabalho de uma tarefa guarda o corte intermediário, a narração, as
legendas e cada cena gerada — bem mais que o vídeo final.

| Comando | O que faz |
|---|---|
| `/disk` no chat | quanto os renders estão ocupando |
| `.venv/bin/python -m growth prune` | lista o que daria para apagar, **sem apagar** |
| `python -m growth prune --yes` | apaga de verdade |

Por padrão o bot **apaga do servidor cada vídeo depois de entregar no
Telegram** — a cópia na conversa passa a ser o arquivo. Para guardar também no
servidor, ponha no `config.toml`:

```toml
[app]
delete_after_send = false
```

## 8. Bot como serviço, e a produção automática

```bash
bash deploy/install-bot.sh
```

Isso cria o serviço systemd que sobe no boot e volta sozinho depois de queda.
Ele falha **antes** de instalar se o bot não conseguir iniciar, para você não
ficar com um serviço em loop de restart por causa de token faltando.

Prove que sobrevive, que é o único teste que importa:

```bash
sudo reboot
# espere, reconecte
systemctl status mpt-growth-bot
journalctl -u mpt-growth-bot -n 50
```

O journal é o único lugar onde a saída do bot aparece — o engine escreve log só
no terminal, então não há arquivo de log para procurar.

Com o bot no ar, a produção automática já vem **ligada**. Confira:

```bash
.venv/bin/python -m growth auto
```

ou `/auto` no chat. A cadência, a rotação dos packs e o que chega na conversa
estão em **`docs/AUTOMACAO.md`** — não repito aqui.

Uma coisa só: **não instale o `deploy/install-timer.sh`**. Ele é o agendador
antigo, renderiza em dobro e não entrega nada no Telegram. Ele mesmo se recusa
a instalar junto com o agendador do bot.

## Ociosidade: a conta que ninguém faz

Esta é a parte que decide se vale a pena. A Oracle diz, literalmente, que
instâncias Always Free ociosas **podem ser recuperadas**, e define ociosa como:
durante um período de **7 dias**, as três coisas abaixo serem verdade ao mesmo
tempo.

| Critério | Limite |
|---|---|
| CPU, percentil 95 | menor que 20% |
| Rede | menor que 20% |
| Memória (só shapes A1) | menor que 20% |

Agora a aritmética, para a cadência padrão de 2 vídeos por dia:

- 7 dias são **10.080 minutos**. O percentil 95 olha os 5% do tempo de maior
  uso, ou seja, os **504 minutos** mais ocupados da semana.
- 2 renders por dia a ~20 min dão **~280 minutos por semana** de CPU alta.
- 280 < 504. Então o minuto que define o percentil 95 cai no tempo **parado**,
  e a CPU do percentil 95 fica perto de zero. **Esse critério dá "ociosa".**
- Para passar dele você precisaria de CPU alta em mais de 504 min/semana, isto
  é, **mais de ~72 minutos por dia** — algo como **4 renders diários ou mais**.

Ou seja: **não, 2 vídeos por dia não passam da régua de CPU.** Não existe
truque aqui, e desconfie de quem oferece um.

O que modera o risco, honestamente:

- A Oracle escreve "**podem** ser recuperadas", não "serão". Muita gente roda
  instância de uso baixo por anos. Não há prazo, aviso prévio nem período de
  carência documentado na página.
- Os três critérios são **simultâneos**, mas isso não te salva, e seria
  desonesto sugerir que salva. Memória é mensurável: um render tem pico de
  586 MB (`docs/HOSPEDAGEM.md`), que em 12 GB é **4,8%** — e parado fica perto
  de 2%. Esse critério vai dar "ociosa" com folga, como esta própria página diz
  nove linhas acima ("os 12 GB sobram com folga"). Rede é a mesma história:
  long polling do Telegram mais dois uploads de ~24 MB por dia não chegam perto
  de 20% de uma vNIC A1. A página não documenta como mede rede, então aí não dá
  para afirmar — mas em memória não há incerteza nenhuma.

- Uma ressalva de método: a conta acima supõe amostragem por minuto, e a Oracle
  **não documenta o intervalo**. A conclusão se mantém a 1, 5 e 15 minutos, mas
  se a medida for média horária ela se inverte (14 renders/semana cairiam em
  14 baldes de ~33%, acima dos 20%). Trate como suposição, não como aritmética
  tirada da página.

Suas opções reais:

| Opção | Custo |
|---|---|
| Aceitar o risco com 2/dia | Pode perder a instância sem aviso. Guarde backup do `config.toml`. |
| `/auto 6h` → 4 renders/dia (~80 min/dia) | Passa da régua de CPU. **Não custa views por post**: a mediana da Buffer é plana em todas as faixas (veja `docs/AUTOMACAO.md`). O custo real é máquina, assunto acabando 2× mais rápido e 2× mais vídeo para você revisar. |
| Rodar na sua própria máquina | Sem risco de recuperação, mas tem que ficar ligada. |

A troca é essa, e é sua: cadência melhor para o algoritmo, ou instância mais
segura contra a Oracle.

## 9. O que ainda falta

- **As pastas de trilha estão vazias** (`resource/songs/dark/`,
  `resource/songs/mystery/`). Até você pôr faixas lá, todo vídeo de terror cai
  nas músicas embutidas e a trilha por tema não faz efeito. Veja
  `resource/songs/README.md`. É o maior ganho que depende só de você.
- **Nada é publicado automaticamente.** O vídeo chega no seu telefone; postar
  é você.

## 10. O que costuma dar errado

| Sintoma | Causa provável | O que fazer |
|---|---|---|
| "Out of host capacity" | sem host A1 livre no AD | seção 3 |
| pacote tentando compilar | wheel ARM faltando | confira `uname -m` = `aarch64`; o bootstrap aceita Python 3.11, 3.12 ou 3.13 |
| render morre no meio | OOM | crie swap (seção 4); confira `free -h` |
| render falha sem motivo claro | disco cheio | `/disk`, depois `.venv/bin/python -m growth prune --yes` |
| bot não volta depois do boot | serviço não habilitado | `systemctl is-enabled mpt-growth-bot` |
| bot não responde no Telegram | webhook registrado no token | reinicie o bot; ele remove webhook ao subir |
| nenhum lote automático sai | agendador pausado sozinho | `.venv/bin/python -m growth doctor`, depois `--auto on` no chat |
| instância desapareceu | recuperada por ociosidade | seção da ociosidade |

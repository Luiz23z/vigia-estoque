# Vigia de estoque → Telegram

Confere seus produtos a cada 5 minutos, na nuvem (GitHub Actions, de graça), e
manda mensagem no Telegram quando algum **volta ao estoque**. Só avisa na virada
esgotado → disponível; não fica repetindo.

## Como funciona

| Arquivo | Para que serve |
|---|---|
| `produtos.yaml` | A sua lista: **só os links**, um por linha. **É o único que você edita.** |
| `vigia.py` | Abre cada link e descobre sozinho se está disponível ou esgotado. |
| `estado.json` | Lembra como cada produto estava na última conferência (o robô atualiza sozinho). |
| `.github/workflows/vigia.yml` | O despertador: roda o `vigia.py` a cada 5 min. |

### Como ele descobre o estoque sem você dizer nada

1. **Loja Shopify:** pergunta direto para a loja.
2. **Dados que as lojas põem para o Google** (`InStock` / `OutOfStock`). Quase toda loja séria tem.
3. **Etiquetas da página** que dizem a disponibilidade.
4. **O botão de compra:** "Comprar"/"Adicionar ao carrinho" ativo = tem;
   "Esgotado"/"Avise-me" ou botão apagado = não tem.
5. **Palavras na página** em português, inglês e espanhol.
6. Se o site bloquear ou nada disso aparecer, abre a página num **navegador
   invisível** (como se fosse você) e tenta tudo de novo.

O primeiro aviso de cada produto diz como ele está: 👀 "Vigiando, está esgotado"
ou ✅ "já estava disponível". Assim você sabe na hora que a vigia daquele link funciona.

## Passo 1 — criar o bot do Telegram (5 min)

1. No Telegram, procure **@BotFather** e mande `/newbot`.
2. Escolha um nome (ex.: "Minha Vigia") e um usuário terminado em `bot`.
3. Ele responde com o **token** (algo como `123456:ABC-...`). Guarde, não mostre para ninguém.
4. Abra o seu bot novo e mande um "oi" para ele.
5. No navegador, abra `https://api.telegram.org/botSEU_TOKEN/getUpdates`
   (troque `SEU_TOKEN`). Procure `"chat":{"id":` — esse número é o seu **chat_id**.

## Passo 2 — subir para o GitHub

1. Crie uma conta em github.com (se não tiver) e um repositório novo, **público**,
   chamado `vigia-estoque`, sem README.
   *Por que público:* repositório privado grátis tem 2.000 min/mês e esta vigia
   gasta ~8.600. Público é ilimitado. Só a lista de links fica visível; o token
   e o chat_id ficam escondidos nos Secrets.
2. Nesta pasta, no PowerShell:
   ```
   git init
   git add .
   git commit -m "vigia de estoque"
   git branch -M main
   git remote add origin https://github.com/SEU_USUARIO/vigia-estoque.git
   git push -u origin main
   ```
3. No repositório: **Settings → Secrets and variables → Actions → New repository secret**:
   - `TELEGRAM_TOKEN` = o token do BotFather
   - `TELEGRAM_CHAT_ID` = o seu chat_id
4. Aba **Actions** → "Vigia de estoque" → **Run workflow**. Se aparecer em verde, está ligado.

## Passo 3 — colocar os seus produtos

Edite `produtos.yaml` (pode ser direto no site do GitHub, no lápis ✏️). Um link por linha:

```yaml
- https://www.kabum.com.br/produto/100000
- https://www.loja-qualquer.com/products/tenis?variant=123
```

**Tamanho ou cor específica:** escolha o tamanho no site e copie o link que
aparece depois (muitas lojas mudam o link). Sem isso, "disponível" pode
significar "algum tamanho disponível".

**Se um produto der ⚠️:** troque a linha dele por um bloco com uma dica:

```yaml
- url: https://www.loja.com.br/produto/123
  esgotado_se_tiver: "Esgotado"     # o texto que aparece quando NÃO tem
```

## Testar no seu PC

Testar um link antes de pôr na lista:
```
python vigia.py "https://link-do-produto"
```
Conferir a lista inteira (sem mandar nada e sem gravar):
```
python vigia.py --ver
```
A resposta diz o status e **como** descobriu (ex.: "dados para o Google").

Para testar o Telegram (no PowerShell):
```
$env:TELEGRAM_TOKEN="SEU_TOKEN"; $env:TELEGRAM_CHAT_ID="SEU_CHAT_ID"; python vigia.py --teste
```

## Mensagens que você vai receber

- ✅ **VOLTOU AO ESTOQUE** — o produto virou disponível.
- 👀 **Vigiando** — primeira conferência de um produto esgotado: está tudo certo.
- ⚠️ **Não consigo conferir** — produto novo que falhou 2 vezes, ou produto que
  já funcionava e falhou 6 vezes seguidas (~30 min). Vem com o motivo e a dica.
- 🔧 **Voltei a conseguir conferir** — o problema acima se resolveu.

## Limitações

- **Atraso:** o Telegram chega em segundos, mas o GitHub roda "a cada 5 min" com
  atrasos de até ~15 min em horário de pico.
- **Lojas com bloqueio pesado** (nos testes: Magazine Luiza, Netshoes, Centauro)
  recusam até o navegador invisível. Nos servidores do GitHub pode ser pior que
  no seu PC: Amazon e Mercado Livre funcionam no PC mas podem ser bloqueados lá.
  Você fica sabendo pelo ⚠️.
- O GitHub desliga agendamentos de repositório parado há 60 dias; o próprio
  workflow grava um sinal de vida a cada 30 dias para evitar isso.

## Testado em 12/12/2026 (no PC)

| Loja | Resultado |
|---|---|
| Kabum | ✅ acerta disponível e esgotado |
| Amazon.com.br | ✅ (pelo navegador) |
| Pichau | ✅ (pelo navegador) |
| Lojas Shopify (3 lojas) | ✅ acerta disponível e esgotado |
| Magazine Luiza, Netshoes, Centauro | ❌ bloqueiam |

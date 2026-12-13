"""Vigia de estoque: confere os produtos de produtos.yaml e avisa no Telegram
quando algum volta ao estoque. Basta o link: o script descobre sozinho se o
produto está disponível.

Uso:
  python vigia.py            confere todos os produtos (o que o GitHub roda)
  python vigia.py --ver      confere e mostra o resultado, sem avisar nem gravar
  python vigia.py --teste    só manda uma mensagem de teste pro Telegram
  python vigia.py --ver URL  confere só esse link (para testar antes de colocar na lista)

O token e o chat_id do Telegram vêm das variáveis de ambiente
TELEGRAM_TOKEN e TELEGRAM_CHAT_ID (no GitHub, ficam em Settings > Secrets).

Como o script descobre o estoque, nesta ordem:
  1. Lojas Shopify: pergunta direto para a loja (endereço .js do produto).
  2. Dados que as lojas põem para o Google (schema.org "availability").
  3. Etiquetas da página (og:availability, itemprop=availability).
  4. O botão de compra: "Comprar"/"Adicionar ao carrinho" ativo x "Esgotado"/"Avise-me".
  5. Dados de estoque escondidos no código da página.
  6. Palavras no texto da página.
  Se nada disso funcionar (ou o site bloquear), abre a página num navegador
  invisível (Playwright) e tenta de novo.
"""

import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
import yaml

PASTA = Path(__file__).resolve().parent
ARQ_PRODUTOS = PASTA / "produtos.yaml"
ARQ_ESTADO = PASTA / "estado.json"

# Falhas seguidas antes de avisar que não consegue conferir um produto.
# Rodando a cada 5 min, 6 = ~30 min. Produto que nunca deu certo avisa na 2ª.
FALHAS_PARA_AVISAR = 6
FALHAS_PARA_AVISAR_NOVO = 2

AGENTE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CABECALHOS = {
    "User-Agent": AGENTE,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8,es;q=0.7",
}

# Valores de "availability" (schema.org), já normalizados (minúsculas, só letras).
SCHEMA_DISPONIVEL = {"instock", "limitedavailability", "onlineonly", "instoreonly",
                     "preorder", "presale"}
SCHEMA_ESGOTADO = {"outofstock", "soldout", "discontinued", "oos"}

# Palavras (sem acento, minúsculas).
PALAVRAS_ESGOTADO = [
    "esgotado", "esgotada", "fora de estoque", "sem estoque", "produto indisponivel",
    "indisponivel no momento", "avise-me", "avise me", "me avise", "avisar quando chegar",
    "out of stock", "sold out", "currently unavailable", "notify me when",
    "temporarily unavailable", "agotado", "sin stock", "sin existencias", "no disponible",
]
PALAVRAS_COMPRA = [
    "adicionar ao carrinho", "adicionar a sacola", "adicionar na sacola", "colocar na sacola",
    "comprar agora", "comprar", "add to cart", "add to bag", "add to basket", "buy now",
    "anadir al carrito", "agregar al carrito", "anadir a la cesta", "comprar ahora",
]


# ---------- utilidades ----------

def sem_acento(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c)).lower()


def texto_visivel(pagina: str) -> str:
    """Tira scripts, estilos e tags: sobra só o texto que a pessoa vê."""
    pagina = re.sub(r"(?is)<(script|style|noscript|template|svg)[^>]*>.*?</\1>", " ", pagina)
    pagina = re.sub(r"(?s)<!--.*?-->", " ", pagina)
    pagina = re.sub(r"(?s)<[^>]+>", " ", pagina)
    return re.sub(r"\s+", " ", html.unescape(pagina)).strip()


def como_lista(valor) -> list[str]:
    if valor is None:
        return []
    return [valor] if isinstance(valor, str) else [str(v) for v in valor]


def normaliza_schema(valor: str) -> str:
    valor = str(valor).strip().lower().rstrip("/").split("/")[-1]
    return re.sub(r"[^a-z]", "", valor)


def titulo_da_pagina(pagina: str) -> str | None:
    m = (re.search(r'(?is)<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', pagina)
         or re.search(r'(?is)<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title', pagina)
         or re.search(r"(?is)<title[^>]*>(.*?)</title>", pagina))
    if not m:
        return None
    t = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
    return t[:90] or None


# ---------- Telegram ----------

ARQ_SEGREDOS = PASTA / ".env"  # só no seu PC; o .gitignore impede de ir pro GitHub


def ler_segredos_locais() -> None:
    """No PC, lê token e chat_id gravados pelo --configurar (no GitHub vêm dos Secrets)."""
    if not ARQ_SEGREDOS.exists():
        return
    for linha in ARQ_SEGREDOS.read_text(encoding="utf-8").splitlines():
        if "=" in linha and not linha.lstrip().startswith("#"):
            chave, valor = linha.split("=", 1)
            os.environ.setdefault(chave.strip(), valor.strip())


def gravar_segredos(**valores: str) -> None:
    """Atualiza só as linhas pedidas do .env, mantendo as outras chaves."""
    linhas = ARQ_SEGREDOS.read_text(encoding="utf-8").splitlines() if ARQ_SEGREDOS.exists() else []
    linhas = [l for l in linhas if l.split("=", 1)[0].strip() not in valores]
    linhas += [f"{k}={v}" for k, v in valores.items()]
    ARQ_SEGREDOS.write_text("\n".join(linhas) + "\n", encoding="utf-8")


def configurar() -> int:
    """Pede o token, descobre o chat_id sozinho e manda uma mensagem de teste."""
    import getpass
    print("Cole o token do BotFather e aperte Enter.")
    print("(Por segurança, nada aparece na tela enquanto você cola. É normal.)")
    token = getpass.getpass("Token: ").strip()
    if not re.fullmatch(r"\d+:[\w-]{20,}", token):
        print(f"Isso não parece um token (recebi {len(token)} caracteres). "
              "Ele tem o formato número:letras. Rode de novo e cole só o token.")
        return 1
    base = f"https://api.telegram.org/bot{token}"
    try:
        eu = requests.get(f"{base}/getMe", timeout=20).json()
    except requests.RequestException as e:
        print(f"Não consegui falar com o Telegram: {e}")
        return 1
    if not eu.get("ok"):
        print("O Telegram recusou esse token. Confira se colou o token NOVO, inteiro.")
        return 1
    nome_bot = eu["result"].get("username", "seu bot")
    print(f"Token certo: bot @{nome_bot}.")

    chat_id = None
    for tentativa in range(5):
        dados = requests.get(f"{base}/getUpdates", timeout=20).json()
        for upd in reversed(dados.get("result", [])):
            chat = (upd.get("message") or upd.get("edited_message") or {}).get("chat", {})
            if chat.get("type") == "private" and chat.get("id"):
                chat_id = str(chat["id"])
                break
        if chat_id:
            break
        input(f"Ainda não vi mensagem sua. Mande um \"oi\" para @{nome_bot} no Telegram "
              "e aperte Enter aqui...")
    if not chat_id:
        print("Não encontrei sua mensagem. Mande um oi para o bot e rode de novo.")
        return 1

    os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = token, chat_id
    if not mandar_telegram("🔔 Teste da vigia de estoque: o bot está funcionando!"):
        print("Achei tudo, mas a mensagem de teste não foi. Tente de novo.")
        return 1
    gravar_segredos(TELEGRAM_TOKEN=token, TELEGRAM_CHAT_ID=chat_id)
    print("\nPronto! Chegou uma mensagem de teste no seu Telegram.")
    print(f"Seu chat_id é: {chat_id}  (vai precisar dele no GitHub)")
    print("Token e chat_id ficaram guardados no arquivo .env, só no seu PC.")
    return 0


def mandar_telegram(texto: str) -> bool:
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("  (sem TELEGRAM_TOKEN/TELEGRAM_CHAT_ID: mensagem não enviada)")
        print("  " + texto.replace("\n", "\n  "))
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": texto},
            timeout=20,
        )
        if r.status_code != 200:
            print(f"  ERRO Telegram {r.status_code}: {r.text[:200]}")
            return False
        return True
    except requests.RequestException as e:
        print(f"  ERRO Telegram: {e}")
        return False


# ---------- detecção automática ----------

def decidir(valores: list[str]) -> str | None:
    """Vários valores de availability: se algum diz que tem, tem."""
    norm = {normaliza_schema(v) for v in valores}
    if norm & SCHEMA_DISPONIVEL:
        return "disponivel"
    if norm & SCHEMA_ESGOTADO:
        return "esgotado"
    return None


def endereco_shopify(url: str) -> str | None:
    partes = urlparse(url)
    if "/products/" not in partes.path:
        return None
    return f"{partes.scheme}://{partes.netloc}{partes.path.rstrip('/')}.js"


def ler_shopify(dados: dict, url: str) -> tuple[str, str] | None:
    variante = parse_qs(urlparse(url).query).get("variant", [None])[0]
    if variante:
        for v in dados.get("variants", []):
            if str(v.get("id")) == variante:
                return ("disponivel" if v.get("available") else "esgotado",
                        f"loja Shopify (variação {v.get('title')})")
    if "available" in dados:
        return ("disponivel" if dados["available"] else "esgotado", "loja Shopify")
    return None


def via_shopify(url: str) -> tuple[str, str] | None:
    endereco = endereco_shopify(url)
    if not endereco:
        return None
    try:
        r = requests.get(endereco, headers=CABECALHOS, timeout=20)
        if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
            return None
        return ler_shopify(r.json(), url)
    except (requests.RequestException, ValueError):
        return None


def via_json_ld(pagina: str) -> str | None:
    valores: list[str] = []

    def andar(no):
        if isinstance(no, dict):
            for chave, valor in no.items():
                if chave.lower() == "availability":
                    valores.extend(como_lista(valor))
                else:
                    andar(valor)
        elif isinstance(no, list):
            for item in no:
                andar(item)

    for bloco in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', pagina):
        try:
            andar(json.loads(html.unescape(bloco.strip()), strict=False))
        except ValueError:
            valores += re.findall(r'(?i)"availability"\s*:\s*"([^"]+)"', bloco)
    return decidir(valores)


def via_etiquetas(pagina: str) -> str | None:
    valores = []
    for tag in re.findall(r"(?is)<(?:meta|link|span|div|data)\b[^>]*>", pagina):
        t = tag.lower()
        if re.search(r'(property|name|itemprop)=["\'](og:|product:)?availability["\']', t):
            m = re.search(r'(content|href|value)=["\']([^"\']+)', tag, re.I)
            if m:
                valores.append(m.group(2))
    return decidir(valores)


def via_botao(pagina: str) -> str | None:
    botoes = re.findall(r"(?is)<button\b([^>]*)>(.*?)</button>", pagina)
    botoes += [(attrs, val) for attrs, val in
               re.findall(r'(?is)<input\b([^>]*type=["\']?submit[^>]*?value=["\']([^"\']*))', pagina)]
    viu_esgotado = False
    for attrs, conteudo in botoes:
        texto = sem_acento(texto_visivel(conteudo))
        if not texto or len(texto) > 60:
            continue
        desligado = re.search(r'\sdisabled(\s|=|>|$)|aria-disabled=["\']true', attrs, re.I)
        if any(p in texto for p in PALAVRAS_ESGOTADO):
            viu_esgotado = True
        elif any(p in texto for p in PALAVRAS_COMPRA):
            if not desligado:
                return "disponivel"
            viu_esgotado = True
    return "esgotado" if viu_esgotado else None


def via_codigo(pagina: str) -> str | None:
    valores = re.findall(
        r'(?i)["\']?availability["\']?\s*[:=]\s*["\']((?:https?:)?(?://)?(?:schema\.org/)?\w+)', pagina)
    return decidir(valores)


def via_texto(pagina: str) -> str | None:
    texto = sem_acento(texto_visivel(pagina))
    if any(p in texto for p in PALAVRAS_ESGOTADO):
        return "esgotado"
    if any(p in texto for p in PALAVRAS_COMPRA) or "in stock" in texto or "em estoque" in texto:
        return "disponivel"
    return None


def detectar(pagina: str) -> tuple[str, str] | None:
    for funcao, nome in ((via_json_ld, "dados para o Google"),
                         (via_etiquetas, "etiqueta da página"),
                         (via_botao, "botão de compra"),
                         (via_codigo, "dados no código da página"),
                         (via_texto, "palavras na página")):
        status = funcao(pagina)
        if status:
            return status, nome
    return None


def por_regra(pagina: str, produto: dict) -> str:
    """Regra manual de produtos.yaml (esgotado_se_tiver / disponivel_se_tiver)."""
    if produto.get("procurar_no_html"):
        alvo = sem_acento(re.sub(r"\s+", " ", pagina))
    else:
        alvo = sem_acento(texto_visivel(pagina))
    esg = [sem_acento(s) for s in como_lista(produto.get("esgotado_se_tiver"))]
    disp = [sem_acento(s) for s in como_lista(produto.get("disponivel_se_tiver"))]
    if esg:
        if any(s in alvo for s in esg):
            return "esgotado"
        if disp and not any(s in alvo for s in disp):
            raise ValueError("nem o texto de esgotado nem o de disponível apareceram na página")
        return "disponivel"
    return "disponivel" if any(s in alvo for s in disp) else "esgotado"


# ---------- navegador invisível ----------

class Navegador:
    """Abre o Chromium só se algum produto precisar, e reaproveita."""

    def __init__(self):
        self._pw = self._browser = self._ctx = None
        self.indisponivel = False

    def _abrir(self) -> bool:
        if self._ctx is not None:
            return True
        if self.indisponivel:
            return False
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            self._ctx = self._browser.new_context(
                user_agent=AGENTE, locale="pt-BR", viewport={"width": 1366, "height": 900})
            return True
        except ImportError:
            print("  (Playwright não instalado: sem navegador invisível)")
        except Exception as e:
            print(f"  (não consegui abrir o navegador invisível: {str(e)[:120]})")
        self.indisponivel = True
        return False

    def pagina(self, url: str) -> str | None:
        if not self._abrir():
            return None
        try:
            aba = self._ctx.new_page()
            try:
                aba.goto(url, wait_until="domcontentloaded", timeout=45000)
                aba.wait_for_timeout(5000)  # espera o estoque carregar
                return aba.content()
            finally:
                aba.close()
        except Exception as e:
            print(f"  (navegador invisível falhou: {str(e)[:120]})")
        return None

    def json(self, url: str) -> dict | None:
        """Abre um endereço de dados (JSON) pelo navegador."""
        if not self._abrir():
            return None
        try:
            aba = self._ctx.new_page()
            try:
                resp = aba.goto(url, timeout=30000)
                if not resp or resp.status != 200:
                    return None
                return json.loads(aba.inner_text("body"))
            finally:
                aba.close()
        except Exception:
            return None

    def fechar(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


def conferir(produto: dict, nav: Navegador) -> dict:
    """Devolve {status, metodo, titulo}. Levanta exceção se não conseguir descobrir."""
    url = produto["url"]
    tem_regra = produto.get("esgotado_se_tiver") or produto.get("disponivel_se_tiver")
    pagina, problema = None, None

    if not produto.get("navegador"):
        if not tem_regra:
            achou = via_shopify(url)
            if achou:
                return {"status": achou[0], "metodo": achou[1], "titulo": None}
        try:
            r = requests.get(url, headers=CABECALHOS, timeout=30)
            if r.status_code == 404 and produto.get("404_e_esgotado"):
                return {"status": "esgotado", "metodo": "página sumiu (404)", "titulo": None}
            if r.status_code in (401, 403, 429, 503):
                problema = f"o site bloqueou o acesso (erro {r.status_code})"
            else:
                r.raise_for_status()
                pagina = r.text
        except requests.RequestException as e:
            problema = f"não consegui abrir a página ({str(e)[:100]})"

    if pagina is not None:
        titulo = titulo_da_pagina(pagina)
        if tem_regra:
            return {"status": por_regra(pagina, produto), "metodo": "regra manual", "titulo": titulo}
        achou = detectar(pagina)
        if achou:
            return {"status": achou[0], "metodo": achou[1], "titulo": titulo}
        problema = "a página não mostra o estoque de um jeito que eu reconheça"

    # Plano B: navegador invisível.
    endereco = endereco_shopify(url)
    if endereco and not tem_regra:
        dados = nav.json(endereco)
        achou = ler_shopify(dados, url) if isinstance(dados, dict) else None
        if achou:
            return {"status": achou[0], "metodo": achou[1] + " (navegador)",
                    "titulo": dados.get("title")}
    pagina = nav.pagina(url)
    if pagina is not None:
        titulo = titulo_da_pagina(pagina)
        if tem_regra:
            return {"status": por_regra(pagina, produto), "metodo": "regra manual + navegador",
                    "titulo": titulo}
        achou = detectar(pagina)
        if achou:
            return {"status": achou[0], "metodo": achou[1] + " (navegador)", "titulo": titulo}
        problema = (f"{problema}; e nem abrindo no navegador consegui ver o estoque"
                    if problema else "nem abrindo no navegador consegui ver o estoque")

    raise ValueError(problema or "não consegui conferir")


# ---------- estado ----------

def carregar_estado() -> dict:
    if ARQ_ESTADO.exists():
        try:
            return json.loads(ARQ_ESTADO.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            print("Aviso: estado.json estava corrompido; começando do zero.")
    return {}


def salvar_estado(estado: dict) -> None:
    ARQ_ESTADO.write_text(
        json.dumps(estado, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------- loja por API: ytseller ----------
# Só usa a consulta "products" (leitura). O robô NUNCA faz pedido nem mexe no saldo.

YTSELLER_API = "https://ytseller.com/api/v2"
_ytseller_cache: list | None = None
_ytseller_erro: Exception | None = None  # se falhou, não pergunta de novo na mesma rodada


def campo(item: dict, *nomes):
    """A documentação da loja aparece traduzida; aceita o nome em inglês ou em português."""
    for n in nomes:
        if n in item:
            return item[n]
    return None


def produtos_ytseller() -> list:
    global _ytseller_erro
    if _ytseller_cache is not None:
        return _ytseller_cache
    if _ytseller_erro is not None:
        raise _ytseller_erro
    try:
        return _buscar_ytseller()
    except Exception as e:
        _ytseller_erro = e
        raise


def _buscar_ytseller() -> list:
    global _ytseller_cache
    chave = os.environ.get("YTSELLER_KEY", "").strip()
    if not chave:
        raise ValueError("falta a chave da API da ytseller (rode: python vigia.py --chave-ytseller)")
    r = requests.post(YTSELLER_API, data={"key": chave, "action": "products"},
                      headers={"User-Agent": AGENTE}, timeout=30)
    r.raise_for_status()
    dados = r.json()
    if isinstance(dados, dict) and dados.get("error"):
        raise ValueError(f"a loja respondeu: {dados['error']}")
    if isinstance(dados, dict):  # caso a lista venha dentro de um campo
        dados = next((v for v in dados.values() if isinstance(v, list)), None)
    if not isinstance(dados, list):
        raise ValueError("a API respondeu num formato que eu não conheço")
    _ytseller_cache = dados
    return dados


def estoque_ytseller(item: dict) -> tuple[str, int | None]:
    """Devolve ('disponivel'|'esgotado', quantidade ou None)."""
    bruto = campo(item, "inventory", "inventário", "inventario", "stock", "estoque")
    try:
        qtd = None if bruto in (None, "", "null") else int(float(str(bruto).replace(",", ".")))
    except ValueError:
        qtd = None
    status = sem_acento(str(campo(item, "status") or ""))
    if any(p in status for p in ("out", "esgot", "sold", "indispon", "sem estoque", "inactive", "disabled")):
        return "esgotado", qtd
    if qtd is not None:
        return ("disponivel" if qtd > 0 else "esgotado"), qtd
    if any(p in status for p in ("in stock", "em estoque", "available", "disponivel", "active")):
        return "disponivel", qtd
    raise ValueError(f"não entendi o status do produto: {status!r}")


def conferir_ytseller(produto: dict) -> dict:
    numero = str(produto["ytseller"]).strip()
    for item in produtos_ytseller():
        if str(campo(item, "product", "produto", "id", "service")).strip() == numero:
            status, qtd = estoque_ytseller(item)
            nome = campo(item, "name", "nome")
            return {"status": status, "titulo": nome,
                    "metodo": "API da loja" + (f" (estoque: {qtd})" if qtd is not None else ""),
                    "extra": f"Estoque: {qtd}" if qtd else None}
    raise ValueError(f"o produto {numero} não existe (mais) na lista da loja")


def listar_ytseller() -> int:
    """Mostra na SUA tela os produtos da loja, para você achar o número."""
    try:
        itens = produtos_ytseller()
    except Exception as e:
        print(f"Não consegui ler os produtos: {e}")
        return 1
    filtro = sem_acento(" ".join(a for a in sys.argv[2:] if not a.startswith("--")))
    print(f"{'Nº':>6}  {'Estoque':<18}  {'Preço':>8}  Nome")
    for item in itens:
        nome = str(campo(item, "name", "nome") or "")
        if filtro and filtro not in sem_acento(nome):
            continue
        try:
            status, qtd = estoque_ytseller(item)
            est = f"{status} ({qtd})" if qtd is not None else status
        except ValueError:
            est = str(campo(item, "status"))
        print(f"{str(campo(item, 'product', 'produto', 'id', 'service')):>6}  {est:<18}  "
              f"{str(campo(item, 'rate', 'taxa') or ''):>8}  {nome[:70]}")
    print("\nPara vigiar um produto, coloque no produtos.yaml:  - ytseller: NÚMERO")
    return 0


def chave_ytseller() -> int:
    import getpass
    print("Cole a chave da API da ytseller e aperte Enter.")
    print("(Por segurança, nada aparece na tela enquanto você cola. É normal.)")
    chave = getpass.getpass("Chave: ").strip()
    if len(chave) < 10:
        print(f"Isso não parece uma chave (recebi {len(chave)} caracteres). Rode de novo.")
        return 1
    os.environ["YTSELLER_KEY"] = chave
    try:
        produtos_ytseller()
    except Exception as e:
        print(f"A loja não aceitou: {e}")
        return 1
    gravar_segredos(YTSELLER_KEY=chave)
    print("Chave certa! Ficou guardada no arquivo .env, só no seu PC.\n")
    return listar_ytseller()


def carregar_produtos(args: list[str]) -> list[dict]:
    links_avulsos = [a for a in args if a.startswith("http")]
    if links_avulsos:
        return [{"url": u} for u in links_avulsos]
    itens = yaml.safe_load(ARQ_PRODUTOS.read_text(encoding="utf-8")) or []
    produtos = []
    for i, item in enumerate(itens):
        if isinstance(item, str) and item.strip().startswith("http"):
            produtos.append({"url": item.strip()})
        elif isinstance(item, dict) and item.get("ytseller") is not None:
            produtos.append({**item, "url": "https://ytseller.com",
                             "_chave": f"ytseller:{item['ytseller']}"})
        elif isinstance(item, dict) and item.get("url"):
            produtos.append(item)
        else:
            print(f"[item {i + 1}] não entendi esta linha de produtos.yaml, pulando: {item!r}")
    return produtos


# ---------- principal ----------

def main() -> int:
    for fluxo in (sys.stdout, sys.stderr):  # Windows: aceitar emoji no terminal
        try:
            fluxo.reconfigure(encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    args = sys.argv[1:]

    # Algo que não é comando nem link (ex.: uma chave colada no lugar errado):
    # para tudo, sem repetir na tela o que foi digitado.
    conhecidos = {"--configurar", "--chave-ytseller", "--ytseller", "--teste", "--ver"}
    opcoes_ruins = [a for a in args if a.startswith("-") and a not in conhecidos]
    palavras_soltas = [a for a in args if not a.startswith(("-", "http"))]
    if opcoes_ruins or (palavras_soltas and "--ytseller" not in args):  # palavras só no filtro
        print("Não reconheci o que foi digitado depois de 'python vigia.py' (não vou mostrar aqui,")
        print("caso seja uma chave). Nada foi conferido nem gravado.")
        print("Comandos: --ver | --teste | --configurar | --chave-ytseller | --ytseller [nome] | \"link\"")
        return 1

    if "--configurar" in args:
        return configurar()
    if "--chave-ytseller" in args:
        return chave_ytseller()
    ler_segredos_locais()
    if "--ytseller" in args:
        return listar_ytseller()

    if "--teste" in args:
        ok = mandar_telegram("🔔 Teste da vigia de estoque: o bot está funcionando!")
        print("Mensagem de teste enviada." if ok else "Não consegui enviar a mensagem de teste.")
        return 0 if ok else 1

    so_ver = "--ver" in args or any(a.startswith("http") for a in args)
    produtos = carregar_produtos(args)
    estado = carregar_estado()
    agora = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    chaves_atuais = set()
    nav = Navegador()

    try:
        for p in produtos:
            url = p["url"]
            # Nome + link: dá pra vigiar dois tamanhos da mesma página separadamente.
            chave = p.get("_chave") or (f"{p['nome']} | {url}" if p.get("nome") else url)
            chaves_atuais.add(chave)
            anterior = estado.get(chave, {})
            nome = p.get("nome") or anterior.get("nome") or (
                f"ytseller produto {p['ytseller']}" if "ytseller" in p else url)

            try:
                res = conferir_ytseller(p) if "ytseller" in p else conferir(p, nav)
            except Exception as e:
                falhas = anterior.get("falhas", 0) + 1
                print(f"[{nome}] NÃO CONSEGUI ({falhas}x seguidas): {e}")
                if so_ver:
                    continue
                limite = FALHAS_PARA_AVISAR_NOVO if anterior.get("status") is None else FALHAS_PARA_AVISAR
                if falhas == limite:
                    mandar_telegram(
                        f"⚠️ Não consigo conferir \"{nome}\" ({falhas} tentativas seguidas).\n"
                        f"Motivo: {str(e)[:150]}\n"
                        + ("" if "ytseller" in p else
                           "Dica: no produtos.yaml, adicione o texto que aparece quando está esgotado "
                           "(esgotado_se_tiver) ou navegador: true.\n")
                        + url
                    )
                estado[chave] = {**anterior, "nome": nome, "falhas": falhas, "ultimo_erro": str(e)[:200]}
                continue

            if not p.get("nome") and res["titulo"] and (nome == url or "ytseller" in p):
                nome = res["titulo"]
            status = res["status"]
            print(f"[{nome}] {status.upper()}  (descobri por: {res['metodo']})")
            if so_ver:
                continue

            status_antes = anterior.get("status")
            if status == "disponivel" and status_antes != "disponivel":
                extra = " (já estava disponível na primeira conferência)" if status_antes is None else ""
                obs = "".join(f"\n{t}" for t in (res.get("extra"), p.get("obs")) if t)
                mandar_telegram(f"✅ VOLTOU AO ESTOQUE: {nome}{extra}{obs}\n{url}")
            elif status_antes is None:
                mandar_telegram(f"👀 Vigiando: {nome}\nEstá esgotado agora; aviso quando voltar.\n{url}")
            limite_antes = FALHAS_PARA_AVISAR_NOVO if status_antes is None else FALHAS_PARA_AVISAR
            if anterior.get("falhas", 0) >= limite_antes:
                mandar_telegram(f"🔧 Voltei a conseguir conferir \"{nome}\". Status: {status}.")

            # "desde" só muda quando o status muda, para o arquivo não ser
            # regravado (e commitado) a cada 5 minutos sem novidade.
            desde = anterior.get("desde") if status == status_antes else agora
            estado[chave] = {"nome": nome, "status": status, "falhas": 0, "desde": desde}
            time.sleep(1)  # um respiro entre um site e outro
    finally:
        nav.fechar()

    if not so_ver:
        estado = {c: v for c, v in estado.items() if c in chaves_atuais}  # esquece os removidos
        salvar_estado(estado)
    return 0


if __name__ == "__main__":
    sys.exit(main())

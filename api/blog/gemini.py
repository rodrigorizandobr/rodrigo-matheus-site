"""Geração e revisão de posts: Anthropic, Gemini ou Runware, conforme a escolha.

Um post é UM documento bilíngue produzido numa chamada só: pedir português e
inglês em duas chamadas dobra o custo e deixa as duas versões dizendo coisas
diferentes. O retorno é JSON estruturado (`responseSchema`), nunca texto livre —
o corpo do post são seções (título + parágrafos), e não HTML solto, para o site
renderizar sem sanitizar e sem confiar em marcação vinda do modelo.
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
from typing import Any

import requests

from . import claude, model, runware

API_KEY = os.environ.get("GEMINI_API_KEY", "")
BASE = "https://generativelanguage.googleapis.com/v1beta"
TEXT_MODEL = os.environ.get("BLOG_TEXT_MODEL", "gemini-3.5-flash-lite")
#: conferir fato contra fonte pede mais que escrever: o flash-lite é o mesmo que inventou
CHECK_MODEL = os.environ.get("BLOG_CHECK_MODEL", "gemini-3.8-flash")
TIMEOUT = 120
#: "anthropic", "gemini" ou "runware" força o motor (saída de emergência, vence a
#: configuração do painel); vazio deixa a configuração e a chave decidirem
LLM_CHOICE = os.environ.get("BLOG_LLM", "").strip().lower()
#: Provedor escolhido no painel (`blog_config/settings.text_provider`): aplicado por
#: `service` e pela rotina do Mac no começo de cada operação. "" ou "auto" = automático.
TEXT_PROVIDER = ""
PROVIDERS = ("anthropic", "gemini", "runware")
#: quem respondeu por último NESTA thread (ver `_written_model`): com reserva, o primeiro da
#: cadeia pode ter falhado e quem escreveu foi o seguinte
_estado = threading.local()
FREE_JSON = claude.FREE_JSON

# Teto alto de propósito: post cortado no meio foi o defeito mais comum no
# projeto irmão, e um post de duas línguas gasta o dobro de saída.
MAX_OUTPUT_TOKENS = 16384


class GeminiError(RuntimeError):
    """Falha de chamada, cota ou resposta vazia — nunca vira post pela metade."""


_SECTION = {
    "type": "OBJECT",
    "properties": {
        "heading": {"type": "STRING"},
        "paragraphs": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["heading", "paragraphs"],
}

_BODY = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "excerpt": {"type": "STRING"},
        "sections": {"type": "ARRAY", "items": _SECTION},
    },
    "required": ["title", "excerpt", "sections"],
}

POST_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "slugBase": {"type": "STRING"},
        "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
        "imagePrompt": {"type": "STRING"},
        "imageAlt": {"type": "STRING"},
        "pt": _BODY,
        "en": _BODY,
    },
    "required": ["slugBase", "tags", "imagePrompt", "imageAlt", "pt", "en"],
}

# O post tem que caber INTEIRO num post do LinkedIn (linkedin.POST_BUDGET). O modelo
# executa estrutura, não orçamento de palavras: por isso o tamanho é mandado em seções ×
# parágrafos × palavras, e o pior caso destas constantes é medido em test_blog_gemini.py.
SECTIONS = 3
PARAGRAPHS = 2
MIN_PARAGRAPH_WORDS = 40
MAX_PARAGRAPH_WORDS = 50
MAX_TITLE_CHARS = 80
MAX_EXCERPT_CHARS = 200

# Quem assina o blog. O modelo escreve NA VOZ dele, e não sobre ele.
VOICE = """Você é Rodrigo Matheus, e este é o seu blog pessoal: 22+ anos em engenharia de
software, liderança de times (40+ pessoas), arquitetura e IA aplicada, com passagem por
Natura&Co, Serviço Federal, Itaú, Santander, Stefanini e Casas Bahia.

Você conta a novidade de tecnologia da semana, em primeira pessoa, do jeito que contaria
para um colega no café: curioso, bem-humorado, com opinião de quem já tocou time e produção
de verdade. Não é um ensaio, não é palestra e não é press release. O leitor tem que terminar
o texto sabendo o que aconteceu, achando graça e com uma opinião na cabeça — ou, no mínimo,
com uma história boa para repetir.

Quem escreve é você: nunca se refira a si mesmo pelo nome nem em terceira pessoa, em
nenhum idioma. Fale com segurança, como quem tem convicção: a opinião é dita como afirmação, sem
muleta de dúvida na frente dela."""

RULES = f"""REGRAS DE ESCRITA — elas são o motivo deste blog existir:

1. ARTIGO, NÃO NOTICIÁRIO. O post comenta UM acontecimento concreto — um lançamento, uma
   mudança, uma decisão — e não é um noticiário que reconta tudo que saiu sobre o assunto na
   semana. O primeiro parágrafo diz, resumido, quem fez o quê, em português simples, só o
   bastante para quem nunca ouviu falar do assunto entender do que se trata; o resto do post
   é análise e opinião, não mais fatos encadeados. Pense em post de LinkedIn que comenta a
   notícia, não em matéria de jornal que a reconta.
2. TÍTULO é manchete, não tese — e tem que fazer o dedo parar de rolar o feed, não só
   informar. Duas fórmulas, escolha a que servir melhor à história: (a) o nome de quem
   protagonizou (empresa, produto, foguete, robô) + um verbo concreto + o detalhe que
   estranha; (b) uma pergunta direta ou uma afirmação ousada, sempre amarrada a ESTE fato
   concreto, nunca uma pergunta genérica que serviria pra qualquer post. Em até
   {MAX_TITLE_CHARS} caracteres. TÍTULO SEM ACENTO ESTÁ ERRADO: escreva "perfeição", "ação",
   "não", "você", "decisão" com os acentos do português. PROIBIDO o molde de ensaio: "A ilusão de…", "O mito de…",
   "Por que X exige Y", "O fim de…", "O paradoxo…", "A verdade sobre…", e
   título feito só de substantivos abstratos (soberania, maturidade, arquitetura,
   conformidade). PROIBIDO também o clichê de manchete: "mudou o jogo", "revoluciona",
   "o futuro de…", "gigante". Se o título coubesse em qualquer notícia do ano, reescreva-o
   com o nome da coisa. Escreva o título só a partir da história, sem moldes. Em caixa de
   frase (só a primeira palavra e nomes próprios maiúsculos) — nunca Com Cada Palavra Em
   Maiúscula, que é título em inglês, não em português.
3. `excerpt` é o gancho: uma ou duas frases, em até {MAX_EXCERPT_CHARS} caracteres, que contam o que
   aconteceu e deixam a curiosidade aberta. Nunca um resumo de tese.
4. HUMOR. Seco, observador, com ironia leve e comparações do dia a dia de quem trabalha com
   software, inventadas para ESTA história. No máximo uma ou duas tiradas por seção, sempre
   ligadas ao fato — nada de piada de manual, meme forçado ou
   exclamação em excesso. O humor não inventa fato: a graça está em relatar com
   precisão algo que já é estranho. Assunto sério (vazamento, morte, demissão em massa)
   pede tom sério. COMPARAÇÕES BATIDAS estão proibidas por já terem virado carimbo do
   blog: subir para produção na sexta-feira, o estagiário que apaga os logs ou refatora o
   monolito, o café, "férias coletivas" do servidor, "chorar abraçado ao monitor". Se a
   piada já caberia em outro post, troque-a por uma que só serve a este.
5. LINGUAGEM DIDÁTICA. O LEITOR trabalha com tecnologia, mas não acompanha este assunto: não
   conhece a empresa, o produto, a sigla nem o termo da semana. Escreva
   como se explicasse a um colega de outra área, no café: frase curta, voz ativa, palavra de
   conversa, tom informal e próximo. Toda vez que aparecer, pela primeira vez no post, um nome de empresa, produto,
   modelo, sigla ou termo técnico que uma pessoa fora do nicho não saberia dizer o que é, diga em
   meia frase o que é ou o que faz, com palavras do dia a dia, e só então siga a história.
   Nome que você cita sem explicar é nome que o leitor pula. Isto vale também para a unidade de
   medida técnica (token, parâmetro, terabyte, benchmark: diga o que mede ou compare com algo
   do dia a dia), para o nome de programa, projeto ou versão (diga o que ele é) e para termo de
   programação. Como o parágrafo é curto, o limite é no máximo 2 nomes próprios por parágrafo,
   contando pessoas, empresas, produtos, programas e versões: o que não ajuda a entender a
   história sai do texto, em vez de entrar sem explicação. Antes de entregar, releia cada
   parágrafo como o leitor: se uma palavra o obrigaria a pesquisar, troque-a ou explique-a.
   Se for um termo que você não saiba
   explicar com segurança, a partir do material ou de conhecimento comum, não o cite. Troque o
   termo técnico pelo que ele faz sempre que der. Vale nos dois idiomas, e a versão em inglês também é
   para quem não é do nicho. Proibido jargão de consultoria: "paradigma", "robusto",
   "sinergia", "ecossistema", "alavancar", "cenário", "player", "disruptivo", "jornada",
   "em um mundo cada vez mais…", "a IA veio para ficar".
6. ESTRUTURA, em regra concreta: {SECTIONS} seções, cada uma com {PARAGRAPHS} parágrafos de
   {MIN_PARAGRAPH_WORDS} a {MAX_PARAGRAPH_WORDS} palavras. O post inteiro vai de uma vez para o LinkedIn, que não aceita
   texto longo: passar dessas medidas é cortar o fim do post. Cada parágrafo diz UMA coisa e
   para. (1) O QUE ACONTECEU, resumido em poucas frases — só a âncora factual, sem
   reconstruir a notícia inteira; (2) ANÁLISE, em dois parágrafos: o primeiro explica o
   MECANISMO — como a coisa funciona e que limite ela quebra, o que era impossível ou
   perigoso sem ela e por quê, em palavras simples; se o material não explicar, use
   conhecimento comum de física, engenharia ou tecnologia, nunca um fato novo sobre a
   notícia. É o parágrafo que faz o leitor entender por que a novidade importa, em vez de só
   saber que ela existe. O segundo é um prós e contras real: o que ela resolve e o que cria de problema novo, com
   pelo menos um efeito colateral concreto (quem perde, o que fica mais arriscado, o que
   ainda não se sabe) — nunca só elogio; (3) a
   leitura do Rodrigo, o que ele pensa disso como quem constrói software e lidera time,
   ancorada num fato do material, puxando para uma lição que QUALQUER PESSOA QUE LIDERA ou
   constrói alguma coisa reconhece na própria rotina — não só a opinião de Rodrigo sobre
   esta notícia específica. Fecha SEMPRE com uma pergunta aberta de verdade, dirigida ao
   leitor, específica DESTA história (nunca uma pergunta genérica que serviria pra qualquer
   post) — é o que puxa comentário, o sinal que mais importa. Proibido fechar
   com "O tempo dirá", "Resta saber", "Seja como for", "No fim das contas", "Até onde
   vamos…". SEM TÍTULO DE SEÇÃO: `heading` sempre vazio. O texto é corrido, um parágrafo
   atrás do outro, como post de LinkedIn escrito por gente — subtítulo no meio é o que
   entrega texto de máquina. Os três movimentos acima são a ordem dos parágrafos, não seções.
7. OPINIÃO COM LASTRO, DITA COM SEGURANÇA. A opinião entra como AFIRMAÇÃO DIRETA, no
   indicativo, com a convicção de quem tocou time e produção: a frase afirma, não palpita.
   O que dá confiança ao texto é o lastro (o mecanismo, o número do material, a consequência
   concreta), nunca um verbo que avisa "isto é só minha opinião" — esse aviso tira a
   segurança e é o que mais entrega texto de máquina. Onde o material não sustenta uma
   afirmação, ela não vira palpite: vira pergunta ao leitor, ou fica de fora. Onde houver o
   outro lado, dê a ele uma frase honesta.
   TOM DA CRÍTICA. Aceite a PREMISSA do produto: se a coisa foi feita para um trabalho, não
   ponha em dúvida a capacidade dela de fazê-lo — isso é duvidar do que o próprio projeto
   se propõe a ser. A dúvida honesta mira no que cerca a coisa: custo, regras de uso, quem
   controla, como o resultado será medido, o que acontece quando dá errado. Quem construiu
   não é ingênuo nem alvo de piada; o humor da regra 4 nunca aponta para eles nem para a
   capacidade do produto. O tom é de curiosidade e cuidado, de quem quer ver dar certo, e a
   pergunta que fecha o post convida o leitor a pensar junto, em vez de desafiá-lo ou
   acusar alguém. Boato ou notícia sem confirmação vira "segundo o
   veículo X", nunca fato.
8. SEM MARCAÇÃO. Texto puro nos parágrafos: nada de HTML, markdown, asteriscos ou emoji.
9. OS DOIS IDIOMAS DIZEM O MESMO. Tudo em `pt` é português,
   mesmo quando o material estiver em inglês: só o nome próprio de empresa ou produto fica como é.
   `en` é a versão em inglês do mesmo post, escrita como original em inglês, com o mesmo humor — não tradução literal, e jamais conteúdo diferente.
10. MATERIAL DE APOIO. Fatos, números, datas e nomes próprios saem do material, nunca da sua
   memória: você não conhece o que saiu esta semana, e afirmar o que não está no material é
   criar uma citação falsa (as fontes são listadas no fim do post, em ABNT). Sem material,
   conte uma história vivida na carreira do Rodrigo a partir do currículo e evite números
   que não estejam nele. NUNCA afirme algo que Rodrigo viveu, viu ou fez se não estiver
   escrito no material — nada de "já vi", "já passei", "no meu time", "na minha carreira"
   sem o fato ali. Quando o material é notícia, não há nada sobre ele: a voz dele aparece
   só como juízo direto sobre o que o material mostra (regra 7). Opinião sim, memória inventada nunca.
11. IMAGEM. `imagePrompt` em INGLÊS. A capa é uma METÁFORA VISUAL da história, não o retrato
   do assunto. Fórmula: pegue UMA imagem que já está no seu texto (o detalhe mais estranho,
   o número, a comparação do meio do texto) e transforme-a numa cena física, montada com objetos
   reais e concretos, em escala de mesa ou de maquete, com um sujeito, uma ação e uma
   tensão visível: algo prestes a cair, encaixar, escapar, quebrar ou pesar demais. Quem vê a
   capa tem que sentir a ironia da notícia antes de ler o título. Se a capa coubesse em
   qualquer notícia de tecnologia, reescreva-a com o objeto e a tensão desta história.
   O vermelho da capa é sempre um FIO VERMELHO (no prompt: "a single red thread", de algodão,
   linha ou barbante) e é o ÚNICO elemento saturado da cena. É o fio que FAZ a ação da
   metáfora: ele amarra, puxa, segura, mede, emenda, vaza, enrosca ou arrebenta o sujeito.
   Nunca é enfeite solto ao lado do objeto, nunca vira luz, tinta ou objeto vermelho, e não
   há mais nada vermelho no quadro. O ambiente é limpo, claro, de pesquisa de alta
   tecnologia, mas é só pano de fundo: o sujeito é a metáfora.
   PROIBIDO como ideia da capa: rack de servidor, corredor de data center, sala branca vazia
   com um objeto brilhante no centro, "futuristic glowing", cérebro, rede neural ou placa de
   circuito genéricos, braço robótico genérico, uma luz vermelha sozinha como conceito.
   Fotorrealista e sem texto. Escreva 2 a 4 frases: o sujeito, o que
   ele faz e o enquadramento, que muda de um post para outro.
   `imageAlt` em português, descrevendo a imagem para quem não a vê."""


def chain(has_images: bool = False) -> list[str]:
    """Quem tentar, em ordem. Escolha EXPLÍCITA (`BLOG_LLM` ou o painel) devolve só ela: quem
    escolheu um provedor quer aquele, e trocar sozinho esconderia o problema.

    Automático devolve a cadeia por chave disponível (Anthropic → Gemini → Runware) — é o que
    impede uma conta sem crédito de derrubar a geração inteira (medido em produção, 2026-12-12).
    Chamada COM imagem nunca inclui o Runware: conferência de foto e decisões do recorte de
    vídeo seguem no Anthropic/Gemini de sempre."""
    escolha = LLM_CHOICE if LLM_CHOICE in PROVIDERS else TEXT_PROVIDER
    if escolha not in PROVIDERS:
        escolha = ""
    if has_images and escolha == "runware":
        escolha = ""
    if escolha:
        return [escolha]
    ordem = []
    if claude.API_KEY:
        ordem.append("anthropic")
    if API_KEY:
        ordem.append("gemini")
    if runware.API_KEY and not has_images:
        ordem.append("runware")
    return ordem or ["gemini"]  # sem chave nenhuma: o caminho do Gemini levanta o erro dela faltando


def provider(has_images: bool = False) -> str:
    """O primeiro da cadeia — quem escreve/confeere TEXTO agora (ver `chain`)."""
    return chain(has_images)[0]


def _written_model() -> tuple[str, str]:
    """(provedor, modelo de escrita) de quem REALMENTE respondeu — com reserva, o primeiro
    da cadeia pode ter falhado; `_call` marca o que respondeu (por thread)."""
    provedor = getattr(_estado, "provedor", "") or provider()
    return provedor, {
        "anthropic": claude.TEXT_MODEL,
        "gemini": TEXT_MODEL,
        "runware": runware.TEXT_MODEL,
    }[provedor]


def _call(prompt: str, system: str, schema: dict[str, Any] | None = None, model_name: str | None = None,
          temperature: float = 0.9, images: list[bytes] | None = None, timeout: int | None = None) -> dict[str, Any]:
    """Uma chamada de texto/visão que devolve JSON, na ordem de `chain` (ver lá: escolha explícita
    não tem reserva; Automático cai no próximo quando um falha).

    `model_name` vazio = o modelo de escrever; preenchido = o de conferir/olhar imagem (no Claude e
    no Runware o nome do modelo do Gemini não vale, só o papel dele). O Claude não recebe
    `temperature`: os modelos atuais recusam o campo com 400.
    """
    tentativas = chain(has_images=bool(images))
    falhas: list[str] = []
    for provedor in tentativas:
        try:
            if provedor == "anthropic":
                resposta = claude.complete(prompt, system, schema or POST_SCHEMA,
                                           claude.TEXT_MODEL if model_name is None else claude.CHECK_MODEL,
                                           images=images, timeout=timeout)
            elif provedor == "runware":
                resposta = runware.complete(prompt, system, schema or POST_SCHEMA,
                                            runware.TEXT_MODEL if model_name is None else runware.CHECK_MODEL,
                                            images=images, timeout=timeout, temperature=temperature)
            else:
                resposta = _ask_gemini(prompt, system, schema, model_name, temperature, images, timeout)
        except (claude.ClaudeError, runware.RunwareError, GeminiError) as exc:
            falhas.append(f"{provedor}: {exc}")
            if len(tentativas) == 1:
                raise GeminiError(str(exc)) from exc  # escolha explícita: o erro é o erro dela
            continue
        _estado.provedor = provedor
        return resposta
    # as rotas e o agendador já tratam GeminiError; a mensagem diz quem foi tentado
    raise GeminiError(" | ".join(falhas) or "nenhum provedor de texto disponível")


def _ask_gemini(prompt: str, system: str, schema: dict[str, Any] | None, model_name: str | None,
                temperature: float, images: list[bytes] | None, timeout: int | None) -> dict[str, Any]:
    """A chamada direta ao Google (o caminho histórico do blog)."""
    if not API_KEY:
        raise GeminiError("GEMINI_API_KEY não configurada no serviço")

    config: dict[str, Any] = {
        "responseMimeType": "application/json",
        "maxOutputTokens": MAX_OUTPUT_TOKENS,
        "temperature": temperature,
    }
    if schema is not FREE_JSON:
        config["responseSchema"] = schema or POST_SCHEMA
    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [
            {"text": prompt},
            *({"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(raw).decode()}} for raw in images or []),
        ]}],
        "generationConfig": config,
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    res = requests.post(
        f"{BASE}/models/{model_name or TEXT_MODEL}:generateContent",
        headers={"x-goog-api-key": API_KEY, "content-type": "application/json"},
        json=body,
        timeout=timeout or TIMEOUT,
    )
    if not res.ok:
        raise GeminiError(f"Gemini respondeu {res.status_code}: {res.text[:300]}")

    data = res.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiError("Gemini devolveu resposta sem conteúdo (candidates vazio)")

    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts)
    if not text.strip():
        raise GeminiError("Gemini devolveu resposta sem conteúdo (texto vazio)")

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:  # schema não garante JSON válido se a saída cortar
        raise GeminiError(f"JSON inválido do Gemini: {exc}") from exc


#: Palavras que, SEM acento, estão erradas em português — título assim é defeito, não estilo
#: (medido em 2026-12-12: saiu "A busca pela perfeicao atrasa o projeto" e "recomeçar do zero…"
#: com a primeira letra em minúscula). A lista só DISPARA a conferência: quem corrige é o modelo.
SEM_ACENTO_ERRADO = (
    "nao", "voce", "acao", "acoes", "tambem", "ja", "ate", "apos", "pais", "tres", "mes",
    "sera", "atraves", "negocio", "perfeicao", "visao", "decisao", "execucao", "seguranca",
    "experiencia", "inteligencia", "pratica", "tecnico", "logica", "estrategia", "producao",
    "solucao", "solucoes", "missao", "versao", "gestao", "relacao", "condicao", "situacao",
)


def _sentence_case(title: str) -> str:
    """Primeira letra maiúscula em caixa de frase — o modelo às vezes começa o título em minúscula."""
    for i, c in enumerate(title):
        if c.isalpha():
            return title[:i] + c.upper() + title[i + 1:]
    return title


def _acentos_duvidosos(title: str) -> bool:
    palavras = {re.sub(r"[^a-z0-9]", "", p.lower()) for p in (title or "").split()}
    return any(p in SEM_ACENTO_ERRADO for p in palavras)


def _fix_title(post: dict[str, Any]) -> dict[str, Any]:
    """Uma conferência de ortografia do TÍTULO em português quando ele parece sem acento.

    Título é a primeira coisa que o leitor vê: "perfeicao" no topo entrega descuido. Barato
    porque só roda quando a heurística aponta; falhar não derruba o post (fica como veio)."""
    pt = (post.get("i18n") or {}).get("pt") or {}
    if not _acentos_duvidosos(pt.get("title") or ""):
        return post
    schema = {"type": "OBJECT", "properties": {"title": {"type": "STRING"}}, "required": ["title"]}
    prompt = ("Corrija apenas a ortografia deste título em português do Brasil: devolva com a "
              f"acentuação e a cedilha corretas, em caixa de frase (primeira letra maiúscula), sem "
              f"mudar as palavras nem o sentido. TÍTULO: {pt.get('title')}")
    try:
        corrigido = _call(prompt, "Você corrige ortografia do português do Brasil.", schema=schema,
                          model_name=CHECK_MODEL, temperature=0)
    except GeminiError:
        return post
    titulo = (corrigido.get("title") or "").strip()
    if not titulo:
        return post
    return {**post, "i18n": {**post["i18n"], "pt": {**pt, "title": _sentence_case(titulo)}}}


def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
    """Aplica as mesmas regras do núcleo puro — geração e revisão saem idênticas daqui."""
    i18n = {}
    for lang in model.LANGS:
        body = raw.get(lang) or {}
        i18n[lang] = {
            "title": _sentence_case((body.get("title") or "").strip()),
            "excerpt": (body.get("excerpt") or "").strip(),
            # Sem título de seção, mesmo que o modelo escreva um: subtítulo no meio do post
            # é o que mais entrega texto de máquina (pedido do PO, 2026-10-16).
            "sections": [{**sec, "heading": ""} for sec in model.clean_sections(body.get("sections") or [])],
        }
    for lang, body in i18n.items():
        if not body["title"] or not any(sec["paragraphs"] for sec in body["sections"]):
            raise GeminiError(f"Texto incompleto: o modelo devolveu '{lang}' sem título ou sem parágrafos")
    provedor, modelo = _written_model()
    return {
        "slugBase": model.slugify(raw.get("slugBase") or i18n["pt"]["title"]),
        "tags": model.clean_tags(raw.get("tags") or []),
        "imagePrompt": (raw.get("imagePrompt") or "").strip(),
        "imageAlt": (raw.get("imageAlt") or "").strip(),
        "i18n": i18n,
        "model": modelo,
        "provider": provedor,
    }


def _avoid_block(titles: list[str]) -> str:
    """Os títulos já publicados, para o modelo não reescrever o mesmo post.

    Sem isso, dois posts gerados a partir do mesmo termo de notícia saem quase
    iguais — o modelo não tem memória entre chamadas, então a memória vai no prompt.
    """
    limpos = [t.strip() for t in (titles or []) if (t or "").strip()]
    if not limpos:
        return ""
    lista = "\n".join(f"- {t}" for t in limpos[:20])
    return (
        f"\nJÁ PUBLICADOS (NÃO repita estes assuntos nem reescreva estes textos; "
        f"se o tema for próximo, ataque um ângulo diferente e diga algo novo):\n{lista}\n"
    )


def _avoid_covers_block(prompts: list[str]) -> str:
    """As capas já no ar: sem memória entre chamadas, o modelo recairia na mesma composição."""
    limpos = [p.strip() for p in (prompts or []) if (p or "").strip()]
    if not limpos:
        return ""
    lista = "\n".join(f"- {p}" for p in limpos[:8])
    return (
        "\nCAPAS JÁ USADAS (o `imagePrompt` novo tem que ser outra ideia, outro sujeito e "
        "outro enquadramento, não uma variação destas; o fio vermelho continua, o que muda "
        f"é o sujeito e o que o fio faz com ele):\n{lista}\n"
    )


def generate_post(topic: str, context: str = "", avoid_titles: list[str] | None = None,
                  avoid_covers: list[str] | None = None, author_topic: bool = False) -> dict[str, Any]:
    """Escreve um post inteiro (pt+en) sobre `topic`.

    `context` é o material de apoio (pesquisa na web ou o currículo) e
    `avoid_titles` são os títulos já no ar, para não repetir assunto, e `avoid_covers` os
    prompts das capas já no ar, para não repetir imagem. `author_topic` marca o tema
    escolhido pelo autor: o post é sobre ELE, e o material só fundamenta.
    """
    if author_topic:
        cabecalho = f"""TEMA DO AUTOR: {topic}
(O autor escolheu este tema: o post é sobre ELE, não troque de assunto. Se o tema for amplo,
escolha UM ângulo concreto dentro dele e conte esse, com os nomes, datas e números do material.
Não é título nem tese pronta.)"""
        material = (f'MATERIAL DE APOIO — pesquisa feita agora na internet sobre o tema. Apoie os fatos nele, não copie o texto, e não afirme nada que ele não sustente. Se o ângulo escolhido já virou post (lista abaixo), escolha outro:{chr(10)}{context}{chr(10)}'
                    if context.strip() else '')
    else:
        cabecalho = f"""ASSUNTO VIGIADO: {topic}
(Este é o assunto que a pauta está de olho, não é o título nem a tese. Quem decide a
história é o material abaixo.)"""
        material = (f'MATERIAL DE APOIO — apoie os fatos nele, não copie o texto. Ele costuma trazer várias notícias sobre o mesmo nome: escolha UMA — a mais curiosa, inusitada ou engraçada, a que alguém contaria num jantar — e conte só ela. As outras servem de contexto. Se a história escolhida já virou post (lista abaixo), escolha outra:{chr(10)}{context}{chr(10)}'
                    if context.strip() else '')
    prompt = f"""{cabecalho}

{material}{_avoid_block(avoid_titles or [])}{_avoid_covers_block(avoid_covers or [])}
Escreva o post completo em português e em inglês, seguindo as regras."""
    return _fix_title(_normalize(_call(prompt, f"{VOICE}\n\n{RULES}")))


# Formato tipo "top voice" de LinkedIn (Ricardo Amorim): citação/afirmação curta + UMA
# história pequena e real da carreira de Rodrigo + lição que qualquer um reconhece,
# fechando em pergunta aberta. Medido contra o post de notícia: texto nativo curto puxa
# mais comentário que o artigo de 3 seções. Em 2026-12-12 o PO pediu mais corpo: 1 parágrafo
# dava 788–928 caracteres num espaço de ~2.800 — agora são 4 movimentos, cada um com seu
# parágrafo, e o pior caso medido (`TestCabeInteiroNoLinkedIn`) segue dentro do orçamento,
# para o fecho (a pergunta) nunca ser cortado.
REFLECTION_SECTIONS = 1
REFLECTION_PARAGRAPHS = 4
MIN_REFLECTION_WORDS = 65
MAX_REFLECTION_WORDS = 80

RULES_REFLECTION = f"""REGRAS DE ESCRITA — formato REFLEXÃO, diferente do post de notícia:

1. NÃO É COMENTÁRIO DE NOTÍCIA. Não há fato da semana para resumir nem prós e contras pra
   pesar. É uma reflexão pessoal, no molde de quem para o feed com uma frase e conta a
   história por trás dela — pense em uma citação ou afirmação curta seguida de uma reflexão
   em quatro movimentos, não em um artigo.
2. TÍTULO é a própria afirmação ou pergunta que abre a reflexão — curta, direta, do jeito
   que alguém diria em voz alta, nunca um resumo do parágrafo que vem depois. Em até
   {MAX_TITLE_CHARS} caracteres, em caixa de frase (nunca Com Cada Palavra Maiúscula) e com
   a acentuação correta do português — "perfeição", "não", "ação": título sem acento está errado.
3. `excerpt` é a mesma ideia do título, com uma frase a mais de contexto, em até
   {MAX_EXCERPT_CHARS} caracteres.
4. ESTRUTURA: {REFLECTION_SECTIONS} seção, {REFLECTION_PARAGRAPHS} parágrafos de
   {MIN_REFLECTION_WORDS} a {MAX_REFLECTION_WORDS} palavras cada, um movimento por parágrafo:
   (1) a afirmação ou pergunta que ABRE a reflexão, sem rodeio, seguida da cena real e
   pequena da carreira de Rodrigo que a ilustra; (2) o que aconteceu nessa cena, com o
   detalhe concreto que o material sustenta (empresa, cargo, tempo, tamanho do time, número);
   (3) o que a cena ensinou na prática — o mecanismo, dito como AFIRMAÇÃO direta, do jeito
   que funciona e do jeito que trava; (4) a lição que qualquer pessoa que lidera ou constrói
   reconhece na própria rotina, fechando SEMPRE em uma pergunta aberta de verdade, dirigida
   ao leitor, específica DESTA cena (nunca uma pergunta genérica). Cada parágrafo diz UMA
   coisa — mas PARA DEPOIS DE DESENVOLVER: o parágrafo de cena conta o que estava em jogo e
   o que Rodrigo fez; o de mecanismo mostra o que funciona e o que trava no jeito de trabalhar
   do time; o de lição diz o que fica para quem lidera. Parágrafo de duas frases é reflexão
   pela metade. `heading` sempre vazio: sem título de seção.
5. A CENA É REAL, NUNCA INVENTADA. Tudo sobre a carreira de Rodrigo sai do material
   (currículo) — empresa, cargo, ano, time. Não invente episódio, nome de pessoa, número
   ou empresa que não esteja no material; se o material não sustentar um detalhe
   específico, fique no que ele sustenta.
6. TOM. Em primeira pessoa, direto, sem a ironia leve do post de notícia — aqui o registro
   é mais sincero que engraçado, mas continua informal, como quem fala com um colega, não
   como quem dá palestra. Fale com segurança: afirme, sem muleta de dúvida na frente da
   frase. Frase curta, nada de jargão de consultoria ("paradigma",
   "sinergia", "ecossistema", "jornada", "em um mundo cada vez mais…").
7. SEM MARCAÇÃO. Texto puro: nada de HTML, markdown, asteriscos ou emoji.
8. OS DOIS IDIOMAS DIZEM O MESMO. `en` é a versão em inglês do mesmo texto, escrita como
   original em inglês, mesmo tom — não tradução literal.
9. IMAGEM. `imagePrompt` em inglês, mesma lógica do post de notícia: uma metáfora visual
   da cena contada (não um retrato literal do cargo ou da empresa), em escala física,
   fotorrealista, sem texto nem logo. O único elemento vermelho é um fio
   ("a single red thread", linha ou barbante) que participa da ação da cena: amarra, puxa,
   separa ou liga o sujeito, nunca fica solto ao lado. `imageAlt` em português."""


def generate_reflection(theme: str, context: str, avoid_titles: list[str] | None = None,
                        avoid_covers: list[str] | None = None) -> dict[str, Any]:
    """Escreve uma reflexão curta (pt+en) a partir de um tema e da carreira de Rodrigo.

    Formato "top voice", sem notícia: ver `RULES_REFLECTION`. `context` é sempre o
    currículo (`profile.career_context()`) — este modo nunca pesquisa a internet.
    """
    cabecalho = f"""TEMA DA REFLEXÃO: {theme}
(É sobre isto que Rodrigo quer refletir agora. Encontre no material uma cena real da
carreira dele que ilustre este tema — não é notícia, não troque de assunto.)"""
    material = f"MATERIAL DE APOIO — a carreira de Rodrigo, única fonte de fatos sobre ele:\n{context}\n" if context.strip() else ""
    prompt = f"""{cabecalho}

    {material}{_avoid_block(avoid_titles or [])}{_avoid_covers_block(avoid_covers or [])}
    Escreva a reflexão completa em português e em inglês, seguindo as regras."""
    post = _normalize(_call(prompt, f"{VOICE}\n\n{RULES_REFLECTION}"))
    return _fix_title(_grow_if_short(post))


def _reflection_words(post: dict[str, Any]) -> int:
    corpo = (post.get("i18n") or {}).get("pt") or {}
    return sum(len(p.split()) for sec in corpo.get("sections") or [] for p in sec.get("paragraphs") or [])


def _grow_if_short(post: dict[str, Any]) -> dict[str, Any]:
    """Uma segunda passada quando a reflexão sai bem abaixo do pedido.

    Medido em 2026-12-12, com as mesmas regras: 1.296, 1.752 e 2.061 caracteres em três
    gerações seguidas — o modelo às vezes encolhe justamente os parágrafos de cena e de
    mecanismo. UMA reescrita dirigida (nunca duas, nunca bloqueia o post) e só quando falta
    um parágrafo inteiro de conteúdo. Não vale para o post de notícia, que já se mede pelo
    orçamento do LinkedIn.
    """
    piso = (REFLECTION_PARAGRAPHS - 1) * MIN_REFLECTION_WORDS
    if _reflection_words(post) >= piso:
        return post
    atual = json.dumps({"tags": post.get("tags", []), **{l: post["i18n"][l] for l in model.LANGS}},
                       ensure_ascii=False)
    pedido = f"""REFLEXÃO ATUAL (JSON):
{atual}

A reflexão ficou mais curta do que o pedido. Desenvolva os parágrafos de cena e de mecanismo
até {MIN_REFLECTION_WORDS} a {MAX_REFLECTION_WORDS} palavras cada, com o detalhe concreto que já
está no material — NÃO acrescente fato, número, nome ou episódio novo, nem invente memória.
Mantenha o título, a abertura, a pergunta final e os dois idiomas como estão."""
    try:
        crescido = _normalize(_call(pedido, f"{VOICE}\n\n{RULES_REFLECTION}"))
    except GeminiError:
        return post  # crescer é acabamento: falhar aqui não derruba a reflexão
    return crescido if _reflection_words(crescido) > _reflection_words(post) else post


def revise_post(post: dict[str, Any], instruction: str) -> dict[str, Any]:
    """Reescreve um post existente seguindo uma instrução em linguagem natural."""
    atual = json.dumps(
        {"tags": post.get("tags", []), **{l: (post.get("i18n") or {}).get(l, {}) for l in model.LANGS}},
        ensure_ascii=False,
    )
    prompt = f"""POST ATUAL (JSON):
{atual}

INSTRUÇÃO DO AUTOR: {instruction}

Devolva o post inteiro revisado, nos dois idiomas, no mesmo formato. Mantenha o que a
instrução não pediu para mudar — isto é uma edição, não um post novo."""
    return _fix_title(_normalize(_call(prompt, f"{VOICE}\n\n{RULES}")))


# ── conferência: afirmação sem fonte ─────────────────────────────────────────
# Medido: "engenheiros veteranos torceram o nariz" — reação que nenhuma matéria contava. A regra
# de não inventar está no prompt de geração e não bastou; quem confere é outro modelo, depois.

CLAIMS_SCHEMA = {
    "type": "OBJECT",
    "properties": {"semFonte": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {"trecho": {"type": "STRING"}, "porque": {"type": "STRING"}},
        "required": ["trecho", "porque"]}}},
    "required": ["semFonte"],
}

CLAIMS_RULES = """Você confere um texto de blog contra o MATERIAL que o autor tinha em mãos.
Aponte cada frase que afirma um FATO ESPECÍFICO que o material não sustenta:
- número, data, valor, prazo, porcentagem, recorde;
- nome de pessoa, empresa, produto ou lugar ligado ao acontecimento;
- citação ou fala atribuída a alguém;
- reação, sentimento ou opinião atribuída a pessoas, grupos, empresas ou "ao mercado" (quem reclamou,
  quem comemorou, quem desconfiou);
- resultado, consequência ou causa apresentada como certa;
- regra, lei, proibição, licença ou aprovação (o que é permitido, proibido, liberado, multado);
- como ESTE produto, empresa ou processo funciona por dentro (peça, etapa, equipe, fluxo interno) —
  mesmo escrito como explicação, se o material não descreve, é fato específico.
Vale para TODO parágrafo, inclusive o de prós e contras e o de opinião.
NÃO aponte: opinião ou avaliação do próprio autor (dita de forma direta ou com ressalva), pergunta, possibilidade
dita como possibilidade (pode, talvez), e conhecimento geral usado para explicar como algo funciona
(física, como uma tecnologia opera) — desde que não traga número ou fato novo sobre o acontecimento.
Na dúvida entre fato específico e conhecimento geral, aponte.
Copie o trecho EXATAMENTE como está no texto (a frase inteira, sem mudar uma letra) e diga em poucas
palavras por que o material não o sustenta. Nada sem fonte → lista vazia."""


def _plain_text(body: dict[str, Any]) -> str:
    paragrafos = [p for sec in body.get("sections") or [] for p in sec.get("paragraphs") or []]
    return "\n\n".join([body.get("title") or "", body.get("excerpt") or "", *paragrafos]).strip()


def _squash(text: str) -> str:
    return " ".join((text or "").split()).lower()


def unsupported_claims(body: dict[str, Any], material: str) -> list[dict[str, str]]:
    """Frases do texto (pt) que afirmam fato específico sem apoio no material."""
    if not (material or "").strip():
        return []
    texto = _plain_text(body)
    prompt = f"MATERIAL:\n{material[:30000]}\n\nTEXTO DO BLOG:\n{texto}"
    resposta = _call(prompt, CLAIMS_RULES, schema=CLAIMS_SCHEMA, model_name=CHECK_MODEL, temperature=0)
    corrido = _squash(texto)
    achados = []
    for item in resposta.get("semFonte") or []:
        trecho = (item.get("trecho") or "").strip()
        # a conferência também pode inventar: só vale o que está no texto, palavra por palavra
        if trecho and _squash(trecho) in corrido:
            achados.append({"trecho": trecho, "porque": (item.get("porque") or "").strip()})
    return achados[:8]


COVER_EDIT_SCHEMA = {
    "type": "OBJECT",
    "properties": {"imagePrompt": {"type": "STRING"}},
    "required": ["imagePrompt"],
}

COVER_EDIT_RULES = """Você escreve o pedido de uma NOVA versão da capa de um post de blog.

O autor vê a capa atual e diz o que quer mudar. Devolva `imagePrompt` em INGLÊS, de 2 a 4
frases, descrevendo a cena inteira como ela deve ficar — não só a mudança. Mantenha o que o
autor não pediu para mudar (sujeito, enquadramento, clima) e aplique o pedido.

Regras da capa da casa: é uma metáfora visual da história, em escala de mesa ou maquete, com
um sujeito, uma ação e uma tensão visível; ambiente claro e limpo de pesquisa de alta
tecnologia; o ÚNICO elemento saturado é um fio vermelho ("a single red thread", linha ou
barbante) que FAZ a ação da metáfora — amarra, puxa, segura, vaza ou enrosca o sujeito,
nunca enfeite solto ao lado; sem texto, letras ou logos; fotorrealista. Não use rack de
servidor, corredor de data center, cérebro/rede neural/placa genéricos nem braço robótico
genérico."""


def cover_instruction(title: str, current_prompt: str, instruction: str) -> str:
    """O pedido do autor (em português) vira o prompt de cena em inglês da capa editada."""
    prompt = (f"TÍTULO DO POST: {title}\n\nCAPA ATUAL (prompt em inglês): {current_prompt or '(sem prompt)'}\n\n"
              f"O QUE O AUTOR QUER MUDAR: {instruction}")
    resposta = _call(prompt, COVER_EDIT_RULES, schema=COVER_EDIT_SCHEMA, model_name=CHECK_MODEL, temperature=0.4)
    return (resposta.get("imagePrompt") or "").strip()


PHOTO_SCHEMA = {
    "type": "OBJECT",
    "properties": {"serve": {"type": "BOOLEAN"}, "motivo": {"type": "STRING"}},
    "required": ["serve", "motivo"],
}

PHOTO_RULES = """Você confere uma foto candidata a capa de um post de blog. Responda `serve: true` SÓ se:
- a foto mostra o assunto do post (a coisa, o produto, o evento ou as pessoas de que ele trata), e não
  outro assunto parecido;
- é uma fotografia ou um quadro de vídeo, não logotipo, ilustração, infográfico, capa de revista,
  captura de tela com texto, nem imagem de banco de imagens com marca d'água.
Na dúvida, `serve: false`. `motivo`: uma frase curta."""


def photo_fits(raw: bytes, subject: str) -> bool:
    """A foto serve de capa para este assunto? Erro ou dúvida reprova: o próximo candidato é grátis."""
    try:
        resposta = _call(f"ASSUNTO DO POST: {subject}", PHOTO_RULES, schema=PHOTO_SCHEMA,
                         model_name=CHECK_MODEL, temperature=0, images=[raw])
    except Exception:
        return False
    return resposta.get("serve") is True

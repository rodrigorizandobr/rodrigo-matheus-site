"""Runware como motor de TEXTO do blog, pelo endpoint compatível com OpenAI.

O mesmo provedor já desenha a capa (`blog/images.py`, via `textInference` de
imagem); texto entra por `/v1/chat/completions` com o Gemini 3.5 Flash-Lite —
a família que já escrevia direto no Google, agora pela conta Runware do autor.
Sem tool_choice aqui: o JSON é pedido no prompt (com o schema em minúsculas,
igual ao Claude) e conferido com retry — saída quebrada se refaz, nunca vira
post pela metade. Espelha a assinatura de `claude.complete`.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

import requests

from . import claude

API_KEY = os.environ.get("RUNWARE_API_KEY", "")
CHAT_URL = "https://api.runware.ai/v1/chat/completions"
TEXT_MODEL = os.environ.get("BLOG_RUNWARE_TEXT_MODEL") or "google:gemini@3.5-flash-lite"
#: conferir fato contra fonte: mesmo modelo barato por padrão; o papel é separado
#: para poder apontar um modelo mais forte sem mexer no código
CHECK_MODEL = os.environ.get("BLOG_RUNWARE_CHECK_MODEL") or "google:gemini@3.5-flash-lite"
TIMEOUT = 120
MAX_TOKENS = 16384
#: saída com o JSON quebrado é refeita. Medido ao vivo: o Flash-Lite via Runware
#: estraga o FECHO do JSON em ~1 de cada 5 chamadas (falta um `}`, entra um `0`
#: solto) — o salvamento de `parse_json` pega a maioria, as tentativas o resto.
MAX_ATTEMPTS = 5


class RunwareError(RuntimeError):
    """Chave ausente, falha de chamada ou resposta sem conteúdo."""


class _TextoRuim(ValueError):
    """O texto veio, mas não é o JSON pedido — defeito de estrutura, refeito."""


def _fecha_faltantes(texto: str) -> str:
    """Acréscimo que fecha o que ficou aberto (inclusive uma string cortada no fim)."""
    pilha: list[str] = []
    em_texto = escapado = False
    for c in texto:
        if em_texto:
            if escapado:
                escapado = False
            elif c == "\\":
                escapado = True
            elif c == '"':
                em_texto = False
        elif c == '"':
            em_texto = True
        elif c in "{[":
            pilha.append(c)
        elif c in "}]" and pilha:
            pilha.pop()
    fecha = '"' if em_texto else ""
    return texto + fecha + "".join("}" if c == "{" else "]" for c in reversed(pilha))


def parse_json(text: str) -> dict[str, Any]:
    """O objeto JSON do texto, desembrulhado de cerca de markdown ou preâmbulo.

    Medido ao vivo: o miolo vem bom e o FECHO estraga (faltam `]`/`}`, ou entra um
    caractere solto antes da última chave). O salvamento é limitado a completar
    fechamentos e a tirar UM caractere na posição do erro de sintaxe — o que sobrar
    de errado o `repair` (em `complete`) e o `_normalize` barram, nunca o texto.
    """
    limpo = (text or "").strip()
    if limpo.startswith("```"):
        linhas = limpo.splitlines()[1:]
        if linhas and linhas[-1].strip().startswith("```"):
            linhas = linhas[:-1]
        limpo = "\n".join(linhas).strip()
    ini = limpo.find("{")
    if ini < 0:
        raise _TextoRuim("sem objeto JSON na resposta")
    alvo = limpo[ini:]

    def _dict(valor: Any) -> dict[str, Any]:
        if not isinstance(valor, dict):
            raise _TextoRuim("a resposta não é um objeto JSON")
        return valor

    try:
        return _dict(json.JSONDecoder().raw_decode(alvo)[0])  # objeto inteiro; lixo depois dele não conta
    except ValueError:
        pass
    for candidato in (_fecha_faltantes(alvo),):
        try:
            return _dict(json.loads(candidato))
        except ValueError:
            pass
    try:
        json.loads(alvo)
    except json.JSONDecodeError as exc:
        for pos in (exc.pos, exc.pos - 1):
            if 0 <= pos < len(alvo):
                for candidato in (alvo[:pos] + alvo[pos + 1:], _fecha_faltantes(alvo[:pos] + alvo[pos + 1:])):
                    try:
                        return _dict(json.loads(candidato))
                    except ValueError:
                        continue
        raise _TextoRuim(str(exc)) from exc
    raise _TextoRuim("a resposta não é um objeto JSON")


def complete(prompt: str, system: str, schema: dict[str, Any], model: str,
             images: list[bytes] | None = None, timeout: int | None = None,
             temperature: float = 0.9) -> dict[str, Any]:
    """Uma chamada que devolve o objeto do schema; refaz até `MAX_ATTEMPTS` se o JSON vier quebrado."""
    for _ in range(MAX_ATTEMPTS):
        try:
            saida = _once(prompt, system, schema, model, images, timeout, temperature)
        except _TextoRuim:
            continue
        if schema is claude.FREE_JSON:
            return saida
        conserto = claude.repair(saida, claude.to_json_schema(schema))
        if conserto is not None:
            return conserto
    raise RunwareError(f"Runware devolveu a estrutura quebrada {MAX_ATTEMPTS} vezes seguidas")


def _pedido(prompt: str, schema: dict[str, Any]) -> str:
    if schema is claude.FREE_JSON:
        return (f"{prompt}\n\nResponda somente com um objeto JSON válido "
                "(sem markdown, sem comentários e sem texto antes ou depois dele).")
    formato = json.dumps(claude.to_json_schema(schema), ensure_ascii=False)
    return (f"{prompt}\n\nResponda somente com um objeto JSON válido, sem markdown, "
            f"sem comentários e sem texto antes ou depois dele, exatamente neste "
            f"formato (JSON Schema):\n{formato}")


def _once(prompt: str, system: str, schema: dict[str, Any], model: str,
          images: list[bytes] | None, timeout: int | None, temperature: float) -> dict[str, Any]:
    if not API_KEY:
        raise RunwareError("RUNWARE_API_KEY não configurada no serviço")

    pedido = _pedido(prompt, schema)
    if images:
        conteudo: Any = [
            {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (
                claude.media_type(raw), base64.b64encode(raw).decode())}} for raw in images
        ] + [{"type": "text", "text": pedido}]
    else:
        conteudo = pedido
    messages: list[dict[str, Any]] = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": conteudo}]

    res = requests.post(
        CHAT_URL,
        headers={"Authorization": f"Bearer {API_KEY}", "content-type": "application/json"},
        json={"model": model, "messages": messages, "temperature": temperature, "max_tokens": MAX_TOKENS,
              "response_format": {"type": "json_object"}},
        timeout=timeout or TIMEOUT,
    )
    if not res.ok:
        raise RunwareError(f"Runware respondeu {res.status_code}: {res.text[:300]}")

    choices = res.json().get("choices") or []
    mensagem = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    texto = (mensagem or {}).get("content") or ""
    if not str(texto).strip():
        raise RunwareError("Runware devolveu resposta sem conteúdo")
    return parse_json(str(texto))

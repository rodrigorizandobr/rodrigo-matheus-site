"""Persistência do blog em Firestore.

Duas coleções: `blog_posts` (um documento por post) e `blog_config` (um único
documento `settings`). O cliente é criado sob demanda para não pagar conexão no
cold start de quem só pede `/api/data`.

A regra que não pode vazar daqui: o site público NUNCA enxerga rascunho,
agendado nem metadado de geração. Por isso existem `list_public_posts` e
`get_public_post` separados do par administrativo — em vez de um filtro
opcional que um dia alguém esquece de passar.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from . import model

POSTS = "blog_posts"
CONFIG = "blog_config"
CONFIG_DOC = "settings"

# Campos que só o painel vê.
INTERNAL_FIELDS = ("generation", "imagePrompt", "scheduledFor", "topic",
                   "linkedinEnabled", "linkedinPostedAt", "linkedinUrn", "videoCandidates")

#: da capa, o site público vê o necessário para exibir e creditar — e nada sobre
#: como ela foi produzida
COVER_PUBLIC_FIELDS = ("hash", "credit", "sourceUrl", "alt", "width", "height")

#: do recorte, o site vê só o pronto, e só o que toca e credita — nunca estado nem motivo de falha
CLIP_PUBLIC_FIELDS = ("hash", "sourceUrl", "title", "channel", "start", "end", "width", "height", "parts")

_client: firestore.Client | None = None


def _db() -> firestore.Client:
    global _client
    if _client is None:
        _client = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or None)
    return _client


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── configuração ────────────────────────────────────────────────────────────

_LIMITS = {
    "publish_hour": (0, 23),
    "generate_hour": (0, 23),
    "delay_days": (0, 60),
}


def get_config() -> dict[str, Any]:
    """Configuração atual. Chaves que saíram do produto (a antiga "pauta") ficam de
    fora mesmo que ainda existam no documento gravado."""
    snap = _db().collection(CONFIG).document(CONFIG_DOC).get()
    saved = {k: v for k, v in (snap.to_dict() or {}).items() if k in model.DEFAULT_CONFIG} if snap.exists else {}
    return {**model.DEFAULT_CONFIG, **saved}


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Grava só as chaves conhecidas, validadas. Chave estranha é ignorada, não gravada."""
    clean: dict[str, Any] = {}
    for key, value in (patch or {}).items():
        if key not in model.DEFAULT_CONFIG:
            continue
        if key in _LIMITS:
            low, high = _LIMITS[key]
            if not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{key} deve ser um inteiro entre {low} e {high}")
        if key == "generate_weekdays":
            if not isinstance(value, list) or any(not isinstance(d, int) or not 0 <= d <= 6 for d in value):
                raise ValueError("generate_weekdays deve ser uma lista de 0 (segunda) a 6 (domingo)")
            value = sorted(set(value))
        if key in ("auto_publish", "research_enabled", "linkedin_enabled") and not isinstance(value, bool):
            raise ValueError(f"{key} deve ser booleano")
        if key == "text_provider":
            if isinstance(value, str):
                value = value.strip().lower()
            if value not in ("auto", "anthropic", "gemini", "runware"):
                raise ValueError("text_provider deve ser auto, anthropic, gemini ou runware")
        if key in ("news_terms", "reflection_topics", "banned_phrases"):
            if not isinstance(value, list) or any(not isinstance(t, str) for t in value):
                raise ValueError(f"{key} deve ser uma lista de textos")
            value = [t.strip() for t in value if t.strip()]
        clean[key] = value

    if clean:
        _db().collection(CONFIG).document(CONFIG_DOC).set(clean, merge=True)
    return get_config()


# ── posts ───────────────────────────────────────────────────────────────────

def _doc_to_post(snap) -> dict[str, Any] | None:
    data = snap.to_dict()
    if not data:
        return None
    return {"id": snap.id, **data}


def create_post(draft: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Cria um post em RASCUNHO. `draft` vem do Gemini (normalizado) ou do formulário."""
    now = now or _now()
    post_id = uuid.uuid4().hex
    # Sufixo do próprio id: dois posts sobre o mesmo tema gerariam o mesmo slug,
    # e a página pública espera um post por slug.
    slug = f"{model.slugify(draft.get('slugBase') or '')}-{post_id[:8]}"

    post = {
        "slug": slug,
        "status": "draft",
        "tags": model.clean_tags(draft.get("tags") or []),
        "i18n": draft.get("i18n") or {},
        "image": draft.get("image"),
        "imageAlt": draft.get("imageAlt", ""),
        "imagePrompt": draft.get("imagePrompt", ""),
        # vídeo achado no YouTube (ver blog/videos.py) e o estado do recorte feito no Mac
        "video": draft.get("video"),
        "clip": draft.get("clip"),
        # reserva: se o vídeo não servir para o recorte, o Mac passa para o próximo
        "videoCandidates": draft.get("videoCandidates") or [],
        "topic": draft.get("topic", ""),
        "sources": draft.get("sources") or [],
        "references": draft.get("references") or [],
        "generation": draft.get("generation"),
        "createdAt": now,
        "updatedAt": now,
        "scheduledFor": None,
        "publishedAt": None,
        # O padrão é compartilhar — o autor desmarca o que não quiser no painel.
        "linkedinEnabled": draft.get("linkedinEnabled", True),
        "linkedinPostedAt": None,
        "linkedinUrn": "",
    }
    _db().collection(POSTS).document(post_id).set(post)
    return {"id": post_id, **post}


def get_post(post_id: str) -> dict[str, Any] | None:
    return _doc_to_post(_db().collection(POSTS).document(post_id).get())


def update_post(post_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Atualiza campos editáveis. Status e datas mudam pelas funções próprias."""
    editable = {k: v for k, v in (patch or {}).items()
                if k in ("i18n", "tags", "imageAlt", "imagePrompt", "image", "video", "clip", "videoCandidates", "topic",
                         "references", "linkedinEnabled")}
    if "tags" in editable:
        editable["tags"] = model.clean_tags(editable["tags"])
    editable["updatedAt"] = _now()
    _db().collection(POSTS).document(post_id).update(editable)
    return get_post(post_id)


def list_posts() -> list[dict[str, Any]]:
    """Tudo, para o painel — inclusive rascunho e agendado."""
    rows = [_doc_to_post(s) for s in _db().collection(POSTS).stream()]
    return sorted((r for r in rows if r), key=lambda p: p.get("createdAt") or _now(), reverse=True)


def list_pending_clips() -> list[dict[str, Any]]:
    """Posts à espera do recorte. Consulta filtrada: sem pendente, não lê documento nenhum."""
    rows = _db().collection(POSTS).where(filter=FieldFilter("clip.status", "==", "pending")).stream()
    posts = [p for p in (_doc_to_post(s) for s in rows) if p]
    return sorted(posts, key=lambda p: p.get("createdAt") or _now(), reverse=True)


def watch_pending_clips(on_change):
    """Escuta a fila de recortes. `on_change(ids)` recebe os ids pendentes a cada mudança. Devolve o assinante (`.unsubscribe()`)."""
    query = _db().collection(POSTS).where(filter=FieldFilter("clip.status", "==", "pending"))
    return query.on_snapshot(lambda docs, changes, read_time: on_change({d.id for d in docs}))


def _public_view(post: dict[str, Any]) -> dict[str, Any]:
    limpo = {k: v for k, v in post.items() if k not in INTERNAL_FIELDS}
    imagem = limpo.get("image")
    if isinstance(imagem, dict):
        limpo["image"] = {k: imagem[k] for k in COVER_PUBLIC_FIELDS if k in imagem}
    clip = limpo.pop("clip", None)
    if isinstance(clip, dict) and clip.get("status") == "ready" and clip.get("hash"):
        limpo["clip"] = {k: clip[k] for k in CLIP_PUBLIC_FIELDS if k in clip}
    return limpo


def list_public_posts() -> list[dict[str, Any]]:
    rows = _db().collection(POSTS).where(filter=FieldFilter("status", "==", "published")).stream()
    posts = [p for p in (_doc_to_post(s) for s in rows) if p]
    posts.sort(key=lambda p: p.get("publishedAt") or p.get("createdAt"), reverse=True)
    return [_public_view(p) for p in posts]


def get_public_post(slug: str) -> dict[str, Any] | None:
    for post in list_public_posts():
        if post.get("slug") == slug:
            return post
    return None


def publish_post(post_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    post = get_post(post_id)
    if not post:
        return None
    model.assert_publishable(post)
    now = now or _now()
    _db().collection(POSTS).document(post_id).update(
        {"status": "published", "publishedAt": now, "scheduledFor": None, "updatedAt": now}
    )
    return get_post(post_id)


def unpublish_post(post_id: str) -> dict[str, Any] | None:
    _db().collection(POSTS).document(post_id).update(
        {"status": "draft", "publishedAt": None, "scheduledFor": None, "updatedAt": _now()}
    )
    return get_post(post_id)


def schedule_post(post_id: str, when: datetime) -> dict[str, Any] | None:
    post = get_post(post_id)
    if not post:
        return None
    model.assert_publishable(post)
    _db().collection(POSTS).document(post_id).update(
        {"status": "scheduled", "scheduledFor": when, "updatedAt": _now()}
    )
    return get_post(post_id)


def delete_post(post_id: str) -> None:
    _db().collection(POSTS).document(post_id).delete()


def due_posts(now: datetime | None = None) -> list[dict[str, Any]]:
    """Agendados cuja hora já chegou — a mesma consulta que `publish_due` usa antes de
    publicar, exposta para quem precisa SABER se há algo vencido sem publicar ainda
    (o `tick` espera um pouco antes de agir, mas só quando há o que fazer)."""
    now = now or _now()
    scheduled = _db().collection(POSTS).where(filter=FieldFilter("status", "==", "scheduled")).stream()
    posts = [p for p in (_doc_to_post(s) for s in scheduled) if p]
    return model.due_for_publishing(posts, now)


def publish_due(now: datetime | None = None) -> list[dict[str, Any]]:
    """Publica o que venceu. Chamado pelo agendador, de hora em hora."""
    now = now or _now()
    published = []
    for post in due_posts(now):
        try:
            published.append(publish_post(post["id"], now=now))
        except ValueError:
            # post agendado que perdeu um idioma no meio do caminho: volta a rascunho
            # em vez de travar a fila inteira toda hora.
            unpublish_post(post["id"])
    return [p for p in published if p]


def recent_topics(limit: int = 30) -> list[str]:
    """Assuntos dos últimos posts, do mais recente para o mais antigo (rodízio de termos)."""
    return [p.get("topic", "") for p in list_posts()[:limit] if p.get("topic")]


def recent_titles(limit: int = 20) -> list[str]:
    """Títulos dos últimos posts — vão no prompt para a IA não repetir assunto."""
    titulos = []
    for post in list_posts()[:limit]:
        titulo = ((post.get("i18n") or {}).get("pt") or {}).get("title", "")
        if titulo:
            titulos.append(titulo)
    return titulos


def recent_cover_prompts(limit: int = 8) -> list[str]:
    """Prompts das últimas capas — vão no prompt para a IA não repetir a imagem."""
    return [p for p in ((post.get("imagePrompt") or "").strip() for post in list_posts()[:limit]) if p]


def mark_shared(post_id: str, urn: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Registra que o post foi ao LinkedIn. É o que tira ele da fila."""
    now = now or _now()
    _db().collection(POSTS).document(post_id).update(
        {"linkedinPostedAt": now, "linkedinUrn": urn, "updatedAt": now}
    )
    return get_post(post_id)


def last_shared_at() -> datetime | None:
    """Quando o último post foi para o LinkedIn."""
    latest = None
    for post in list_posts():
        when = post.get("linkedinPostedAt")
        if when and (latest is None or when > latest):
            latest = when
    return latest


def last_generated_at() -> datetime | None:
    """Quando o robô gerou o último post. Posts criados na mão não contam."""
    latest = None
    for post in list_posts():
        generation = post.get("generation") or {}
        when = generation.get("generatedAt")
        if when and (latest is None or when > latest):
            latest = when
    return latest


# ── sinal de vida da rotina de recorte (Mac do autor) ───────────────────────

CLIP_WORKER_DOC = "clip_worker"


def clip_worker_heartbeat() -> dict[str, Any]:
    snap = _db().collection(CONFIG).document(CLIP_WORKER_DOC).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def touch_clip_worker(now: datetime | None = None) -> None:
    """Toda rodada do Mac grava isto — é como o servidor sabe que a rotina está viva."""
    _db().collection(CONFIG).document(CLIP_WORKER_DOC).set({"lastRunAt": now or _now()}, merge=True)


def mark_clip_worker_alert(now: datetime | None = None) -> None:
    _db().collection(CONFIG).document(CLIP_WORKER_DOC).set({"stallAlertAt": now or _now()}, merge=True)

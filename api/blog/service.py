"""Orquestração do blog: tema → texto → capa → gravação com o destino certo.

É a única camada que sabe a ordem das coisas. Tudo que ela usa (`model`,
`store`, `gemini`, `images`) é testável sozinho; aqui o que se testa é a
COREOGRAFIA: o que acontece quando a capa falha, quando a pauta acaba, quando
o agendador bate duas vezes no mesmo dia.

Regra de ouro do `tick`: publicar o que venceu NUNCA pode ser impedido por uma
falha ao gerar o post novo. São duas responsabilidades independentes e a
primeira é a que tem hora marcada.
"""
from __future__ import annotations

import random
import re
import time
from datetime import datetime, timezone
from typing import Any

from . import gemini, images, linkedin, media, model, notify, photos, profile, research, store, videos


class NoTopicError(RuntimeError):
    """Não há termo vigiado cadastrado — sem assunto, não há post."""


class NoResearchError(RuntimeError):
    """O tema do autor não trouxe material da internet — melhor não escrever que escrever do nada."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _pick_subject(cfg: dict[str, Any]) -> str:
    """Termo da vez, em rodízio entre os termos vigiados."""
    term = model.pick_rotating(cfg.get("news_terms") or [], store.recent_topics())
    if not term:
        raise NoTopicError("nenhum termo vigiado cadastrado — configure os assuntos no painel")
    return term


def _pick_reflection_theme(cfg: dict[str, Any]) -> str:
    """Tema da vez, em rodízio entre os temas de reflexão (ver `model.DEFAULT_CONFIG`)."""
    theme = model.pick_rotating(cfg.get("reflection_topics") or [], store.recent_topics())
    if not theme:
        raise NoTopicError("nenhum tema de reflexão cadastrado — configure os temas no painel")
    return theme


def generate(topic: str | None, now: datetime | None = None, context: str = "",
             use_research: bool | None = None, from_topic: bool = False,
             reflection: bool = False, with_image: bool = True, with_video: bool = True,
             force_publish: bool = False, third_party_media: bool = True,
             require_news: bool = False) -> dict[str, Any]:
    """Escreve um post inteiro e grava conforme a configuração (agendado ou publicado).

    `use_research` sobrepõe a configuração para esta geração — é o que permite ao
    painel oferecer "escrever com pesquisa" como escolha por post.

    `from_topic` é o modo "escreva sobre ESTE tema": o autor escolheu o assunto, a busca
    é geral (não só notícia da semana) e, sem material, o post NÃO sai — cair no
    currículo daria um texto que não é sobre o que ele pediu.

    `reflection` é o modo "top voice" (ver `gemini.RULES_REFLECTION`): curto, sem
    notícia, sempre ancorado na carreira — nunca pesquisa a internet.

    `with_image` desligado pula a capa de IA — post só texto, como o Ricardo Amorim
    também posta (nem todo post de top voice tem imagem).

    `with_video` desligado nunca busca vídeo no YouTube; `force_publish` publica na hora
    em vez de agendar.

    `third_party_media` desligado é o post que o robô pode publicar sozinho: não busca vídeo
    nem foto de terceiro, a capa é a da casa — nada nele espera a autorização que só o autor
    dá. `require_news` recusa escrever sem material de pesquisa (`NoResearchError`) em vez de
    cair no currículo. Os dois, com `force_publish`, são a reserva de `ensure_linkedin_share`.
    """
    now = now or _now()
    cfg = store.get_config()
    gemini.TEXT_PROVIDER = cfg.get("text_provider") or ""
    source = "manual"

    if reflection:
        theme = (topic or "").strip() or _pick_reflection_theme(cfg)
        return _save_generated(theme, profile.career_context(), research.Research(), "reflection",
                               now, cfg, reflection=True, with_image=with_image, with_video=with_video,
                               force_publish=force_publish)

    if from_topic:
        topic = (topic or "").strip()
        if not topic:
            raise NoTopicError("escreva o tema do post")
        found = research.search_topic(research.topic_queries(topic))
        if not found.context.strip():
            motivo = ("a chave SERPER_API_KEY não está configurada no servidor" if not research.SERPER_KEY
                      else f"a busca não trouxe material sobre «{topic}»")
            raise NoResearchError(f"Nada escrito: {motivo}. Reformule o tema ou use outro modo.")
        return _save_generated(topic, found.context, found, "tema", now, cfg, author_topic=True,
                               with_image=with_image, with_video=with_video, force_publish=force_publish)

    if not (topic or "").strip():
        topic = _pick_subject(cfg)
        source = "news"

    wants_research = cfg.get("research_enabled", True) if use_research is None else use_research
    found = research.Research()
    if wants_research and not context.strip():
        if research.is_url(topic):
            # o autor colou o link da matéria: ela é a fonte, e só ela
            found = research.from_url(topic)
            topic = (found.references[0]["title"] if found.references else topic) or topic
            source = "link"
        else:
            found = research.search_web(research.news_queries(topic))
        context = found.context

    if not context.strip():
        if require_news:
            raise NoResearchError(f"a pesquisa não trouxe notícia sobre «{topic}»")
        # Sem notícia, o lastro é a CARREIRA: melhor um post ancorado em 22 anos de
        # experiência real do que um texto genérico escrito de memória.
        context = profile.career_context()
        source = f"{source}+curriculo"

    return _save_generated(topic, context, found, source, now, cfg, with_image=with_image,
                           with_video=with_video, force_publish=force_publish,
                           third_party_media=third_party_media)


def _check_claims(draft: dict[str, Any], material: str) -> tuple[dict[str, Any], list[str], list[str] | None]:
    """Confere o texto contra o material; o que não tem fonte vira corte, opinião ou pergunta.

    Devolve (rascunho, achados, sobras). `sobras` None = a conferência não rodou (fora do ar):
    o post sai mesmo assim — conferir é proteção, nunca motivo para não publicar.
    """
    corpo = lambda d: (d.get("i18n") or {}).get("pt") or {}  # noqa: E731
    try:
        achados = gemini.unsupported_claims(corpo(draft), material)
    except Exception:
        return draft, [], None
    if not achados:
        return draft, [], []
    lista = "; ".join(f"«{a['trecho']}» ({a['porque']})" for a in achados)
    try:
        revisado = gemini.revise_post(draft, (
            "Estes trechos afirmam fatos que o material da pesquisa não sustenta: " + lista + ". "
            "Para cada um: corte, ou transforme em avaliação direta do autor (afirmada com segurança, "
            "sem marcador de opinião) ou em pergunta ao leitor — nunca troque por outro fato, número ou nome, e não acrescente "
            "informação nenhuma, nem sobre o que alguém disse ou deixou de dizer. Ajuste a frase "
            "vizinha só se precisar para o texto continuar fluindo. Não mude mais nada, nos dois idiomas."))
        draft = {**draft, "i18n": revisado["i18n"], "tags": revisado.get("tags") or draft.get("tags")}
    except Exception:
        return draft, [a["trecho"] for a in achados], [a["trecho"] for a in achados]
    try:
        sobras = [a["trecho"] for a in gemini.unsupported_claims(corpo(draft), material)]
    except Exception:
        sobras = None
    return draft, [a["trecho"] for a in achados], sobras


def _scrub_vocab(draft: dict[str, Any], phrases: list[str],
                 memories: tuple[str, ...] = ()) -> tuple[dict[str, Any], list[str]]:
    """Tira, numa reescrita dirigida, o que entrega texto de IA ou inventa a vida do autor.

    `phrases` é vocabulário (lista do painel); `memories` são memórias em primeira pessoa,
    passadas só quando o material NÃO é o currículo — aí toda memória é invenção. As listas
    ficam fora do prompt de geração (palavra citada como proibida é ecoada); aqui só são
    citadas para quem tem a tarefa de tirá-las. Devolve o rascunho e o que SOBROU — a
    reescrita falhar ou deixar resto nunca derruba o post, só fica registrado.
    """
    def achar(rascunho: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
        i18n = rascunho.get("i18n") or {}
        corpo = i18n.get("pt") or {}
        nomes = list(dict.fromkeys(model.author_named(corpo) + model.author_named(i18n.get("en") or {})))
        muletas = model.hedges_found(corpo, i18n.get("en") or {})
        return model.banned_found(corpo, phrases), model.banned_found(corpo, memories), nomes, muletas

    palavras, lembrancas, nomes, muletas = achar(draft)
    if not palavras and not lembrancas and not nomes and not muletas:
        return draft, []
    pedidos = ["Não mude mais nada do texto além do que se pede abaixo, nos dois idiomas."]
    if palavras:
        pedidos.append("Troque estas palavras e expressões, que não são do vocabulário do autor, por "
                       "palavras simples de conversa (cada item vale para qualquer palavra que comece "
                       "assim): " + "; ".join(f"«{a}…»" for a in palavras) + ".")
    if lembrancas:
        pedidos.append("O material não fala da vida do autor: tire as frases em que ele conta algo que "
                       "teria visto, vivido ou feito — transforme em opinião direta, afirmada sem marcador "
                       "de opinião, ou corte. Começam assim: " + "; ".join(f"«{a}…»" for a in lembrancas) + ".")
    if nomes:
        pedidos.append("O blog é do autor e é escrito por ele, em primeira pessoa: onde o texto fala dele "
                       "pelo nome ou em terceira pessoa, reescreva em primeira pessoa (eu, minha, acho), "
                       "sem citar o nome. Nomes que aparecem: " + "; ".join(f"«{a}»" for a in nomes) + ".")
    if muletas:
        pedidos.append("O autor fala com segurança, e marcador de opinião tira isso do texto. Reescreva estas "
                       "passagens como AFIRMAÇÃO DIRETA: mantenha o juízo e tire só o aviso de que é opinião "
                       "(o texto afirma, não palpita). Se o que a frase diz não se sustenta como afirmação, "
                       "vire pergunta ao leitor ou corte — nunca troque por outro marcador de dúvida. "
                       "Nos dois idiomas. Aparecem assim: " + "; ".join(f"«{a}…»" for a in muletas) + ".")
    try:
        revisado = gemini.revise_post(draft, " ".join(pedidos))
    except Exception:
        return draft, palavras + lembrancas + nomes + muletas
    draft = {**draft, "i18n": revisado["i18n"], "tags": revisado.get("tags") or draft.get("tags")}
    palavras, lembrancas, nomes, muletas = achar(draft)
    return draft, palavras + lembrancas + nomes + muletas


def _save_generated(topic: str, context: str, found: research.Research, source: str,
                    now: datetime, cfg: dict[str, Any], author_topic: bool = False,
                    reflection: bool = False, with_image: bool = True, with_video: bool = True,
                    force_publish: bool = False, third_party_media: bool = True) -> dict[str, Any]:
    """Texto → capa → gravação, igual para os três caminhos de geração."""
    if reflection:
        draft = gemini.generate_reflection(topic, context, avoid_titles=store.recent_titles(),
                                           avoid_covers=store.recent_cover_prompts())
    else:
        draft = gemini.generate_post(topic, context=context, avoid_titles=store.recent_titles(),
                                     avoid_covers=store.recent_cover_prompts(), author_topic=author_topic)
    # Fato sem fonte primeiro: a reescrita de vocabulário vem depois e é estreita.
    draft, sem_fonte, sem_fonte_sobrou = _check_claims(draft, context)
    # Memória só é verdade quando o material é a carreira (reflexão, ou notícia que caiu no
    # currículo por falta de pesquisa); com notícia como material, é sempre invenção.
    sem_curriculo = not reflection and "curriculo" not in source
    draft, sobrou = _scrub_vocab(draft, cfg.get("banned_phrases") or [],
                                 model.MEMORY_CLAIMS if sem_curriculo else ())
    draft["topic"] = topic
    draft["generation"] = {
        "model": draft.get("model", ""), "provider": draft.get("provider", ""),
        "generatedAt": now, "topic": topic, "source": source,
        "researched": bool(found.context), "pagesRead": found.pages_read, "bannedLeft": sobrou,
        "unsupportedFound": sem_fonte, "unsupportedLeft": sem_fonte_sobrou,
    }
    # Referências completas para a citação ABNT no fim do post. A data de acesso é
    # gravada aqui — é quando a página foi de fato lida, e a norma pede essa data.
    draft["references"] = [{**ref, "accessedAt": now.isoformat()} for ref in found.references[:8]]
    draft["sources"] = found.sources[:8]
    # Reflexão não tem fonte: a imagem de IA é a primeira opção. Notícia sem vídeo tenta a foto
    # real antes (escada abaixo); com vídeo, leva a capa da casa (ver o ramo `if achados`).
    draft["image"] = (images.build_cover(draft.get("imagePrompt", ""), draft.get("imageAlt", ""))
                      if with_image and reflection else None)

    # Recorte de vídeo sempre que possível (decisão do PO, 2026-10-16). O servidor só ACHA o
    # vídeo; quem corta é o Mac do autor (`clip_worker.py`), porque o YouTube bloqueia download
    # de IP de datacenter. Notícia busca pelo título em inglês (o vídeo oficial costuma estar
    # em inglês) e só na última semana; reflexão busca pelo tema, com âncora de domínio.
    # Vários achados: o primeiro vira o vídeo, os outros ficam de reserva para o Mac.
    if not with_video or not third_party_media:
        achados = []
    elif reflection:
        achados = videos.search_candidates(topic, recent=False, anchor=True)
    else:
        titulo_en = ((draft.get("i18n") or {}).get("en") or {}).get("title") or topic
        achados = videos.search_candidates(titulo_en, recent=True, anchor=False, prefer=topic)
    if achados:
        como_dict = [{"title": a.title, "url": a.url, "thumbnail": a.thumbnail, "channel": a.channel} for a in achados]
        draft["video"], draft["videoCandidates"] = como_dict[0], como_dict[1:]
        draft["clip"] = {"status": "pending"}
        # Post com vídeo também nasce com a capa da casa (pedido do PO, 2026-11-16). Antes ele ficava
        # sem capa e, com o recorte pronto, recebia um quadro do YouTube — miniatura de outro canal,
        # que a home nova esconde. Foto de terceiro não entra aqui: o vídeo já é o material de fora.
        if with_image and not draft.get("image"):
            draft["image"] = images.build_cover(draft.get("imagePrompt", ""), draft.get("imageAlt", ""))
    elif with_image and not reflection:
        # Sem vídeo: foto real do assunto; só se não houver, a IA desenha (decisão do PO, 2026-10-17).
        # Sem mídia de terceiro, a capa da casa direto: foto real deixaria o post em rascunho.
        draft["image"] = (_news_cover(draft, found) if third_party_media
                          else images.build_cover(draft.get("imagePrompt", ""), draft.get("imageAlt", "")))

    post = store.create_post(draft, now=now)

    # Com recorte de vídeo ou foto de terceiro, fica RASCUNHO, sem agendar: o PO pede
    # autorização ao dono antes de publicar — nada de terceiro vai ao ar sozinho.
    if draft.get("clip") or (draft.get("image") or {}).get("provider") == "web":
        return post

    if force_publish or cfg.get("auto_publish"):
        return store.publish_post(post["id"], now=now) or post
    return store.schedule_post(post["id"], model.scheduled_for(now, cfg)) or post


def _news_cover(draft: dict[str, Any], found: research.Research) -> dict[str, Any] | None:
    """Foto real do assunto e, se não houver, a imagem de IA (que tem o prompt escrito com o texto)."""
    pt = (draft.get("i18n") or {}).get("pt") or {}
    en = (draft.get("i18n") or {}).get("en") or {}
    paginas = list(dict.fromkeys([r["url"] for r in found.references] + list(found.sources)))
    return _real_photo_or_ai(pt.get("title", ""), pt.get("excerpt", ""), en.get("title", ""), paginas,
                             draft.get("imagePrompt", ""), draft.get("imageAlt", ""))


def _real_photo_or_ai(title: str, excerpt: str, title_en: str, pages: list[str],
                      image_prompt: str, image_alt: str) -> dict[str, Any] | None:
    queries = [q for q in dict.fromkeys([title_en, title]) if q]
    foto = photos.find(f"{title}. {excerpt}".strip(". "), queries, pages, alt=title)
    return foto or images.build_cover(image_prompt, image_alt)


def ensure_cover(post_id: str) -> dict[str, Any] | None:
    """Dá capa a um post que ficou sem: quando o recorte de vídeo desistiu, foto real e depois IA."""
    post = store.get_post(post_id)
    if not post or post.get("image"):
        return post
    pt = (post.get("i18n") or {}).get("pt") or {}
    en = (post.get("i18n") or {}).get("en") or {}
    paginas = list(dict.fromkeys([r.get("url", "") for r in post.get("references") or []] + list(post.get("sources") or [])))
    capa = _real_photo_or_ai(pt.get("title", ""), pt.get("excerpt", ""), en.get("title", ""), paginas,
                             post.get("imagePrompt", ""), post.get("imageAlt", ""))
    return store.update_post(post_id, {"image": capa}) if capa else post


def revise(post_id: str, instruction: str) -> dict[str, Any] | None:
    """Reescreve o conteúdo de um post por instrução. Slug e status ficam como estão."""
    post = store.get_post(post_id)
    if not post:
        return None
    cfg = store.get_config()
    gemini.TEXT_PROVIDER = cfg.get("text_provider") or ""
    revised = gemini.revise_post(post, instruction)
    revised, _ = _scrub_vocab(revised, cfg.get("banned_phrases") or [])
    return store.update_post(post_id, {"i18n": revised["i18n"], "tags": revised["tags"]})


class NoVideoFoundError(RuntimeError):
    """A busca não trouxe nenhum vídeo diferente dos que já passaram por este post."""


def _clean_video_url(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", url or "")
    return f"https://www.youtube.com/watch?v={m[1]}" if m else (url or "")


def redo_clip(post_id: str, instruction: str = "") -> dict[str, Any] | None:
    """O autor quer OUTRO vídeo (ex.: "em português ou inglês"). A busca é do servidor; o recorte volta
    para a fila do Mac com o pedido. Sem candidato novo, o post fica exatamente como está."""
    post = store.get_post(post_id)
    if not post:
        raise PostNotFoundError(post_id)
    instruction = (instruction or "").strip()
    atual = post.get("video") or {}
    clip = post.get("clip") or {}
    vistos = {_clean_video_url(t["url"]) for t in clip.get("tried") or []}
    if atual.get("url"):
        vistos.add(_clean_video_url(atual["url"]))

    i18n = post.get("i18n") or {}
    termos = [(i18n.get("en") or {}).get("title"), (i18n.get("pt") or {}).get("title"), post.get("topic")]
    achados: list[dict[str, Any]] = []
    for lang in videos.languages_in(instruction) or [""]:
        for termo in filter(None, termos):
            for v in videos.search_candidates(termo, anchor=False, prefer=post.get("topic") or "", lang=lang):
                url = _clean_video_url(v.url)
                if url in vistos or any(url == _clean_video_url(a["url"]) for a in achados):
                    continue
                achados.append({"url": v.url, "title": v.title, "channel": v.channel, "thumbnail": v.thumbnail})
            if len(achados) >= 5:
                break
    if not achados:
        raise NoVideoFoundError("não achei outro vídeo diferente dos que já passaram por este post")

    novo: dict[str, Any] = {"status": "pending", "request": instruction}
    if atual.get("url"):
        novo["tried"] = [{"url": _clean_video_url(atual["url"]), "title": atual.get("title", ""),
                          "channel": atual.get("channel", ""), "reason": "trocado a pedido do autor",
                          "kind": "pedido"}]
    if clip.get("status") == "ready" and clip.get("hash"):
        novo["previous"] = {"clip": {k: v for k, v in clip.items() if k not in ("tried", "request", "previous")},
                            "video": atual}
    elif isinstance(clip.get("previous"), dict):
        novo["previous"] = clip["previous"]
    return store.update_post(post_id, {"video": achados[0], "videoCandidates": achados[1:], "clip": novo})


def regenerate_cover(post_id: str, prompt: str | None = None) -> dict[str, Any] | None:
    """Nova capa para um post — mesmo prompt ou um novo escrito pelo autor."""
    post = store.get_post(post_id)
    if not post:
        return None
    usado = (prompt or post.get("imagePrompt") or "").strip()
    cover = images.build_cover(usado, post.get("imageAlt", ""))
    return store.update_post(post_id, {"image": cover, "imagePrompt": usado})


class CoverEditError(RuntimeError):
    """A edição da capa não produziu imagem — a capa atual fica como está."""


def edit_cover(post_id: str, instruction: str) -> dict[str, Any] | None:
    """Edita a CAPA por instrução em português (pedido do PO, 2026-12-12).

    Vai em duas etapas: o pedido do autor vira prompt de cena em inglês (o modelo de imagem
    segue inglês muito melhor) e a imagem atual entra como referência, então a composição que
    ele aprovou continua de pé — é edição, não um sorteio novo. Sem capa ainda, cai na geração
    normal. Falhou a imagem: a capa antiga fica e a rota diz o motivo.
    """
    post = store.get_post(post_id)
    if not post:
        return None
    pedido = (instruction or "").strip()
    if not pedido:
        raise CoverEditError("escreva o que você quer mudar na capa")
    pt = (post.get("i18n") or {}).get("pt") or {}
    novo_prompt = gemini.cover_instruction(pt.get("title", ""), post.get("imagePrompt", ""), pedido)
    if not novo_prompt:
        raise CoverEditError("não deu para montar o pedido da capa — tente de novo")
    atual = post.get("image") or {}
    reference = media.read_image(atual["hash"]) if atual.get("hash") else None
    cover = (images.edit_image(novo_prompt, reference, alt=post.get("imageAlt", "")) if reference
             else images.build_cover(novo_prompt, post.get("imageAlt", "")))
    if not cover:
        raise CoverEditError("a IA não devolveu imagem — a capa atual foi mantida")
    return store.update_post(post_id, {"image": cover, "imagePrompt": novo_prompt})


class NotConnectedError(RuntimeError):
    """Sem token do LinkedIn — o autor precisa conectar a conta no painel."""


class PostNotFoundError(RuntimeError):
    """Não existe post com esse id."""


def _send_to_linkedin(auth: dict[str, Any], post: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    texto = linkedin.share_text(post, f"{linkedin.SITE}/blog/{post['slug']}")
    if linkedin.has_native_clip(post):
        # Recorte pronto vai como vídeo NATIVO, sem capa. Sumiu do bucket → não publica nada:
        # sair sem o vídeo prometido é irreversível, e o próximo tick tenta de novo.
        clip = post["clip"]
        video = media.read_video(clip["hash"])
        if not video:
            raise linkedin.LinkedInError("o recorte do post não está no bucket")
        urn = linkedin.publish(auth, texto, video=video, video_title=clip.get("title") or "")
        return store.mark_shared(post["id"], urn, now=now)
    # Imagem nativa + link que o LinkedIn desenha sozinho nunca foram validados juntos
    # (um post só tem um cartão de prévia); com vídeo, o cartão é o do YouTube.
    cover = {} if post.get("video") else (post.get("image") or {})
    image = media.read_image(cover["hash"]) if cover.get("hash") else None
    urn = linkedin.publish(auth, texto, image, alt=cover.get("alt") or post.get("imageAlt") or "")
    return store.mark_shared(post["id"], urn, now=now)


def share_next(now: datetime | None = None) -> dict[str, Any] | None:
    """Manda para o LinkedIn o post mais antigo que ainda não foi.

    Devolve o post compartilhado, ou None quando a fila está vazia. Só marca como
    compartilhado DEPOIS que o LinkedIn confirma — falhar e marcar perderia o post
    para sempre.
    """
    now = now or _now()
    auth = linkedin.get_auth()
    if not auth:
        raise NotConnectedError("conecte a conta do LinkedIn no painel")

    fila = model.linkedin_queue(store.list_posts())
    if not fila:
        return None
    return _send_to_linkedin(auth, fila[0], now)


def ensure_linkedin_share(now: datetime | None = None) -> dict[str, Any] | None:
    """Garante que o dia de compartilhar nunca fica em branco (pedido do PO, 2026-11-06).

    Três camadas, cada uma só entra quando a anterior está vazia: a fila de publicados
    (`linkedin_queue`); um rascunho que o robô pode publicar sozinho (`draft_ready_to_publish` —
    nunca um que aguarda autorização de terceiro); e, se não houver nem isso, um post novo
    escrito na hora (`_reserve_post`). É o `tick` que chama isto; o botão "compartilhar
    o próximo da fila" do painel continua em `share_next`, só a fila, por decisão do autor.
    """
    now = now or _now()
    auth = linkedin.get_auth()
    if not auth:
        raise NotConnectedError("conecte a conta do LinkedIn no painel")

    posts = store.list_posts()
    fila = model.linkedin_queue(posts)
    if fila:
        return _send_to_linkedin(auth, fila[0], now)

    rascunho = model.draft_ready_to_publish(posts)
    if rascunho:
        try:
            publicado = store.publish_post(rascunho["id"], now=now)
        except ValueError:
            publicado = None
        if publicado:
            return _send_to_linkedin(auth, publicado, now)

    return _send_to_linkedin(auth, _reserve_post(now), now)


def _reserve_post(now: datetime) -> dict[str, Any]:
    """O post que o robô escreve e publica sozinho quando não há nada aprovado para compartilhar.

    É uma NOTÍCIA (decisão do PO, 2026-11-17), sem vídeo nem foto de terceiro, para não cair na
    mesma espera de autorização que a reserva existe para evitar. Até essa data era sempre uma
    reflexão do currículo — e como toda notícia vinha ficando em rascunho (vídeo ou foto de
    terceiro), a fila vivia vazia e o LinkedIn só recebia currículo. A reflexão continua sendo o
    último recurso: sem material de notícia, ou com a notícia falhando, o dia não fica em branco.
    """
    try:
        return generate(None, now=now, third_party_media=False, require_news=True, force_publish=True)
    except Exception:
        return generate(None, now=now, reflection=True, with_video=False, force_publish=True)


def _has_something_to_share() -> bool:
    """Há post publicado na fila do LinkedIn, ou rascunho que o robô pode publicar sozinho?"""
    posts = store.list_posts()
    return bool(model.linkedin_queue(posts) or model.draft_ready_to_publish(posts))


def share_post(post_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Manda ESTE post ao LinkedIn, por decisão do autor.

    Ignora a fila, o interruptor `linkedinEnabled`, o status e o `linkedinPostedAt`:
    o clique é a decisão, inclusive repetir um post ou mandar um rascunho.
    """
    now = now or _now()
    auth = linkedin.get_auth()
    if not auth:
        raise NotConnectedError("conecte a conta do LinkedIn no painel")

    post = store.get_post(post_id)
    if not post:
        raise PostNotFoundError("post não encontrado")
    return _send_to_linkedin(auth, post, now)


def check_expiry(now: datetime | None = None) -> int | None:
    """Régua de avisos: manda e-mail quando a autorização do LinkedIn cruza uma marca.

    Devolve a marca avisada, ou None. Quem lembra o que já foi dito é o próprio
    documento do token, então reconectar recomeça a régua do zero.
    """
    auth = linkedin.get_auth()
    if not auth:
        return None
    # O prazo é medido com o `now` da batida, não com o relógio: é o mesmo instante
    # que decide publicação e compartilhamento, e é o que os testes conseguem fixar.
    dias = linkedin.days_left(auth, now)
    marca = model.expiry_step(dias, linkedin.notices())
    if marca is None:
        return None
    assunto, corpo = notify.expiry_message(marca, dias)
    notify.send(assunto, corpo)
    linkedin.mark_notices(model.expiry_marks(dias), now=now)
    return marca


def check_clip_worker(now: datetime | None = None) -> bool:
    """Recorte esperando e a rotina do Mac calada: manda UM e-mail por parada.

    O recorte depende do Mac ligado; sem isto, o post ficaria em rascunho esperando para
    sempre sem ninguém saber. Quem lembra se já avisou é o documento de sinal de vida.
    """
    now = now or _now()
    pendentes = [p for p in store.list_posts() if (p.get("clip") or {}).get("status") == "pending"]
    vida = store.clip_worker_heartbeat()
    if not model.clip_worker_stalled([p["createdAt"] for p in pendentes if p.get("createdAt")],
                                     vida.get("lastRunAt"), vida.get("stallAlertAt"), now):
        return False
    titulos = "\n".join(f"- {((p.get('i18n') or {}).get('pt') or {}).get('title') or p['id']}" for p in pendentes)
    ultima = vida.get("lastRunAt")
    notify.send(
        "Recorte de vídeo parado: a rotina do Mac não está rodando",
        f"{len(pendentes)} post(s) esperando o recorte de vídeo:\n{titulos}\n\n"
        f"A rotina do Mac rodou pela última vez em {ultima.isoformat() if ultima else 'nunca'}.\n"
        "Confira se o Mac está ligado e acordado; para rodar à mão: ./scripts/clip-worker.sh\n"
        "Log: ~/Library/Logs/rodrigo-matheus-recorte.log")
    store.mark_clip_worker_alert(now)
    return True


def _delay_a_few_minutes() -> None:
    """Espera de verdade, de 1 a 15 min, antes de publicar, compartilhar ou gerar.

    O Cloud Scheduler bate de hora em hora: comparar horários não basta para nunca
    agir no minuto exato (ver CLAUDE.md), então o `tick` precisa literalmente esperar
    dentro da própria chamada HTTP — por isso o timeout do Cloud Run é maior que o
    atraso máximo. Uma espera só por batida: as três ações elegíveis no mesmo tick
    não ficam uma esperando a outra.
    """
    time.sleep(random.uniform(model.JITTER_MIN_MINUTES, model.JITTER_MAX_MINUTES) * 60)


def tick(now: datetime | None = None) -> dict[str, Any]:
    """Batida do agendador: publica o que venceu e, se for a hora, gera o próximo."""
    now = now or _now()
    result: dict[str, Any] = {"published": 0, "generated": 0, "shared": 0, "notified": None, "error": ""}

    cfg = store.get_config()
    ha_para_publicar = bool(store.due_posts(now))
    deve_compartilhar = model.should_share(now, cfg, store.last_shared_at())
    deve_gerar = model.should_generate(now, cfg, store.last_generated_at())

    if ha_para_publicar or deve_compartilhar or deve_gerar:
        _delay_a_few_minutes()

    # Primeiro o que tem hora marcada — não pode depender do Gemini estar de pé.
    try:
        result["published"] = len(store.publish_due(now=now))
    except Exception as exc:
        result["error"] = f"publicação: {exc}"

    def gerar() -> None:
        try:
            generate(None, now=now)
            result["generated"] = 1
        except (NoTopicError, gemini.GeminiError, Exception) as exc:
            result["error"] = (result["error"] + " | " if result["error"] else "") + f"geração: {exc}"

    # LinkedIn antes da geração, pela mesma razão que publicar vem antes: tem hora
    # marcada e não pode depender do Gemini estar de pé.
    if deve_compartilhar:
        try:
            # A exceção é o dia sem nada pronto para compartilhar: aí o LinkedIn depende de um post
            # novo de qualquer jeito, então a NOTÍCIA DO DIA é escrita antes. Saiu publicável → é ela
            # que vai. Ficou em rascunho (vídeo ou foto de terceiro) → entra a reserva, com outra
            # notícia. Antes a reserva rodava na frente, contava como a geração do dia e a notícia
            # nem era escrita (medido em 14 e 17/11/2026: só reflexão do currículo).
            if deve_gerar and not _has_something_to_share():
                gerar()
            compartilhado = ensure_linkedin_share(now=now)
            result["shared"] = 1 if compartilhado else 0
        except Exception as exc:
            result["error"] = (result["error"] + " | " if result["error"] else "") + f"linkedin: {exc}"

    # A régua avisa que a autorização vai vencer. Um e-mail não pode derrubar a batida.
    try:
        result["notified"] = check_expiry(now=now)
    except Exception as exc:
        result["error"] = (result["error"] + " | " if result["error"] else "") + f"aviso: {exc}"

    try:
        check_clip_worker(now=now)
    except Exception as exc:
        result["error"] = (result["error"] + " | " if result["error"] else "") + f"recorte: {exc}"

    # Revalidado aqui, não só no `deve_gerar` do início: se o passo do LinkedIn acima já escreveu
    # (a notícia do dia, ou a reserva), gerar de novo faria mais um post na mesma batida.
    if deve_gerar and model.should_generate(now, cfg, store.last_generated_at()):
        gerar()
    return result

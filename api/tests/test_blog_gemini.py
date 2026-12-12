"""Camada de geração: o que sai do Gemini precisa chegar normalizado e nunca pela metade."""
import json
import re

import pytest

from blog import gemini, linkedin


def _resposta(payload: dict) -> dict:
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]}


POST_OK = {
    "slugBase": "Escala de Times de Engenharia",
    "tags": ["Liderança", "lideranca", "IA", "", "a", "b", "c", "d"],
    "imagePrompt": "sterile white lab",
    "imageAlt": "laboratório branco",
    "pt": {"title": "Escala", "excerpt": "resumo", "sections": [
        {"heading": "Um", "paragraphs": ["texto do parágrafo"]},
        {"heading": "Vazia", "paragraphs": []},
    ]},
    "en": {"title": "Scale", "excerpt": "summary", "sections": [
        {"heading": "One", "paragraphs": ["paragraph text"]},
    ]},
}


class FakePost:
    """Captura o que foi enviado e devolve um payload fixo."""

    def __init__(self, payload, status=200):
        self.payload, self.status, self.calls = payload, status, []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return type("R", (), {
            "status_code": self.status,
            "ok": self.status < 400,
            "json": lambda _self: self.payload,
            "text": json.dumps(self.payload),
        })()


@pytest.fixture
def fake(monkeypatch):
    f = FakePost(_resposta(POST_OK))
    monkeypatch.setattr(gemini.requests, "post", f)
    monkeypatch.setattr(gemini, "API_KEY", "chave-de-teste")
    return f


class TestPostIncompleto:
    """Medido ao vivo com o Claude: um post saiu com título vazio. Post pela metade não é gravado."""

    @pytest.mark.parametrize("lang,campo", [("pt", "title"), ("en", "title")])
    def test_sem_titulo_em_um_idioma_nao_vira_post(self, fake, lang, campo):
        fake.payload = _resposta({**POST_OK, lang: {**POST_OK[lang], campo: "  "}})
        with pytest.raises(gemini.GeminiError, match="incompleto"):
            gemini.generate_post("tema")

    @pytest.mark.parametrize("lang", ["pt", "en"])
    def test_sem_nenhum_paragrafo_nao_vira_post(self, fake, lang):
        fake.payload = _resposta({**POST_OK, lang: {**POST_OK[lang], "sections": [
            {"heading": "", "paragraphs": []}]}})
        with pytest.raises(gemini.GeminiError, match="incompleto"):
            gemini.generate_post("tema")


class TestGeracaoDePost:
    def test_usa_flash_lite_e_manda_a_chave_no_header(self, fake):
        gemini.generate_post("liderança em IA")
        chamada = fake.calls[0]
        assert "flash-lite" in chamada["url"]
        assert chamada["headers"]["x-goog-api-key"] == "chave-de-teste"

    def test_pede_json_estruturado_com_os_dois_idiomas(self, fake):
        gemini.generate_post("liderança em IA")
        corpo = fake.calls[0]["json"]
        schema = corpo["generationConfig"]["responseSchema"]
        assert corpo["generationConfig"]["responseMimeType"] == "application/json"
        assert {"pt", "en"} <= set(schema["properties"])

    def test_o_tema_pedido_chega_no_prompt(self, fake):
        gemini.generate_post("liderança em IA")
        texto = json.dumps(fake.calls[0]["json"], ensure_ascii=False)
        assert "liderança em IA" in texto

    def test_normaliza_tags_e_descarta_secao_vazia(self, fake):
        post = gemini.generate_post("x")
        assert post["tags"] == ["liderança", "ia", "a", "b", "c", "d"]
        # seção sem parágrafo some; título de seção é apagado — o post é texto corrido
        assert [s["heading"] for s in post["i18n"]["pt"]["sections"]] == [""]

    def test_devolve_i18n_pronto_com_slug_e_prompt_de_imagem(self, fake):
        post = gemini.generate_post("x")
        assert post["slugBase"] == "escala-de-times-de-engenharia"
        assert post["imagePrompt"] == "sterile white lab"
        assert post["i18n"]["en"]["title"] == "Scale"

    def test_resposta_sem_candidato_falha_alto_em_vez_de_gravar_post_vazio(self, monkeypatch):
        monkeypatch.setattr(gemini.requests, "post", FakePost({"candidates": []}))
        monkeypatch.setattr(gemini, "API_KEY", "k")
        with pytest.raises(gemini.GeminiError, match="sem conteúdo"):
            gemini.generate_post("x")

    def test_erro_http_vira_GeminiError_com_o_status(self, monkeypatch):
        monkeypatch.setattr(gemini.requests, "post", FakePost({"error": {"message": "cota"}}, status=429))
        monkeypatch.setattr(gemini, "API_KEY", "k")
        with pytest.raises(gemini.GeminiError, match="429"):
            gemini.generate_post("x")

    def test_sem_chave_configurada_falha_antes_de_chamar_a_rede(self, monkeypatch):
        monkeypatch.setattr(gemini, "API_KEY", "")
        with pytest.raises(gemini.GeminiError, match="GEMINI_API_KEY"):
            gemini.generate_post("x")


class TestEdicaoPorPrompt:
    def test_manda_o_post_atual_e_a_instrucao_do_usuario(self, fake):
        atual = {"i18n": {"pt": {"title": "Velho", "excerpt": "e", "sections": []}, "en": {"title": "Old", "excerpt": "e", "sections": []}}, "tags": []}
        gemini.revise_post(atual, "deixe mais curto e tire o jargão")
        texto = json.dumps(fake.calls[0]["json"], ensure_ascii=False)
        assert "deixe mais curto" in texto and "Velho" in texto

    def test_devolve_post_normalizado_igual_a_geracao(self, fake):
        post = gemini.revise_post({"i18n": {}, "tags": []}, "encurte")
        assert post["i18n"]["pt"]["title"] == "Escala"
        assert post["tags"] == ["liderança", "ia", "a", "b", "c", "d"]


def _sistema(fake) -> str:
    return fake.calls[0]["json"]["systemInstruction"]["parts"][0]["text"]


def _pedido(fake) -> str:
    return fake.calls[0]["json"]["contents"][0]["parts"][0]["text"]


class TestPostDeNovidade:
    """O blog conta a novidade da semana; ensaio de opinião genérico é o defeito a evitar."""

    def test_manda_escolher_UMA_historia_do_material(self, fake):
        # o material traz várias matérias sobre o mesmo nome; sem escolher, o modelo faz sopa
        gemini.generate_post("OpenAI", context="várias notícias")
        assert "escolha UMA" in _pedido(fake)

    def test_o_tema_e_assunto_vigiado_e_nao_o_titulo(self, fake):
        gemini.generate_post("OpenAI", context="várias notícias")
        assert "não é o título" in _pedido(fake)

    def test_o_titulo_nomeia_o_acontecimento_e_proibe_o_formato_de_tese(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "TÍTULO" in regras
        assert "A ilusão de" in regras, "os moldes que vinham saindo precisam estar proibidos pelo nome"

    def test_pede_humor_sem_inventar_fato(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "HUMOR" in regras and "não inventa" in regras

    def test_nao_exige_mais_tese_defensavel_em_todo_paragrafo(self, fake):
        # foi esta exigência que produziu os ensaios corporativos
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "possa ser discordada" not in regras
        assert "PROFUNDO" not in regras

    def test_a_capa_nasce_de_uma_imagem_do_proprio_texto(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "METÁFORA VISUAL" in regras and "já está no seu texto" in regras

    def test_nao_oferece_titulo_nem_piada_pronta_para_o_modelo_copiar(self, fake):
        # medido: o modelo devolveu o exemplo do prompt quase palavra por palavra
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "olhou para ele e desistiu" not in regras
        assert "subir para produção numa sexta-feira" not in regras

    def test_nao_ha_mais_titulo_de_secao_para_proibir(self, fake):
        # seções saíram do post (pedido do PO, 2026-10-16): as regras de título de seção também
        gemini.generate_post("OpenAI")
        assert "PROIBIDO como título" not in _sistema(fake)

    def test_proibe_comparacao_e_cliche_batidos(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "COMPARAÇÕES BATIDAS" in regras
        assert "mudou o jogo" in regras

    def test_papel_da_secao_nao_usa_as_palavras_que_o_modelo_ecoa_no_titulo(self, fake):
        # a descrição "o que isso muda" voltava como título da seção 3, mesmo proibida
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "o que isso muda" not in regras

    def test_proibe_fecho_de_carimbo(self, fake):
        # todo post terminava em "até onde vamos confiar…" / "o tempo dirá"
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "O tempo dirá" in regras and "Resta saber" in regras

    def test_nao_planta_a_expressao_de_opiniao_que_virava_titulo_de_secao(self, fake):
        # "Na minha leitura…" abriu o título da seção 3 em 3 de 3 posts
        gemini.generate_post("OpenAI")
        assert "Na minha leitura" not in _sistema(fake)


class TestTituloSemAcento:
    """Medido em 2026-12-12: "A busca pela perfeicao atrasa o projeto" e título começando em
    minúscula. Título é a primeira coisa que o leitor vê; acento faltando entrega descuido."""

    def test_primeira_letra_sobe_sozinha_sem_chamar_o_modelo(self, fake):
        fake.payload = _resposta({**POST_OK, "pt": {**POST_OK["pt"], "title": "escala de times"}})
        assert gemini.generate_post("tema")["i18n"]["pt"]["title"] == "Escala de times"

    def test_titulo_sem_acento_dispara_uma_conferencia(self, monkeypatch):
        """A lista só DISPARA; quem corrige é o modelo (uma chamada barata, só quando precisa)."""
        chamadas = []
        torto = {**POST_OK, "pt": {**POST_OK["pt"], "title": "A busca pela perfeicao atrasa o projeto"}}

        def _call(prompt, system, **kw):
            chamadas.append(prompt)
            if "ortografia" in prompt:
                return {"title": "A busca pela perfeição atrasa o projeto"}
            return torto

        monkeypatch.setattr(gemini, "_call", _call)
        post = gemini.generate_post("tema")
        assert post["i18n"]["pt"]["title"] == "A busca pela perfeição atrasa o projeto"
        assert any("ortografia" in c for c in chamadas)

    def test_titulo_correto_nao_gasta_chamada_extra(self, monkeypatch):
        chamadas = []
        monkeypatch.setattr(gemini, "_call", lambda *a, **kw: chamadas.append(1) or POST_OK)
        gemini.generate_post("tema")
        assert len(chamadas) == 1

    def test_se_a_conferencia_falhar_o_post_sai_como_veio(self, monkeypatch):
        def _call(prompt, *a, **kw):
            if "ortografia" in prompt:
                raise gemini.GeminiError("fora do ar")
            return {**POST_OK, "pt": {**POST_OK["pt"], "title": "Titulo sem acento em acao"}}
        monkeypatch.setattr(gemini, "_call", _call)
        assert gemini.generate_post("tema")["i18n"]["pt"]["title"] == "Titulo sem acento em acao"


class TestCabeInteiroNoLinkedIn:
    """O post inteiro tem que caber num post do LinkedIn, sem 'Continua no site'."""

    URL = "https://rodrigomatheus.com.br/blog/um-slug-razoavelmente-comprido-de-exemplo-abc12345"

    def _pior_caso(self) -> dict:
        # palavra de 6 letras + espaço = 7 caracteres: mais larga que a média do português
        paragrafo = " ".join(["abcdef"] * gemini.MAX_PARAGRAPH_WORDS)
        secoes = [
            {"heading": "", "paragraphs": [paragrafo] * gemini.PARAGRAPHS}
            for _ in range(gemini.SECTIONS)
        ]
        pt = {"title": "t" * gemini.MAX_TITLE_CHARS, "excerpt": "e" * gemini.MAX_EXCERPT_CHARS, "sections": secoes}
        return {"tags": ["inteligencia artificial", "engenharia de software", "arquitetura", "produtividade"],
                "i18n": {"pt": pt, "en": pt}}

    def test_o_maior_post_que_as_regras_permitem_cabe_sem_corte(self):
        texto = linkedin.share_text(self._pior_caso(), self.URL)
        assert len(texto) <= linkedin.POST_BUDGET
        assert "Continua no site" not in texto

    def test_a_reflexao_no_pior_caso_tambem_cabe_sem_corte(self):
        """Ela passou a usar o espaço do LinkedIn (pedido do PO, 2026-12-12): o fecho — a pergunta
        que puxa comentário — não pode ser cortado por excesso de tamanho."""
        paragrafo = " ".join(["abcdef"] * gemini.MAX_REFLECTION_WORDS)
        secoes = [{"heading": "", "paragraphs": [paragrafo] * gemini.REFLECTION_PARAGRAPHS}]
        pt = {"title": "t" * gemini.MAX_TITLE_CHARS, "excerpt": "e" * gemini.MAX_EXCERPT_CHARS, "sections": secoes}
        texto = linkedin.share_text({"tags": ["lideranca", "carreira"], "i18n": {"pt": pt, "en": pt}}, self.URL)
        assert len(texto) <= linkedin.POST_BUDGET

    def test_a_reflexao_tem_substancia_suficiente_para_o_espaco_do_linkedin(self):
        """Medido antes: 1 parágrafo de 60–120 palavras dava 788–928 caracteres — metade de vazio."""
        assert gemini.REFLECTION_PARAGRAPHS * gemini.MIN_REFLECTION_WORDS >= 240

    def test_o_orcamento_deixa_folga_sob_o_limite_do_linkedin(self):
        assert linkedin.POST_BUDGET < linkedin.MAX_TEXT

    def test_o_prompt_manda_os_numeros_das_constantes(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert f"{gemini.SECTIONS} seções" in regras
        assert f"{gemini.PARAGRAPHS} parágrafos" in regras
        assert f"{gemini.MIN_PARAGRAPH_WORDS} a {gemini.MAX_PARAGRAPH_WORDS} palavras" in regras
        assert f"{gemini.MAX_TITLE_CHARS} caracteres" in regras
        assert f"{gemini.MAX_EXCERPT_CHARS} caracteres" in regras
        assert "4 seções" not in regras


def _usuario(fake) -> str:
    return fake.calls[0]["json"]["contents"][0]["parts"][0]["text"]


class TestCapaComAnalogia:
    """A capa é uma metáfora da história, não o cenário genérico de TI de sempre."""

    def test_pede_metafora_visual_e_nao_o_objeto_literal(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "metáfora" in regras
        assert "literal e reconhecível" not in regras

    def test_proibe_pelo_nome_o_cenario_que_todo_post_repetia(self, fake):
        # dois posts seguidos (banco e IA) saíram "laboratório branco com rack de servidor e luz vermelha"
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "rack de servidor" in regras

    def test_manda_as_capas_ja_usadas_para_nao_repetir_composicao(self, fake):
        gemini.generate_post("OpenAI", avoid_covers=["a glowing server rack", "a robot arm over a chessboard"])
        usuario = _usuario(fake)
        assert "a glowing server rack" in usuario and "a robot arm over a chessboard" in usuario

    def test_sem_capas_anteriores_nao_inventa_bloco_vazio(self, fake):
        gemini.generate_post("OpenAI")
        assert "CAPAS JÁ USADAS" not in _usuario(fake)

    def test_o_vermelho_da_capa_e_um_fio_que_faz_a_acao(self, fake):
        # pedido do PO, 2026-11-16: o fio vermelho vira a assinatura de toda capa (site e LinkedIn)
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "FIO VERMELHO" in regras
        assert "red thread" in regras  # o imagePrompt é em inglês: o termo tem que estar dado
        assert "enfeite" in regras  # o fio participa da metáfora, não fica solto ao lado

    def test_o_fio_se_repete_de_proposito_mesmo_com_capas_ja_usadas(self, fake):
        # sem isso, "outra ideia, não uma variação destas" faria o modelo fugir do fio
        gemini.generate_post("OpenAI", avoid_covers=["a red thread tied around a toy car"])
        assert "o fio vermelho continua" in _usuario(fake)

    def test_a_reflexao_tambem_leva_o_fio(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        assert "red thread" in _sistema(fake)

    def test_regras_nao_proibem_pessoas_nem_rostos_na_capa(self, fake):
        gemini.generate_post("OpenAI")
        regras = _sistema(fake)
        assert "sem pessoas" not in regras and "sem rostos" not in regras
        assert "sem texto" in regras


class TestTemaDoAutor:
    """Quando o autor escolhe o tema, o post é sobre ELE — não sobre a notícia mais curiosa do resultado."""

    def test_o_tema_do_autor_manda_e_nao_troca_de_assunto(self, fake):
        gemini.generate_post("RAG em produção", context="material", author_topic=True)
        usuario = _usuario(fake)
        assert "TEMA DO AUTOR: RAG em produção" in usuario
        assert "ASSUNTO VIGIADO" not in usuario

    def test_nao_manda_escolher_uma_noticia_entre_varias(self, fake):
        gemini.generate_post("RAG em produção", context="material", author_topic=True)
        assert "escolha UMA" not in _usuario(fake)

    def test_o_material_de_apoio_continua_indo_no_prompt(self, fake):
        gemini.generate_post("RAG em produção", context="fato do material", author_topic=True)
        assert "fato do material" in _usuario(fake)

    def test_o_modo_vigia_nao_mudou(self, fake):
        gemini.generate_post("OpenAI", context="material")
        usuario = _usuario(fake)
        assert "ASSUNTO VIGIADO: OpenAI" in usuario and "escolha UMA" in usuario


def _corrido(fake) -> str:
    """As regras com a quebra de linha achatada: a frase não pode depender de onde a linha quebra."""
    return " ".join(_sistema(fake).split())


class TestLinguagemDidatica:
    """O texto saía como se o leitor já soubesse tudo: nome de empresa, sigla e jargão sem explicação."""

    def test_define_quem_e_o_leitor_e_que_ele_nao_e_do_nicho(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "LEITOR" in regras and "não acompanha" in regras

    def test_todo_nome_estranho_ganha_uma_explicacao_na_primeira_vez(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "primeira vez" in regras and "nome de empresa" in regras and "sigla" in regras

    def test_limita_nomes_por_paragrafo_porque_o_orcamento_de_palavras_e_curto(self, fake):
        # explicar tudo não cabe em 40-50 palavras: o que não ajuda a entender a história sai
        gemini.generate_post("OpenAI")
        assert "no máximo" in _corrido(fake) and "nomes próprios por parágrafo" in _corrido(fake)

    def test_nao_sabe_o_que_e_nao_cita_em_vez_de_inventar_a_explicacao(self, fake):
        gemini.generate_post("OpenAI")
        assert "não saiba explicar" in _corrido(fake)

    def test_tom_de_conversa_e_nao_de_relatorio(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "como se explicasse a um colega" in regras

    def test_o_ingles_segue_a_mesma_regra(self, fake):
        gemini.generate_post("OpenAI")
        assert "nos dois idiomas" in _corrido(fake)

    def test_nao_planta_exemplo_de_explicacao_pronto_para_o_modelo_copiar(self, fake):
        # exemplo no prompt é copiado quase palavra por palavra (ver CLAUDE.md)
        gemini.generate_post("OpenAI")
        assert "que é uma" not in _corrido(fake)
        assert "ou seja," not in _corrido(fake)

    def test_medida_tecnica_e_nome_de_programa_tambem_entram_na_regra(self, fake):
        # medido: "tokens", "Fairwind" e "linha de base" saíam sem explicação, e quatro nomes por parágrafo
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "unidade de medida" in regras and "token" in regras
        assert "programa" in regras and "pessoas, empresas, produtos" in regras

    def test_manda_reler_cada_paragrafo_como_o_leitor_antes_de_entregar(self, fake):
        gemini.generate_post("OpenAI")
        assert "releia cada parágrafo" in _corrido(fake)

    def test_o_texto_em_portugues_sai_inteiro_em_portugues_mesmo_com_fonte_em_ingles(self, fake):
        # medido: título de seção do `pt` saiu em inglês, copiado do material de busca
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "material estiver em inglês" in regras


class TestFormatoDeArtigo:
    """O post virou noticiário "o que aconteceu, como funciona"; o pedido do PO é artigo que comenta."""

    def test_regra_1_vira_artigo_que_comenta_em_vez_de_noticiario_que_reconta(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "ARTIGO" in regras
        assert "não é um noticiário" in regras

    def test_primeiro_paragrafo_ainda_ancora_o_fato_mas_resumido_sem_reconstruir_a_noticia(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "resumido" in regras
        assert "a notícia contada do começo ao fim" not in regras

    def test_segunda_secao_vira_analise_com_pros_contras_e_efeito_colateral(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "ANÁLISE" in regras
        assert "prós" in regras and "contras" in regras
        assert "efeito colateral" in regras

    def test_analise_nao_pode_ser_so_elogio(self, fake):
        gemini.generate_post("OpenAI")
        assert "nunca só elogio" in _corrido(fake)

    def test_terceira_secao_continua_sendo_a_opiniao_do_rodrigo_fechando_em_pergunta(self, fake):
        # regra que já existia e não pode se perder na reescrita
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "a leitura do Rodrigo" in regras

    def test_fechos_de_carimbo_continuam_proibidos(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "O tempo dirá" in regras and "Resta saber" in regras


class TestGanchoDeEngajamento:
    """Pedido do PO, 2026-10-07: o blog comenta bem, mas não para o dedo no feed. Medido
    contra padrões de LinkedIn top voice: pergunta/afirmação ousada > manchete informativa
    no título; fechar em pergunta aberta puxa comentário, que é o sinal mais forte do
    algoritmo; a leitura final generaliza para uma lição, não só uma opinião sobre o fato."""

    def test_titulo_pode_ser_pergunta_ou_afirmacao_ousada_ligada_ao_fato(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "pergunta direta" in regras or "afirmação ousada" in regras

    def test_fechamento_vira_pergunta_aberta_de_verdade_ao_leitor(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "pergunta aberta" in regras and "comentário" in regras

    def test_leitura_final_generaliza_para_uma_licao_nao_so_opiniao_sobre_o_fato(self, fake):
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "qualquer pessoa que lidera" in regras or "lição" in regras

    def test_nao_perde_a_exigencia_de_pergunta_especifica_desta_historia(self, fake):
        # sem isso a pergunta genérica ("o que você acha da IA?") volta a ser aceitável
        gemini.generate_post("OpenAI")
        assert "DESTA história" in _corrido(fake)

    def test_titulo_e_titulos_de_secao_em_caixa_de_frase_nao_titulo_em_ingles(self, fake):
        # medido num post real: "A Nvidia Lançou a Vera Para Cuidar dos Seus Agentes" —
        # Title Case de cada palavra, que não é como título se escreve em português
        gemini.generate_post("OpenAI")
        regras = _corrido(fake)
        assert "caixa de frase" in regras


class TestReflexaoPessoal:
    """Pedido do PO, 2026-10-07: um formato tipo Ricardo Amorim — curto, sem notícia,
    citação/afirmação + história curta da carreira + lição universal. Não é o post de
    3 seções sobre novidade da semana."""

    def test_gera_a_partir_de_um_tema_sem_pesquisa_nenhuma(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        assert fake.calls, "devia ter chamado o Gemini"

    def test_nao_usa_as_regras_de_noticia(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        regras = " ".join(_sistema(fake).split())
        assert "ARTIGO, NÃO NOTICIÁRIO" not in regras
        assert "ANÁLISE" not in regras

    def test_e_curto_uma_secao_sem_titulo_mas_com_quatro_movimentos(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        regras = " ".join(_sistema(fake).split())
        assert f"{gemini.REFLECTION_SECTIONS} seç" in regras or "uma seção" in regras
        assert "não é comentário de notícia" in regras.lower()
        assert f"{gemini.REFLECTION_PARAGRAPHS} parágrafos" in regras
        assert f"{gemini.MIN_REFLECTION_WORDS} a {gemini.MAX_REFLECTION_WORDS} palavras" in regras

    def test_fecha_em_pergunta_aberta_tambem(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        assert "pergunta aberta" in " ".join(_sistema(fake).split())

    def test_lastro_e_a_carreira_nunca_episodio_inventado(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        regras = " ".join(_sistema(fake).split())
        assert "inventar" in regras or "invente" in regras

    def test_o_tema_chega_no_pedido(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="")
        assert "liderar quem sabe mais do que você" in _pedido(fake)

    def test_reflexao_tambem_sai_sem_titulo_de_secao(self, fake):
        gemini.generate_reflection("liderar quem sabe mais do que você", context="currículo aqui")
        assert "`heading` sempre vazio" in " ".join(_sistema(fake).split())


class TestReflexaoCurtaGanhaSegundaPassada:
    """Medido: mesma regra, três gerações — 1.296, 1.752 e 2.061 caracteres. Quando encolhe,
    UMA reescrita dirigida; nunca duas, nunca bloqueia o post."""

    CURTA = {"slugBase": "x", "tags": ["lideranca"], "imagePrompt": "p", "imageAlt": "a",
             "pt": {"title": "T", "excerpt": "e", "sections": [{"heading": "", "paragraphs": ["curto"]}]},
             "en": {"title": "T", "excerpt": "e", "sections": [{"heading": "", "paragraphs": ["short"]}]}}

    def _longa(self, palavras=gemini.MIN_REFLECTION_WORDS):
        par = " ".join(["palavra"] * palavras)
        return {"slugBase": "x", "tags": ["lideranca"], "imagePrompt": "p", "imageAlt": "a",
                "pt": {"title": "T", "excerpt": "e", "sections": [
                    {"heading": "", "paragraphs": [par] * gemini.REFLECTION_PARAGRAPHS}]},
                "en": {"title": "T", "excerpt": "e", "sections": [
                    {"heading": "", "paragraphs": [par] * gemini.REFLECTION_PARAGRAPHS}]}}

    def test_curta_demais_pede_uma_reescrita_e_fica_com_a_maior(self, monkeypatch):
        respostas = [self.CURTA, self._longa()]
        chamadas = []

        def _call(prompt, system, **kw):
            chamadas.append(system)
            return respostas[min(len(chamadas), len(respostas)) - 1]

        monkeypatch.setattr(gemini, "_call", _call)
        post = gemini.generate_reflection("tema", context="currículo")
        assert len(chamadas) == 2
        assert gemini.RULES_REFLECTION in chamadas[1]
        assert gemini._reflection_words(post) >= (gemini.REFLECTION_PARAGRAPHS - 1) * gemini.MIN_REFLECTION_WORDS

    def test_no_tamanho_nao_ha_segunda_chamada(self, monkeypatch):
        chamadas = []
        monkeypatch.setattr(gemini, "_call", lambda *a, **kw: chamadas.append(1) or self._longa())
        gemini.generate_reflection("tema", context="currículo")
        assert len(chamadas) == 1

    def test_se_a_reescrita_nao_melhorar_fica_a_original_sem_terceira_tentativa(self, monkeypatch):
        chamadas = []
        monkeypatch.setattr(gemini, "_call", lambda *a, **kw: chamadas.append(1) or self.CURTA)
        post = gemini.generate_reflection("tema", context="currículo")
        assert len(chamadas) == 2
        assert post["i18n"]["pt"]["sections"][0]["paragraphs"] == ["curto"]

    def test_falha_na_reescrita_nao_derruba_a_reflexao(self, monkeypatch):
        chamadas = []

        def _call(*a, **kw):
            chamadas.append(1)
            if len(chamadas) == 1:
                return self.CURTA
            raise gemini.GeminiError("cota")

        monkeypatch.setattr(gemini, "_call", _call)
        post = gemini.generate_reflection("tema", context="currículo")
        assert post["i18n"]["pt"]["title"] == "T"


class TestSemSecoesESemVicioDeIA:
    """Pedido do PO, 2026-10-16: seções e certas palavras entregavam que o post era de IA."""

    def test_noticia_pede_texto_corrido_sem_titulo_de_secao(self, fake):
        gemini.generate_post("Tesla")
        assert "`heading` sempre vazio" in _corrido(fake)

    def test_titulo_de_secao_que_o_modelo_insistir_em_escrever_e_apagado(self, fake):
        post = gemini.generate_post("Tesla")
        for lang in ("pt", "en"):
            assert all(sec["heading"] == "" for sec in post["i18n"][lang]["sections"])

    def test_revisao_por_ia_tambem_sai_sem_titulo_de_secao(self, fake):
        post = gemini.revise_post({"tags": [], "i18n": {}}, "encurte")
        assert all(sec["heading"] == "" for sec in post["i18n"]["pt"]["sections"])

    def test_prompt_nao_tem_mais_o_exemplo_que_o_modelo_copiava(self, fake):
        # "já vi time inteiro cair nessa" era exemplo da regra 10 e voltava em todo post
        gemini.generate_post("Tesla")
        assert "já vi time" not in _corrido(fake).lower()

    def test_prompt_nao_cita_revela_nem_como_proibido(self, fake):
        # palavra citada como proibida também é ecoada (ver CLAUDE.md); quem barra é o filtro
        gemini.generate_post("Tesla")
        assert "revela" not in _corrido(fake).lower()

    def test_nunca_inventa_experiencia_do_rodrigo(self, fake):
        # medido: "já vi time botar [produto] complexo na rua" — ele nem trabalha com produto
        # físico. No modo notícia o modelo nem recebe o currículo: toda memória era inventada.
        gemini.generate_post("Tesla")
        regras = _corrido(fake)
        assert "memória inventada nunca" in regras
        assert "Opinião sim" in regras


class TestProfundidade:
    """Medido no post da Tesla (2026-10-16): contou que o carro tem sucção e propulsores,
    mas não explicou POR QUE isso importa — o limite físico que a tecnologia quebra."""

    def test_analise_comeca_explicando_o_mecanismo(self, fake):
        gemini.generate_post("Tesla")
        regras = _corrido(fake)
        assert "MECANISMO" in regras
        assert "que limite" in regras

    def test_pode_usar_conhecimento_comum_para_explicar_mas_nao_para_fato_novo(self, fake):
        gemini.generate_post("Tesla")
        assert "conhecimento comum" in _corrido(fake)

    def test_sem_exemplo_pronto_que_o_modelo_copiaria(self, fake):
        # exemplo no prompt é copiado quase palavra por palavra (ver CLAUDE.md)
        gemini.generate_post("Tesla")
        regras = _corrido(fake).lower()
        assert "sucção" not in regras and "capota" not in regras


class TestAfirmacoesSemFonte:
    """Medido: "engenheiros veteranos torceram o nariz" — reação que nenhuma matéria contava.
    Um modelo mais forte confere o texto contra o material e aponta o que não tem fonte."""

    CORPO = {"title": "Tesla bota foguete em carro", "excerpt": "e", "sections": [{"heading": "", "paragraphs": [
        "A Tesla mostrou o Roadster com propulsores. Engenheiros veteranos torceram o nariz para a ideia.",
        "Acho que isso vai virar só vitrine."]}]}

    def _fake(self, monkeypatch, achados):
        f = FakePost({"candidates": [{"content": {"parts": [{"text": json.dumps({"semFonte": achados})}]}}]})
        monkeypatch.setattr(gemini.requests, "post", f)
        monkeypatch.setattr(gemini, "API_KEY", "k")
        return f

    def test_usa_o_modelo_de_conferencia_em_temperatura_zero_com_material_e_texto(self, monkeypatch):
        f = self._fake(monkeypatch, [])
        gemini.unsupported_claims(self.CORPO, "MATERIAL: a Tesla mostrou o Roadster com propulsores.")
        chamada = f.calls[0]
        assert gemini.CHECK_MODEL in chamada["url"] and gemini.CHECK_MODEL != gemini.TEXT_MODEL
        assert chamada["json"]["generationConfig"]["temperature"] == 0
        prompt = chamada["json"]["contents"][0]["parts"][0]["text"]
        assert "a Tesla mostrou o Roadster com propulsores" in prompt and "torceram o nariz" in prompt

    def test_devolve_o_trecho_e_o_motivo(self, monkeypatch):
        self._fake(monkeypatch, [{"trecho": "Engenheiros veteranos torceram o nariz para a ideia.",
                                  "porque": "o material não fala de reação de engenheiros"}])
        achados = gemini.unsupported_claims(self.CORPO, "material")
        assert achados == [{"trecho": "Engenheiros veteranos torceram o nariz para a ideia.",
                            "porque": "o material não fala de reação de engenheiros"}]

    def test_trecho_que_nao_esta_no_texto_e_descartado(self, monkeypatch):
        # a conferência também pode inventar: só vale o que está escrito, palavra por palavra
        self._fake(monkeypatch, [{"trecho": "A Tesla faliu em 2025.", "porque": "x"}])
        assert gemini.unsupported_claims(self.CORPO, "material") == []

    def test_sem_material_nao_confere(self, monkeypatch):
        f = self._fake(monkeypatch, [])
        assert gemini.unsupported_claims(self.CORPO, "   ") == []
        assert f.calls == []

    def test_regra_poupa_opiniao_pergunta_e_conhecimento_geral(self):
        assert "opinião" in gemini.CLAIMS_RULES and "pergunta" in gemini.CLAIMS_RULES
        assert "conhecimento geral" in gemini.CLAIMS_RULES
        assert "reação" in gemini.CLAIMS_RULES  # a categoria que escapava
        # medido em 3 posts reais: escapavam "proibido na rua porque arremessa pedras" e "alertas
        # chegam aos gabinetes de compliance" — regra/proibição e funcionamento interno disfarçado
        assert "proibição" in gemini.CLAIMS_RULES and "por dentro" in gemini.CLAIMS_RULES


class TestFotoServeDeCapa:
    """Foto real achada na web: a visão confere se mostra o assunto do post, sem logo,
    ilustração, captura de tela nem marca d'água. Na dúvida (ou erro), reprova."""

    def _fake(self, monkeypatch, resposta):
        f = FakePost({"candidates": [{"content": {"parts": [{"text": json.dumps(resposta)}]}}]})
        monkeypatch.setattr(gemini.requests, "post", f)
        monkeypatch.setattr(gemini, "API_KEY", "k")
        return f

    def test_manda_a_imagem_e_o_assunto_ao_modelo_de_conferencia_em_temperatura_zero(self, monkeypatch):
        f = self._fake(monkeypatch, {"serve": True, "motivo": "mostra o robô"})
        assert gemini.photo_fits(b"JPEGBYTES", "Arcanjo, o robô policial") is True
        chamada = f.calls[0]
        assert gemini.CHECK_MODEL in chamada["url"]
        assert chamada["json"]["generationConfig"]["temperature"] == 0
        partes = chamada["json"]["contents"][0]["parts"]
        assert any("inlineData" in p or "inline_data" in p for p in partes)
        assert "Arcanjo, o robô policial" in "".join(p.get("text", "") for p in partes)

    def test_reprovada_devolve_falso(self, monkeypatch):
        self._fake(monkeypatch, {"serve": False, "motivo": "é um logotipo"})
        assert gemini.photo_fits(b"x", "assunto") is False

    def test_erro_do_modelo_reprova_em_vez_de_aprovar_no_escuro(self, monkeypatch):
        monkeypatch.setattr(gemini, "API_KEY", "k")
        monkeypatch.setattr(gemini.requests, "post", lambda *a, **k: (_ for _ in ()).throw(OSError("fora")))
        assert gemini.photo_fits(b"x", "assunto") is False

    def test_sem_chave_reprova(self, monkeypatch):
        monkeypatch.setattr(gemini, "API_KEY", "")
        assert gemini.photo_fits(b"x", "assunto") is False


class TestCriticaQueAceitaAPremissa:
    """Post do robô policial (2026-10-13): fechou duvidando que o robô andasse em rua esburacada, sendo que
    ele foi feito justamente para rua e para derrubar porta. A crítica deve aceitar o que o produto se
    propõe a fazer e olhar para o que o cerca."""

    def test_manda_aceitar_a_premissa_do_produto(self, fake):
        gemini.generate_post("Robô")
        regras = _corrido(fake)
        assert "TOM DA CRÍTICA" in regras and "PREMISSA" in regras

    def test_duvida_vai_para_custo_regra_e_controle_nao_para_a_capacidade(self, fake):
        gemini.generate_post("Robô")
        regras = _corrido(fake)
        assert "custo" in regras and "quem controla" in regras and "capacidade" in regras

    def test_nao_zomba_de_quem_construiu(self, fake):
        gemini.generate_post("Robô")
        assert "quem construiu" in _corrido(fake).lower()

    def test_o_fecho_convida_em_vez_de_desafiar(self, fake):
        gemini.generate_post("Robô")
        assert "convida" in _corrido(fake)

    def test_desconfio_nao_e_mais_verbo_sugerido_de_opiniao(self, fake):
        gemini.generate_post("Robô")
        assert "desconfio" not in _corrido(fake)


class TestVozDoPrompt:
    """O prompt descrevia o autor em terceira pessoa ("ele conta…"); o modelo imitava a voz do
    prompt e escrevia "Rodrigo acha…" no fecho do post."""

    def test_o_prompt_fala_com_o_modelo_como_o_autor_em_primeira_pessoa(self):
        voz = gemini.VOICE.lower()
        assert "você é rodrigo" in voz or "você é o rodrigo" in voz
        assert " ele " not in f" {voz} "

    def test_manda_assinar_como_eu_sem_citar_o_proprio_nome_no_texto(self):
        assert "primeira pessoa" in gemini.VOICE and "nunca" in gemini.VOICE and "nome" in gemini.VOICE


class TestOpiniaoSemMuleta:
    """Post sobre tamanho de squad (2026-11-14): saiu com "imagino que", "acho que" e "minha aposta".
    O autor tirou à mão no LinkedIn: sem a muleta o texto passa segurança, com ela vira "achômetro" e
    entrega texto de IA. A causa era o PRÓPRIO prompt, que mandava opinar "com verbos de quem opina"."""

    MULETAS = ("acho", "aposto", "imagino", "minha aposta", "na minha leitura", "desconfio")

    def test_o_prompt_de_noticia_nao_sugere_nenhuma_muleta(self, fake):
        gemini.generate_post("Robô")
        regras = _corrido(fake).lower()
        for m in self.MULETAS:
            assert not re.search(r"\b" + m + r"\b", regras), m

    def test_a_voz_nao_sugere_nenhuma_muleta(self):
        for m in self.MULETAS:
            assert not re.search(r"\b" + m + r"\b", gemini.VOICE.lower()), m

    def test_o_prompt_de_reflexao_nao_sugere_nenhuma_muleta(self):
        for m in self.MULETAS:
            assert not re.search(r"\b" + m + r"\b", gemini.RULES_REFLECTION.lower()), m

    def test_manda_afirmar_a_opiniao_de_forma_direta(self, fake):
        gemini.generate_post("Robô")
        assert "AFIRMAÇÃO DIRETA" in _corrido(fake)

    def test_a_voz_manda_falar_com_seguranca(self):
        assert "segurança" in gemini.VOICE

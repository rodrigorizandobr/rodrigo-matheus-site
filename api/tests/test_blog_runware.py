"""Runware como terceiro motor de TEXTO do blog (escrita, revisão e conferência).

O Runware entra pelo endpoint compatível com OpenAI (`/v1/chat/completions`)
com o Gemini 3.5 Flash-Lite — a mesma família que já escrevia direto no Google.
JSON estruturado aqui é pedido no prompt (sem tool_choice) e conferido com
retry, igual ao espírito de `claude.complete`.
"""
import json

import pytest
import requests

from blog import claude, gemini, runware, service, store
from tests.test_blog_gemini import POST_OK, FakePost


def _chat(payload, finish="stop"):
    texto = payload if isinstance(payload, str) else json.dumps(payload)
    return {"choices": [{"message": {"content": texto}, "finish_reason": finish}]}


class Sequencia:
    """Devolve uma resposta diferente a cada chamada (a última se repete)."""

    def __init__(self, *payloads):
        self.payloads, self.calls = list(payloads), []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        payload = self.payloads[min(len(self.calls), len(self.payloads)) - 1]
        return type("R", (), {"status_code": 200, "ok": True, "json": lambda _s: payload,
                              "text": json.dumps(payload)})()


@pytest.fixture
def chave(monkeypatch):
    monkeypatch.setattr(runware, "API_KEY", "chave-runware")
    monkeypatch.setattr(gemini, "TEXT_PROVIDER", "")
    monkeypatch.setattr(gemini, "LLM_CHOICE", "")


@pytest.fixture
def fake(monkeypatch, chave):
    f = FakePost(_chat(POST_OK))
    monkeypatch.setattr(runware.requests, "post", f)
    return f


class TestPedidoAoRunware:
    def test_fala_com_o_endpoint_compativel_e_manda_a_chave(self, fake):
        runware.complete("oi", "sistema", {"type": "OBJECT", "properties": {}}, "modelo-x")
        chamada = fake.calls[0]
        assert chamada["url"] == "https://api.runware.ai/v1/chat/completions"
        assert chamada["headers"]["Authorization"] == "Bearer chave-runware"

    def test_sistema_vira_primeira_mensagem_e_modelo_vai_no_corpo(self, fake):
        runware.complete("oi", "sistema", {"type": "OBJECT"}, "modelo-x")
        corpo = fake.calls[0]["json"]
        assert corpo["model"] == "modelo-x"
        assert corpo["messages"][0] == {"role": "system", "content": "sistema"}
        assert corpo["messages"][1]["role"] == "user"

    def test_sem_sistema_o_campo_nem_vai(self, fake):
        runware.complete("oi", "", {"type": "OBJECT"}, "modelo-x")
        assert [m["role"] for m in fake.calls[0]["json"]["messages"]] == ["user"]

    def test_o_prompt_pede_json_no_formato_do_schema_sem_markdown(self, fake):
        runware.complete("escreva", "s", gemini.POST_SCHEMA, "modelo-x")
        conteudo = fake.calls[0]["json"]["messages"][-1]["content"]
        assert "JSON" in conteudo
        assert '"pt"' in conteudo and '"object"' in conteudo  # schema em minúsculas, como no Claude

    def test_temperatura_e_max_tokens_vao_no_corpo(self, fake):
        runware.complete("oi", "s", {"type": "OBJECT"}, "modelo-x", temperature=0)
        corpo = fake.calls[0]["json"]
        assert corpo["temperature"] == 0
        assert corpo["max_tokens"] == runware.MAX_TOKENS
        assert corpo["response_format"] == {"type": "json_object"}


class TestParseJson:
    """Medido ao vivo no Flash-Lite via Runware: o JSON vem bom no miolo e estraga no FECHO —
    falta um `}` no fim, ou entra um `0` solto antes da última chave. Salvamento limitado:
    completar o que faltou ou tirar o caractere do erro; o resto o `repair` e o `_normalize` barram."""

    def test_aceita_o_objeto_e_ignora_lixo_depois_dele(self):
        assert runware.parse_json(json.dumps(POST_OK) + "0}") == POST_OK

    def test_completa_os_fechamentos_que_faltaram_no_fim(self):
        assert runware.parse_json(json.dumps(POST_OK)[:-1]) == POST_OK
        assert runware.parse_json(json.dumps(POST_OK)[:-3]) == POST_OK

    def test_tira_o_caractere_solto_antes_da_chave_final(self):
        torto = json.dumps(POST_OK)[:-1] + "0}"
        assert runware.parse_json(torto) == POST_OK

    def test_sem_objeto_nenhum_e_erro_de_estrutura(self):
        with pytest.raises(ValueError):
            runware.parse_json("não é json")

    def test_devolve_o_json_parseado(self, fake):
        assert runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x") == POST_OK

    def test_json_em_cerca_de_markdown_e_desembrulhado(self, fake):
        fake.payload = _chat("```json\n" + json.dumps(POST_OK) + "\n```")
        assert runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x") == POST_OK

    def test_preambulo_antes_do_json_e_recuperado(self, fake):
        fake.payload = _chat("Claro, aqui está o post:\n" + json.dumps(POST_OK))
        assert runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x") == POST_OK

    def test_json_livre_devolve_o_objeto_sem_validar_schema(self, fake):
        fake.payload = _chat({"inicio": 3})
        assert runware.complete("oi", "s", gemini.FREE_JSON, "modelo-x") == {"inicio": 3}

    def test_imagens_vao_como_partes_image_url_em_data_uri(self, fake):
        runware.complete("qual?", "s", {"type": "OBJECT"}, "modelo-x", images=[b"\xff\xd8abc"])
        partes = fake.calls[0]["json"]["messages"][-1]["content"]
        assert partes[0]["type"] == "image_url"
        assert partes[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert partes[-1] == {"type": "text", "text": partes[-1]["text"]}

    def test_sem_chave_falha_antes_de_chamar_a_rede(self, monkeypatch):
        monkeypatch.setattr(runware, "API_KEY", "")
        with pytest.raises(runware.RunwareError, match="RUNWARE_API_KEY"):
            runware.complete("oi", "s", {"type": "OBJECT"}, "modelo-x")

    def test_erro_http_diz_o_status_e_o_motivo(self, monkeypatch, chave):
        monkeypatch.setattr(runware.requests, "post", FakePost({"error": {"message": "quota"}}, status=402))
        with pytest.raises(runware.RunwareError, match="402.*quota"):
            runware.complete("oi", "s", {"type": "OBJECT"}, "modelo-x")

    def test_resposta_sem_conteudo_falha_alto(self, monkeypatch, chave):
        monkeypatch.setattr(runware.requests, "post", FakePost({"choices": []}))
        with pytest.raises(runware.RunwareError, match="sem conteúdo"):
            runware.complete("oi", "s", {"type": "OBJECT"}, "modelo-x")

    def test_json_quebrado_tenta_de_novo_e_devolve_o_bom(self, monkeypatch, chave):
        seq = Sequencia(_chat("não é json"), _chat(POST_OK))
        monkeypatch.setattr(runware.requests, "post", seq)
        assert runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x") == POST_OK
        assert len(seq.calls) == 2

    def test_estrutura_quebrada_desiste_depois_das_tentativas(self, monkeypatch, chave):
        seq = Sequencia(_chat("não é json"))
        monkeypatch.setattr(runware.requests, "post", seq)
        with pytest.raises(runware.RunwareError, match="estrutura"):
            runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x")
        assert len(seq.calls) == runware.MAX_ATTEMPTS

    def test_objeto_obrigatorio_ausente_tenta_de_novo(self, monkeypatch, chave):
        sem_en = {k: v for k, v in POST_OK.items() if k != "en"}
        seq = Sequencia(_chat(sem_en), _chat(POST_OK))
        monkeypatch.setattr(runware.requests, "post", seq)
        assert runware.complete("oi", "s", gemini.POST_SCHEMA, "modelo-x") == POST_OK
        assert len(seq.calls) == 2

    def test_lista_omitida_nao_e_defeito(self, monkeypatch, chave):
        seq = Sequencia(_chat({}))
        monkeypatch.setattr(runware.requests, "post", seq)
        assert runware.complete("oi", "s", gemini.CLAIMS_SCHEMA, "modelo-x") == {}
        assert len(seq.calls) == 1


class TestEscolhaDoProvedorRunware:
    def test_config_runware_manda_a_escrita_para_o_runware(self, monkeypatch, fake):
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "runware")
        post = gemini.generate_post("tema")
        assert [c["url"] for c in fake.calls] == [runware.CHAT_URL]
        assert fake.calls[0]["json"]["model"] == runware.TEXT_MODEL
        assert post["provider"] == "runware"
        assert post["model"] == runware.TEXT_MODEL

    def test_config_gemini_vence_a_chave_do_claude(self, monkeypatch):
        monkeypatch.setattr(claude, "API_KEY", "chave-claude")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "gemini")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        g = FakePost({"candidates": [{"content": {"parts": [{"text": json.dumps(POST_OK)}]}}]})
        monkeypatch.setattr(gemini.requests, "post", g)
        gemini.generate_post("tema")
        assert "generativelanguage" in g.calls[0]["url"]

    def test_blog_llm_runware_vence_a_config(self, monkeypatch, fake):
        monkeypatch.setattr(gemini, "LLM_CHOICE", "runware")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "gemini")
        gemini.generate_post("tema")
        assert fake.calls[0]["url"] == runware.CHAT_URL

    def test_runware_escolhido_sem_chave_falha_em_vez_de_trocar_de_provedor(self, monkeypatch):
        monkeypatch.setattr(runware, "API_KEY", "")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "runware")
        with pytest.raises(gemini.GeminiError, match="RUNWARE_API_KEY"):
            gemini.generate_post("tema")

    def test_conferencia_de_fato_usa_o_modelo_de_conferencia_do_runware(self, monkeypatch, fake):
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "runware")
        monkeypatch.setattr(runware, "TEXT_MODEL", "escreve-x")
        monkeypatch.setattr(runware, "CHECK_MODEL", "confere-x")
        fake.payload = _chat({"semFonte": []})
        gemini.unsupported_claims(
            {"title": "T", "excerpt": "", "sections": [{"heading": "", "paragraphs": ["p"]}]}, "material")
        assert fake.calls[0]["json"]["model"] == "confere-x"

    def test_visao_nunca_vai_ao_runware_mesmo_com_ele_escolhido(self, monkeypatch):
        """Foto/vídeo seguem no Anthropic/Gemini (decisão do PO): recorte e capa não quebram."""
        monkeypatch.setattr(runware, "API_KEY", "chave-runware")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "runware")
        monkeypatch.setattr(claude, "API_KEY", "chave-claude")
        monkeypatch.setattr(claude, "WORKSPACE_ID", "")

        def _tool(payload):
            return {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "t1", "name": "responder", "input": payload}]}

        f = FakePost(_tool({"serve": True, "motivo": "ok"}))
        monkeypatch.setattr(claude.requests, "post", f)
        assert gemini.photo_fits(b"x", "assunto") is True
        assert f.calls[0]["url"] == claude.URL

class PorHost:
    """Responde por host — `claude.requests`, `gemini.requests` e `runware.requests` são o MESMO
    módulo `requests`, então patchear cada um separado faria o último vencer para todos."""

    def __init__(self, **por_host):
        self.por_host, self.calls = por_host, []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        for host, resposta in self.por_host.items():
            if host in url:
                status, payload = resposta
                return type("R", (), {"status_code": status, "ok": status < 400,
                                      "json": lambda _s: payload, "text": json.dumps(payload)})()
        raise AssertionError(f"host inesperado: {url}")


def _gemini_ok():
    return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps(POST_OK)}]}}]}


def _runware_ok():
    return 200, _chat(POST_OK)


class TestCadeiaAutomatica:
    """Medido em produção (2026-12-12): Anthropic sem crédito derrubou a geração inteira com o
    Automático ligado. Automático agora tem RESERVA: falhou um, tenta o próximo. Escolha
    explícita no painel continua sem reserva — quem escolheu sabe o que quer."""

    def test_anthropic_sem_credito_cai_no_proximo_da_cadeia(self, monkeypatch):
        monkeypatch.setattr(claude, "API_KEY", "c")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        router = PorHost(**{"api.anthropic.com": (400, {"error": {"message": "Your credit balance is too low"}}),
                            "generativelanguage": _gemini_ok()})
        monkeypatch.setattr(requests, "post", router)
        post = gemini.generate_post("tema")
        assert [c["url"] for c in router.calls][0].startswith("https://api.anthropic.com")
        assert "generativelanguage" in router.calls[1]["url"]
        assert post["provider"] == "gemini"

    def test_anthropic_e_gemini_fora_cai_no_runware(self, monkeypatch):
        monkeypatch.setattr(claude, "API_KEY", "c")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(runware, "API_KEY", "r")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        router = PorHost(**{"api.anthropic.com": (400, {"error": {"message": "credit"}}),
                            "generativelanguage": (429, {"error": {"message": "cota"}}),
                            "api.runware.ai": _runware_ok()})
        monkeypatch.setattr(requests, "post", router)
        post = gemini.generate_post("tema")
        assert router.calls[-1]["url"] == runware.CHAT_URL
        assert post["provider"] == "runware"

    def test_todas_falhando_levantam_erro_dizendo_quem_falhou(self, monkeypatch, chave):
        monkeypatch.setattr(claude, "API_KEY", "c")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        router = PorHost(**{"api.anthropic.com": (400, {"error": {"message": "credit"}}),
                            "generativelanguage": (429, {"error": {"message": "cota"}}),
                            "api.runware.ai": (402, {"error": {"message": "saldo"}})})
        monkeypatch.setattr(requests, "post", router)
        with pytest.raises(gemini.GeminiError) as exc:
            gemini.generate_post("tema")
        assert "anthropic" in str(exc.value) and "gemini" in str(exc.value) and "runware" in str(exc.value)

    def test_escolha_explicita_nao_troca_de_provedor_sozinha(self, monkeypatch):
        monkeypatch.setattr(claude, "API_KEY", "c")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "anthropic")
        router = PorHost(**{"api.anthropic.com": (400, {"error": {"message": "credit balance is too low"}}),
                            "generativelanguage": _gemini_ok()})
        monkeypatch.setattr(requests, "post", router)
        with pytest.raises(gemini.GeminiError, match="credit balance"):
            gemini.generate_post("tema")
        assert [c["url"] for c in router.calls] == ["https://api.anthropic.com/v1/messages"]

    def test_com_imagem_a_cadeia_nao_tem_runware(self, monkeypatch, chave):
        monkeypatch.setattr(claude, "API_KEY", "")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        assert "runware" not in gemini.chain(has_images=True)
        assert gemini.chain(has_images=False)[-1] == "runware"

    def test_automatico_sem_claude_nem_gemini_cai_no_runware(self, monkeypatch, fake):
        monkeypatch.setattr(claude, "API_KEY", "")
        monkeypatch.setattr(gemini, "API_KEY", "")
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        gemini.generate_post("tema")
        assert fake.calls[0]["url"] == runware.CHAT_URL



    def test_automatico_mantem_a_precedencia_antiga(self, monkeypatch):
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "auto")
        monkeypatch.setattr(claude, "API_KEY", "c")
        monkeypatch.setattr(gemini, "API_KEY", "g")
        monkeypatch.setattr(runware, "API_KEY", "r")
        assert gemini.provider() == "anthropic"
        monkeypatch.setattr(claude, "API_KEY", "")
        assert gemini.provider() == "gemini"
        monkeypatch.setattr(gemini, "API_KEY", "")
        assert gemini.provider() == "runware"

    def test_falha_do_runware_chega_como_gemini_error(self, monkeypatch, chave):
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "runware")
        monkeypatch.setattr(runware.requests, "post", FakePost({"error": {"message": "x"}}, status=503))
        with pytest.raises(gemini.GeminiError, match="503"):
            gemini.generate_post("tema")


class TestConfigChegaAoMotor:
    def test_generate_aplica_o_provedor_da_configuracao(self, monkeypatch):
        cfg = {"research_enabled": False, "text_provider": "runware", "banned_phrases": []}
        monkeypatch.setattr(store, "get_config", lambda: cfg)
        capturado = {}

        def _save(topic, context, found, source, now, cfg2, **kw):
            capturado["cfg"] = cfg2
            return {"id": "p1"}

        monkeypatch.setattr(service, "_save_generated", _save)
        monkeypatch.setattr(gemini, "TEXT_PROVIDER", "")
        service.generate("tema", context="material")
        assert capturado["cfg"]["text_provider"] == "runware"
        assert gemini.TEXT_PROVIDER == "runware"

"""Editar a capa com IA (pedido do PO, 2026-12-12): o pedido em português vira prompt de cena
em inglês e a imagem atual entra como referência — é edição, não um sorteio novo."""
import base64
import io

import pytest
from PIL import Image

from blog import gemini, images, media, service, store
from tests.fakes import FakeBucket, FakeDb, FakeFilter


def _png(w=1200, h=700, cor=(240, 240, 242)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), cor).save(buf, format="PNG")
    return buf.getvalue()


class Resp:
    def __init__(self, payload=None, content=b"", status=200):
        self._payload, self.content, self.status_code = payload, content, status
        self.ok = status < 400
        self.text = str(payload)

    def json(self):
        return self._payload


@pytest.fixture
def bucket(monkeypatch):
    b, db = FakeBucket(), FakeDb()
    monkeypatch.setattr(media, "_bucket", lambda: b)
    monkeypatch.setattr(media, "_db", lambda: db)
    monkeypatch.setattr(store, "_db", lambda: db)
    monkeypatch.setattr(store, "FieldFilter", FakeFilter)
    return b


class TestImagemComReferencia:
    def test_runware_edita_a_partir_da_imagem_atual(self, monkeypatch):
        monkeypatch.setattr(images, "RUNWARE_KEY", "chave")
        monkeypatch.setattr(images, "PROVIDER_CHOICE", "runware")
        chamadas = []
        payload = {"data": [{"imageBase64Data": base64.b64encode(_png()).decode()}]}

        def _post(url, **kw):
            chamadas.append(kw["json"])
            return Resp(payload)

        monkeypatch.setattr(images.requests, "post", _post)
        assert images.edit_image("uma cena nova", b"\xff\xd8imagem-antiga") is not None
        tarefa = chamadas[0][0]
        assert tarefa["inputs"]["referenceImages"][0].startswith("data:image/jpeg;base64,")

    def test_gemini_edita_mandando_a_imagem_antes_do_texto(self, monkeypatch):
        monkeypatch.setattr(images, "RUNWARE_KEY", "")
        monkeypatch.setattr(images, "PROVIDER_CHOICE", "gemini")
        monkeypatch.setattr(images, "API_KEY", "chave")
        chamadas = []
        resposta = {"candidates": [{"content": {"parts": [
            {"inlineData": {"data": base64.b64encode(_png()).decode()}}]}}]}

        def _post(url, **kw):
            chamadas.append(kw["json"])
            return Resp(resposta)

        monkeypatch.setattr(images.requests, "post", _post)
        assert images.edit_image("uma cena nova", b"\xff\xd8imagem-antiga") is not None
        partes = chamadas[0]["contents"][0]["parts"]
        assert "inlineData" in partes[0]
        assert partes[0]["inlineData"]["mimeType"] == "image/jpeg"
        assert "uma cena nova" in partes[1]["text"]

    def test_sem_referencia_continua_gerando_do_zero(self, monkeypatch):
        monkeypatch.setattr(images, "RUNWARE_KEY", "chave")
        monkeypatch.setattr(images, "PROVIDER_CHOICE", "runware")
        chamadas = []
        payload = {"data": [{"imageBase64Data": base64.b64encode(_png()).decode()}]}
        monkeypatch.setattr(images.requests, "post", lambda url, **kw: chamadas.append(kw["json"]) or Resp(payload))
        images.generate_image("uma cena", alt="x")
        assert "inputs" not in chamadas[0][0]


class TestInstrucaoDaCapa:
    def test_pedido_em_portugues_vira_prompt_em_ingles(self, monkeypatch):
        visto = {}

        def _call(prompt, system, **kw):
            visto["pedido"], visto["sistema"] = prompt, system
            return {"imagePrompt": "A red thread pulling a tiny paper boat out of a drawer."}

        monkeypatch.setattr(gemini, "_call", _call)
        novo = gemini.cover_instruction("Título", "old prompt", "troque o objeto por um barquinho")
        assert novo.startswith("A red thread")
        assert "barquinho" in visto["pedido"] and "old prompt" in visto["pedido"]
        assert "fio vermelho" in visto["sistema"]


class TestEditarCapaDoPost:
    def _post(self, bucket):
        return store.create_post({"slugBase": "t", "tags": ["ia"], "imagePrompt": "cena antiga",
                                  "imageAlt": "alt", "i18n": {
                                      "pt": {"title": "Título", "excerpt": "e",
                                             "sections": [{"heading": "", "paragraphs": ["p"]}]},
                                      "en": {"title": "T", "excerpt": "e",
                                             "sections": [{"heading": "", "paragraphs": ["p"]}]}}})

    def test_edita_com_a_capa_atual_como_referencia(self, monkeypatch, bucket):
        post = self._post(bucket)
        capa = media.store_image(_png(), provider="runware", alt="capa")
        store.update_post(post["id"], {"image": capa})
        monkeypatch.setattr(gemini, "cover_instruction", lambda *a: "nova cena em inglês")
        visto = {}

        def _edit(prompt, reference, alt=""):
            visto.update(prompt=prompt, tem_referencia=bool(reference))
            return media.store_image(_png(cor=(200, 200, 200)), provider="runware", alt=alt)

        monkeypatch.setattr(images, "edit_image", _edit)
        novo = service.edit_cover(post["id"], "deixe mais claro")
        assert visto == {"prompt": "nova cena em inglês", "tem_referencia": True}
        assert novo["imagePrompt"] == "nova cena em inglês"
        assert novo["image"]["hash"] != capa["hash"]

    def test_sem_capa_gera_do_zero(self, monkeypatch, bucket):
        post = self._post(bucket)
        monkeypatch.setattr(gemini, "cover_instruction", lambda *a: "cena nova")
        monkeypatch.setattr(images, "build_cover", lambda p, a, **kw: {"hash": "novo", "credit": "", "sourceUrl": "", "alt": a})
        assert service.edit_cover(post["id"], "quero uma capa")["image"]["hash"] == "novo"

    def test_pedido_vazio_recusa(self, bucket):
        post = self._post(bucket)
        with pytest.raises(service.CoverEditError, match="o que você quer mudar"):
            service.edit_cover(post["id"], "   ")

    def test_ia_sem_imagem_mantem_a_capa_atual(self, monkeypatch, bucket):
        post = self._post(bucket)
        capa = media.store_image(_png(), provider="runware", alt="capa")
        store.update_post(post["id"], {"image": capa})
        monkeypatch.setattr(gemini, "cover_instruction", lambda *a: "cena nova")
        monkeypatch.setattr(images, "edit_image", lambda *a, **kw: None)
        with pytest.raises(service.CoverEditError, match="capa atual foi mantida"):
            service.edit_cover(post["id"], "mude o fundo")
        assert store.get_post(post["id"])["image"]["hash"] == capa["hash"]

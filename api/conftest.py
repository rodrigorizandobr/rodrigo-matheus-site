"""Shared fixtures. Keeps every test off the network, off GCS and off the real cache file."""

import os
import sys
from pathlib import Path

import pytest

# server.py reads REFRESH_KEY into a module-level constant at import time,
# so it has to be set before the import below.
os.environ.setdefault("REFRESH_KEY", "test-refresh-key")
os.environ.setdefault("GITHUB_TOKEN", "test-token")

sys.path.insert(0, str(Path(__file__).parent))

import server  # noqa: E402
from blog import claude, gemini, images, runware, service  # noqa: E402
from guard import appcheck, web as guard_web  # noqa: E402
from guard.ratelimit import Limiter  # noqa: E402


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    """No GCS, no shared cache file, no leaked i18n memo between tests."""
    # quem rodou `source .env` não pode mandar teste de Gemini para o Claude por acidente
    monkeypatch.setattr(claude, "API_KEY", "")
    monkeypatch.setattr(gemini, "LLM_CHOICE", "")
    monkeypatch.setattr(gemini, "TEXT_PROVIDER", "")
    monkeypatch.setattr(runware, "API_KEY", "")
    # idem para a capa: com a chave do Runware no ambiente, teste de Gemini iria para o Runware
    monkeypatch.setattr(images, "RUNWARE_KEY", "")
    monkeypatch.setattr(images, "PROVIDER_CHOICE", "")
    # a prova do navegador fica DESLIGADA na suíte (as rotas são testadas pelo que fazem); quem testa
    # a portaria liga de volta (tests/test_guard_web.py). Os limites nascem zerados a cada teste.
    monkeypatch.setattr(appcheck, "MODE", "off")
    monkeypatch.setattr(guard_web, "_browser", Limiter(*guard_web.BROWSER_LIMIT))
    monkeypatch.setattr(guard_web, "_account", Limiter(*guard_web.ACCOUNT_LIMIT))
    monkeypatch.setattr(server, "_gcs_blob", lambda *a, **kw: None)
    monkeypatch.setattr(server, "CACHE_FILE", tmp_path / "github_cache.json")
    monkeypatch.setattr(server, "REFRESH_KEY", "test-refresh-key")
    monkeypatch.setattr(server, "_i18n_cache", {})
    # service.tick() espera de verdade (1-15 min) antes de agir — sem isso, um teste
    # que bate o tick real travaria o suite por minutos. Um teste que precisa checar
    # a espera sobrescreve isto com seu próprio monkeypatch.
    monkeypatch.setattr(service.time, "sleep", lambda *_: None)


@pytest.fixture
def client():
    server.app.config["TESTING"] = True
    return server.app.test_client()


@pytest.fixture
def cached(monkeypatch):
    """Install a known cache payload so /api/data never rebuilds."""
    payload = {
        "ts": 1_700_000_000.0,
        "repos": [
            {
                "name": "rodrigo-matheus-site",
                "html_url": "https://github.com/rodrigorizandobr/rodrigo-matheus-site",
                "description": "portfolio",
                "language": "Python",
                "topics": ["portfolio"],
                "stargazers_count": 3,
                "forks_count": 0,
                "pushed_at": "2026-04-16T08:34:00Z",
                "sparkline": {"days": [0] * 27 + [2], "commits": 2},
                "commits": [{"sha": "bc22b09", "date": "2026-04-16T08:34:00Z", "message": "page blog"}],
            }
        ],
    }
    monkeypatch.setattr(server, "_read_cache", lambda: payload)
    return payload

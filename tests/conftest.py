from __future__ import annotations

from pathlib import Path

import pytest

from ai_quota_monitor.providers import gemini


@pytest.fixture(autouse=True)
def _isolate_agy_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Aísla la caché TTL de agy y rutas locales de Antigravity en todos los tests.

    Evita que cualquier test lea o escriba en `~/.cache/ai-quota-monitor/agy-usage-cache.json`
    o dependa de los mtime reales bajo `~/.gemini`.
    """
    monkeypatch.setattr(gemini, "AGY_USAGE_CACHE_JSON", tmp_path / "agy-usage-cache.json")
    monkeypatch.setattr(gemini, "GEMINI_DIR", tmp_path / ".gemini")
    monkeypatch.setattr(gemini, "ANTIGRAVITY_DIR", tmp_path / ".local" / "share" / "antigravity")
    monkeypatch.delenv("AI_QUOTA_FORCE_AGY", raising=False)
    return tmp_path

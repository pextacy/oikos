import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Each test gets its own data dir and no network connectors / LLM."""
    cfg = json.loads((ROOT / "config" / "oikos.json").read_text())
    cfg["data_dir"] = str(tmp_path / "data")
    cfg["gateway"]["list_url"] = "http://127.0.0.1:9/none"
    for k in ("box", "pinecone", "apify"):
        cfg[k]["mode"] = "local"
    cfg["ollama"]["mode"] = "off"
    p = tmp_path / "oikos.json"
    p.write_text(json.dumps(cfg))
    monkeypatch.setenv("OIKOS_CONFIG", str(p))
    for k in list(os.environ):
        if k.startswith("OIKOS_") and k != "OIKOS_CONFIG":
            monkeypatch.delenv(k)

    from oikos import config, gateway, llm, store
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    config.load.cache_clear()
    store.reset_connection()
    gateway._discovered = {}
    llm._backend_cache.clear()
    yield
    store.reset_connection()
    config.load.cache_clear()
    llm._backend_cache.clear()

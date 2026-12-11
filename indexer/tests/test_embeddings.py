"""Tokenizer load stays offline and any other download has a deadline."""

import tiktoken
from src import embeddings


def test_cl100k_loads_from_the_vendored_file(monkeypatch, tmp_path):
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))

    def refuse(url, **kwargs):
        raise AssertionError(f"unexpected download of {url}")

    monkeypatch.setattr(embeddings.requests, "get", refuse)
    tiktoken.registry.ENCODINGS.pop("cl100k_base", None)
    encoding = embeddings._encoding("Qwen/Qwen3-Embedding-4B")
    assert encoding.name == "cl100k_base"
    assert encoding.encode("城投")


def test_other_encoding_download_has_a_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    seen = {}

    def fake_get(url, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise RuntimeError("stop")

    monkeypatch.setattr(embeddings.requests, "get", fake_get)

    def fetch(_model):
        embeddings.requests.get("https://example.invalid/encoding")
        raise KeyError("unused")

    monkeypatch.setattr(tiktoken, "encoding_for_model", fetch)
    try:
        embeddings._encoding("gpt-4")
    except RuntimeError as exc:
        assert str(exc) == "stop"
    else:
        raise AssertionError("the download was not attempted")
    assert seen["timeout"] == embeddings.ENCODING_TIMEOUT_S

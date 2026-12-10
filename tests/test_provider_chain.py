"""PUKU first, Gemini second, parser last: the provider chain in app/compiler.py."""
import asyncio

import httpx
import pytest

from app import compiler

TEXT = "If the amount is more than 777 Taka, hold it for the analysts with no fraud reason and keep checking the rest."
GOOD = {"when": {"fact": "event.amount", "op": "gt", "value": 777},
        "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False}


class Fake(compiler.Provider):
    def __init__(self, name, behaviour):
        super().__init__(name, "openai", "k", "http://x", ["m"], [])
        self.behaviour, self.calls = behaviour, 0

    async def ask(self, model, text, feedback):
        self.calls += 1
        if self.behaviour == "offline":
            raise httpx.ConnectError("TLS handshake failure")
        if self.behaviour == "unauthorized":
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("401", request=req, response=httpx.Response(401, request=req))
        return GOOD


@pytest.fixture
def chain(monkeypatch):
    def make(*providers):
        monkeypatch.setattr(compiler, "PROVIDERS", list(providers))
        compiler._cache.pop(compiler._h(TEXT), None)
        return providers
    yield make
    compiler._cache.pop(compiler._h(TEXT), None)


def run(coro):
    return asyncio.run(coro)


def test_puku_works_gemini_not_used(chain):
    puku, gemini = chain(Fake("puku", "ok"), Fake("gemini", "ok"))
    assert run(compiler.compile_text(TEXT)) == GOOD
    assert (puku.calls, gemini.calls) == (1, 0)


def test_puku_offline_falls_to_gemini_and_is_skipped_next_time(chain):
    puku, gemini = chain(Fake("puku", "offline"), Fake("gemini", "ok"))

    async def body():
        assert await compiler.compile_text(TEXT) == GOOD
        assert (puku.calls, gemini.calls) == (1, 1)
        assert not puku.available() and gemini.available()
        compiler._cache.pop(compiler._h(TEXT), None)
        assert await compiler.compile_text(TEXT) == GOOD
        assert (puku.calls, gemini.calls) == (1, 2)       # PUKU skipped during cooldown
        puku.down_until = 0.0                              # cooldown over: PUKU tried again
        puku.behaviour = "ok"
        compiler._cache.pop(compiler._h(TEXT), None)
        assert await compiler.compile_text(TEXT) == GOOD
        assert (puku.calls, gemini.calls) == (2, 2)
    run(body())


def test_rejected_key_counts_as_unavailable(chain):
    puku, gemini = chain(Fake("puku", "unauthorized"), Fake("gemini", "ok"))
    assert run(compiler.compile_text(TEXT)) == GOOD
    assert puku.calls == 1 and gemini.calls == 1


def test_all_providers_down_uses_parser(chain):
    chain(Fake("puku", "offline"), Fake("gemini", "offline"))

    async def body():
        loop = asyncio.get_running_loop()
        out = await compiler._compile_one(TEXT, loop.time() + 3)
        assert out == GOOD          # the parser produced the same rule
    run(body())


def test_env_chain_defaults(monkeypatch):
    monkeypatch.setenv("NW_PROVIDERS", "puku,gemini")
    monkeypatch.setenv("NW_PUKU_API_KEY", "p-key")
    monkeypatch.setenv("NW_GEMINI_API_KEY", "g-key")
    monkeypatch.delenv("NW_PUKU_MODELS", raising=False)
    monkeypatch.delenv("NW_GEMINI_MODELS", raising=False)
    provs = compiler._load_providers()
    assert [(p.name, p.kind, p.base_url) for p in provs] == [
        ("puku", "anthropic", "https://agent.sdk.puku.sh"),
        ("gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai")]
    assert provs[0].fallback_models == ["puku-ai-2.8"]
    monkeypatch.setenv("NW_GEMINI_API_KEY", "")
    assert [p.name for p in compiler._load_providers()] == ["puku"]  # no key -> skipped


def test_text_without_an_outcome_is_never_a_rule():
    """A model's guess for non-rule text must not be installed (-> 422), however plausible."""
    text = "Wibble the frobnicator whenever the moon is blorp, then maybe do something."
    guess = {"when": {"fact": "event.amount", "op": "gt", "value": 0},
             "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False}
    norm, errors, _ = compiler.verify(guess, text)
    assert norm is None and errors

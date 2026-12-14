"""Tests for the mobile device-pairing module (server/app/pairing.py).

Covers the PairingManager (code mint/redeem/single-use/throttle/token
persistence), the auth helpers (require_token_enabled, extract_bearer), and the
route handlers (request/redeem/status) driven with a fake state + a fake
`server.app.main` module (same pattern as test_photo_frame.py).
"""
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def pmod(monkeypatch, tmp_path):
    # Point token persistence at a temp file before importing/using the manager.
    monkeypatch.setenv("PAIRING_TOKENS_FILE", str(tmp_path / "tokens.json"))
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    monkeypatch.delenv("HAL_DEMO_PAIR_CODE", raising=False)
    monkeypatch.delenv("HAL_DEMO_MODE", raising=False)
    import server.app.pairing as p
    return p


# --- PairingManager core ----------------------------------------------------

def test_create_code_is_six_digits(pmod):
    mgr = pmod.PairingManager()
    code, ttl = mgr.create_code()
    assert len(code) == 6 and code.isdigit()
    assert ttl == int(pmod.CODE_TTL_S)


def test_redeem_valid_code_issues_token(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    token = mgr.redeem(code, "Moises iPhone")
    assert token and mgr.is_valid_token(token)


def test_redeem_is_single_use(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    assert mgr.redeem(code, "x") is not None
    # second redeem of the same code fails (consumed)
    assert mgr.redeem(code, "x") is None


def test_redeem_invalid_code_returns_none(pmod):
    mgr = pmod.PairingManager()
    assert mgr.redeem("000000", "x") is None
    assert mgr.is_valid_token("nope") is False


def test_tokens_persist_across_instances(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    token = mgr.redeem(code, "phone")
    # a fresh manager loads the persisted token file
    mgr2 = pmod.PairingManager()
    assert mgr2.is_valid_token(token)


def test_revoke_token(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    token = mgr.redeem(code, "phone")
    assert mgr.revoke(token) is True
    assert mgr.is_valid_token(token) is False
    assert mgr.revoke(token) is False


def test_throttle_blocks_after_max_attempts(pmod):
    mgr = pmod.PairingManager()
    # first MAX_REDEEM_ATTEMPTS are allowed, then throttled
    for _ in range(pmod.MAX_REDEEM_ATTEMPTS):
        assert mgr.throttled() is False
    assert mgr.throttled() is True


# --- helpers ----------------------------------------------------------------

def test_require_token_enabled_env(monkeypatch, pmod):
    monkeypatch.setenv("HAL_REQUIRE_TOKEN", "1")
    assert pmod.require_token_enabled() is True
    monkeypatch.setenv("HAL_REQUIRE_TOKEN", "off")
    assert pmod.require_token_enabled() is False
    monkeypatch.delenv("HAL_REQUIRE_TOKEN", raising=False)
    assert pmod.require_token_enabled() is False


def test_extract_bearer(pmod):
    req = SimpleNamespace(headers={"authorization": "Bearer abc123"})
    assert pmod.extract_bearer(req) == "abc123"
    assert pmod.extract_bearer(SimpleNamespace(headers={})) is None
    assert pmod.extract_bearer(SimpleNamespace(headers={"authorization": "Basic x"})) is None


# --- route handlers ---------------------------------------------------------

def _fake_state():
    state = SimpleNamespace()
    state.pairing = None  # set by caller
    state.audio_websocket = None
    state.ui_clients = set()
    return state


@pytest.fixture
def fake_main(monkeypatch, pmod):
    """Install a fake server.app.main so pairing's late imports resolve to a
    controllable _get_state + broadcast_to_ui."""
    state = _fake_state()
    state.pairing = pmod.PairingManager()
    fake = SimpleNamespace(
        _get_state=lambda app: state,
        broadcast_to_ui=AsyncMock(),
    )
    monkeypatch.setitem(sys.modules, "server.app.main", fake)
    return SimpleNamespace(state=state, broadcast=fake.broadcast_to_ui)


@pytest.mark.asyncio
async def test_pair_request_returns_code_and_broadcasts(pmod, fake_main):
    req = SimpleNamespace(app=SimpleNamespace())
    out = await pmod.pair_request(req)
    assert len(out["code"]) == 6 and out["expires_in"] == int(pmod.CODE_TTL_S)
    # show_pairing_code was broadcast to the display
    types = [c.args[1]["type"] for c in fake_main.broadcast.await_args_list]
    assert "show_pairing_code" in types


@pytest.mark.asyncio
async def test_pair_redeem_roundtrip(pmod, fake_main):
    req = SimpleNamespace(app=SimpleNamespace())
    code, _ = fake_main.state.pairing.create_code()
    out = await pmod.pair_redeem(req, pmod.RedeemRequest(code=code, device_name="iPhone"))
    assert "token" in out and fake_main.state.pairing.is_valid_token(out["token"])
    # gateway_url is always present (empty when HAL_GATEWAY_URL is unset) so the
    # app can store it for away-from-home failover.
    assert "gateway_url" in out


@pytest.mark.asyncio
async def test_pair_redeem_includes_gateway_url(pmod, fake_main, monkeypatch):
    monkeypatch.setenv("HAL_GATEWAY_URL", "https://pal.example.com")
    code, _ = fake_main.state.pairing.create_code()
    out = await pmod.pair_redeem(SimpleNamespace(app=SimpleNamespace()),
                                 pmod.RedeemRequest(code=code, device_name="iPhone"))
    assert out["gateway_url"] == "https://pal.example.com"


@pytest.mark.asyncio
async def test_pair_redeem_invalid_is_400(pmod, fake_main):
    req = SimpleNamespace(app=SimpleNamespace())
    resp = await pmod.pair_redeem(req, pmod.RedeemRequest(code="999999"))
    assert resp.status_code == 400
    assert json.loads(resp.body)["error"] == "invalid_or_expired"


def test_revoke_by_device_name(pmod):
    mgr = pmod.PairingManager()
    for nm in ("iPhone", "iPhone", "Pixel"):
        code, _ = mgr.create_code()
        mgr.redeem(code, nm)
    assert mgr.revoke_by_device_name("iphone") == 2     # case-insensitive, both
    assert mgr.revoke_by_device_name("iphone") == 0     # already gone
    assert len(mgr.list_devices()) == 1                 # Pixel remains


def test_list_devices_never_exposes_full_token(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    token = mgr.redeem(code, "Pixel")
    devs = mgr.list_devices()
    assert len(devs) == 1
    d = devs[0]
    assert d["device_name"] == "Pixel"
    assert d["token_prefix"] == token[:6]
    assert token not in str(d)                          # full token never leaks


@pytest.mark.asyncio
async def test_pair_devices_and_revoke_routes(pmod, fake_main):
    code, _ = fake_main.state.pairing.create_code()
    token = fake_main.state.pairing.redeem(code, "iPhone")
    req = SimpleNamespace(app=SimpleNamespace())

    listed = await pmod.pair_devices(req)
    assert listed["devices"][0]["device_name"] == "iPhone"
    assert token not in str(listed)                     # full secret never leaks
    assert listed["devices"][0]["token_prefix"] == token[:6]

    out = await pmod.pair_revoke(req, pmod.RevokeRequest(device_name="iPhone"))
    assert out == {"revoked": 1}
    assert fake_main.state.pairing.is_valid_token(token) is False

    bad = await pmod.pair_revoke(req, pmod.RevokeRequest())
    assert bad.status_code == 400


# --- push tokens ------------------------------------------------------------

def test_set_and_query_push_token(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "Pixel")
    assert mgr.set_push_token(token, "fcm", "fcm-abc") is True
    assert mgr.push_targets() == [(token, "fcm", "fcm-abc")]
    dev = mgr.list_devices()[0]
    assert dev["has_push"] is True and "fcm-abc" not in str(dev)  # token never leaks


def test_set_push_token_unknown_token(pmod):
    assert pmod.PairingManager().set_push_token("nope", "apns", "x") is False


def test_clear_push_token(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "iPhone")
    mgr.set_push_token(token, "apns", "apns-tok")
    mgr.clear_push_token(token)
    assert mgr.push_targets() == []
    assert mgr.list_devices()[0]["has_push"] is False


def test_set_push_token_dedups_across_pairing_entries(pmod):
    # A re-paired device re-registers the SAME push token under a new pairing
    # token; the stale entry must lose it so dispatch doesn't double-notify.
    mgr = pmod.PairingManager()
    old = mgr.redeem(mgr.create_code()[0], "Pixel")
    new = mgr.redeem(mgr.create_code()[0], "Pixel")
    mgr.set_push_token(old, "fcm", "fcm-dup")
    mgr.set_push_token(new, "fcm", "fcm-dup")
    assert mgr.push_targets() == [(new, "fcm", "fcm-dup")]


def test_push_token_persists_across_instances(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "phone")
    mgr.set_push_token(token, "fcm", "fcm-xyz")
    mgr2 = pmod.PairingManager()                    # reload from disk (schemaless)
    assert mgr2.push_targets() == [(token, "fcm", "fcm-xyz")]


@pytest.mark.asyncio
async def test_push_register_route(pmod, fake_main):
    pairing = fake_main.state.pairing
    token = pairing.redeem(pairing.create_code()[0], "Pixel")
    ok = await pmod.pair_push_register(
        SimpleNamespace(app=SimpleNamespace(), headers={"authorization": f"Bearer {token}"}),
        pmod.PushRegisterRequest(platform="android", push_token="fcm-xyz"))
    assert ok == {"status": "ok", "service": "fcm"}
    assert pairing.push_targets() == [(token, "fcm", "fcm-xyz")]
    # missing token -> 401
    bad = await pmod.pair_push_register(
        SimpleNamespace(app=SimpleNamespace(), headers={}),
        pmod.PushRegisterRequest(platform="ios", push_token="x"))
    assert bad.status_code == 401
    # unknown platform -> 400
    bad2 = await pmod.pair_push_register(
        SimpleNamespace(app=SimpleNamespace(), headers={"authorization": f"Bearer {token}"}),
        pmod.PushRegisterRequest(platform="symbian", push_token="x"))
    assert bad2.status_code == 400


@pytest.mark.asyncio
async def test_push_register_is_noop_in_demo_mode(pmod, fake_main, monkeypatch):
    """The public demo holds no push creds and must not accumulate installers'
    device tokens: accept the call but store nothing."""
    monkeypatch.setenv("HAL_DEMO_MODE", "1")
    pairing = fake_main.state.pairing
    token = pairing.redeem(pairing.create_code()[0], "iPhone")
    ok = await pmod.pair_push_register(
        SimpleNamespace(app=SimpleNamespace(), headers={"authorization": f"Bearer {token}"}),
        pmod.PushRegisterRequest(platform="ios", push_token="apns-demo"))
    assert ok == {"status": "ok", "service": "apns", "stored": False}
    assert pairing.push_targets() == []          # nothing stored
    assert pairing.list_devices()[0]["has_push"] is False


@pytest.mark.asyncio
async def test_pair_status_valid_and_invalid(pmod, fake_main):
    code, _ = fake_main.state.pairing.create_code()
    token = fake_main.state.pairing.redeem(code, "x")
    ok = await pmod.pair_status(SimpleNamespace(app=SimpleNamespace(),
                                                headers={"authorization": f"Bearer {token}"}))
    assert ok == {"valid": True, "device_name": "x"}
    bad = await pmod.pair_status(SimpleNamespace(app=SimpleNamespace(), headers={}))
    assert bad.status_code == 401


def test_rename(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "iPhone")
    assert mgr.rename(token, "  Kitchen  ") is True
    assert mgr.device_name(token) == "Kitchen"      # trimmed
    assert mgr.rename(token, "") is False           # empty rejected
    assert mgr.device_name(token) == "Kitchen"      # unchanged
    assert mgr.rename("nope", "X") is False          # unknown token


@pytest.mark.asyncio
async def test_pair_rename_endpoint(pmod, fake_main):
    token = fake_main.state.pairing.redeem(fake_main.state.pairing.create_code()[0], "iPhone")
    out = await pmod.pair_rename(
        SimpleNamespace(app=SimpleNamespace(), headers={"authorization": f"Bearer {token}"}),
        pmod.RenameRequest(name="Maria's phone"))
    assert out == {"ok": True, "device_name": "Maria's phone"}
    assert fake_main.state.pairing.device_name(token) == "Maria's phone"
    # unauthorized
    bad = await pmod.pair_rename(SimpleNamespace(app=SimpleNamespace(), headers={}),
                                 pmod.RenameRequest(name="x"))
    assert bad.status_code == 401


# --- Scoped tokens (watch enrollment) ----------------------------------------

def test_redeemed_token_has_full_scope(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "iPhone")
    assert mgr.token_scope(token) == "full"
    assert mgr.scope_allows(token, "command")
    assert mgr.scope_allows(token, "ws_ui")           # full = unrestricted
    assert mgr.scope_allows(token, "cloud_llm")


def test_legacy_token_without_scope_field_is_full(pmod):
    # Tokens issued before scopes existed have no "scope" key — treated as full.
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "old phone")
    del mgr._tokens[token]["scope"]
    assert mgr.token_scope(token) == "full"
    assert mgr.scope_allows(token, "ws_ui")


def test_derive_mints_scoped_child(pmod):
    mgr = pmod.PairingManager()
    parent = mgr.redeem(mgr.create_code()[0], "iPhone")
    child = mgr.derive(parent, "watch", "Apple Watch")
    assert child and child != parent
    assert mgr.is_valid_token(child)
    assert mgr.token_scope(child) == "watch"
    # the stored entry references the parent by PREFIX only, never the secret
    assert mgr._tokens[child]["derived_from"] == parent[:6]
    assert parent not in str(mgr._tokens[child])
    # persisted: a fresh manager loads it with the scope intact
    mgr2 = pmod.PairingManager()
    assert mgr2.token_scope(child) == "watch"


def test_watch_scope_permission_matrix(pmod):
    mgr = pmod.PairingManager()
    parent = mgr.redeem(mgr.create_code()[0], "iPhone")
    watch = mgr.derive(parent, "watch", "Apple Watch")
    # allowed
    assert mgr.scope_allows(watch, "command")
    assert mgr.scope_allows(watch, "pair_status")
    assert mgr.scope_allows(watch, "push_register")
    # denied
    assert not mgr.scope_allows(watch, "ws_ui")
    assert not mgr.scope_allows(watch, "cloud_llm")
    assert not mgr.scope_allows(watch, "anything_else")
    # invalid/absent tokens deny everything
    assert not mgr.scope_allows("nope", "command")
    assert not mgr.scope_allows(None, "command")


def test_derive_rejects_bad_parents_and_scopes(pmod):
    mgr = pmod.PairingManager()
    parent = mgr.redeem(mgr.create_code()[0], "iPhone")
    watch = mgr.derive(parent, "watch", "Apple Watch")
    assert mgr.derive("invalid-token", "watch", "w") is None    # unknown parent
    assert mgr.derive(None, "watch", "w") is None
    assert mgr.derive(watch, "watch", "w2") is None             # no chaining
    assert mgr.derive(parent, "full", "evil") is None           # full not derivable
    assert mgr.derive(parent, "banana", "w") is None            # unknown scope


def test_unknown_scope_fails_closed(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "phone")
    mgr._tokens[token]["scope"] = "mystery"     # e.g. config from a newer version
    assert not mgr.scope_allows(token, "command")
    assert not mgr.scope_allows(token, "ws_ui")


def test_derived_token_revocable_independently(pmod):
    mgr = pmod.PairingManager()
    parent = mgr.redeem(mgr.create_code()[0], "iPhone")
    watch = mgr.derive(parent, "watch", "Apple Watch")
    assert mgr.revoke(watch) is True
    assert not mgr.is_valid_token(watch)
    assert mgr.is_valid_token(parent)           # parent untouched


def test_list_devices_includes_scope(pmod):
    mgr = pmod.PairingManager()
    parent = mgr.redeem(mgr.create_code()[0], "iPhone")
    mgr.derive(parent, "watch", "Apple Watch")
    by_name = {d["device_name"]: d for d in mgr.list_devices()}
    assert by_name["iPhone"]["scope"] == "full"
    assert by_name["Apple Watch"]["scope"] == "watch"


@pytest.mark.asyncio
async def test_pair_derive_route(pmod, fake_main, monkeypatch):
    monkeypatch.setenv("HAL_GATEWAY_URL", "https://pal.example")
    pairing = fake_main.state.pairing
    parent = pairing.redeem(pairing.create_code()[0], "iPhone")

    ok = await pmod.pair_derive(
        SimpleNamespace(app=SimpleNamespace(),
                        headers={"authorization": f"Bearer {parent}"}),
        pmod.DeriveRequest(scope="watch", device_name="Apple Watch"))
    assert ok["scope"] == "watch"
    assert ok["gateway_url"] == "https://pal.example"   # watch learns the failover base
    assert pairing.token_scope(ok["token"]) == "watch"

    # no bearer -> 401
    bad = await pmod.pair_derive(
        SimpleNamespace(app=SimpleNamespace(), headers={}),
        pmod.DeriveRequest())
    assert bad.status_code == 401
    # a scoped (watch) bearer cannot derive -> 401
    bad2 = await pmod.pair_derive(
        SimpleNamespace(app=SimpleNamespace(),
                        headers={"authorization": f"Bearer {ok['token']}"}),
        pmod.DeriveRequest())
    assert bad2.status_code == 401
    # full bearer + unknown scope -> 400
    bad3 = await pmod.pair_derive(
        SimpleNamespace(app=SimpleNamespace(),
                        headers={"authorization": f"Bearer {parent}"}),
        pmod.DeriveRequest(scope="banana"))
    assert bad3.status_code == 400


@pytest.mark.asyncio
async def test_watch_token_can_use_status_and_push_register(pmod, fake_main):
    """The watch's whole allowlist besides /api/command: validity probe +
    push registration must accept a watch-scoped bearer."""
    pairing = fake_main.state.pairing
    parent = pairing.redeem(pairing.create_code()[0], "iPhone")
    watch = pairing.derive(parent, "watch", "Apple Watch")

    ok = await pmod.pair_status(SimpleNamespace(
        app=SimpleNamespace(), headers={"authorization": f"Bearer {watch}"}))
    assert ok == {"valid": True, "device_name": "Apple Watch"}

    reg = await pmod.pair_push_register(
        SimpleNamespace(app=SimpleNamespace(),
                        headers={"authorization": f"Bearer {watch}"}),
        pmod.PushRegisterRequest(platform="ios", push_token="watch-apns-tok"))
    assert reg == {"status": "ok", "service": "apns"}


# --- scoped redeem (watch self-enrollment) -----------------------------------

def test_redeem_with_watch_scope(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    token = mgr.redeem(code, "Pixel Watch 3", scope="watch")
    assert token and mgr.token_scope(token) == "watch"
    assert mgr.scope_allows(token, "command")
    assert not mgr.scope_allows(token, "ws_ui")


def test_redeem_defaults_to_full(pmod):
    mgr = pmod.PairingManager()
    token = mgr.redeem(mgr.create_code()[0], "iPhone")
    assert mgr.token_scope(token) == "full"


def test_redeem_rejects_unknown_scope(pmod):
    mgr = pmod.PairingManager()
    code, _ = mgr.create_code()
    assert mgr.redeem(code, "x", scope="superuser") is None
    # the code is NOT consumed when the scope was invalid (pre-check)
    assert mgr.redeem(code, "x", scope="watch") is not None


@pytest.mark.asyncio
async def test_pair_redeem_route_scope(pmod, fake_main):
    pairing = fake_main.state.pairing
    code, _ = pairing.create_code()
    out = await pmod.pair_redeem(SimpleNamespace(app=SimpleNamespace()),
                                 pmod.RedeemRequest(code=code, device_name="Watch", scope="watch"))
    assert out["scope"] == "watch"
    assert pairing.token_scope(out["token"]) == "watch"
    # unknown scope -> 400
    code2, _ = pairing.create_code()
    bad = await pmod.pair_redeem(SimpleNamespace(app=SimpleNamespace()),
                                 pmod.RedeemRequest(code=code2, device_name="x", scope="root"))
    assert bad.status_code == 400


# --- Standing demo pair code (App Store review instance) ---------------------
# HAL_DEMO_PAIR_CODE lets the public demo server accept a fixed code that always
# redeems to the SAME long-lived full token. Unset in every real deployment.

def test_demo_pair_code_env_default_off(pmod, monkeypatch):
    monkeypatch.delenv("HAL_DEMO_PAIR_CODE", raising=False)
    assert pmod.demo_pair_code() is None
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "000000")
    assert pmod.demo_pair_code() == "000000"
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "   ")   # blank -> disabled
    assert pmod.demo_pair_code() is None


def test_demo_code_off_by_default_is_invalid(pmod):
    # With no HAL_DEMO_PAIR_CODE, "000000" is just an unknown random code.
    mgr = pmod.PairingManager()
    assert mgr.redeem("000000", "x") is None


def test_demo_code_issues_unique_full_tokens(pmod, monkeypatch):
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "000000")
    mgr = pmod.PairingManager()
    t1 = mgr.redeem("000000", "App Review")
    t2 = mgr.redeem("000000", "A Different Reviewer")
    # UNIQUE per device: satellite_ws is keyed by token (one live socket per
    # token), so a shared token would evict concurrent demo devices.
    assert t1 and t2 and t1 != t2
    assert mgr.is_valid_token(t1) and mgr.is_valid_token(t2)
    assert mgr.token_scope(t1) == "full" and mgr.token_scope(t2) == "full"
    assert all(m.get("demo") for m in mgr._tokens.values())


def test_demo_tokens_capped(pmod, monkeypatch):
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "000000")
    mgr = pmod.PairingManager()
    for _ in range(pmod._DEMO_TOKEN_CAP + 12):
        mgr.redeem("000000", "x")
    assert sum(1 for m in mgr._tokens.values() if m.get("demo")) == pmod._DEMO_TOKEN_CAP


def test_demo_token_persists_across_instances(pmod, monkeypatch):
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "000000")
    mgr = pmod.PairingManager()
    t1 = mgr.redeem("000000", "App Review")
    # A fresh manager loads the persisted token; it stays valid, and a new
    # redeem mints a DIFFERENT valid token.
    mgr2 = pmod.PairingManager()
    assert mgr2.is_valid_token(t1)
    t2 = mgr2.redeem("000000", "App Review")
    assert t2 != t1 and mgr2.is_valid_token(t2)


def test_demo_code_does_not_disturb_normal_codes(pmod, monkeypatch):
    monkeypatch.setenv("HAL_DEMO_PAIR_CODE", "000000")
    mgr = pmod.PairingManager()
    # A normal random code still works and stays single-use.
    code, _ = mgr.create_code()
    assert code != "000000"           # astronomically unlikely, guards the test
    tok = mgr.redeem(code, "phone")
    assert tok is not None and mgr.token_scope(tok) == "full"
    assert not mgr._tokens[tok].get("demo")
    assert mgr.redeem(code, "phone") is None    # consumed


def test_demo_mode_env(pmod, monkeypatch):
    monkeypatch.delenv("HAL_DEMO_MODE", raising=False)
    assert pmod.demo_mode() is False
    monkeypatch.setenv("HAL_DEMO_MODE", "1")
    assert pmod.demo_mode() is True
    monkeypatch.setenv("HAL_DEMO_MODE", "off")
    assert pmod.demo_mode() is False


@pytest.mark.asyncio
async def test_a_re_paired_install_stays_whose_it_was(pmod, fake_main, tmp_path):
    """The same app install pairs again (its token was lost): it registers the
    same push token, and takes over the old pairing's person."""
    from server.app.people import People
    pairing = fake_main.state.pairing
    ppl = fake_main.state.people = People(str(tmp_path / "people.json"))
    papa = ppl.add("Papa", admin=True)
    old = pairing.redeem(pairing.create_code()[0], "iPhone")
    ppl.assign(pairing.public_id(old), papa)

    async def register(tok, push):
        return await pmod.pair_push_register(
            SimpleNamespace(app=SimpleNamespace(), headers={"authorization": f"Bearer {tok}"}),
            pmod.PushRegisterRequest(platform="ios", push_token=push))
    await register(old, "apns-1")
    new = pairing.redeem(pairing.create_code()[0], "iPhone")
    assert ppl.owner_of(pairing.public_id(new)) is None
    await register(new, "apns-1")
    assert ppl.owner_of(pairing.public_id(new)) == papa
    assert ppl.owner_of(pairing.public_id(old)) is None          # the stale pairing is the household's
    # a different install (another push token) inherits nothing
    other = pairing.redeem(pairing.create_code()[0], "iPad")
    await register(other, "apns-2")
    assert ppl.owner_of(pairing.public_id(other)) is None


def test_carry_over_never_overrides_an_assignment(tmp_path):
    from server.app.people import People
    ppl = People(str(tmp_path / "people.json"))
    papa, mama = ppl.add("Papa", admin=True), ppl.add("Mama")
    ppl.assign("a" * 16, papa)
    ppl.assign("b" * 16, mama)
    assert ppl.carry_over(["a" * 16], "b" * 16) is None
    assert ppl.owner_of("b" * 16) == mama and ppl.owner_of("a" * 16) == papa
    assert ppl.carry_over(["c" * 16], "d" * 16) is None


def test_last_used_is_recorded_but_not_written_on_every_request(pmod, monkeypatch):
    mgr = pmod.PairingManager()
    tok = mgr.redeem(mgr.create_code()[0], "Duo")
    saves = []
    monkeypatch.setattr(mgr, "_save", lambda: saves.append(1))
    now = [1_900_000_000.0]
    monkeypatch.setattr(pmod.time, "time", lambda: now[0])
    assert mgr.is_valid_token(tok) and mgr.is_valid_token(tok)
    assert len(saves) == 1 and mgr.list_devices()[0]["last_seen"] == now[0]
    now[0] += mgr.SEEN_SAVE_S + 1
    assert mgr.is_valid_token(tok)
    assert len(saves) == 2
    assert not mgr.is_valid_token("nope") and not mgr.is_valid_token(None)

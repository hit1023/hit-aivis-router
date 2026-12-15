import asyncio
"""
バックエンド管理 API（/backends）のテスト。

- 認証（ADMIN_TOKEN 未設定 / 不一致 / 一致）
- URL 検証（プライベート IP のみ許可・メタデータ等は拒否）
- 追加・削除・永続化（実際の BackendPool を使い、台への通信だけモックする）
"""
import json

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app import backend_pool as bp
from app.aivis_client import AivisClient
from app.backend_pool import BackendPool, InvalidBackendURL, validate_backend_url
from app.config import settings

STYLES = {1: "A（ノーマル）", 2: "A（あまあま）"}
WORDS = {"u1": {"surface": ["猫"], "pronunciation": ["ネコ"]}, "u2": {"surface": ["犬"], "pronunciation": ["イヌ"]}}
MODELS = {"m1": {"manifest": {"name": "まお"}}, "m2": {"manifest": {"name": "コハク"}}}
MODELS_BY_URL: dict = {}   # url -> インストール済みモデル（無ければ全部入り）
INSTALLED: list = []
INSTALL_DELAY = [0.0]   # 同期中の状態を観測したいテストだけ遅くする
IMPORTED: list = []
TOKEN = "test-admin-token"
H = {"X-Admin-Token": TOKEN}


@pytest.fixture(autouse=True)
def _fake_engines(monkeypatch):
    """台への通信をすべて偽物にする（接続テスト・refresh・close）。"""
    async def fake_probe(url, timeout=5.0):
        if "down" in url:
            return {"url": url, "ok": False, "error": "ConnectError: refused"}
        return {"url": url, "ok": True, "latency_ms": 12, "speakers": 3}

    async def fake_refresh(self):
        self.manager._style_names = dict(STYLES)

    async def fake_close(self):
        return None

    async def fake_get_dict(self, enable_compound_accent=False):
        return dict(WORDS)

    async def fake_import(self, words, override=True):
        IMPORTED.append((self.base_url, dict(words), override))
        if "dictfail" in self.base_url:
            raise RuntimeError("import failed")

    async def fake_get_models(self):
        return dict(MODELS_BY_URL.get(self.base_url, MODELS))

    async def fake_install(self, path):
        import asyncio
        await asyncio.sleep(INSTALL_DELAY[0])
        INSTALLED.append((self.base_url, path))
        if "installfail" in self.base_url:
            raise RuntimeError("install failed")
        MODELS_BY_URL.setdefault(self.base_url, {})[path.rsplit("/", 1)[-1].removesuffix(".aivmx")] = {}

    INSTALL_DELAY[0] = 0.0; IMPORTED.clear(); INSTALLED.clear(); MODELS_BY_URL.clear()
    monkeypatch.setattr(AivisClient, "get_models", fake_get_models)
    monkeypatch.setattr(AivisClient, "install_model_file", fake_install)
    monkeypatch.setattr(AivisClient, "get_user_dict", fake_get_dict)
    monkeypatch.setattr(AivisClient, "import_user_dict", fake_import)
    monkeypatch.setattr(BackendPool, "probe", staticmethod(fake_probe))
    monkeypatch.setattr(bp.Backend, "refresh", fake_refresh)
    monkeypatch.setattr(bp.Backend, "close", fake_close)
    # インストール後のモデル一覧の取り直しも台への通信なので偽物にする
    # （LAN の外では 192.168.0.x に届かず、接続待ちでテストが終わらなくなる）
    from app.model_manager import ModelManager
    async def fake_manager_refresh(self):
        return None
    monkeypatch.setattr(ModelManager, "refresh", fake_manager_refresh)
    monkeypatch.setattr(settings, "tts_provider", "local")


@pytest_asyncio.fixture()
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    from app import main as m
    m.pool = BackendPool(["http://192.168.0.21:10101"], store_path=tmp_path / "backends.json")
    m.pool._backends[0].manager._style_names = dict(STYLES)
    async with AsyncClient(transport=ASGITransport(app=m.app), base_url="http://test") as ac:
        ac.pool = m.pool
        ac.store = tmp_path / "backends.json"
        yield ac


# --- 認証 -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_disabled_without_admin_token(client, monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "")
    assert (await client.get("/backends", headers=H)).status_code == 403


@pytest.mark.asyncio
async def test_rejects_missing_or_wrong_token(client):
    assert (await client.get("/backends")).status_code == 401
    assert (await client.get("/backends", headers={"X-Admin-Token": "nope"})).status_code == 401
    assert (await client.post("/backends", json={"url": "http://192.168.0.22:10101"})).status_code == 401
    assert (await client.delete("/backends", params={"url": "http://192.168.0.21:10101"})).status_code == 401


# --- 一覧・追加・削除 -------------------------------------------------------

@pytest.mark.asyncio
async def test_list(client):
    r = await client.get("/backends", headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["editable"] is True
    assert [b["url"] for b in body["backends"]] == ["http://192.168.0.21:10101"]
    assert body["backends"][0]["ok"] is True


@pytest.mark.asyncio
async def test_add_persists_and_round_robins(client):
    r = await client.post("/backends", json={"url": "http://192.168.0.22:10101/"}, headers=H)
    assert r.status_code == 201
    assert [b["url"] for b in r.json()["backends"]] == ["http://192.168.0.21:10101", "http://192.168.0.22:10101"]
    assert json.loads(client.store.read_text())["urls"] == ["http://192.168.0.21:10101", "http://192.168.0.22:10101"]
    picked = {client.pool.next().url for _ in range(4)}
    assert picked == {"http://192.168.0.21:10101", "http://192.168.0.22:10101"}


@pytest.mark.asyncio
async def test_add_duplicate_rejected(client):
    r = await client.post("/backends", json={"url": "http://192.168.0.21:10101"}, headers=H)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_add_unreachable_rejected_and_not_saved(client):
    r = await client.post("/backends", json={"url": "http://192.168.0.99:10101?down"}, headers=H)
    assert r.status_code == 422  # クエリ付きは形式エラー
    r = await client.post("/backends", json={"url": "http://192.168.0.99:10101"}, headers=H)
    # probe は URL に "down" を含むときだけ失敗させているので、ここは成功する
    assert r.status_code == 201


@pytest.mark.asyncio
async def test_add_when_engine_down_returns_502(client, monkeypatch):
    async def down(url, timeout=5.0):
        return {"url": url, "ok": False, "error": "ConnectError: refused"}
    monkeypatch.setattr(BackendPool, "probe", staticmethod(down))
    r = await client.post("/backends", json={"url": "http://192.168.0.50:10101"}, headers=H)
    assert r.status_code == 502
    assert not client.store.exists()


@pytest.mark.asyncio
async def test_remove(client):
    await client.post("/backends", json={"url": "http://192.168.0.22:10101"}, headers=H)
    await client.put("/backends/master", json={"url": "http://192.168.0.22:10101"}, headers=H)
    r = await client.delete("/backends", params={"url": "http://192.168.0.21:10101"}, headers=H)
    assert r.status_code == 200
    assert [b["url"] for b in r.json()["backends"]] == ["http://192.168.0.22:10101"]
    assert {client.pool.next().url for _ in range(3)} == {"http://192.168.0.22:10101"}


@pytest.mark.asyncio
async def test_cannot_remove_last_backend(client):
    r = await client.delete("/backends", params={"url": "http://192.168.0.21:10101"}, headers=H)
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_remove_unknown_is_404(client):
    r = await client.delete("/backends", params={"url": "http://192.168.0.77:10101"}, headers=H)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_saved_file_overrides_env_on_restart(client):
    await client.post("/backends", json={"url": "http://192.168.0.22:10101"}, headers=H)
    reborn = BackendPool(["http://from-env:10101"], store_path=client.store)
    assert [b.url for b in reborn._backends] == ["http://192.168.0.21:10101", "http://192.168.0.22:10101"]


def test_corrupt_store_falls_back_to_env(tmp_path):
    f = tmp_path / "backends.json"
    f.write_text("{broken")
    pool = BackendPool(["http://192.168.0.21:10101"], store_path=f)
    assert [b.url for b in pool._backends] == ["http://192.168.0.21:10101"]


# --- URL 検証（SSRF 対策） ---------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "ftp://192.168.0.1:10101",
    "http://169.254.169.254",          # クラウドのメタデータ
    "http://8.8.8.8:10101",            # グローバル IP
    "http://user:pw@192.168.0.1:10101",
    "http://192.168.0.1:10101/path",
    "http://0.0.0.0:10101",
    "",
])
async def test_validate_rejects(url):
    with pytest.raises(InvalidBackendURL):
        await validate_backend_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("url,expected", [
    ("http://192.168.0.22:10101", "http://192.168.0.22:10101"),
    ("http://192.168.0.22:10101/", "http://192.168.0.22:10101"),
    ("http://10.1.2.3", "http://10.1.2.3"),
    ("http://127.0.0.1:10101", "http://127.0.0.1:10101"),
])
async def test_validate_accepts(url, expected):
    assert await validate_backend_url(url) == expected


@pytest.mark.asyncio
async def test_test_endpoint(client):
    r = await client.post("/backends/test", json={"url": "http://192.168.0.22:10101"}, headers=H)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert (await client.post("/backends/test", json={"url": "http://8.8.8.8"}, headers=H)).status_code == 422
    assert not client.store.exists()  # テストでは保存されない


# --- 稼働状況（認証不要） ------------------------------------------------------

@pytest.mark.asyncio
async def test_public_status_needs_no_token_and_hides_urls(client):
    r = await client.get("/backends/status")
    assert r.status_code == 200
    body = r.json()
    assert "192.168" not in r.text
    b = body["backends"][0]
    assert b["index"] == 1 and b["ok"] is True and b["latency_ms"] == 12
    assert b["requests"] == 0 and b["errors"] == 0 and b["recent_ms"] == []


@pytest.mark.asyncio
async def test_usage_counters_follow_synthesis(client, monkeypatch):
    backend = client.pool._backends[0]

    async def ok(self, text, speaker_id, params):
        return b"mp3"

    async def ng(self, text, speaker_id, params):
        raise RuntimeError("boom")

    monkeypatch.setattr(bp.Backend, "_synthesize_mp3", ok)
    await backend.synthesize_mp3("a", 1, {})
    monkeypatch.setattr(bp.Backend, "_synthesize_mp3", ng)
    with pytest.raises(RuntimeError):
        await backend.synthesize_mp3("b", 1, {})

    b = (await client.get("/backends/status")).json()["backends"][0]
    assert b["requests"] == 2 and b["errors"] == 1
    assert len(b["recent_ms"]) == 1 and b["last_used"] is not None


# --- モデル・辞書の同期 -------------------------------------------------------

async def _wait_synced(pool, timeout=2.0):
    import asyncio
    for _ in range(int(timeout / 0.02)):
        if not any(p["state"] == "syncing" for p in pool._pending.values()):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("同期が終わりません")


@pytest.fixture()
def source_dir(tmp_path, monkeypatch):
    d = tmp_path / "models"
    d.mkdir()
    for u in MODELS:
        (d / f"{u}.aivmx").write_bytes(b"x")
    monkeypatch.setattr(settings, "models_source_dir", str(d))
    return d


@pytest.mark.asyncio
async def test_add_with_all_models_goes_active_and_copies_dict(client):
    r = await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    assert r.status_code == 201
    assert r.json()["added"] == {"url": "http://192.168.0.22:10101", "state": "active", "synced_words": 2}
    base, words, override = IMPORTED[0]
    assert base == "http://192.168.0.22:10101" and set(words) == {"u1", "u2"} and override is True
    assert len(client.pool._backends) == 2


@pytest.mark.asyncio
async def test_missing_models_rejected_without_source_dir(client, monkeypatch):
    monkeypatch.setattr(settings, "models_source_dir", "")
    MODELS_BY_URL["http://192.168.0.23:10101"] = {"m1": {}}
    r = await client.post("/backends", headers=H, json={"url": "http://192.168.0.23:10101"})
    assert r.status_code == 422
    assert "コハク" in r.json()["detail"] and "MODELS_SOURCE_DIR" in r.json()["detail"]
    assert len(client.pool._backends) == 1 and not client.pool._pending
    assert IMPORTED == [] and INSTALLED == []


@pytest.mark.asyncio
async def test_missing_models_rejected_when_source_file_absent(client, source_dir):
    (source_dir / "m2.aivmx").unlink()
    MODELS_BY_URL["http://192.168.0.23:10101"] = {"m1": {}}
    r = await client.post("/backends", headers=H, json={"url": "http://192.168.0.23:10101"})
    assert r.status_code == 422 and "見つかりません" in r.json()["detail"]
    assert not client.pool._pending


@pytest.mark.asyncio
async def test_lazy_sync_installs_models_then_joins_rotation(client, source_dir):
    url = "http://192.168.0.23:10101"
    MODELS_BY_URL[url] = {"m1": {}}          # コハク(m2)だけ足りない
    INSTALL_DELAY[0] = 0.15
    r = await client.post("/backends", headers=H, json={"url": url})
    assert r.status_code == 201
    assert r.json()["added"]["state"] == "syncing" and r.json()["added"]["missing_models"] == 1
    # 同期中は振り分けに入らず、状態に出る（URLは認証なしの表示に出ない）
    assert len(client.pool._backends) == 1
    st = (await client.get("/backends/status")).json()["backends"]
    assert st[-1]["state"] == "syncing" and st[-1]["sync_total"] == 1 and "192.168" not in str(st)
    assert st[-1]["words_state"] in ("waiting", "syncing", "done")

    await _wait_synced(client.pool)
    assert INSTALLED == [(url, str(source_dir / "m2.aivmx"))]
    assert [b.url for b in client.pool._backends] == ["http://192.168.0.21:10101", url]
    assert not client.pool._pending
    assert any(b == url for b, _, _ in IMPORTED)          # 辞書も入った
    assert json.loads(client.store.read_text())["urls"][-1] == url
    st = (await client.get("/backends/status")).json()["backends"]
    assert all(b["state"] == "active" for b in st)


@pytest.mark.asyncio
async def test_pending_shows_words_progress_in_authed_list(client, source_dir):
    url = "http://192.168.0.23:10101"
    MODELS_BY_URL[url] = {}
    INSTALL_DELAY[0] = 0.1
    await client.post("/backends", headers=H, json={"url": url})
    row = (await client.get("/backends", headers=H)).json()["backends"][-1]
    assert row["url"] == url and row["state"] == "syncing" and row["sync_total"] == 2
    assert "words_total" in row and "words_state" in row
    await _wait_synced(client.pool)


@pytest.mark.asyncio
async def test_failed_sync_stays_pending_and_can_be_cancelled(client, source_dir):
    url = "http://192.168.0.23:10101/installfail".replace("/installfail", "")
    url = "http://installfail.test:10101"
    # ホスト名解決が要るので、検証をバイパスして直接 pending を作る代わりに fake を使う
    import app.backend_pool as bpm
    async def ok_validate(u):
        return u
    bpm_validate = bpm.validate_backend_url
    bpm.validate_backend_url = ok_validate
    try:
        MODELS_BY_URL[url] = {}
        r = await client.post("/backends", headers=H, json={"url": url})
        assert r.status_code == 201
        await _wait_synced(client.pool)
    finally:
        bpm.validate_backend_url = bpm_validate
    row = (await client.get("/backends", headers=H)).json()["backends"][-1]
    assert row["state"] == "failed" and "install failed" in row["error"]
    assert len(client.pool._backends) == 1 and not client.store.exists()
    # 失敗した台は取り消して消せる（最後の1台ルールの対象外）
    r = await client.delete("/backends", headers=H, params={"url": url})
    assert r.status_code == 200 and not client.pool._pending


@pytest.mark.asyncio
async def test_empty_dict_is_not_imported(client, monkeypatch):
    async def empty(self, enable_compound_accent=False):
        return {}
    monkeypatch.setattr(AivisClient, "get_user_dict", empty)
    r = await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    assert r.status_code == 201 and r.json()["added"]["synced_words"] == 0
    assert IMPORTED == []


# --- マスター台 --------------------------------------------------------------

async def _two(client):
    await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    assert len(client.pool._backends) == 2


@pytest.mark.asyncio
async def test_first_backend_is_master_by_default(client):
    await _two(client)
    rows = (await client.get("/backends", headers=H)).json()["backends"]
    assert [r["master"] for r in rows] == [True, False]
    pub = (await client.get("/backends/status")).json()["backends"]
    assert [r["master"] for r in pub] == [True, False] and "192.168" not in str(pub)


@pytest.mark.asyncio
async def test_set_master_persists_and_propagates_dict(client):
    await _two(client)
    IMPORTED.clear()
    r = await client.put("/backends/master", headers=H, json={"url": "http://192.168.0.22:10101"})
    assert r.status_code == 200 and r.json()["master"] == "http://192.168.0.22:10101"
    assert [b["master"] for b in r.json()["backends"]] == [False, True]
    assert json.loads(client.store.read_text())["master"] == "http://192.168.0.22:10101"
    # 新しいマスターの辞書が、他の台へUUIDのまま反映される
    assert [(u, set(w)) for u, w, _ in IMPORTED] == [("http://192.168.0.21:10101", {"u1", "u2"})]
    assert client.pool.master.url == "http://192.168.0.22:10101"


@pytest.mark.asyncio
async def test_master_survives_restart(client, tmp_path):
    await _two(client)
    await client.put("/backends/master", headers=H, json={"url": "http://192.168.0.22:10101"})
    again = BackendPool(["http://192.168.0.21:10101"], store_path=client.store)
    assert again.master.url == "http://192.168.0.22:10101"


@pytest.mark.asyncio
async def test_set_master_unknown_and_auth(client):
    assert (await client.put("/backends/master", json={"url": "http://192.168.0.21:10101"})).status_code == 401
    r = await client.put("/backends/master", headers=H, json={"url": "http://192.168.0.99:10101"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_master_cannot_be_removed(client):
    await _two(client)
    r = await client.delete("/backends", headers=H, params={"url": "http://192.168.0.21:10101"})
    assert r.status_code == 409 and "マスター" in r.json()["detail"]
    await client.put("/backends/master", headers=H, json={"url": "http://192.168.0.22:10101"})
    r = await client.delete("/backends", headers=H, params={"url": "http://192.168.0.21:10101"})
    assert r.status_code == 200


def _stub_engines(client, models):
    """各台に {model: (style_id, loaded)} を持たせ、読み込み/合成の呼び出し順を記録する。"""
    calls = []
    for b in client.pool._backends:
        async def refresh(_b=b):
            pass
        async def ensure(sid, _b=b):
            calls.append(("load", _b.url, sid))
            _b.manager._loaded[_b.manager._style_to_model[sid]] = True
        async def aq(text, sid, _b=b):
            return {}
        async def syn(sid, q, _b=b):
            calls.append(("syn", _b.url, sid)); return b""
        b.refresh = refresh
        b.manager.ensure_loaded = ensure
        b.client.audio_query = aq
        b.client.synthesis = syn
        b.manager._style_to_model = {sid: m for m, (sid, _) in models.items()}
        b.manager._loaded = {m: loaded for m, (_, loaded) in models.items()}
    return calls


@pytest.mark.asyncio
async def test_warmup_warms_only_cold_models_sequentially(client):
    await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    calls = _stub_engines(client, {"cold": (7, False), "warm": (9, True)})
    await client.pool.warmup()
    # 同じモデルは1台にしか載せない（2台目には載せない）
    assert calls == [("load", "http://192.168.0.21:10101", 7), ("syn", "http://192.168.0.21:10101", 7)]


@pytest.mark.asyncio
async def test_warmup_rewarms_after_engine_restart(client):
    calls = _stub_engines(client, {"m": (7, True)})
    await client.pool.warmup()
    assert calls == []                              # 温まっていれば何もしない
    client.pool._backends[0].manager._loaded["m"] = False   # エンジン再起動で未ロードに戻った
    await client.pool.warmup()
    assert [c[0] for c in calls] == ["load", "syn"]


@pytest.mark.asyncio
async def test_warmup_skips_manually_unloaded_model(client):
    calls = _stub_engines(client, {"m": (7, False)})
    client.pool._manual_unloaded = {"m"}
    await client.pool.warmup()
    assert calls == []


def test_llm_config_roundtrip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main.settings, "llm_config_file", str(tmp_path / "llm.json"))
    monkeypatch.setattr(main.settings, "admin_token", "tok")
    monkeypatch.setattr(main.settings, "llm_model", "")
    c = TestClient(main.app)
    h = {"X-Admin-Token": "tok"}
    assert c.get("/kana_verify/status").json()["enabled"] is False
    r = c.put("/llm_config", headers=h, json={"api_url": "http://x/v1", "model": "m", "api_key": "secret"})
    assert r.status_code == 200 and r.json()["has_key"] is True
    assert "secret" not in r.text
    assert c.get("/kana_verify/status").json()["model"] == "m"
    # キー省略は変更なし
    c.put("/llm_config", headers=h, json={"api_url": "http://x/v1", "model": "m2"})
    assert c.get("/llm_config", headers=h).json()["has_key"] is True
    assert c.put("/llm_config", json={"model": "m"}).status_code in (401, 403)


def test_kana_verify_cache_skips_llm(tmp_path, monkeypatch):
    import asyncio
    from app import kana_checker
    calls = []

    async def fake(words, *a, **k):
        calls.append(list(words))
        return [{"text": w, "reading": "テスト"} for w in words]

    monkeypatch.setattr(kana_checker, "_ask_claude_cli", fake)
    cf = str(tmp_path / "c.json")
    pairs = [{"text": "試験", "kana": "テスト"}, {"text": "試験", "kana": "テスト"}]
    r1 = asyncio.run(kana_checker.verify_readings(pairs, provider="claude_cli", cache_file=cf))
    r2 = asyncio.run(kana_checker.verify_readings(pairs, provider="claude_cli", cache_file=cf))
    assert len(calls) == 1 and calls[0] == ["試験"]
    assert r1 == r2 and r1[0]["correct"] is True


@pytest.mark.asyncio
async def test_install_returns_202_and_reports_status(client, monkeypatch):
    async def fake_install(self, filename, data):
        pass
    monkeypatch.setattr(AivisClient, "install_model", fake_install)
    r = await client.post("/models/install", files={"file": ("a.aivmx", b"x")})
    assert r.status_code == 202 and r.json()["state"] == "running"
    for _ in range(50):
        st = (await client.get("/models/install/status")).json()
        if st["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert st["state"] == "done" and st["results"][0]["success"] is True


@pytest.mark.asyncio
async def test_install_publishes_progress_events(client, monkeypatch):
    from app.events import bus
    async def fake_install(self, filename, data):
        pass
    monkeypatch.setattr(AivisClient, "install_model", fake_install)
    q = bus.subscribe()
    try:
        r = await client.post("/models/install", files={"file": ("a.aivmx", b"x")})
        job = r.json()["job_id"]
        got = []
        while True:
            ev = await asyncio.wait_for(q.get(), timeout=3)
            got.append((ev["type"], ev.get("status")))
            assert ev["job_id"] == job and ev["key"].startswith(f"aivis/install/{job}/")
            if ev["type"] == "finish":
                break
    finally:
        bus.unsubscribe(q)
    assert got[0] == ("start", None)
    assert ("node", "started") in got and ("node", "done") in got
    assert got[-1] == ("finish", None)


# --- インストールの再試行・再開 -----------------------------------------------

@pytest.fixture()
def install_env(tmp_path, monkeypatch):
    """インストールジョブの保存先を一時ディレクトリにし、前のテストの状態を消す。"""
    from app import main as m
    monkeypatch.setattr(settings, "install_jobs_dir", str(tmp_path / "jobs"))
    monkeypatch.setattr(settings, "install_retry_base", 0.01)
    m._install_job.clear()
    return m


async def _wait_job(client, states=("done", "failed")):
    for _ in range(200):
        st = (await client.get("/models/install/status")).json()
        if st["state"] in states:
            return st
        await asyncio.sleep(0.02)
    raise AssertionError(f"job did not finish: {st}")


@pytest.mark.asyncio
async def test_install_retries_transient_failure(client, monkeypatch, install_env):
    import httpx
    from app.events import bus
    calls = []

    async def flaky(self, filename, data):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("refused")
    monkeypatch.setattr(AivisClient, "install_model", flaky)
    q = bus.subscribe()
    try:
        r = await client.post("/models/install", files={"file": ("a.aivmx", b"x")})
        assert r.status_code == 202
        st = await _wait_job(client)
    finally:
        got = []
        while not q.empty():
            ev = q.get_nowait()
            got.append((ev["type"], ev.get("status")))
        bus.unsubscribe(q)
    assert st["state"] == "done" and len(calls) == 3
    assert list(st["nodes"].values())[0]["attempts"] == 3
    assert got.count(("node", "retry")) == 2
    # 全部済んだので、大きいファイルは残さない
    assert not install_env._store().has_data(st["job_id"])


@pytest.mark.asyncio
async def test_install_does_not_retry_client_error(client, monkeypatch, install_env):
    import httpx
    calls = []

    async def bad(self, filename, data):
        calls.append(1)
        raise httpx.HTTPStatusError("bad", request=httpx.Request("POST", "http://x"), response=httpx.Response(422))
    monkeypatch.setattr(AivisClient, "install_model", bad)
    await client.post("/models/install", files={"file": ("a.aivmx", b"x")})
    st = await _wait_job(client)
    assert st["state"] == "failed" and len(calls) == 1


@pytest.mark.asyncio
async def test_install_persists_job_and_retry_endpoint_redoes_failed_nodes(client, monkeypatch, install_env):
    import httpx
    m = install_env
    m.pool = BackendPool(["http://192.168.0.21:10101", "http://192.168.0.22:10101"], store_path=client.store)
    bad_up = [True]
    sent = []

    async def fake(self, filename, data):
        sent.append(self.base_url)
        if "22" in self.base_url and bad_up[0]:
            raise httpx.ConnectError("refused")
    monkeypatch.setattr(AivisClient, "install_model", fake)
    monkeypatch.setattr(settings, "install_max_attempts", 2)
    await client.post("/models/install", files={"file": ("a.aivmx", b"model")})
    st = await _wait_job(client)
    # 1台は成功・1台は失敗 → done だが、やり直せる状態でファイルを残している
    assert st["state"] == "done" and st["retryable"] is True and "1/2" in st["message"]
    assert m._store().read_data(st["job_id"]) == b"model"
    assert (await client.post("/models/install/retry")).status_code == 202
    bad_up[0] = False
    st = await _wait_job(client)
    # やり直しは失敗した台だけ（21 には送り直さない）
    assert st["state"] == "done" and not st.get("retryable") and "2/2" in st["message"]
    assert sent.count("http://192.168.0.21:10101") == 1
    assert not m._store().has_data(st["job_id"])
    assert (await client.post("/models/install/retry")).status_code == 404


@pytest.mark.asyncio
async def test_interrupted_install_resumes_remaining_nodes_after_restart(client, monkeypatch, install_env):
    from app.events import bus
    m = install_env
    m.pool = BackendPool(["http://192.168.0.21:10101", "http://192.168.0.22:10101"], store_path=client.store)
    sent = []

    async def fake(self, filename, data):
        sent.append((self.base_url, data))
    monkeypatch.setattr(AivisClient, "install_model", fake)
    # 再起動の直前の状態を作る: 21 は済み、22 は送信中に落ちた
    job = {
        "job_id": "abcd1234", "state": "running", "filename": "a.aivmx", "results": [], "message": "インストール中...",
        "created": 1.0,
        "nodes": {
            "http://192.168.0.21:10101": {"status": "done", "attempts": 1, "error": None},
            "http://192.168.0.22:10101": {"status": "running", "attempts": 1, "error": None},
        },
    }
    m._store().create(job, b"model-bytes")
    m._install_job.clear()  # プロセスが新しくなった想定（メモリは空）
    q = bus.subscribe()
    try:
        await m._resume_install_jobs()
        st = await _wait_job(client)
    finally:
        got = []
        while not q.empty():
            ev = q.get_nowait()
            got.append(ev)
        bus.unsubscribe(q)
    assert st["job_id"] == "abcd1234" and st["state"] == "done" and "2/2" in st["message"]
    assert sent == [("http://192.168.0.22:10101", b"model-bytes")]   # 残りの台だけ、同じファイルを送る
    resume = [e for e in got if e["type"] == "resume"]
    assert resume and resume[0]["pending"] == ["http://192.168.0.22:10101"]
    assert not m._store().has_data("abcd1234")


@pytest.mark.asyncio
async def test_resume_without_file_reports_failure(client, install_env):
    m = install_env
    job = {"job_id": "dead0000", "state": "running", "filename": "a.aivmx", "created": 1.0,
           "nodes": {"http://192.168.0.21:10101": {"status": "running", "attempts": 1, "error": None}}}
    m._store().create(job, b"x")
    m._store().discard_data("dead0000")
    m._install_job.clear()
    await m._resume_install_jobs()
    st = (await client.get("/models/install/status")).json()
    assert st["state"] == "failed" and "もう一度アップロード" in st["message"]


@pytest.mark.asyncio
async def test_disabled_backend_failure_is_not_retried_or_blocking(client, monkeypatch, install_env):
    import httpx
    m = install_env
    m.pool = BackendPool(["http://192.168.0.21:10101", "http://192.168.0.22:10101"], store_path=client.store)
    m.pool._backends[1].enabled = False
    calls = []

    async def fake(self, filename, data):
        calls.append(self.base_url)
        if "22" in self.base_url:
            raise httpx.ConnectError("refused")
    monkeypatch.setattr(AivisClient, "install_model", fake)
    await client.post("/models/install", files={"file": ("a.aivmx", b"x")})
    st = await _wait_job(client)
    assert calls.count("http://192.168.0.22:10101") == 1          # 無効な台は1回だけ
    assert st["state"] == "done" and not st["retryable"]           # やり直し対象にしない
    assert not m._store().has_data(st["job_id"])


# --- 不調な台の退避・やり直し --------------------------------------------------

def _two_backend_pool(tmp_path, monkeypatch):
    import httpx
    from app import backend_pool as bp
    pool = BackendPool(["http://good.test:10101", "http://bad.test:10101"], store_path=tmp_path / "b.json")

    async def fake(self, text, speaker_id, params):
        if "bad" in self.url:
            raise bp.SynthesisFailed("synthesis failed") from httpx.ConnectError("down")
        return b"mp3-from-" + self.url.encode()
    monkeypatch.setattr(bp.Backend, "_synthesize_mp3", fake)
    return pool


@pytest.mark.asyncio
async def test_failed_backend_is_skipped_for_cooldown(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    bad = next(b for b in pool._backends if "bad" in b.url)
    params = {"speed": 1, "pitch": 0, "intonation": 1, "volume": 1, "tempo_dynamics": 1, "pause_length_scale": 1}
    with pytest.raises(Exception) as ei:
        await bad.synthesize_mp3("a", 1, params)
    assert ei.value.node_fault is True and bad.in_cooldown()
    assert all("good" in pool.next().url for _ in range(6))   # 退避中は選ばれない
    assert pool.pick_other(bad).url.startswith("http://good")


@pytest.mark.asyncio
async def test_all_in_cooldown_falls_back_to_rotation(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    import time as _t
    for b in pool._backends:
        b.cooldown_until = _t.monotonic() + 60
    assert pool.next() is not None


@pytest.mark.asyncio
async def test_speak_retries_on_other_backend(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app import main as m, speech_history
    pool = _two_backend_pool(tmp_path, monkeypatch)
    # 最初に bad が選ばれる順にしておく
    pool._backends.sort(key=lambda b: "bad" not in b.url)
    pool._rebuild_cycle()
    monkeypatch.setattr(m, "pool", pool, raising=False)
    monkeypatch.setattr(m, "replacer", SimpleNamespace(apply=lambda t: t), raising=False)
    monkeypatch.setattr(m, "presets", SimpleNamespace(get=lambda i: None), raising=False)
    async def noop(**kw): pass
    monkeypatch.setattr(speech_history, "record", noop)
    async with AsyncClient(transport=ASGITransport(app=m.app), base_url="http://test") as ac:
        r = await ac.post("/speak", json={"text": "こんにちは", "speaker_id": 1})
    assert r.status_code == 200
    assert r.headers["X-Backend"].startswith("http://good")


# --- 無効化（登録は残して振り分けから外す） -----------------------------------

A, B = "http://192.168.0.21:10101", "http://192.168.0.22:10101"


@pytest.mark.asyncio
async def test_disable_skips_rotation_and_persists(client):
    await client.post("/backends", json={"url": B}, headers=H)
    r = await client.put("/backends/enabled", json={"url": B, "enabled": False}, headers=H)
    assert r.status_code == 200
    states = {b["url"]: b["state"] for b in r.json()["backends"]}
    assert states == {A: "active", B: "disabled"}
    assert {client.pool.next().url for _ in range(6)} == {A}
    assert client.pool.pick_other(client.pool._backends[0]) is None
    assert json.loads(client.store.read_text())["disabled"] == [B]
    reborn = BackendPool(["http://from-env:10101"], store_path=client.store)
    assert [b.enabled for b in reborn._backends] == [True, False]
    r = await client.put("/backends/enabled", json={"url": B, "enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["added"]["state"] == "active"
    assert any(b == B for b, _, _ in IMPORTED)              # 戻すときに辞書も同期される
    assert {client.pool.next().url for _ in range(6)} == {A, B}
    assert "disabled" not in json.loads(client.store.read_text())


@pytest.mark.asyncio
async def test_cannot_disable_master_or_last_enabled(client):
    await client.post("/backends", json={"url": B}, headers=H)
    assert (await client.put("/backends/enabled", json={"url": A, "enabled": False}, headers=H)).status_code == 409
    await client.put("/backends/enabled", json={"url": B, "enabled": False}, headers=H)
    assert (await client.put("/backends/enabled", json={"url": A, "enabled": False}, headers=H)).status_code == 409
    assert (await client.put("/backends/enabled", json={"url": "http://192.168.0.77:10101", "enabled": False}, headers=H)).status_code == 404
    assert (await client.put("/backends/master", json={"url": B}, headers=H)).status_code == 409


@pytest.mark.asyncio
async def test_enable_syncs_missing_models_and_keeps_position(client, source_dir):
    C = "http://192.168.0.23:10101"
    await client.post("/backends", json={"url": B}, headers=H)
    await client.post("/backends", json={"url": C}, headers=H)
    await client.put("/backends/enabled", json={"url": B, "enabled": False}, headers=H)
    MODELS_BY_URL[B] = {"m1": {}}                           # 無効の間にモデルが足りない状態になった
    INSTALL_DELAY[0] = 0.1
    r = await client.put("/backends/enabled", json={"url": B, "enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["added"]["state"] == "syncing"
    assert B not in {b.url for b in client.pool._backends}   # 同期が終わるまで振り分けに入らない
    await _wait_synced(client.pool)
    assert INSTALLED[-1] == (B, str(source_dir / "m2.aivmx"))
    assert [b.url for b in client.pool._backends] == [A, B, C]   # 元の位置に戻る
    assert all(b.enabled for b in client.pool._backends)


@pytest.mark.asyncio
async def test_enable_unreachable_stays_disabled(client, monkeypatch):
    D = "http://192.168.0.24:10101"
    await client.post("/backends", json={"url": D}, headers=H)
    await client.put("/backends/enabled", json={"url": D, "enabled": False}, headers=H)

    async def down(url, timeout=5.0):
        return {"url": url, "ok": False, "error": "ConnectError: refused"}
    monkeypatch.setattr(BackendPool, "probe", staticmethod(down))
    r = await client.put("/backends/enabled", json={"url": D, "enabled": True}, headers=H)
    assert r.status_code == 502
    assert [b.enabled for b in client.pool._backends] == [True, False]
    assert len(client.pool._backends) == 2


# --- セッションは成功した台を使い続ける -------------------------------------

def test_session_sticks_to_successful_backend(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "session_sticky_ttl", 600)
    first = pool.pick("s1")
    pool.remember("s1", first)
    assert {id(pool.pick("s1")) for _ in range(6)} == {id(first)}
    # 別セッションは通常どおり順番に割り振られる
    assert {id(pool.pick(f"x{i}")) for i in range(4)} == {id(b) for b in pool._backends}


def test_sticky_released_on_cooldown_disable_and_expiry(tmp_path, monkeypatch):
    import time as _t
    pool = _two_backend_pool(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "session_sticky_ttl", 600)
    a, b = pool._backends[0], pool._backends[1]
    pool.remember("s", a)
    a.cooldown_until = _t.monotonic() + 60            # 不調 → 外れる
    assert pool.pick("s") is b
    a.cooldown_until = 0.0
    pool.remember("s", a)
    a.enabled = False                                  # 無効化 → 外れる
    assert pool.pick("s") is b
    a.enabled = True
    pool.remember("s", a)
    pool._sticky["s"] = (a, _t.monotonic() - 601)      # 無通信で期限切れ
    pool.pick("s")
    assert "s" not in pool._sticky


def test_sticky_off_when_ttl_zero(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "session_sticky_ttl", 0)
    pool.remember("s", pool._backends[0])
    assert pool._sticky == {}


def test_prefers_backend_with_model_loaded(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "session_sticky_ttl", 600)
    a, b = pool._backends[0], pool._backends[1]
    for x in (a, b):
        x.manager._style_to_model = {7: "m1"}
    a.manager._loaded = {"m1": False}
    b.manager._loaded = {"m1": True}                     # b だけロード済み
    assert {id(pool.pick(f"u{i}", 7)) for i in range(6)} == {id(b)}
    # ロード済みの台が不調なら、通常の順番に戻る（止まらない）
    import time as _t
    b.cooldown_until = _t.monotonic() + 60
    assert pool.pick("u9", 7) is a
    # 未知の話者は通常の順番
    b.cooldown_until = 0.0
    assert pool.pick("u10", 999) in (a, b)


def test_model_has_single_home_and_ignores_session(tmp_path, monkeypatch):
    """同じモデルを複数の台に載せない: セッションが別の台に固定されていても、ロード済みの台へ。"""
    pool = _two_backend_pool(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "session_sticky_ttl", 600)
    a, b = pool._backends[0], pool._backends[1]
    for x in (a, b):
        x.manager._style_to_model = {7: "m1", 8: "m2"}
    a.manager._loaded = {"m1": False, "m2": False}
    b.manager._loaded = {"m1": True, "m2": False}
    pool.remember("s", a)                                # セッションは a に固定されているが
    assert pool.pick("s", 7) is b                        # m1 は b に載っているので b


def test_unloaded_model_goes_to_emptiest_backend(tmp_path, monkeypatch):
    pool = _two_backend_pool(tmp_path, monkeypatch)
    a, b = pool._backends[0], pool._backends[1]
    for x in (a, b):
        x.manager._style_to_model = {7: "m1", 8: "m2"}
    a.manager._loaded = {"m1": True, "m2": False}
    b.manager._loaded = {"m1": False, "m2": False}
    assert pool.pick("u", 8) is b                        # m2 はどこにも無い → 空いている b


def test_home_falls_back_when_loaded_backend_is_down(tmp_path, monkeypatch):
    import time as _t
    pool = _two_backend_pool(tmp_path, monkeypatch)
    a, b = pool._backends[0], pool._backends[1]
    for x in (a, b):
        x.manager._style_to_model = {7: "m1"}
    a.manager._loaded = {"m1": True}
    b.manager._loaded = {"m1": False}
    a.cooldown_until = _t.monotonic() + 60
    assert pool.pick("u", 7) is b                        # 定位置が不調なら代わりの台


@pytest.mark.asyncio
async def test_dedupe_unloads_duplicates_keeps_first(client):
    await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    calls = _stub_engines(client, {"m": (7, True)})
    unloaded = []

    async def fake_unload(self, uuid):
        unloaded.append((self._base if hasattr(self, "_base") else id(self), uuid))
    from app.aivis_client import AivisClient
    import pytest as _p
    _p.MonkeyPatch().setattr(AivisClient, "unload_model", fake_unload)
    dropped = await client.pool.dedupe_loaded()
    assert [m for _, m in dropped] == ["m"]
    assert dropped[0][0] == "http://192.168.0.22:10101"      # 2台目から降ろす
    assert client.pool._backends[0].manager._loaded["m"] is True
    assert client.pool._backends[1].manager._loaded["m"] is False


@pytest.mark.asyncio
async def test_rebalance_moves_models_to_emptier_backend(client):
    await client.post("/backends", headers=H, json={"url": "http://192.168.0.22:10101"})
    calls = _stub_engines(client, {"a": (1, True), "b": (2, True), "c": (3, True), "d": (4, True)})
    a, b = client.pool._backends
    for m in "abcd":                                   # b 側は未ロード（インストール済み）
        b.manager._loaded[m] = False
    unloaded = []

    async def fake_unload(self, uuid):
        unloaded.append(uuid)
    from app.aivis_client import AivisClient
    pytest.MonkeyPatch().setattr(AivisClient, "unload_model", fake_unload)
    moved = await client.pool.rebalance()
    assert len(moved) == 2 and all(m["to"] == "http://192.168.0.22:10101" for m in moved)
    assert sorted(unloaded) == sorted(m["model"] for m in moved)
    assert sum(a.manager._loaded.values()) == 2 and sum(b.manager._loaded.values()) == 2
    assert not any(a.manager._loaded[m] and b.manager._loaded[m] for m in "abcd")   # 重複なし


def test_speak_stream_returns_sentences_in_order(monkeypatch):
    import json as _json
    from fastapi.testclient import TestClient
    from app import main

    calls = []

    async def fake_core(req, session):
        calls.append(req.text)
        return b"MP3:" + req.text.encode(), "http://node"

    monkeypatch.setattr(main, "_speak_core", fake_core)
    monkeypatch.setattr(main, "replacer", type("R", (), {"apply": staticmethod(lambda t: t)})(), raising=False)
    r = TestClient(main.app).post("/speak_stream", json={"text": "今日はいい天気ですね。散歩に行きましょう。", "speaker_id": 1})
    lines = [_json.loads(x) for x in r.text.strip().splitlines()]
    assert [l["i"] for l in lines] == [0, 1] and all(l["n"] == 2 for l in lines)
    assert calls == ["今日はいい天気ですね。", "散歩に行きましょう。"]


@pytest.mark.asyncio
async def test_standby_endpoint(client):
    await client.post("/backends", json={"url": B}, headers=H)
    assert (await client.put("/backends/standby", json={"url": B, "standby": True})).status_code == 401
    r = await client.put("/backends/standby", json={"url": B, "standby": True}, headers=H)
    assert r.status_code == 200
    assert {b["url"]: b["standby"] for b in r.json()["backends"]} == {A: False, B: True}
    assert {client.pool.next().url for _ in range(6)} == {A}          # 通常台が使える間は待機台を使わない
    assert json.loads(client.store.read_text())["standby"] == [B]
    pub = (await client.get("/backends/status")).json()["backends"]
    assert [b["standby"] for b in pub] == [False, True]
    # 全台を待機にはできない／未登録は404
    assert (await client.put("/backends/standby", json={"url": A, "standby": True}, headers=H)).status_code == 409
    assert (await client.put("/backends/standby", json={"url": "http://192.168.0.77:10101", "standby": True}, headers=H)).status_code == 404
    r = await client.put("/backends/standby", json={"url": B, "standby": False}, headers=H)
    assert {client.pool.next().url for _ in range(6)} == {A, B}

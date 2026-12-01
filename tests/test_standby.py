"""待機台（standby）のテスト: 通常台が使えるときは使わず、使えないときだけ代わりに受ける。"""
import json
import time

import pytest

from app.backend_pool import BackendPool, InvalidBackendURL
from app.config import settings

G, C1, C2 = "http://192.168.0.23:10101", "http://192.168.0.21:10101", "http://192.168.0.20:10101"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "tts_provider", "local", raising=False)
    p = BackendPool([G, C1, C2], store_path=tmp_path / "backends.json")
    p.set_standby(C1, True)
    p.set_standby(C2, True)
    return p


def _by(pool, url):
    return next(b for b in pool._backends if b.url == url)


def test_standby_not_used_while_primary_healthy(pool):
    assert {pool.next().url for _ in range(10)} == {G}
    assert pool.pick(None, None).url == G
    assert pool.pick(None, 123).url == G                 # モデルの定位置も通常台
    assert pool.pick_other(_by(pool, G)).url in {C1, C2}  # 失敗時の再試行先は待機台


def test_failover_to_standby_when_primary_in_cooldown(pool):
    _by(pool, G).cooldown_until = time.monotonic() + 30
    assert pool.next().url in {C1, C2}
    assert pool.pick(None, 123).url in {C1, C2}
    # 復帰（退避が解ける）したら自動で通常台に戻る
    _by(pool, G).cooldown_until = 0.0
    assert {pool.next().url for _ in range(10)} == {G}
    assert pool.pick(None, 123).url == G


def test_failover_when_primary_disabled(pool):
    # 通常台が無効の間は待機台が受ける（マスターはGなので、先にマスターを待機台側へ寄せる）
    pool._master_url = C1
    pool.set_enabled(G, False)
    assert {pool.next().url for _ in range(10)} <= {C1, C2}


def test_sticky_session_returns_to_primary(pool):
    _by(pool, G).cooldown_until = time.monotonic() + 30
    standby = pool.pick("s1", None)
    pool.remember("s1", standby)
    _by(pool, G).cooldown_until = 0.0
    assert pool.pick("s1", None).url == G                # 待機台に居座らない


def test_pick_other_prefers_primary(pool):
    pool.set_standby(C1, False)
    assert pool.pick_other(_by(pool, C2)).url in {G, C1}   # 待機台が失敗 → 通常台へ
    assert pool.pick_other(_by(pool, G)).url == C1         # 通常台が失敗 → 他の通常台が先


def test_cannot_make_every_backend_standby(tmp_path):
    p = BackendPool([G, C1], store_path=tmp_path / "b.json")
    p.set_standby(C1, True)
    with pytest.raises(InvalidBackendURL):
        p.set_standby(G, True)
    with pytest.raises(KeyError):
        p.set_standby("http://192.168.0.99:10101", True)


def test_persisted_and_restored(pool, tmp_path):
    saved = json.loads((tmp_path / "backends.json").read_text())
    assert saved["standby"] == [C1, C2]
    reborn = BackendPool(["http://from-env:10101"], store_path=tmp_path / "backends.json")
    assert [reborn.is_standby(b) for b in reborn._backends] == [False, True, True]
    reborn.set_standby(C1, False)
    assert json.loads((tmp_path / "backends.json").read_text())["standby"] == [C2]


@pytest.mark.asyncio
async def test_remove_clears_standby(pool, tmp_path):
    pool._master_url = G
    await pool.remove_backend(C1)
    assert json.loads((tmp_path / "backends.json").read_text())["standby"] == [C2]

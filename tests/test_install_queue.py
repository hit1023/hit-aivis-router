"""モデルインストールの順番待ち（キュー）のテスト。

- インストール中に次のファイルを受け付け、順番に1本ずつ処理する
- 順番待ちの上限・ジョブごとの状態 API
- 再起動時の積み直し（実行中を先に、あとは受け付けた順）と、二重の合図の読み飛ばし
- RabbitMQ に繋がらないときはプロセス内のキューで動く
- RabbitMQ のメッセージ処理（ジョブ ID を読んでハンドラへ渡す・読めないものは捨てる）
"""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app import backend_pool as bp
from app.aivis_client import AivisClient
from app.backend_pool import BackendPool
from app.config import settings
from app.install_queue import InstallQueue, RabbitInstallQueue
from app.model_manager import ModelManager

A, B = "http://192.168.0.21:10101", "http://192.168.0.22:10101"


@pytest_asyncio.fixture()
async def env(tmp_path, monkeypatch):
    from app import main as m

    async def noop(self):
        return None
    monkeypatch.setattr(ModelManager, "refresh", noop)
    monkeypatch.setattr(bp.Backend, "refresh", noop)
    monkeypatch.setattr(bp.Backend, "close", noop)
    monkeypatch.setattr(settings, "tts_provider", "local")
    monkeypatch.setattr(settings, "install_jobs_dir", str(tmp_path / "jobs"))
    monkeypatch.setattr(settings, "install_retry_base", 0.01)
    monkeypatch.setattr(settings, "install_queue_max", 5)
    m.pool = BackendPool([A, B], store_path=tmp_path / "backends.json")
    m._install_job.clear()
    async with AsyncClient(transport=ASGITransport(app=m.app), base_url="http://test") as ac:
        ac.m = m
        yield ac


def _gate():
    """台への送信を、テスト側が開けるまで止めておく仕掛け。送った順も記録する。"""
    log, opened = [], asyncio.Event()

    async def fake(self, filename, data):
        log.append(("begin", filename, self.base_url))
        await opened.wait()
        log.append(("end", filename, self.base_url))
    return fake, log, opened


async def _wait(client, job_id, states=("done", "failed")):
    for _ in range(300):
        st = (await client.get(f"/models/install/jobs/{job_id}")).json()
        if st.get("state") in states:
            return st
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not reach {states}: {st}")


@pytest.mark.asyncio
async def test_second_upload_is_queued_and_runs_after_first(env, monkeypatch):
    fake, log, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)

    r1 = await env.post("/models/install", files={"file": ("one.aivmx", b"1")})
    assert r1.status_code == 202 and r1.json()["state"] == "running" and r1.json()["position"] == 0
    r2 = await env.post("/models/install", files={"file": ("two.aivmx", b"2")})
    # 以前は 409 で断っていた。いまは順番待ちで受け付ける
    assert r2.status_code == 202 and r2.json()["state"] == "queued" and r2.json()["position"] == 1
    j1, j2 = r1.json()["job_id"], r2.json()["job_id"]

    st = (await env.get("/models/install/status")).json()
    assert st["job_id"] == j1 and [q["job_id"] for q in st["queue"]] == [j2]
    q2 = (await env.get(f"/models/install/jobs/{j2}")).json()
    assert q2["state"] == "queued" and q2["position"] == 1

    opened.set()
    assert (await _wait(env, j1))["state"] == "done"
    assert (await _wait(env, j2))["state"] == "done"
    # 1本目が全台で終わってから2本目が始まる（重ならない）
    names = [f for kind, f, _ in log]
    assert names.index("two.aivmx") > max(i for i, f in enumerate(names) if f == "one.aivmx")
    assert (await env.get("/models/install/status")).json()["queue"] == []


@pytest.mark.asyncio
async def test_queued_event_is_published_with_position(env, monkeypatch):
    from app.events import bus
    fake, _, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)
    q = bus.subscribe()
    try:
        r1 = await env.post("/models/install", files={"file": ("one.aivmx", b"1")})
        r2 = await env.post("/models/install", files={"file": ("two.aivmx", b"2")})
        opened.set()
        await _wait(env, r2.json()["job_id"])
        got = []
        while not q.empty():
            got.append(q.get_nowait())
    finally:
        bus.unsubscribe(q)
    j1, j2 = r1.json()["job_id"], r2.json()["job_id"]
    queued = [e for e in got if e["type"] == "queued"]
    assert [(e["job_id"], e["position"]) for e in queued] == [(j2, 1)]   # すぐ始まった1本目には出ない
    starts = [e["job_id"] for e in got if e["type"] == "start"]
    finishes = [e["job_id"] for e in got if e["type"] == "finish"]
    assert starts == [j1, j2] and finishes == [j1, j2]


@pytest.mark.asyncio
async def test_queue_limit_returns_429(env, monkeypatch):
    fake, _, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)
    monkeypatch.setattr(settings, "install_queue_max", 1)
    assert (await env.post("/models/install", files={"file": ("a.aivmx", b"a")})).json()["state"] == "running"
    assert (await env.post("/models/install", files={"file": ("b.aivmx", b"b")})).json()["state"] == "queued"
    r = await env.post("/models/install", files={"file": ("c.aivmx", b"c")})
    assert r.status_code == 429 and "順番待ち" in r.json()["detail"]
    opened.set()


@pytest.mark.asyncio
async def test_unknown_job_is_404(env):
    assert (await env.get("/models/install/jobs/nope1234")).status_code == 404


@pytest.mark.asyncio
async def test_restart_requeues_running_first_then_queued_in_order(env, monkeypatch):
    m = env.m
    sent = []

    async def fake(self, filename, data):
        sent.append((filename, self.base_url))
    monkeypatch.setattr(AivisClient, "install_model", fake)
    store = m._store()
    # 再起動の直前: r が途中（A は済み）、q1・q2 が順番待ち
    store.create({"job_id": "q2000000", "state": "queued", "filename": "q2.aivmx", "created": 3.0, "nodes": {}}, b"q2")
    store.create({"job_id": "q1000000", "state": "queued", "filename": "q1.aivmx", "created": 2.0, "nodes": {}}, b"q1")
    store.create({"job_id": "r0000000", "state": "running", "filename": "r.aivmx", "created": 1.0,
                  "nodes": {A: {"status": "done", "attempts": 1, "error": None},
                            B: {"status": "running", "attempts": 1, "error": None}}}, b"r")
    m._install_job.clear()
    await m._resume_install_jobs()
    for j in ("r0000000", "q1000000", "q2000000"):
        assert (await _wait(env, j))["state"] == "done"
    # 途中のものは残りの台（B）だけ、順番待ちは受け付けた順に全台へ
    assert sent[0] == ("r.aivmx", B)
    assert [f for f, _ in sent[1:]] == ["q1.aivmx", "q1.aivmx", "q2.aivmx", "q2.aivmx"]


@pytest.mark.asyncio
async def test_duplicate_signal_for_same_job_runs_once(env, monkeypatch):
    m = env.m
    calls = []

    async def fake(self, filename, data):
        calls.append(self.base_url)
        await asyncio.sleep(0.05)
    monkeypatch.setattr(AivisClient, "install_model", fake)
    m._store().create({"job_id": "dup00000", "state": "queued", "filename": "d.aivmx", "created": 1.0, "nodes": {}}, b"d")
    # RabbitMQ の再配達などで、同じジョブの合図が2回届いた想定
    await asyncio.gather(m._process_install_job("dup00000"), m._process_install_job("dup00000"))
    await m._process_install_job("dup00000")   # 終わったあとに遅れて届いた分も読み飛ばす
    assert sorted(calls) == [A, B]
    assert m._store().load("dup00000")["state"] == "done"


@pytest.mark.asyncio
async def test_new_upload_keeps_queued_jobs_on_disk(env, monkeypatch):
    fake, _, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)
    r1 = await env.post("/models/install", files={"file": ("one.aivmx", b"1")})
    r2 = await env.post("/models/install", files={"file": ("two.aivmx", b"2")})
    r3 = await env.post("/models/install", files={"file": ("three.aivmx", b"3")})
    store = env.m._store()
    for r in (r1, r2, r3):   # 新しいジョブを作っても、待っている・実行中のファイルは消さない
        assert store.has_data(r.json()["job_id"])
    opened.set()
    await _wait(env, r3.json()["job_id"])


@pytest.mark.asyncio
async def test_falls_back_to_local_queue_when_rabbitmq_unreachable():
    handled = []

    async def handler(job_id):
        handled.append(job_id)
    q = InstallQueue(handler)
    await q.start("amqp://guest:guest@127.0.0.1:1/", "aivis.install")   # 誰も待っていないポート
    try:
        assert q.kind == "local"
        await q.put("abc")
        for _ in range(50):
            if handled:
                break
            await asyncio.sleep(0.01)
        assert handled == ["abc"]
    finally:
        await q.close()


class _FakeMessage:
    def __init__(self, body: bytes):
        self.body = body
        self.processed = None

    def process(self, requeue=False, ignore_processed=False):
        msg = self

        @asynccontextmanager
        async def cm():
            try:
                yield
            except Exception:
                msg.processed = ("reject", requeue)
                raise
            msg.processed = ("ack", None)
        return cm()


@pytest.mark.asyncio
async def test_rabbit_message_passes_job_id_and_acks():
    handled = []

    async def handler(job_id):
        handled.append(job_id)
    rq = RabbitInstallQueue("amqp://unused/", "aivis.install", handler)
    msg = _FakeMessage(json.dumps({"job_id": "j1234567"}).encode())
    await rq._on_message(msg)
    assert handled == ["j1234567"] and msg.processed == ("ack", None)

    bad = _FakeMessage(b"not json")
    await rq._on_message(bad)          # 読めないものは捨てる（ハンドラは呼ばない・例外にしない）
    assert handled == ["j1234567"] and bad.processed == ("ack", None)


# --- 取り消し ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancel_queued_job_skips_it_and_removes_file(env, monkeypatch):
    from app.events import bus
    fake, log, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)
    q = bus.subscribe()
    try:
        r1 = await env.post("/models/install", files={"file": ("one.aivmx", b"1")})
        r2 = await env.post("/models/install", files={"file": ("two.aivmx", b"2")})
        r3 = await env.post("/models/install", files={"file": ("three.aivmx", b"3")})
        j1, j2, j3 = (r.json()["job_id"] for r in (r1, r2, r3))
        c = await env.delete(f"/models/install/jobs/{j2}")
        assert c.status_code == 200 and c.json()["state"] == "cancelled"
        assert not env.m._store().has_data(j2)
        st = (await env.get("/models/install/status")).json()
        assert [x["job_id"] for x in st["queue"]] == [j3] and st["queue"][0]["position"] == 1
        assert st["queue_backend"] == "local"
        opened.set()
        await _wait(env, j3)
        got = []
        while not q.empty():
            got.append(q.get_nowait())
    finally:
        bus.unsubscribe(q)
    assert "two.aivmx" not in [f for _, f, _ in log]          # 取り消したものは台へ送らない
    assert (await env.get(f"/models/install/jobs/{j2}")).json()["state"] == "cancelled"
    assert [e["job_id"] for e in got if e["type"] == "cancelled"] == [j2]
    assert [e["job_id"] for e in got if e["type"] == "start"] == [j1, j3]


@pytest.mark.asyncio
async def test_cannot_cancel_running_or_finished_or_unknown(env, monkeypatch):
    fake, _, opened = _gate()
    monkeypatch.setattr(AivisClient, "install_model", fake)
    j1 = (await env.post("/models/install", files={"file": ("one.aivmx", b"1")})).json()["job_id"]
    for _ in range(50):          # 取り出されて実行中になるまで待つ
        if j1 in env.m._install_running:
            break
        await asyncio.sleep(0.01)
    assert (await env.delete(f"/models/install/jobs/{j1}")).status_code == 409
    opened.set()
    await _wait(env, j1)
    assert (await env.delete(f"/models/install/jobs/{j1}")).status_code == 409   # 終わったもの
    assert (await env.delete("/models/install/jobs/nope0000")).status_code == 404


@pytest.mark.asyncio
async def test_cancel_queued_retry_restores_retryable_state(env):
    m = env.m
    # 一部の台が失敗したジョブの「やり直し」が順番待ちになっている状態
    job = {"job_id": "rt000000", "state": "queued", "retry": True, "retryable": False, "filename": "a.aivmx",
           "created": 1.0, "nodes": {A: {"status": "done", "attempts": 1, "error": None},
                                     B: {"status": "failed", "attempts": 1, "error": "refused"}}}
    m._store().create(job, b"a")
    m._install_job.clear()
    m._install_job.update(job)
    c = await env.delete("/models/install/jobs/rt000000")
    assert c.status_code == 200 and c.json()["state"] == "done"
    after = m._store().load("rt000000")
    assert after["retryable"] is True and not after.get("retry") and m._store().has_data("rt000000")
    assert m._install_job["state"] == "done"
    # 取り消したあと、もう一度やり直しを頼める
    assert (await env.post("/models/install/retry")).status_code == 202

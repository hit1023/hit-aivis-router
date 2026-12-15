"""モデルインストールの順番待ち（キュー）。

アップロードされたモデルは、まずジョブとしてディスク（install_jobs）に保存し、
ジョブ ID だけをこのキューに積む。取り出し役（コンシューマ）は1本ずつ順に処理する。

- RABBITMQ_URL があれば RabbitMQ を使う（耐久キュー・永続メッセージ・prefetch=1）。
  ルーターが処理の途中で落ちても、受領確認(ack)前のメッセージは RabbitMQ に残り、
  再接続・再起動のあとに続きから処理される。
- 無い・繋がらないときは、同じプロセス内の asyncio.Queue で同じことをする（機能は落とさない）。

どちらの場合も「何を・どこまでやったか」はディスクのジョブが正。キューは「次に何をやるか」の
合図だけを運ぶ。同じジョブの合図が2回届いても、処理側（main._process_install_job）が
終わったジョブ・処理中のジョブを読み飛ばすので二重には動かない。

RabbitMQ はルーターと同じホスト（h-1）の中だけで使う想定。外（インターネット）には公開しない。
"""
import asyncio
import json
import logging
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

Handler = Callable[[str], Awaitable[None]]


class LocalInstallQueue:
    """プロセス内のキュー。ワーカーは最初に積まれたときに、そのときのイベントループで起動する。"""

    kind = "local"

    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self._q: Optional[asyncio.Queue] = None
        self._worker: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _ensure_worker(self) -> None:
        loop = asyncio.get_running_loop()
        # テストなどでイベントループが作り直されたときは、キューもワーカーも作り直す
        if self._loop is not loop or self._worker is None or self._worker.done():
            if self._loop is not loop or self._q is None:
                self._q = asyncio.Queue()
            self._loop = loop
            self._worker = loop.create_task(self._run())

    async def _run(self) -> None:
        assert self._q is not None
        while True:
            job_id = await self._q.get()
            try:
                await self._handler(job_id)
            except Exception as exc:  # 1件の失敗で取り出しを止めない
                logger.error("インストールジョブ %s の処理で例外: %s", job_id, exc)

    async def start(self) -> None:
        self._ensure_worker()

    async def put(self, job_id: str) -> None:
        self._ensure_worker()
        assert self._q is not None
        self._q.put_nowait(job_id)

    async def close(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
        self._worker = None


class RabbitInstallQueue:
    """RabbitMQ のキュー（aio-pika）。接続が切れたら自動で繋ぎ直す（connect_robust）。"""

    kind = "rabbitmq"

    def __init__(self, url: str, queue_name: str, handler: Handler) -> None:
        self._url = url
        self._queue_name = queue_name
        self._handler = handler
        self._connection = None
        self._channel = None

    async def start(self) -> None:
        import aio_pika  # 使うときだけ読み込む（デスクトップ版などには入っていない）

        self._connection = await aio_pika.connect_robust(self._url, timeout=10)
        self._channel = await self._connection.channel()
        # 1本ずつ処理する（インストールは数百 MB を全台へ送るので、同時に走らせない）
        await self._channel.set_qos(prefetch_count=1)
        queue = await self._channel.declare_queue(self._queue_name, durable=True)
        await queue.consume(self._on_message)
        logger.info("RabbitMQ に接続しました（キュー %s）", self._queue_name)

    async def _on_message(self, message) -> None:
        # 処理が終わってから ack する。途中で落ちたら RabbitMQ が再配達する。
        # ハンドラが想定外に失敗したときは捨てる（requeue すると同じ失敗を繰り返すため）。
        # 捨てても、ジョブはディスクに残っていて、次の起動時に積み直される。
        async with message.process(requeue=False, ignore_processed=True):
            try:
                job_id = json.loads(message.body.decode("utf-8"))["job_id"]
            except (ValueError, KeyError, UnicodeDecodeError):
                logger.warning("読めないメッセージを捨てました: %r", message.body[:200])
                return
            await self._handler(job_id)

    async def put(self, job_id: str) -> None:
        import aio_pika

        if self._channel is None:
            raise RuntimeError("RabbitMQ に未接続です")
        await self._channel.default_exchange.publish(
            aio_pika.Message(
                body=json.dumps({"job_id": job_id}).encode("utf-8"),
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            ),
            routing_key=self._queue_name,
        )

    async def close(self) -> None:
        try:
            if self._connection is not None:
                await self._connection.close()
        except Exception as exc:
            logger.warning("RabbitMQ の切断に失敗: %s", exc)
        self._connection = None
        self._channel = None


class InstallQueue:
    """RabbitMQ を優先し、使えないときはプロセス内キューで動く窓口。"""

    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self._local = LocalInstallQueue(handler)
        self._rabbit: Optional[RabbitInstallQueue] = None

    @property
    def kind(self) -> str:
        return self._rabbit.kind if self._rabbit is not None else self._local.kind

    async def start(self, rabbitmq_url: str, queue_name: str) -> None:
        if rabbitmq_url:
            rabbit = RabbitInstallQueue(rabbitmq_url, queue_name, self._handler)
            try:
                await rabbit.start()
                self._rabbit = rabbit
                return
            except Exception as exc:
                logger.warning("RabbitMQ に接続できません（プロセス内のキューで動きます）: %s", exc)
                await rabbit.close()
        else:
            logger.info("RabbitMQ 無効（RABBITMQ_URL 未設定）: プロセス内のキューで順番待ちします")
        await self._local.start()

    async def put(self, job_id: str) -> None:
        if self._rabbit is not None:
            try:
                await self._rabbit.put(job_id)
                return
            except Exception as exc:
                logger.warning("RabbitMQ への登録に失敗（プロセス内のキューへ）: %s", exc)
        await self._local.put(job_id)

    async def close(self) -> None:
        if self._rabbit is not None:
            await self._rabbit.close()
            self._rabbit = None
        await self._local.close()

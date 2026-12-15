"""Проверки повторной сдачи 8c06f83. Из корня репозитория с установленными
requirements.txt выполнить python -m unittest -v test_editorial_review2
Только временные SQLite и имитаторы. Тесты проверяют ожидаемое поведение.
При изменении сигнатур адаптировать вызовы, сохранив проверяемые условия.
"""
import asyncio
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from editorial.bot import build_editorial_router
from editorial.models import PostStatus
from editorial.publisher import ChannelPublisher
from tests import test_editorial_v01 as existing


class RepeatReview(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        t = self.t = existing.EditorialV01TestSuite()
        t.setUp()
        self.addCleanup(t.tearDown)
        self.s, self.o, self.db = t.service, t.owner_id, t.db
        self.bot = AsyncMock()
        self.due = datetime.now(t.config.tz) + timedelta(hours=2)
        self.chat = NS(id=self.o, type="private")
        self.router = build_editorial_router(config=t.config, db=t.db,
            memory=t.memory,budget=t.budget,service=self.s,publisher=t.publisher,
            providers=t.providers,bot=self.bot)
        p, v, _ = await self.s.create_autonomous_post(self.o)
        self.pid, self.vid = p.id, v.id

    def schedule(self):
        self.s.approve_post(self.o, self.pid, self.vid, scheduled_at=self.due.isoformat())

    async def click(self, action):
        callback = NS(from_user=NS(id=self.o),message=NS(chat=self.chat),
                      data=f"ed:{action}:{self.pid}:{self.vid}", answer=AsyncMock())
        await self.router.callback_query.handlers[0].callback(callback)

    async def test_test_only_blocks_old_destination_after_config_change(self):
        self.schedule()
        cfg = replace(self.t.config, channel_id="@new_target", allow_main_channel_publish=False)
        pub = ChannelPublisher(cfg, self.db, self.t.sender)
        try:
            await pub.process_due_schedules(now=self.due)
        except (ValueError, PermissionError):
            pass
        self.assertFalse(self.t.sender.sent, "В режиме теста вышел пост из старой очереди")

    async def test_no_live_schedule_created_while_disabled(self):
        t = self.t
        cfg = replace(t.config,allow_main_channel_publish=False)
        pub = ChannelPublisher(cfg,self.db,t.sender)
        self.s.config = cfg
        self.router = build_editorial_router(config=cfg,db=t.db,memory=t.memory,
            budget=t.budget,service=self.s,publisher=pub,providers=t.providers,bot=self.bot)
        await self.click("approve")
        slot = self.db.get_post(self.pid).scheduled_at
        if slot:
            await t.publisher.process_due_schedules(now=datetime.fromisoformat(slot))
        self.assertFalse(t.sender.sent, "После включения публикации ушёл тестовый черновик")

    async def test_voice_input_blocks_scheduled_post_before_transcription(self):
        self.schedule()
        await self.click("revise")
        started,release = asyncio.Event(),asyncio.Event()
        async def download(file_id,destination):
            Path(destination).write_bytes(b"mock")
        self.bot.download.side_effect=download
        original=self.t.providers.transcribe
        async def wait_for_voice(*args,**kwargs):
            started.set()
            await release.wait()
            return await original(*args,**kwargs)
        self.t.providers.transcribe=wait_for_voice
        msg=NS(chat=self.chat,from_user=NS(id=self.o),text=None,caption=None,
               voice=NS(file_id="test"),photo=None,video=None,answer=AsyncMock())
        before=asyncio.all_tasks()
        task=asyncio.create_task(self.router.message.handlers[-1].callback(msg))
        try:
            await asyncio.wait_for(started.wait(),2)
            await self.t.publisher.process_due_schedules(now=self.due)
        finally:
            release.set()
            await task
            await asyncio.wait_for(asyncio.gather(*(asyncio.all_tasks()-before)),2)
        self.assertFalse(self.t.sender.sent,"Во время распознавания вышла старая версия")

    async def test_reschedule_never_moves_backwards(self):
        await self.click("approve")
        await self.click("resched")
        previous=self.db.get_post(self.pid).scheduled_at
        await self.click("resched")
        current=self.db.get_post(self.pid).scheduled_at
        self.assertGreaterEqual(datetime.fromisoformat(current),datetime.fromisoformat(previous))

    async def test_reconciled_delivery_in_archive(self):
        self.s.approve_post(self.o,self.pid,self.vid)
        self.t.sender.fail_on_text=TimeoutError()
        await self.t.publisher.publish_approved_post(self.pid,self.vid)
        self.assertEqual(self.db.get_post(self.pid).status,PostStatus.DELIVERY_UNKNOWN)
        self.s.resolve_delivery_unknown(self.o,self.pid,delivered=True)
        self.assertIn(self.db.get_version(self.vid).text,[x["text"] for x in self.db.list_archive()])

    async def test_partial_delivery_not_reused_for_different_media(self):
        t=self.t
        t.providers.next_text='X'*1300
        p,v,_=await self.s.create_autonomous_post(self.o)
        path=t.root/'one.jpg'
        path.write_bytes(b'old')
        _,v,_=self.s.attach_user_media(self.o,p.id,str(path),'photo')
        self.s.approve_post(self.o,p.id,v.id)
        t.sender.fail_on_text=TimeoutError()
        await t.publisher.publish_approved_post(p.id,v.id)
        self.assertEqual([x[0] for x in t.sender.sent],['photo'])
        self.s.resolve_delivery_unknown(self.o,p.id,delivered=False)
        t.sender.fail_on_text=None
        path=t.root/'two.jpg'
        path.write_bytes(b'new')
        try:
            _,v,_=self.s.attach_user_media(self.o,p.id,str(path),'photo',replace_existing=True)
            self.s.approve_post(self.o,p.id,v.id)
            await t.publisher.publish_approved_post(p.id,v.id)
        except (ValueError,PermissionError):
            pass
        self.assertNotEqual([x[0] for x in t.sender.sent],['photo','text'],
                            "Вышел текст новой версии без её согласованного фото")


    def test_v1_usage_preserves_unknown_after_upgrade(self):
        import sqlite3
        from editorial.db import EditorialDB
        path = self.t.root / "v1.db"
        # Старое ограничение CHECK из 149c450. Остальные таблицы создаёт EditorialDB.
        con = sqlite3.connect(path)
        try:
            con.executescript("""CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL UNIQUE,
    post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('reserved', 'settled', 'failed', 'aborted_on_restart')),
    estimated_usd REAL NOT NULL DEFAULT 0.0,
    actual_usd REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
PRAGMA user_version=1;""")
        finally:
            con.close()
        db = EditorialDB(path)
        db.reserve_usage(operation_id="migration",post_id=None,kind="text",
                         provider="openai",model="x",estimated_usd=0.1)
        try:
            db.mark_usage_unknown("migration","timeout")
        except sqlite3.IntegrityError as exc:
            self.fail(f"База помечена как v{db.get_schema_version()}, осталось старое ограничение: {exc}")
        with db.connect() as conn:
            status = conn.execute("SELECT status FROM api_usage WHERE operation_id='migration'").fetchone()[0]
        self.assertEqual(status, "unknown_pending_reconcile")

if __name__ == "__main__":
    unittest.main()

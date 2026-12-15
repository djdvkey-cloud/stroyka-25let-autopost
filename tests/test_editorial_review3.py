"""Проверки перед публичным запуском, исходный SHA 610f21c.
Положить в корень репозитория и выполнить python -m unittest -v test_editorial_review3
Используются только имитаторы и временная БД из tests/test_editorial_review2.py.
"""
import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from editorial.models import PostStatus
from editorial.publisher import ChannelPublisher
from tests import test_editorial_review2 as prior


class ProductionChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ctx = prior.RepeatReview()
        await self.ctx.asyncSetUp()
        self.addCleanup(self.ctx.doCleanups)

    async def test_old_channel_becoming_test_requires_new_approval(self):
        a = self.ctx
        a.schedule()
        cfg = replace(a.t.config, channel_id="@new_target",
                      test_channel_id=a.t.config.channel_id)
        pub = ChannelPublisher(cfg, a.db, a.t.sender)
        await pub.process_due_schedules(now=a.due)
        self.assertFalse(a.t.sender.sent)
        self.assertEqual(a.db.get_post(a.pid).status, PostStatus.AWAITING_APPROVAL)

    async def test_no_lock_leak_on_ack_timeout(self):
        a = self.ctx
        a.schedule()
        await a.click("revise")
        msg = NS(chat=a.chat, from_user=NS(id=a.o), text="Уточни текст",
                 caption=None, voice=None, photo=None, video=None,
                 answer=AsyncMock(side_effect=TimeoutError()))
        before = asyncio.all_tasks()
        try:
            await a.router.message.handlers[-1].callback(msg)
        except TimeoutError:
            pass
        spawned = asyncio.all_tasks() - before
        if spawned:
            await asyncio.wait_for(asyncio.gather(*spawned), 3)
        post = a.db.get_post(a.pid)
        self.assertIsNone(post.active_op_id)
        self.assertIsNone(post.scheduled_at)

    async def test_legacy_reconcile_cannot_confirm_new_attempt(self):
        a = self.ctx
        a.s.approve_post(a.o, a.pid, a.vid)
        a.t.sender.fail_on_text = TimeoutError()
        await a.t.publisher.publish_approved_post(a.pid, a.vid)
        self.assertTrue(a.db.get_post(a.pid).delivery_attempt_id)
        cb = NS(from_user=NS(id=a.o), message=NS(chat=a.chat),
                data=f"ed:reconcile:{a.pid}:yes", answer=AsyncMock())
        await a.router.callback_query.handlers[0].callback(cb)
        self.assertEqual(a.db.get_post(a.pid).status, PostStatus.DELIVERY_UNKNOWN)


if __name__ == "__main__":
    unittest.main()

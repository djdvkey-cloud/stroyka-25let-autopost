"""Независимая проверка stroyka-25let-autopost, SHA 149c4502ec84892b3994f46f6332221e19e81a97.
Положить в корень рабочей копии с установленными requirements.txt и выполнить
python -m unittest -v test_editorial_review

Проверки описывают ожидаемое безопасное поведение. На указанном SHA они должны
выявить ошибки. Временная SQLite и имитаторы проекта. Без API-ключей и сети.
Тесты кнопок вызывают обработчик напрямую, без транспорта Telegram.
При изменении интерфейса обработчиков следует адаптировать метод click.
"""
import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from editorial.bot import build_editorial_router
from editorial.models import PostStatus
from tests import test_editorial_v01 as existing


class EditorialReview(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        t = self.case = existing.EditorialV01TestSuite()
        t.setUp()
        self.addCleanup(t.tearDown)
        self.service, self.db, self.owner = t.service, t.db, t.owner_id
        self.bot = AsyncMock()
        self.router = build_editorial_router(
            config=t.config, db=t.db, memory=t.memory, budget=t.budget,
            service=t.service, publisher=t.publisher, providers=t.providers, bot=self.bot)
        p, v, _ = await self.service.create_autonomous_post(self.owner)
        self.pid, self.vid = p.id, v.id

    def post(self):
        return self.db.get_post(self.pid)

    async def click(self, action, group=False):
        chat = SimpleNamespace(id=-9999 if group else self.owner,
                               type='supergroup' if group else 'private')
        data = 'ed:export' if action == 'export' else f'ed:{action}:{self.pid}:{self.vid}'
        cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=self.owner),
                             message=SimpleNamespace(chat=chat), answer=AsyncMock())
        before = asyncio.all_tasks()
        await self.router.callback_query.handlers[0].callback(cb)
        spawned = asyncio.all_tasks() - before
        if spawned:
            await asyncio.wait_for(asyncio.gather(*spawned), timeout=3)

    async def test_repeat_schedule_keeps_slot(self):
        await self.click('approve')
        first = self.post().scheduled_at
        self.assertIsNotNone(first)
        await self.click('approve')
        self.assertEqual(self.post().scheduled_at, first)

    async def test_test_send_preserves_production_schedule(self):
        await self.click('approve')
        before = self.post()
        await self.click('pubtest')
        after = self.post()
        self.assertEqual((after.status, after.scheduled_at, after.target_channel),
                         (before.status, before.scheduled_at, before.target_channel))

    async def test_test_send_does_not_enter_real_archive(self):
        before = self.db.list_archive()
        await self.click('pubtest')
        self.assertTrue(self.case.sender.sent)
        self.assertEqual(self.db.list_archive(), before)

    async def test_old_buttons_cannot_republish(self):
        await self.click('pubnow')
        self.assertEqual(self.post().status, PostStatus.PUBLISHED)
        await self.click('reject')
        await self.click('pubnow')
        self.assertEqual(len(self.case.sender.sent), 1)

    async def test_unknown_stays_blocked_until_reconciled(self):
        self.case.sender.fail_on_text = TimeoutError()
        await self.click('pubnow')
        self.assertEqual(self.post().status, PostStatus.DELIVERY_UNKNOWN)
        self.case.sender.fail_on_text = None
        await self.click('reject')
        await self.click('pubnow')
        self.assertFalse(self.case.sender.sent)

    async def test_export_never_sent_to_owner_group(self):
        await self.click('export', group=True)
        for call in self.bot.send_document.await_args_list:
            dest = call.args[0] if call.args else call.kwargs['chat_id']
            self.assertEqual(str(dest), str(self.owner))

    async def test_cannot_override_approved_channel(self):
        t = self.case
        self.service.approve_post(self.owner, self.pid, self.vid,
                                  target_channel=t.config.test_channel_id)
        try:
            await t.publisher.publish_approved_post(
                self.pid, self.vid, override_channel=t.config.channel_id)
        except (PermissionError, ValueError):
            pass
        self.assertNotIn(t.config.channel_id, [item[1] for item in t.sender.sent])

    async def attach(self):
        f = self.case.root / 'image.jpg'
        f.write_bytes(b'original')
        _, v, _ = self.service.attach_user_media(self.owner, self.pid, str(f), 'photo')
        self.vid = v.id
        self.service.approve_post(self.owner, self.pid, self.vid)
        return f

    async def test_changed_media_is_not_sent(self):
        f = await self.attach()
        f.write_bytes(b'changed')
        try:
            await self.case.publisher.publish_approved_post(self.pid, self.vid)
        except (ValueError, PermissionError):
            pass
        self.assertFalse(self.case.sender.sent)

    async def test_reaction_ids_are_not_substrings(self):
        await self.attach()
        t = self.case
        await t.publisher.publish_approved_post(self.pid, self.vid)
        mid = self.post().published_media_ids[0]
        before = self.post().reactions_json
        t.publisher.record_reaction_count_update(mid // 10, {'like': 7})
        self.assertEqual(self.post().reactions_json, before)

    async def test_no_publication_while_owner_edit_in_progress(self):
        t = self.case
        due = datetime.now(t.config.tz) + timedelta(hours=2)
        self.service.approve_post(self.owner, self.pid, self.vid, scheduled_at=due.isoformat())
        started, release = asyncio.Event(), asyncio.Event()
        original = t.providers.generate

        async def hold(*args):
            started.set()
            await release.wait()
            return await original(*args)

        t.providers.generate = hold
        job = asyncio.create_task(self.service.revise_post_text(self.owner, self.pid, 'Обнови текст'))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await t.publisher.process_due_schedules(now=due)
        finally:
            release.set()
            await job
        self.assertFalse(t.sender.sent)

    async def test_timeout_keeps_reserve(self):
        t = self.case
        before = t.budget.get_summary()['monthly_spend_usd']
        t.providers.generate = AsyncMock(side_effect=TimeoutError())
        try:
            await t.service.revise_post_text(self.owner, self.pid, 'Уточни текст')
        except TimeoutError:
            pass
        self.assertGreater(t.budget.get_summary()['monthly_spend_usd'], before)


if __name__ == '__main__':
    unittest.main()

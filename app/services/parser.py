import asyncio
import logging
import random
from datetime import datetime, timezone, timedelta

from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from types import SimpleNamespace
from sqlalchemy.dialects.postgresql import insert
from telethon.tl.types import User as TLUser

from app.config import settings
from app.db.session import Session
from app.db.models import User, TgAccount, Chat, OwnerProfile, ChatRoom, PersonalChat, ParticipantSeen
from app.services.gift_detector import get_profile_gifts
from app.services.account_manager import AccountManager

logger = logging.getLogger(__name__)


class ParserService:
    def __init__(self, accounts: AccountManager):
        self.accounts = accounts
        self.user_locks: dict[int, asyncio.Lock] = {}
        self.chat_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.stop_events: dict[int, asyncio.Event] = {}

    def is_running(self, telegram_user_id: int) -> bool:
        event = self.stop_events.get(telegram_user_id)
        return event is not None and not event.is_set()

    def stop(self, telegram_user_id: int) -> bool:
        event = self.stop_events.get(telegram_user_id)
        if event is None or event.is_set():
            return False
        event.set()
        return True

    async def _check_and_issue(self, client, sender, chat, user_id, paid_active, send_result, gift_result=None):
        """Return (status, gift_count, links). Notification failures never become access errors.

        gift_result may be pre-fetched by the bounded parallel scanner.
        """
        if not isinstance(sender, TLUser) or sender.bot or sender.deleted:
            return "skipped", 0, []

        try:
            count, links = gift_result if gift_result is not None else await get_profile_gifts(client, sender)
        except Exception:
            logger.exception(
                "NFT_ACCESS_ERROR account_id=%s chat_id=%s user_id=%s username=%s",
                chat.account_id, chat.peer_id, sender.id, sender.username,
            )
            return "access_error", 0, []

        logger.info(
            "NFT_CHECK account_id=%s chat_id=%s user_id=%s username=%s unique_count=%s links=%s",
            chat.account_id, chat.peer_id, sender.id, sender.username, count, links,
        )
        if count <= 0:
            return "no_gifts", 0, []

        now = datetime.now(timezone.utc)
        async with Session() as db:
            # Insert if new, then lock/read the canonical row. A previous version could
            # leave an unissued row after failing to deliver its Telegram notification.
            stmt = insert(OwnerProfile).values(
                telegram_user_id=sender.id,
                username=sender.username,
                display_name=' '.join(filter(None, [sender.first_name, sender.last_name])),
                gift_count=count,
                gift_links='\n'.join(links),
                source_chat_title=chat.title,
                source_chat_id=chat.peer_id,
                discovered_by_account_id=chat.account_id,
                discovered_at=now,
                issued_to_user_id=None,
                issued_at=None,
            ).on_conflict_do_nothing(index_elements=['telegram_user_id'])
            await db.execute(stmt)
            row = await db.scalar(
                select(OwnerProfile)
                .where(OwnerProfile.telegram_user_id == sender.id)
                .with_for_update()
            )
            if row is None:
                await db.rollback()
                logger.error("NFT_DB_ERROR user_id=%s: row missing after insert", sender.id)
                return "db_error", count, links

            # Keep existing owner details fresh, including when reclaiming an orphaned row.
            row.username = sender.username
            row.display_name = ' '.join(filter(None, [sender.first_name, sender.last_name]))
            row.gift_count = count
            row.gift_links = '\n'.join(links)
            row.source_chat_title = chat.title
            row.source_chat_id = chat.peer_id
            row.discovered_by_account_id = chat.account_id

            if row.issued_to_user_id not in (None, user_id):
                assigned_to_other = row.issued_to_user_id
                await db.commit()
                logger.info(
                    "NFT_ALREADY_ASSIGNED user_id=%s assigned_to=%s",
                    sender.id, assigned_to_other,
                )
                return "already_assigned", count, links

            if row.issued_to_user_id is None:
                row.issued_to_user_id = user_id
                row.issued_at = now

            if row.delivered_at is not None:
                await db.commit()
                logger.info("NFT_ALREADY_DELIVERED user_id=%s recipient=%s", sender.id, user_id)
                return "already_delivered", count, links

            await db.commit()

        try:
            await send_result(sender.username, sender.id, count, links, chat.title)
        except Exception:
            # Do not release the globally unique profile: it is reserved for this user.
            # delivered_at stays NULL, so the next parser run retries the notification.
            logger.exception(
                "NFT_NOTIFICATION_PENDING owner_id=%s recipient_id=%s username=%s",
                sender.id, user_id, sender.username,
            )
            return "notification_pending", count, links

        async with Session() as db:
            row = await db.scalar(
                select(OwnerProfile)
                .where(OwnerProfile.telegram_user_id == sender.id)
                .with_for_update()
            )
            if row and row.issued_to_user_id == user_id and row.delivered_at is None:
                row.delivered_at = datetime.now(timezone.utc)
            trial_user = await db.get(User, user_id)
            if not paid_active and trial_user:
                trial_user.trial_profiles_sent += 1
            await db.commit()

        logger.info(
            "NFT_DELIVERED owner_id=%s recipient_id=%s username=%s gift_count=%s",
            sender.id, user_id, sender.username, count,
        )
        return "sent", count, links

    async def run_for(self, telegram_user_id: int, send_result, send_status, personal: bool = False, limit_override: int | None = None, chats_override=None, chat_member_counts=None):
        lock = self.user_locks.setdefault(telegram_user_id, asyncio.Lock())
        if lock.locked():
            await send_status('Ваш поиск уже выполняется.', False)
            return

        async with lock:
            stop_event = asyncio.Event()
            self.stop_events[telegram_user_id] = stop_event
            try:
                async with Session() as db:
                    user = await db.get(User, telegram_user_id)
                    now = datetime.now(timezone.utc)
                    if not user:
                        await send_status('Пользователь не найден. Выполните /start.', False)
                        return
                    if user.is_blocked and telegram_user_id not in settings.admins:
                        await send_status('Доступ к парсеру ограничен администратором.', False)
                        return
                    paid_active = bool(user.access_until and user.access_until > now)
                    from app.services.bot_settings import get_value
                    trial_limit = await get_value("trial_max_profiles")
                    trial_active = bool(user.trial_used and user.trial_profiles_sent < trial_limit)
                    if not paid_active and not trial_active and telegram_user_id not in settings.admins:
                        await send_status('Доступ не активен или лимит пробного периода исчерпан. Оформите доступ в главном меню.', False)
                        return
                    from app.services.bot_settings import get_value
                    cooldown_seconds = await get_value("personal_parser_cooldown_seconds") if personal else await get_value("parser_cooldown_seconds")
                    max_results = min(10, limit_override or 10) if personal else await get_value("parser_max_results")
                    trial_limit = await get_value("trial_max_profiles")
                    is_admin = telegram_user_id in settings.admins
                    if not is_admin and user.last_parser_at and now - user.last_parser_at < timedelta(seconds=cooldown_seconds):
                        left = int(cooldown_seconds - (now - user.last_parser_at).total_seconds())
                        await send_status(f'Следующий запуск будет доступен через {max(left, 1)} сек.', False)
                        return
                    if not is_admin:
                        user.last_parser_at = now
                    trial_remaining = trial_limit - user.trial_profiles_sent
                    await db.commit()

                target = max_results if paid_active or is_admin else max(0, trial_remaining)
                if personal:
                    target = min(10, target)
                sent = 0
                attempted_count = 0
                successful_checks = 0
                access_errors = 0
                notification_errors = 0
                checked_successfully: set[int] = set()
                attempted_by_account: set[tuple[int, int]] = set()
                found_names: list[str] = []
                started_at = asyncio.get_running_loop().time()

                def elapsed_text():
                    seconds = int(asyncio.get_running_loop().time() - started_at)
                    return f"{seconds // 60:02d}:{seconds % 60:02d}"

                def progress_text(chat_title: str = '', prefix: str = 'Парсер работает'):
                    elapsed_seconds = max(1, int(asyncio.get_running_loop().time() - started_at))
                    speed = attempted_count / elapsed_seconds
                    return (
                        f"{prefix}\n"
                        f"Прошло времени: {elapsed_text()}\n"
                        f"Скорость: {speed:.1f} проф./сек.\n"
                        f"Профилей просмотрено: {attempted_count}\n"
                        f"Успешных проверок NFT: {successful_checks}\n"
                        f"Ошибок доступа к профилям: {access_errors}\n"
                        f"Найдено профилей: {sent}/{target}"
                        + (f"\nОшибок отправки уведомления: {notification_errors}" if notification_errors else "")
                    )

                async with Session() as db:
                    if chats_override is not None:
                        # A personal search is strictly scoped to the chat links
                        # supplied for this run; saved chats are never added implicitly.
                        chats = list(chats_override)
                    elif personal:
                        own = (await db.scalars(select(PersonalChat).where(
                            PersonalChat.user_id == telegram_user_id,
                            PersonalChat.enabled.is_(True)
                        ).order_by(PersonalChat.id))).all()
                        chats = [SimpleNamespace(account_id=x.account_id, peer_id=x.peer_id, title=x.title, id=x.id) for x in own]
                    else:
                        chats = (await db.scalars(
                            select(Chat).join(ChatRoom, Chat.room_id == ChatRoom.id, isouter=True)
                            .where(Chat.enabled.is_(True), (Chat.room_id.is_(None)) | (ChatRoom.enabled.is_(True)))
                            .order_by(Chat.id)
                        )).all()
                    account_ids = set((await db.scalars(select(TgAccount.id).where(
                        TgAccount.is_enabled.is_(True), TgAccount.is_authorized.is_(True)
                    ))).all())
                chats = [chat for chat in chats if chat.account_id in account_ids]
                if not chats:
                    await send_status('Нет активных чатов у авторизованных аккаунтов. Проверьте раздел «Чаты» и статус Telethon-аккаунтов.', False)
                    return

                random.shuffle(chats)
                deadline = asyncio.get_running_loop().time() + settings.parser_job_timeout_seconds
                last_chat_title = '—'
                for chat in chats:
                    if stop_event.is_set() or sent >= target or asyncio.get_running_loop().time() > deadline:
                        break
                    last_chat_title = chat.title
                    await send_status(progress_text(), True)

                    try:
                        client = await self.accounts.ensure_client(chat.account_id)
                    except Exception:
                        logger.exception("Could not restore account %s for chat %s", chat.account_id, chat.title)
                        access_errors += 1
                        await send_status(progress_text(), True)
                        continue

                    chat_lock = self.chat_locks.setdefault((chat.account_id, chat.peer_id), asyncio.Lock())
                    if chat_lock.locked():
                        continue
                    async with chat_lock:
                        try:
                            entity = await client.get_entity(chat.peer_id)
                            candidates = []
                            try:
                                async for participant in client.iter_participants(entity):
                                    if stop_event.is_set():
                                        break
                                    candidates.append(participant)
                                    if len(candidates) >= settings.parser_scan_messages_limit * 5:
                                        break
                            except Exception:
                                logger.warning(
                                    "PARTICIPANT_ENUM_ERROR account_id=%s chat_id=%s",
                                    chat.account_id, chat.peer_id, exc_info=True,
                                )
                                candidates = []

                            if not personal and not candidates and not stop_event.is_set():
                                async for msg in client.iter_messages(entity, limit=settings.parser_scan_messages_limit):
                                    if stop_event.is_set():
                                        break
                                    try:
                                        sender = msg.sender or await msg.get_sender()
                                    except Exception:
                                        logger.warning(
                                            "MESSAGE_SENDER_ERROR account_id=%s chat_id=%s message_id=%s",
                                            chat.account_id, chat.peer_id, msg.id, exc_info=True,
                                        )
                                        continue
                                    if sender is not None:
                                        candidates.append(sender)

                            random.shuffle(candidates)
                            # Prepare a unique batch and update the sightings table in one
                            # transaction instead of one DB round-trip per participant.
                            batch = []
                            batch_ids = set()
                            for sender in candidates:
                                if not isinstance(sender, TLUser) or sender.bot or sender.deleted:
                                    continue
                                if sender.id in checked_successfully or sender.id in batch_ids:
                                    continue
                                account_user_key = (chat.account_id, sender.id)
                                if account_user_key in attempted_by_account:
                                    continue
                                attempted_by_account.add(account_user_key)
                                batch_ids.add(sender.id)
                                batch.append(sender)
                            if not batch:
                                continue

                            now_seen = datetime.now(timezone.utc)
                            async with Session() as seen_db:
                                values = [
                                    {"telegram_user_id": x.id, "username": x.username,
                                     "sightings": 1, "last_seen_at": now_seen}
                                    for x in batch
                                ]
                                stmt = pg_insert(ParticipantSeen).values(values).on_conflict_do_update(
                                    index_elements=["telegram_user_id"],
                                    set_={
                                        "sightings": ParticipantSeen.sightings + 1,
                                        "username": pg_insert(ParticipantSeen).excluded.username,
                                        "last_seen_at": now_seen,
                                    },
                                )
                                await seen_db.execute(stmt)
                                await seen_db.commit()

                            # Use a bounded worker pool. Workers pull the next profile only
                            # when ready, and stop pulling as soon as the requested number
                            # of owners has been issued. This prevents scanning the entire
                            # participant batch after reaching the result limit.
                            concurrency = max(1, min(4, int(getattr(
                                settings, "parser_max_profile_checks_per_account", 4
                            ))))
                            issue_lock = asyncio.Lock()
                            limit_reached = asyncio.Event()
                            candidate_queue: asyncio.Queue = asyncio.Queue()
                            for candidate in batch:
                                candidate_queue.put_nowait(candidate)

                            async def worker():
                                nonlocal attempted_count, successful_checks, access_errors, sent
                                nonlocal notification_errors
                                while not stop_event.is_set() and not limit_reached.is_set():
                                    if asyncio.get_running_loop().time() > deadline:
                                        return
                                    try:
                                        sender = candidate_queue.get_nowait()
                                    except asyncio.QueueEmpty:
                                        return
                                    # Another worker may have reached the target between
                                    # the previous loop condition and queue retrieval.
                                    if stop_event.is_set() or limit_reached.is_set() or sent >= target:
                                        return
                                    attempted_count += 1
                                    try:
                                        gift_count, gift_links = await get_profile_gifts(client, sender)
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception:
                                        access_errors += 1
                                        logger.exception(
                                            "NFT_ACCESS_ERROR account_id=%s chat_id=%s user_id=%s username=%s",
                                            chat.account_id, chat.peer_id, sender.id, sender.username,
                                        )
                                        continue
                                    successful_checks += 1
                                    checked_successfully.add(sender.id)
                                    if gift_count <= 0:
                                        continue
                                    async with issue_lock:
                                        if stop_event.is_set() or sent >= target:
                                            limit_reached.set()
                                            continue
                                        outcome, _, _ = await self._check_and_issue(
                                            client, sender, chat, telegram_user_id, paid_active,
                                            send_result, gift_result=(gift_count, gift_links)
                                        )
                                        if outcome in ("access_error", "db_error"):
                                            access_errors += 1
                                        elif outcome in ("sent", "notification_pending"):
                                            sent += 1
                                            found_names.append(
                                                f"@{sender.username}" if sender.username else f"ID {sender.id}"
                                            )
                                            if outcome == "notification_pending":
                                                notification_errors += 1
                                            if sent >= target:
                                                limit_reached.set()
                                        elif outcome == "already_assigned":
                                            # Already assigned profiles are skipped silently.
                                            pass

                            workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(batch)))]
                            try:
                                await asyncio.gather(*workers)
                            except Exception:
                                for task in workers:
                                    if not task.done():
                                        task.cancel()
                                await asyncio.gather(*workers, return_exceptions=True)
                                raise
                            await send_status(progress_text(), True)
                        except Exception:
                            access_errors += 1
                            logger.exception(
                                "PARSER_CHAT_ERROR account_id=%s chat_id=%s title=%s",
                                chat.account_id, chat.peer_id, chat.title,
                            )
                            await send_status(progress_text(), True)

                if stop_event.is_set():
                    prefix = '⏹ Поиск остановлен'
                elif asyncio.get_running_loop().time() > deadline:
                    prefix = 'Поиск остановлен: достигнут лимит времени'
                else:
                    prefix = 'Поиск завершён'

                final_text = progress_text(prefix=prefix) + (
                    f"\n\nИтог: успешно проверено {successful_checks} из {attempted_count} профилей."
                )
                if found_names:
                    final_text += "\n\nНайдены владельцы NFT:\n" + "\n".join(found_names)
                if personal and chat_member_counts:
                    known_total = sum(v for v in chat_member_counts.values() if isinstance(v, int))
                    unknown = sum(1 for v in chat_member_counts.values() if v is None)
                    final_text += "\n\nУчастники по чатам:\n" + "\n".join(
                        f"{title}: {count if count is not None else 'не удалось определить'}"
                        for title, count in chat_member_counts.items()
                    )
                    final_text += f"\nВсего участников (по данным Telegram): {known_total}"
                    if unknown:
                        final_text += f"\nЧатов без точного счётчика: {unknown}"
                if notification_errors:
                    final_text += (
                        f"\n\nВнимание: {notification_errors} уведомлений не доставлено. "
                        "Профили сохранены и закреплены за вами; отправка будет повторена при следующем запуске."
                    )
                if attempted_count and access_errors:
                    final_text += (
                        f"\nНе удалось проверить: {access_errors}. Это не означает, что у этих пользователей нет подарков."
                    )
                if successful_checks == 0 and attempted_count:
                    final_text += (
                        "\n\nВнимание: ни одна проверка NFT не завершилась успешно. Проверьте доступ Telegram-аккаунтов "
                        "и совместимость метода получения подарков; нулевой результат нельзя считать достоверным."
                    )
                await send_status(final_text, False)
                from app.services.notifications import notify_admins
                from app.services.formatting import format_user
                async with Session() as db:
                    requester = await db.get(User, telegram_user_id)
                    requester_username = requester.username if requester else None
                await notify_admins(
                    f"Парсинг завершён\nЮз: {format_user(requester_username, telegram_user_id)}\n"
                    f"Найдено профилей: {sent}/{target}\nПроверено: {successful_checks}/{attempted_count}\n"
                    f"Ошибок: {access_errors + notification_errors}"
                )
            finally:
                self.stop_events.pop(telegram_user_id, None)

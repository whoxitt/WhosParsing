import asyncio, logging, re
from html import escape
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from app.config import settings
from app.db.session import init_db, Session, engine
from app.db.models import TgAccount, PersonalChat
from app.handlers import user, admin
from app.services.account_manager import AccountManager
from app.services.parser import ParserService
from app.services.ton import TonService
from telethon import utils
from sqlalchemy import select

logging.basicConfig(level=getattr(logging,settings.log_level.upper(),logging.INFO),format='%(asctime)s %(levelname)s %(name)s: %(message)s')
accounts=AccountManager(); parser=ParserService(accounts); ton=TonService()
personal_steps = {}

async def parser_callback(c, bot):
    await c.answer()
    kb = InlineKeyboardBuilder()
    kb.button(text='Начать поиск', callback_data='parser_go')
    await c.message.answer('Готов начать поиск коллекционных подарков.', reply_markup=kb.as_markup())


async def parser_go(c, bot):
    await c.answer()
    status_message = await c.message.answer('Подготавливаю парсер…')

    async def status(text, running=False):
        markup = None
        if running:
            stop_kb = InlineKeyboardBuilder()
            stop_kb.button(text='⏹ Стоп', callback_data='parser_stop')
            markup = stop_kb.as_markup()
        try:
            await status_message.edit_text(text, reply_markup=markup)
        except Exception as exc:
            # Never create a stream of new progress messages. The status stays in one message.
            if 'message is not modified' not in str(exc).lower():
                logging.debug('Could not edit parser status message: %s', exc)

    async def result(username, uid, count, links, chat):
        # Compact owner card: username and NFT count only, no emojis or NFT links.
        from app.services.formatting import format_user
        message = f"Пользователь: {format_user(username, uid)}\nNFT-подарков: {count}"
        await bot.send_message(c.from_user.id, message)


    async def run_job():
        try:
            await parser.run_for(c.from_user.id, result, status)
        except Exception:
            logging.exception("Parser job failed for user %s", c.from_user.id)
            await status("Произошла ошибка во время поиска. Подробности записаны в журнал.")

    asyncio.create_task(run_job())


async def parser_stop(c, bot):
    if parser.stop(c.from_user.id):
        await c.answer('Останавливаю поиск…')
    else:
        await c.answer('Активный поиск не найден.', show_alert=True)


async def parser_stop_command(m, bot):
    personal_steps.pop(m.from_user.id, None)
    if parser.stop(m.from_user.id):
        await m.answer("Останавливаю поиск…")
    else:
        await m.answer("Активный поиск не найден.")


def extract_public_chat_links(text: str) -> list[str]:
    """Extract public t.me usernames/@names; private invite links are intentionally unsupported."""
    found = re.findall(r'(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{5,})|(?<!\w)@([A-Za-z0-9_]{5,})', text or '', re.I)
    values = []
    seen = set()
    for url_name, at_name in found:
        name = (url_name or at_name).strip()
        if name and name.lower() not in seen and name.lower() not in {'joinchat', 'addstickers'}:
            seen.add(name.lower())
            values.append(name)
    return values[:20]


async def parser_mine(c, bot):
    await c.answer()
    personal_steps[c.from_user.id] = {"step": "links"}
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="personal_cancel")
    await c.message.answer(
        "Отправьте одну или несколько публичных ссылок на Telegram-чаты. "
        "Можно отправить их одним сообщением, каждая с новой строки.\n"
        "После проверки покажу число участников в каждом чате и общий итог.",
        reply_markup=kb.as_markup(),
    )


async def personal_cancel(c, bot):
    personal_steps.pop(c.from_user.id, None)
    try:
        await c.message.edit_text("Настройка «Моего парсера» отменена.")
    except Exception:
        await c.message.answer("Настройка «Моего парсера» отменена.")
    await c.answer("Отменено.")


async def prepare_personal_chats(user_id: int, links: list[str], status_message):
    async with Session() as db:
        accounts_rows = (await db.scalars(select(TgAccount).where(
            TgAccount.is_enabled.is_(True), TgAccount.is_authorized.is_(True)
        ).order_by(TgAccount.id))).all()
    if not accounts_rows:
        await status_message.edit_text("Нет подключённых Telegram-аккаунтов.")
        personal_steps.pop(user_id, None)
        return

    resolved_chats = []
    counts = {}
    seen_peers = set()
    errors = []
    for name in links:
        resolved = None
        for account in accounts_rows:
            try:
                client = await accounts.ensure_client(account.id)
                entity = await client.get_entity(name)
                peer_id = utils.get_peer_id(entity)
                if peer_id in seen_peers:
                    resolved = (None, None, None)
                    break
                title = getattr(entity, "title", None) or getattr(entity, "username", None) or name
                member_count = getattr(entity, "participants_count", None)
                if not isinstance(member_count, int):
                    member_count = None
                resolved = (account, entity, (client, peer_id, title, member_count))
                break
            except Exception:
                continue
        if resolved is None:
            errors.append(name)
            continue
        account, entity, data = resolved
        if account is None:
            continue
        client, peer_id, title, member_count = data
        seen_peers.add(peer_id)
        from types import SimpleNamespace
        chat_ref = SimpleNamespace(account_id=account.id, peer_id=peer_id, title=title, id=peer_id)
        resolved_chats.append(chat_ref)
        count_label = f"{title} (@{getattr(entity, 'username', None)})" if getattr(entity, 'username', None) else f"{title} [ID {peer_id}]"
        counts[count_label] = member_count
        async with Session() as db:
            old = await db.scalar(select(PersonalChat).where(
                PersonalChat.user_id == user_id,
                PersonalChat.account_id == account.id,
                PersonalChat.peer_id == peer_id
            ))
            if old:
                old.enabled = True
                old.title = title
                old.username = getattr(entity, "username", None)
            else:
                db.add(PersonalChat(user_id=user_id, account_id=account.id, peer_id=peer_id,
                    title=title, username=getattr(entity, "username", None)))
            await db.commit()

    if not resolved_chats:
        msg = "Не удалось открыть ни один чат подключёнными аккаунтами. Проверьте публичные ссылки и доступ."
        if errors:
            msg += "\nНе открылись: " + ", ".join(errors)
        await status_message.edit_text(msg)
        personal_steps.pop(user_id, None)
        return

    known_total = sum(v for v in counts.values() if isinstance(v, int))
    unknown = sum(1 for v in counts.values() if v is None)
    lines = ["Чаты готовы к поиску:"]
    lines.extend(f"• {title}: {count if count is not None else 'число участников недоступно'}" for title, count in counts.items())
    lines.append(f"Всего участников (по данным Telegram): {known_total}")
    if unknown:
        lines.append(f"Для {unknown} чатов Telegram не вернул точное число участников.")
    if errors:
        lines.append("Не удалось открыть: " + ", ".join(errors))
    lines.append("\nСколько владельцев NFT искать? Введите число от 1 до 10.")
    personal_steps[user_id] = {"step": "limit", "chats": resolved_chats, "counts": counts}
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="personal_cancel")
    await status_message.edit_text("\n".join(lines), reply_markup=kb.as_markup())


async def personal_input(m, bot):
    if m.chat.type != "private" or not m.from_user:
        return
    state = personal_steps.get(m.from_user.id)
    value = (m.text or "").strip()

    # A chat link sent directly to the bot starts the personal parser without
    # requiring the user to press the «Мой парсер» menu button.
    if state is None:
        # Do not steal @username messages from admin profile lookup or broadcast input.
        if m.from_user.id in admin.pending_profile_search or m.from_user.id in admin.pending_broadcast_input:
            return
        if "t.me/" not in value.lower():
            return
        links = extract_public_chat_links(value)
        if not links:
            return
        state = {"step": "links"}
        personal_steps[m.from_user.id] = state

    if state["step"] == "links":
        links = extract_public_chat_links(value)
        if not links:
            await m.answer("Не нашёл публичных ссылок. Отправьте t.me/username или @username. Можно несколько ссылок одним сообщением.")
            return
        status_message = await m.answer(f"Проверяю доступ к {len(links)} чат(ам)…")
        await prepare_personal_chats(m.from_user.id, links, status_message)
        return

    if state["step"] == "limit":
        try:
            limit = int(value)
            if not 1 <= limit <= 10:
                raise ValueError
        except ValueError:
            await m.answer("Введите целое число от 1 до 10.")
            return
        chats = state["chats"]
        counts = state["counts"]
        status_message = await m.answer("Начинаю поиск только в указанных чатах…")
        personal_steps.pop(m.from_user.id, None)

        async def status(text, running=False):
            kb = InlineKeyboardBuilder()
            if running:
                kb.button(text="⏹ Стоп", callback_data="parser_stop")
            try:
                await status_message.edit_text(text, reply_markup=kb.as_markup() if running else None)
            except Exception:
                pass

        async def result(username, uid, count, links, chat):
            from app.services.formatting import format_user
            await bot.send_message(m.from_user.id, f"Пользователь: {format_user(username, uid)}\nNFT-подарков: {count}")

        async def run_job():
            try:
                await parser.run_for(m.from_user.id, result, status, personal=True,
                    limit_override=limit, chats_override=chats, chat_member_counts=counts)
            except Exception:
                logging.exception("Personal parser failed for user %s", m.from_user.id)
                await status("Произошла ошибка во время поиска. Подробности записаны в журнал.")
        asyncio.create_task(run_job())


async def clear_personal_input_on_command(handler, event, data):
    # A slash-command always exits the personal parser input step and continues
    # to its normal command handler instead of being consumed as a link/number.
    if getattr(event, "from_user", None) and getattr(event, "text", None):
        if event.text.lstrip().startswith("/"):
            personal_steps.pop(event.from_user.id, None)
    return await handler(event, data)


async def main():
    if not settings.bot_token: raise RuntimeError('BOT_TOKEN is missing')
    if not settings.database_url: raise RuntimeError('DATABASE_URL is missing')
    await init_db(); await accounts.restore_all()
    admin.account_manager=accounts
    admin.parser_service=parser
    bot=Bot(settings.bot_token)
    from app.services import notifications
    notifications.bot = bot
    parser.bot = bot
    dp=Dispatcher()
    dp.message.middleware(clear_personal_input_on_command)
    dp.callback_query.register(parser_mine, F.data == 'parser_mine')
    dp.callback_query.register(personal_cancel, F.data == 'personal_cancel')
    dp.message.register(parser_stop_command, Command('stop'))
    dp.message.register(
        personal_input,
        lambda m: bool(
            m.from_user and m.chat.type == 'private'
            and m.text and not m.text.lstrip().startswith('/')
            and (m.from_user.id in personal_steps or bool(extract_public_chat_links(m.text)))
        ),
    )
    user.router.callback_query.register(parser_callback, F.data == 'parser')
    user.router.callback_query.register(parser_go, F.data == 'parser_go')
    user.router.callback_query.register(parser_stop, F.data == 'parser_stop')
    dp.include_router(admin.router); dp.include_router(user.router)
    async def ton_worker():
        while True:
            try: await ton.poll(bot)
            except Exception: logging.exception('TON payment polling failed')
            await asyncio.sleep(settings.payment_poll_seconds)
    worker=asyncio.create_task(ton_worker())
    try: await dp.start_polling(bot)
    finally:
        worker.cancel(); await accounts.close(); await bot.session.close(); await engine.dispose()

if __name__=='__main__': asyncio.run(main())

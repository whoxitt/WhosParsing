import asyncio, logging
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


async def parser_mine(c, bot):
    await c.answer()
    personal_steps[c.from_user.id] = {"step": "link"}
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="personal_cancel")
    await c.message.answer(
        "Отправьте ссылку на открытый Telegram-чат, участники которого доступны подключённым аккаунтам.",
        reply_markup=kb.as_markup(),
    )


async def personal_cancel(c, bot):
    personal_steps.pop(c.from_user.id, None)
    try:
        await c.message.edit_text("Настройка «Моего парсера» отменена.")
    except Exception:
        await c.message.answer("Настройка «Моего парсера» отменена.")
    await c.answer("Отменено.")

def _public_chat_username(value: str) -> str | None:
    """Accept only a public t.me username link or @username."""
    from urllib.parse import urlparse

    value = (value or "").strip()
    if value.startswith("@"):
        username = value[1:]
    else:
        candidate = value if "://" in value else "https://" + value
        parsed = urlparse(candidate)
        if parsed.netloc.lower() not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            return None
        path = parsed.path.strip("/")
        if not path or "/" in path:
            return None
        username = path
    if not (5 <= len(username) <= 32) or not username.replace("_", "").isalnum():
        return None
    # Reserved Telegram paths are not public chat usernames.
    if username.lower() in {"joinchat", "addstickers", "addemoji", "proxy", "socks", "share", "login", "nft"}:
        return None
    return username


async def personal_link_entry(m, bot):
    # A public chat link sent directly to the bot starts the personal flow;
    # the user no longer needs to press «Мой парсер» first.
    if not m.from_user or m.chat.type != "private":
        return
    value = (m.text or "").strip()
    if not value or value.lstrip().startswith("/"):
        return
    username = _public_chat_username(value)
    if not username:
        return
    personal_steps[m.from_user.id] = {"step": "limit", "link": value, "username": username}
    kb = InlineKeyboardBuilder()
    kb.button(text="Отмена", callback_data="personal_cancel")
    await m.answer(
        f"Чат @{username} принят. Сколько владельцев NFT искать? Введите число от 1 до 10.",
        reply_markup=kb.as_markup(),
    )
    return


async def personal_input(m, bot):
    state = personal_steps.get(m.from_user.id)
    if not state or m.chat.type != "private":
        return
    value = (m.text or "").strip()
    if state["step"] == "link":
        username = _public_chat_username(value)
        if not username:
            await m.answer("Нужна публичная публичная ссылка на открытый чат вида https://t.me/username.")
            return
        state["link"] = value
        state["username"] = username
        state["step"] = "limit"
        kb = InlineKeyboardBuilder()
        kb.button(text="Отмена", callback_data="personal_cancel")
        await m.answer(
            "Сколько владельцев NFT искать? Введите число от 1 до 10. Повторный запуск доступен через 3 минуты.",
            reply_markup=kb.as_markup(),
        )
        return
    if state["step"] == "limit":
        try:
            limit = int(value)
            if not 1 <= limit <= 10:
                raise ValueError
        except ValueError:
            await m.answer("Введите целое число от 1 до 10.")
            return
        link = state["link"]
        raw = state.get("username") or _public_chat_username(link)
        if not raw:
            await status_message.edit_text("Нужна публичная ссылка вида https://t.me/username.")
            personal_steps.pop(m.from_user.id, None)
            return
        status_message = await m.answer("Проверяю доступ к чату…")
        try:
            async with Session() as db:
                accounts_rows = (await db.scalars(select(TgAccount).where(
                    TgAccount.is_enabled.is_(True), TgAccount.is_authorized.is_(True)
                ).order_by(TgAccount.id))).all()
            resolved = None
            for account in accounts_rows:
                try:
                    client = await accounts.ensure_client(account.id)
                    entity = await client.get_entity(raw)
                    # Participant enumeration is available only where this account has access.
                    resolved = (account.id, entity, client)
                    break
                except Exception:
                    continue
            if resolved is None:
                await status_message.edit_text("Не удалось открыть этот чат через подключённые аккаунты. Проверьте ссылку и доступ аккаунтов.")
                personal_steps.pop(m.from_user.id, None)
                return
            account_id, entity, client = resolved
            title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(entity.id)
            peer_id = utils.get_peer_id(entity)
            async with Session() as db:
                old = await db.scalar(select(PersonalChat).where(
                    PersonalChat.user_id == m.from_user.id,
                    PersonalChat.account_id == account_id,
                    PersonalChat.peer_id == peer_id
                ))
                if old:
                    old.enabled = True
                    old.title = title
                else:
                    db.add(PersonalChat(user_id=m.from_user.id, account_id=account_id,
                        peer_id=peer_id, title=title, username=getattr(entity, "username", None)))
                await db.commit()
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
                    await parser.run_for(m.from_user.id, result, status, personal=True, limit_override=limit, personal_chat=(account_id, peer_id))
                except Exception:
                    logging.exception("Personal parser failed for user %s", m.from_user.id)
                    await status("Произошла ошибка во время поиска. Подробности записаны в журнал.")
            asyncio.create_task(run_job())
        except Exception as exc:
            logging.exception("Could not prepare personal parser for user %s", m.from_user.id)
            await status_message.edit_text(f"Не удалось подготовить поиск: {type(exc).__name__}.")
            personal_steps.pop(m.from_user.id, None)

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
        personal_link_entry,
        lambda m: bool(
            m.from_user and m.chat.type == 'private'
            and m.text and not m.text.lstrip().startswith('/')
            and _public_chat_username(m.text.strip())
        ),
    )
    dp.message.register(
        personal_input,
        lambda m: bool(
            m.from_user and m.chat.type == 'private'
            and m.from_user.id in personal_steps
            and m.text and not m.text.lstrip().startswith('/')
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

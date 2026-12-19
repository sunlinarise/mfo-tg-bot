"""Telegram-бот партнёрской программы МФО (перенос с Puzzlebot).

Структура повторяет сценарий из конструктора:
  /start -> сообщение с картинкой и подписью, две кнопки:
            РОССИЯ     -> mini app https://finhelper.su/692017f72fbc9
            КАЗАХСТАН  -> mini app https://oformit-mikrokrediti-bistro.zaimstore.com/
  /broadcast <текст> -> рассылка по базе (только для админа).
  /stats             -> статистика базы (только для админа).

Дожим: после /start, если человек ничего не написал, бот присылает
напоминания через 10 минут, 4 часа и 24 часа (SQLite в DATA_DIR).

Хостинг: botost.ru (long polling, токен берётся из BOT_TOKEN).
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

import storage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
log = logging.getLogger("mfo-bot")

# Без этого в контейнере строки могут «застрять» в буфере и панель покажет
# пустые логи, хотя бот работает.
for _h in logging.getLogger().handlers:
    _h.flush = _h.flush  # noqa: PLW0127 — keep default flush behaviour
sys.stdout.reconfigure(line_buffering=True)

# --- Настройки из переменных окружения (botost.ru подставляет BOT_TOKEN сам) ---

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()

# Если переменная не задана, /broadcast просто недоступен никому.
_admin_raw = os.getenv("BROADCAST_ADMIN_ID", "").strip()
BROADCAST_ADMIN_ID = int(_admin_raw) if _admin_raw.isdigit() else 0

# Mini App по странам. Telegram требует HTTPS для Web App.
SITE_RU = os.getenv(
    "SITE_RU_URL", "https://finhelper.su/692017f72fbc9"
).strip()
SITE_KZ = os.getenv(
    "SITE_KZ_URL",
    "https://oformit-mikrokrediti-bistro.zaimstore.com/",
).strip()

# Текст и картинка приветственного сообщения — как в конструкторе.
START_TEXT = os.getenv(
    "START_TEXT",
    "Нужны деньги? Подберите предложение для своей страны.\n\n"
    "Нажмите кнопку ниже — откроется каталог предложений.",
).strip()

START_IMAGE = Path(__file__).parent / os.getenv("START_IMAGE", "assets/start.png")

# --- Дожим: тексты и тайминги (время считается от последнего /start) ---

# Через сколько секунд после /start отправлять каждый шаг.
FOLLOWUP_DELAYS = (10 * 60, 4 * 3600, 24 * 3600)

# Тексты шагов. Кнопки стран прикрепляются к каждому сообщению.
FOLLOWUPS = [
    os.getenv(
        "FOLLOWUP_1_TEXT",
        "Не подавайте заявку в одну организацию — сравните несколько "
        "предложений: так больше вариантов и выше шанс найти подходящие "
        "условия.\n\n"
        "Выберите страну и нажмите кнопку ниже.",
    ).strip(),
    os.getenv(
        "FOLLOWUP_2_TEXT",
        "Все предложения в одном месте: сравните срок, сумму и ставку "
        "и оформите заявку онлайн.\n\n"
        "Выберите страну и нажмите кнопку ниже.",
    ).strip(),
    os.getenv(
        "FOLLOWUP_3_TEXT",
        "Последнее напоминание: если деньги ещё нужны, выберите страну "
        "и нажмите кнопку ниже.\n\n"
        "Если нет — просто пропустите сообщение.",
    ).strip(),
]

# Если недавно была рассылка, дожим откладывается, чтобы не задваивать
# сообщения подряд.
BROADCAST_PAUSE_SECONDS = 12 * 3600

# Тихие часы по Москве: ночью дожим не отправляем, переносим на утро.
QUIET_START_HOUR = 22
QUIET_END_HOUR = 9
MSK = timezone(timedelta(hours=3))


def in_quiet_hours(ts: int) -> bool:
    hour = datetime.fromtimestamp(ts, MSK).hour
    return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR


def shift_out_of_quiet(ts: int) -> int:
    """Если время попадает в тихие часы — переносим на 09:00 МСК."""
    if not in_quiet_hours(ts):
        return ts
    dt = datetime.fromtimestamp(ts, MSK)
    target = dt.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    if dt.hour >= QUIET_START_HOUR:
        target += timedelta(days=1)
    return int(target.timestamp())


def start_next_followup(now: int) -> int:
    return shift_out_of_quiet(now + FOLLOWUP_DELAYS[0])


def next_step_time(last_start: int, next_step: int, now: int) -> int:
    candidate = last_start + FOLLOWUP_DELAYS[next_step]
    # Если шаг пропущен из-за простоя бота — не догоняем все сразу,
    # а ждём час и отправляем один следующий.
    if candidate < now + 600:
        candidate = now + 3600
    return shift_out_of_quiet(candidate)


def countries_keyboard() -> InlineKeyboardMarkup:
    # Важно: кнопка открывает Mini App через web_app. callback_data с web_app
    # вместе не ставятся — Telegram такую кнопку игнорирует.
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="РОССИЯ",
                    web_app=WebAppInfo(url=SITE_RU),
                )
            ],
            [
                InlineKeyboardButton(
                    text="КАЗАХСТАН",
                    web_app=WebAppInfo(url=SITE_KZ),
                )
            ],
        ]
    )


dp = Dispatcher()


async def send_start(message: Message) -> None:
    if message.from_user and message.from_user.id:
        now = int(time.time())
        storage.record_activity(
            user_id=message.from_user.id,
            username=message.from_user.username,
            next_followup_at=start_next_followup(now),
            now=now,
        )

    if START_IMAGE.is_file():
        await message.answer_photo(
            photo=FSInputFile(START_IMAGE),
            caption=START_TEXT,
            reply_markup=countries_keyboard(),
        )
    else:
        log.warning("Картинка не найдена: %s", START_IMAGE)
        await message.answer(START_TEXT, reply_markup=countries_keyboard())


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await send_start(message)


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "Доступные команды:\n"
        "/start — начать заново\n"
        "/help — эта справка"
    )


@dp.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    if not message.from_user or message.from_user.id != BROADCAST_ADMIN_ID:
        await message.answer("⛔ Эта команда доступна только администратору.")
        return
    s = storage.get_stats()
    await message.answer(
        "📊 Статистика базы:\n"
        f"Всего пользователей: {s['total']}\n"
        f"Активных: {s['active']}\n"
        f"Заблокировали бота: {s['blocked']}\n"
        f"Получили 1-й дожим: {s['step1']}\n"
        f"Получили 2-й дожим: {s['step2']}\n"
        f"Получили 3-й дожим: {s['step3']}"
    )


# Один замок на все исходящие пачки сообщений: рассылка и дожим не должны
# идти одновременно — иначе легко поймать 429 от Telegram.
send_lock = asyncio.Lock()


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message, command: CommandObject) -> None:
    if not message.from_user or message.from_user.id != BROADCAST_ADMIN_ID:
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    text = (command.args or "").strip()
    if not text:
        await message.answer(
            "Напишите текст так:\n<code>/broadcast Текст сообщения</code>"
        )
        return

    user_ids = storage.get_active_user_ids()
    if not user_ids:
        await message.answer("Пока нет сохранённых пользователей в базе.")
        return

    sent = 0
    blocked = 0
    errors = 0
    total = len(user_ids)
    safe_text = html.escape(text)

    status = await message.answer(f"⏳ Рассылка… 0/{total}")
    storage.mark_broadcast()

    async with send_lock:
        for idx, user_id in enumerate(user_ids, start=1):
            try:
                await message.bot.send_message(user_id, safe_text)
                sent += 1
            except TelegramForbiddenError:
                blocked += 1
                storage.mark_blocked(user_id)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
                errors += 1
            except Exception:
                log.exception("Ошибка при отправке %s", user_id)
                errors += 1

            if idx % 25 == 0:
                await asyncio.sleep(1)  # не уходить в 429
                try:
                    await status.edit_text(f"⏳ Рассылка… {idx}/{total}")
                except Exception:
                    pass

    await status.edit_text(
        f"✅ Рассылка завершена.\n"
        f"Отправлено: {sent}\n"
        f"Заблокировали: {blocked}\n"
        f"Ошибок: {errors}"
    )


async def send_followup(bot: Bot, user_id: int, step: int) -> None:
    if START_IMAGE.is_file():
        await bot.send_photo(
            chat_id=user_id,
            photo=FSInputFile(START_IMAGE),
            caption=FOLLOWUPS[step],
            reply_markup=countries_keyboard(),
        )
    else:
        await bot.send_message(
            chat_id=user_id,
            text=FOLLOWUPS[step],
            reply_markup=countries_keyboard(),
        )


async def process_due_followups(bot: Bot) -> None:
    now = int(time.time())
    if in_quiet_hours(now):
        return

    for row in storage.get_due_followups(now):
        user_id = row["user_id"]
        step = row["followup_step"]
        if step >= len(FOLLOWUPS):
            storage.set_followup(user_id, step, None)
            continue

        # Недавно была рассылка — откладываем дожим, чтобы не задваивать.
        last_broadcast = row["last_broadcast_at"]
        if last_broadcast and now - last_broadcast < BROADCAST_PAUSE_SECONDS:
            postpone = shift_out_of_quiet(
                last_broadcast + BROADCAST_PAUSE_SECONDS + 60
            )
            storage.postpone_followup(user_id, postpone)
            continue

        try:
            async with send_lock:
                await send_followup(bot, user_id, step)
        except TelegramForbiddenError:
            storage.mark_blocked(user_id)
            continue
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            continue
        except Exception:
            log.exception("Дожим шаг %s не отправлен user=%s", step + 1, user_id)
            continue

        new_step = step + 1
        next_at = None
        if new_step < len(FOLLOWUPS):
            last_start = row["last_start_at"] or now
            next_at = next_step_time(last_start, new_step, now)
        storage.set_followup(user_id, new_step, next_at)
        log.info("Дожим: шаг %s отправлен user=%s", new_step, user_id)


async def followup_worker(bot: Bot) -> None:
    while True:
        try:
            await process_due_followups(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка планировщика дожима")
        await asyncio.sleep(30)


@dp.message()
async def fallback(message: Message) -> None:
    # Любой текст вне команд — снова показываем приветствие с кнопками.
    await send_start(message)


async def main() -> None:
    storage.init_db()
    log.info("База данных: %s", storage.DB_PATH)

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    # Если на токене остался webhook (например, от Puzzlebot), polling его не
    # получит. Пытаемся снять, но с таймаутом: при заблокированном Telegram
    # запрос может висеть бесконечно и бот так и не начнёт polling.
    # start_polling на aiogram 3 сам вызывает delete_webhook перед циклом.
    try:
        await asyncio.wait_for(
            bot.delete_webhook(drop_pending_updates=True), timeout=15
        )
        log.info("Webhook снят (если был)")
    except asyncio.TimeoutError:
        log.warning("delete_webhook не ответил за 15 с — продолжаем")
    except Exception as exc:
        log.warning("Не удалось снять webhook при старте: %s", exc)

    worker = asyncio.create_task(followup_worker(bot))
    log.info("Запуск polling…")
    try:
        await dp.start_polling(bot, allowed_updates=["message"])
    finally:
        worker.cancel()


if __name__ == "__main__":
    asyncio.run(main())

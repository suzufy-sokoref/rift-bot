import asyncio
import logging
import base64
import os
import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, BaseMiddleware
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, Message, CallbackQuery,
    TelegramObject
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
API_URL = os.getenv("API_URL", "https://rift-api-hzv9.onrender.com")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://glittery-dolphin-1fbc26.netlify.app")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "RIFTBS")
CHANNEL_URL = f"https://t.me/{CHANNEL_USERNAME}"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

notified_participants = set()
poll_initialized = False
ADMIN_HEADERS = {"X-Bot-Token": BOT_TOKEN}


class CreateTour(StatesGroup):
    title = State()
    fee = State()
    map_name = State()
    map_image = State()
    start_at = State()


class ResultFlow(StatesGroup):
    entering_place = State()


# ============ SUBSCRIPTION CHECK ============

async def is_subscribed(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=f"@{CHANNEL_USERNAME}", user_id=user_id)
        status = member.status
        if status in ("creator", "administrator", "member"):
            return True
        if status == "restricted":
            return bool(getattr(member, "is_member", False))
        return False
    except Exception as e:
        logging.error(f"is_subscribed error: {e}")
        return True


async def send_subscribe_gate(chat_id: int):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался", callback_data="check_sub")]
    ])
    try:
        await bot.send_message(
            chat_id,
            f"🔒 Чтобы пользоваться RIFT, подпишись на наш канал @{CHANNEL_USERNAME}.\n\n"
            f"После подписки нажми «Я подписался».",
            reply_markup=kb
        )
    except Exception as e:
        logging.error(f"send_subscribe_gate error: {e}")


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)
        if user.id == ADMIN_ID:
            return await handler(event, data)

        if isinstance(event, Message) and event.text and event.text.startswith("/start"):
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "check_sub":
            return await handler(event, data)

        if not await is_subscribed(user.id):
            if isinstance(event, Message):
                await send_subscribe_gate(event.chat.id)
            elif isinstance(event, CallbackQuery):
                try:
                    await event.answer("Сначала подпишись на канал", show_alert=True)
                except Exception:
                    pass
                if event.message:
                    await send_subscribe_gate(event.message.chat.id)
            return

        return await handler(event, data)


dp.message.middleware(SubscriptionMiddleware())
dp.callback_query.middleware(SubscriptionMiddleware())


def admin_only(func):
    import inspect
    needs_state = 'state' in inspect.signature(func).parameters
    async def wrapper(message: Message, state=None, **kwargs):
        if message.from_user.id != ADMIN_ID:
            await message.answer("Эта команда только для владельца.")
            return
        if needs_state and state is not None:
            return await func(message, state)
        return await func(message)
    return wrapper


async def api_get(path, admin=False, **params):
    headers = ADMIN_HEADERS if admin else None
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(API_URL + path, params=params, headers=headers)
        return r.json()


async def api_post(path, payload, admin=False):
    headers = ADMIN_HEADERS if admin else None
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(API_URL + path, json=payload, headers=headers)
        return r.json()


def fmt_start_at(iso_str):
    if not iso_str:
        return None
    try:
        from datetime import datetime, timedelta
        s = iso_str.split("+")[0].split("Z")[0]
        if "." in s:
            s = s.split(".")[0]
        dt = datetime.fromisoformat(s)
        dt_msk = dt + timedelta(hours=3)
        return dt_msk.strftime("%d.%m %H:%M МСК")
    except Exception:
        return iso_str


async def poll_pending():
    global poll_initialized
    while True:
        try:
            data = await api_get("/api/admin/tournaments", admin=True)
            if data.get("status") == "ok":
                for t in data.get("tournaments", []):
                    if t.get("pending_count", 0) > 0:
                        pdata = await api_get(
                            f"/api/admin/tournaments/{t['id']}/participants",
                            admin=True
                        )
                        if pdata.get("status") == "ok":
                            for p in pdata.get("participants", []):
                                if p["status"] == "pending_payment" and p["id"] not in notified_participants:
                                    notified_participants.add(p["id"])
                                    if poll_initialized:
                                        try:
                                            await bot.send_message(
                                                ADMIN_ID,
                                                f"🆕 Новая заявка на турнир #{t['id']} «{t['title']}»\n"
                                                f"Игрок: {p['bs_nick']} ({p['bs_tag']})\n"
                                                f"Отправитель: {p['payment_sender_name'] or '—'}\n"
                                                f"Заявка #{p['id']}\n\n"
                                                f"/approve {p['id']}  /reject {p['id']}"
                                            )
                                        except Exception as e:
                                            logging.error(f"send error: {e}")

                    if t.get("status") == "open" and not t.get("start_notified") and t.get("paid_count", 0) >= 9:
                        if poll_initialized:
                            try:
                                pdata = await api_get(
                                    f"/api/admin/tournaments/{t['id']}/participants",
                                    admin=True
                                )
                                if pdata.get("status") == "ok":
                                    participants = [x for x in pdata.get("participants", []) if x["status"] == "paid"]
                                    for p in participants:
                                        try:
                                            await bot.send_message(
                                                p["telegram_id"],
                                                f"🎮 Турнир «{t['title']}» стартует!\n"
                                                f"Набралось 9 участников. Организатор запустит матч в ближайшее время.\n"
                                                f"Открой Mini App, чтобы посмотреть список участников и карту."
                                            )
                                        except Exception as e:
                                            logging.error(f"start notify to player error: {e}")
                                    await bot.send_message(
                                        ADMIN_ID,
                                        f"🎮 Турнир #{t['id']} «{t['title']}» заполнен (9/9).\n"
                                        f"Все участники уведомлены о старте.\n"
                                        f"Когда матч будет отыгран — введи результаты: /result {t['id']}"
                                    )
                                    await api_post("/api/admin/tournaments/start_notified", {
                                        "tournament_id": t["id"]
                                    }, admin=True)
                            except Exception as e:
                                logging.error(f"start notify error: {e}")
            poll_initialized = True
        except Exception as e:
            logging.error(f"poll error: {e}")
        await asyncio.sleep(15)


@dp.message(Command("start"))
async def cmd_start(message: Message):
    if message.from_user.id != ADMIN_ID:
        if not await is_subscribed(message.from_user.id):
            await send_subscribe_gate(message.chat.id)
            return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть RIFT", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    await message.answer(
        f"Привет, {message.from_user.first_name}! Это RIFT. Жми кнопку ниже:",
        reply_markup=kb
    )


@dp.callback_query(lambda c: c.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery):
    if await is_subscribed(callback.from_user.id):
        await callback.answer("Подписка подтверждена ✓")
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть RIFT", web_app=WebAppInfo(url=WEBAPP_URL))]
        ])
        try:
            await callback.message.edit_text(
                f"Отлично, {callback.from_user.first_name}! Теперь ты можешь пользоваться RIFT. Жми кнопку:",
                reply_markup=kb
            )
        except Exception:
            await callback.message.answer(
                f"Отлично, {callback.from_user.first_name}! Теперь ты можешь пользоваться RIFT.",
                reply_markup=kb
            )
    else:
        await callback.answer("Ты ещё не подписан. Подпишись и попробуй снова.", show_alert=True)


@dp.message(Command("admin"))
@admin_only
async def cmd_admin(message: Message):
    text = (
        "Команды владельца:\n\n"
        "ТУРНИРЫ:\n"
        "/newtour — создать (с шаблоном или с нуля)\n"
        "/tournaments — список турниров\n"
        "/tour <id> — детали турнира\n"
        "/deltour <id> — удалить (не завершённый)\n"
        "/canceltour <id> [<причина>] — отменить и уведомить участников\n"
        "/result <id> — ввести результаты\n"
        "/editresult <id> — переписать результаты\n"
        "/payouts <id> — реквизиты для выплат\n"
        "/paid <id> <место> — отметить приз выплаченным (off — снять)\n"
        "/lobby <id> <код> [<ссылка>] — сохранить лобби и разослать\n\n"
        "РЕДАКТИРОВАНИЕ:\n"
        "/settour <id> title/fee/map/start <значение>\n"
        "/tourphoto <id> — прикрепить фото (ответом на фото)\n"
        "/setprize <id> <место 1-9> <сумма>\n\n"
        "ШАБЛОН:\n"
        "/savetemplate <id>, /template, /cleartemplate\n\n"
        "УЧАСТНИКИ:\n"
        "/approve <participant_id>, /reject <participant_id>\n\n"
        "НАСТРОЙКИ:\n"
        "/setdetails <текст>, /details"
    )
    await message.answer(text)


@dp.message(Command("setdetails"))
@admin_only
async def cmd_setdetails(message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /setdetails СБП +7 999 123-45-67 (Т-Банк)")
        return
    text = args[1].strip()
    data = await api_post("/api/admin/settings", {
        "key": "payment_details", "value": text
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer("Реквизиты обновлены.")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("details"))
@admin_only
async def cmd_details(message: Message):
    data = await api_get("/api/settings")
    text = (data.get("settings") or {}).get("payment_details", "—")
    await message.answer(f"Текущие реквизиты:\n{text}")


@dp.message(Command("savetemplate"))
@admin_only
async def cmd_savetemplate(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /savetemplate <id>")
        return
    tid = int(args[1])
    tdata = await api_get(f"/api/tournaments/{tid}")
    if tdata.get("status") != "ok":
        await message.answer(f"Ошибка: {tdata.get('message')}")
        return
    t = tdata["tournament"]
    prizes = tdata.get("prizes", [])
    template = {
        "title": t["title"],
        "entry_fee": t["entry_fee"],
        "map_name": t.get("map_name"),
        "map_image": t.get("map_image"),
        "prizes": [{"place": p["place"], "prize": p["prize"]} for p in prizes]
    }
    data = await api_post("/api/admin/template/save", {"template": template}, admin=True)
    if data.get("status") == "ok":
        has_photo = "есть" if template.get("map_image") else "нет"
        prizes_str = ", ".join([f"{p['place']}→{p['prize']}₽" for p in template["prizes"]])
        await message.answer(
            f"Шаблон сохранён:\n"
            f"Название: {template['title']}\n"
            f"Взнос: {template['entry_fee']} ₽\n"
            f"Карта: {template.get('map_name') or '—'}\n"
            f"Фото карты: {has_photo}\n"
            f"Призы: {prizes_str}"
        )
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("template"))
@admin_only
async def cmd_template(message: Message):
    data = await api_get("/api/admin/template", admin=True)
    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return
    tmpl = data.get("template")
    if not tmpl:
        await message.answer("Шаблона нет. Создай через /savetemplate <id>.")
        return
    has_photo = "есть" if tmpl.get("map_image") else "нет"
    prizes_str = ", ".join([f"{p['place']}→{p['prize']}₽" for p in tmpl.get("prizes", [])])
    await message.answer(
        f"Текущий шаблон:\n"
        f"Название: {tmpl.get('title')}\n"
        f"Взнос: {tmpl.get('entry_fee')} ₽\n"
        f"Карта: {tmpl.get('map_name') or '—'}\n"
        f"Фото карты: {has_photo}\n"
        f"Призы: {prizes_str}"
    )


@dp.message(Command("cleartemplate"))
@admin_only
async def cmd_cleartemplate(message: Message):
    data = await api_post("/api/admin/template/save", {"template": None}, admin=True)
    if data.get("status") == "ok":
        await message.answer("Шаблон удалён.")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.")


@dp.message(Command("newtour"))
@admin_only
async def cmd_newtour(message: Message, state: FSMContext):
    await state.clear()
    tdata = await api_get("/api/admin/template", admin=True)
    tmpl = tdata.get("template") if tdata.get("status") == "ok" else None
    if not tmpl:
        await state.set_state(CreateTour.title)
        await message.answer("Шаблона нет. Создаём с нуля.\n\nШаг 1/5. Введи название турнира:")
        return
    has_photo = "есть" if tmpl.get("map_image") else "нет"
    prizes_str = ", ".join([f"{p['place']}→{p['prize']}₽" for p in tmpl.get("prizes", [])])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Да, использовать", callback_data="tpl:yes"),
            InlineKeyboardButton(text="Нет, с нуля", callback_data="tpl:no")
        ]
    ])
    await message.answer(
        f"Использовать сохранённый шаблон?\n\n"
        f"Название: {tmpl.get('title')}\n"
        f"Взнос: {tmpl.get('entry_fee')} ₽\n"
        f"Карта: {tmpl.get('map_name') or '—'}\n"
        f"Фото карты: {has_photo}\n"
        f"Призы: {prizes_str}",
        reply_markup=kb
    )


@dp.callback_query(lambda c: c.data and c.data.startswith("tpl:"))
async def cb_template_choice(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет прав")
        return
    if callback.data == "tpl:yes":
        tdata = await api_get("/api/admin/template", admin=True)
        tmpl = tdata.get("template") if tdata.get("status") == "ok" else None
        if not tmpl:
            await callback.message.edit_text("Шаблон не найден. Начни заново /newtour")
            await callback.answer()
            return
        await state.update_data(use_template=True, template=tmpl)
        await state.set_state(CreateTour.title)
        await callback.message.edit_text(
            f"Используем шаблон.\n\nШаг 1/2. Введи название турнира\n(по умолчанию: {tmpl.get('title')}):"
        )
    else:
        await state.update_data(use_template=False)
        await state.set_state(CreateTour.title)
        await callback.message.edit_text("Ок, с нуля.\n\nШаг 1/5. Введи название турнира:")
    await callback.answer()


def parse_start_at(text: str):
    from datetime import datetime, timedelta
    text = text.strip()
    if text in ("-", "нет", "пропустить"):
        return None, None

    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M")
        return dt.strftime("%Y-%m-%dT%H:%M:%S"), None
    except ValueError:
        pass

    try:
        now = datetime.now()
        dt = datetime.strptime(text, "%d.%m %H:%M")
        dt = dt.replace(year=now.year)
        if dt < now - timedelta(days=1):
            dt = dt.replace(year=now.year + 1)
        return dt.strftime("%Y-%m-%dT%H:%M:%S"), None
    except ValueError:
        pass

    try:
        dt = datetime.strptime(text, "%d.%m.%Y %H:%M")
        return dt.strftime("%Y-%m-%dT%H:%M:%S"), None
    except ValueError:
        pass

    return None, "Не понял формат. Пример: 25.12 20:00 или 2026-12-25 20:00"


@dp.message(CreateTour.title)
async def step_title(message: Message, state: FSMContext):
    title = message.text.strip()
    if len(title) < 2:
        await message.answer("Название слишком короткое. Попробуй ещё:")
        return
    data = await state.get_data()
    use_template = data.get("use_template", False)
    if use_template:
        await state.update_data(title=title)
        await state.set_state(CreateTour.start_at)
        await message.answer(
            "Шаг 2/2. Когда старт?\n"
            "Форматы: `25.12 20:00` (МСК) или `2026-12-25 20:00`\n"
            "Или `-`, чтобы без даты"
        )
        return
    await state.update_data(title=title)
    await state.set_state(CreateTour.fee)
    await message.answer("Шаг 2/5. Введи стоимость участия (число, в рублях):")


@dp.message(CreateTour.fee)
async def step_fee(message: Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("Нужно число. Попробуй ещё:")
        return
    fee = int(message.text.strip())
    if fee < 0 or fee > 100000:
        await message.answer("Некорректная сумма. Попробуй ещё:")
        return
    await state.update_data(fee=fee)
    await state.set_state(CreateTour.map_name)
    await message.answer("Шаг 3/5. Введи название карты:\n(или «-», чтобы пропустить)")


@dp.message(CreateTour.map_name)
async def step_map_name(message: Message, state: FSMContext):
    val = message.text.strip()
    map_name = None if val == "-" else val
    await state.update_data(map_name=map_name)
    await state.set_state(CreateTour.map_image)
    await message.answer("Шаг 4/5. Прикрепи фото карты:\n(или «-», чтобы пропустить)")


@dp.message(CreateTour.map_image)
async def step_map_image(message: Message, state: FSMContext):
    data = await state.get_data()
    map_image = None
    if message.photo:
        file = await bot.download(message.photo[-1])
        b64 = base64.b64encode(file.read()).decode()
        map_image = f"data:image/jpeg;base64,{b64}"
    elif message.text and message.text.strip() != "-":
        await message.answer("Пришли фото карты или «-» чтобы пропустить.")
        return
    await state.update_data(map_image=map_image)
    await state.set_state(CreateTour.start_at)
    await message.answer(
        "Шаг 5/5. Когда старт?\n"
        "Форматы: `25.12 20:00` (МСК) или `2026-12-25 20:00`\n"
        "Или `-`, чтобы без даты"
    )


@dp.message(CreateTour.start_at)
async def step_start_at(message: Message, state: FSMContext):
    start_iso, err = parse_start_at(message.text)
    if err:
        await message.answer(f"Ошибка: {err}\nПопробуй ещё:")
        return

    data = await state.get_data()
    await state.clear()

    payload = {
        "title": data.get("title", "Турнир"),
        "entry_fee": data.get("entry_fee", 100),
        "map_name": data.get("map_name"),
        "map_image": data.get("map_image"),
        "start_at": start_iso,
    }
    result = await api_post("/api/admin/tournaments/create", payload, admin=True)
    if result.get("status") != "ok":
        await message.answer(f"Ошибка: {result.get('message')}")
        return

    t = result["tournament"]

    if data.get("use_template"):
        prizes = (data.get("template") or {}).get("prizes") or []
        if prizes:
            await api_post("/api/admin/tournaments/prizes", {
                "tournament_id": t["id"],
                "prizes": prizes
            }, admin=True)

    text = f"Турнир #{t['id']} создан.\n"
    text += f"Название: {t['title']}\n"
    text += f"Взнос: {t['entry_fee']} ₽\n"
    if t.get("map_name"):
        text += f"Карта: {t['map_name']}\n"
    if start_iso:
        text += f"Старт: {fmt_start_at(start_iso)}\n"
    if data.get("use_template"):
        prizes = (data.get("template") or {}).get("prizes") or []
        prizes_str = ", ".join([f"{p['place']}→{p['prize']}₽" for p in prizes])
        text += f"Призы: {prizes_str or '0'}"
    else:
        text += "\nПризы пока 0. Установи через /setprize <id> <место> <сумма>."
    await message.answer(text)


@dp.message(Command("tournaments"))
@admin_only
async def cmd_tournaments(message: Message):
    data = await api_get("/api/admin/tournaments", admin=True)
    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return
    ts = data.get("tournaments", [])
    if not ts:
        await message.answer("Турниров нет. Создай: /newtour")
        return
    lines = ["Турниры:"]
    for t in ts:
        if t["status"] == "open":
            emoji = "🟢"
        elif t["status"] == "finished":
            emoji = "🏁"
        elif t["status"] == "cancelled":
            emoji = "❌"
        else:
            emoji = "❔"
        line = f"{emoji} #{t['id']} «{t['title']}» — {t['status']}"
        if t.get("start_at"):
            line += f" | старт: {fmt_start_at(t['start_at'])}"
        if t.get("map_name"):
            line += f" | карта: {t['map_name']}"
        line += f"\n   оплачено: {t['paid_count']}/9, ожидает: {t['pending_count']}"
        if t.get("lobby_id"):
            line += f"\n   лобби: {t['lobby_id']}"
        lines.append(line)
    lines.append("\nДетали: /tour <id>")
    await message.answer("\n".join(lines))


@dp.message(Command("tour"))
@admin_only
async def cmd_tour(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /tour <id>")
        return
    tid = int(args[1])
    data = await api_get(f"/api/tournaments/{tid}")
    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return
    t = data["tournament"]
    ps = data.get("participants", [])
    prizes = data.get("prizes", [])
    text = f"#{t['id']} «{t['title']}» ({t['status']})\n"
    text += f"Взнос: {t['entry_fee']} ₽\n"
    if t.get("start_at"):
        text += f"Старт: {fmt_start_at(t['start_at'])}\n"
    if t.get("map_name"):
        text += f"Карта: {t['map_name']}\n"
    if t.get("lobby_id"):
        text += f"Лобби: {t['lobby_id']}\n"
    if t.get("lobby_link"):
        text += f"Ссылка: {t['lobby_link']}\n"
    text += "\nПризы по местам:\n"
    text += ", ".join([f"{p['place']}→{p['prize']}₽" for p in prizes]) + "\n"
    if ps:
        text += "\nУчастники:\n"
        for p in ps:
            st = "✅" if p["status"] == "paid" else "⏳"
            line = f"{st} #{p['id']} — {p['bs_nick']} ({p['bs_tag']})"
            if p["status"] == "pending_payment":
                line += f"\n   отправитель: {p['payment_sender_name'] or '—'}\n   /approve {p['id']}  /reject {p['id']}"
            else:
                if p.get("place"):
                    line += f" | место {p['place']}, {p['prize']} ₽"
                    if p.get("prize", 0) > 0:
                        line += " ✅" if p.get("prize_paid") else " ⏳"
            text += line + "\n"
    else:
        text += "\nУчастников нет.\n"
    await message.answer(text)


@dp.message(Command("settour"))
@admin_only
async def cmd_settour(message: Message):
    parts = message.text.split(maxsplit=3)
    if len(parts) < 4:
        await message.answer(
            "Использование:\n"
            "/settour <id> title <новое>\n"
            "/settour <id> fee <число>\n"
            "/settour <id> map <название>\n"
            "/settour <id> start <25.12 20:00>"
        )
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await message.answer("ID должен быть числом.")
        return
    field = parts[2].lower()
    value = parts[3].strip()
    payload = {"tournament_id": tid}
    if field == "title":
        payload["title"] = value
    elif field == "fee":
        if not value.isdigit():
            await message.answer("Стоимость должна быть числом.")
            return
        payload["entry_fee"] = int(value)
    elif field == "map":
        payload["map_name"] = value
    elif field == "start":
        start_iso, err = parse_start_at(value)
        if err:
            await message.answer(f"Ошибка: {err}")
            return
        payload["start_at"] = start_iso or ""
    else:
        await message.answer("Неизвестное поле. Доступно: title, fee, map, start")
        return
    data = await api_post("/api/admin/tournaments/update", payload, admin=True)
    if data.get("status") == "ok":
        await message.answer(f"Турнир #{tid} обновлён.")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("tourphoto"))
@admin_only
async def cmd_tourphoto(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Ответь (reply) на фото командой /tourphoto <id>")
        return
    tid = int(args[1])
    if not message.reply_to_message or not message.reply_to_message.photo:
        await message.answer("Ответь (reply) на сообщение с фото и отправь /tourphoto <id>")
        return
    photo = message.reply_to_message.photo[-1]
    file = await bot.download(photo)
    b64 = base64.b64encode(file.read()).decode()
    map_image = f"data:image/jpeg;base64,{b64}"
    data = await api_post("/api/admin/tournaments/update", {
        "tournament_id": tid, "map_image": map_image
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer(f"Фото карты для #{tid} обновлено.")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("setprize"))
@admin_only
async def cmd_setprize(message: Message):
    parts = message.text.split()
    if len(parts) != 4:
        await message.answer("Использование: /setprize <id> <место 1-9> <сумма>")
        return
    if not (parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit()):
        await message.answer("Все аргументы должны быть числами.")
        return
    tid, place, amount = int(parts[1]), int(parts[2]), int(parts[3])
    if place < 1 or place > 9:
        await message.answer("Место должно быть 1-9.")
        return
    data = await api_post("/api/admin/tournaments/prizes", {
        "tournament_id": tid,
        "prizes": [{"place": place, "prize": amount}]
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer(f"Приз за {place} место: {amount} ₽")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("deltour"))
@admin_only
async def cmd_deltour(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /deltour <id>")
        return
    tid = int(args[1])
    data = await api_post("/api/admin/tournaments/delete", {
        "tournament_id": tid
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer(data["message"])
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("canceltour"))
@admin_only
async def cmd_canceltour(message: Message):
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer(
            "Использование: /canceltour <id> [<причина>]\n"
            "Пример: /canceltour 5 Не собралось 9 участников"
        )
        return
    tid = int(parts[1])
    reason = parts[2].strip() if len(parts) >= 3 else None

    data = await api_post("/api/admin/tournaments/cancel", {
        "tournament_id": tid,
        "reason": reason
    }, admin=True)

    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return

    title = data.get("title", "")
    participants = data.get("participants", [])

    sent = 0
    notify_text = f"❌ Турнир «{title}» отменён."
    if reason:
        notify_text += f"\nПричина: {reason}"
    notify_text += "\n\nЕсли ты переводил взнос — свяжись с организатором для возврата."

    for p in participants:
        try:
            await bot.send_message(p["telegram_id"], notify_text)
            sent += 1
        except Exception as e:
            logging.error(f"cancel notify error to {p['telegram_id']}: {e}")

    await message.answer(
        f"✅ Турнир #{tid} «{title}» отменён.\n"
        f"Уведомлено участников: {sent}/{len(participants)}\n"
        f"{'Причина: ' + reason if reason else ''}"
    )


@dp.message(Command("approve"))
@admin_only
async def cmd_approve(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /approve <participant_id>")
        return
    pid = int(args[1])
    data = await api_post("/api/admin/tournaments/approve", {
        "participant_id": pid
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer(f"Оплата заявки #{pid} подтверждена.")
        try:
            p = data.get("participant") or {}
            player_tg = p.get("telegram_id")
            if player_tg:
                title = p.get("tournament_title") or ""
                await bot.send_message(
                    player_tg,
                    f"✅ Твоя заявка на турнир «{title}» подтверждена!\n"
                    f"Ты в списке участников. Открой Mini App, чтобы следить за турниром."
                )
        except Exception as e:
            logging.error(f"notify approve error: {e}")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("reject"))
@admin_only
async def cmd_reject(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /reject <participant_id>")
        return
    pid = int(args[1])
    data = await api_post("/api/admin/tournaments/reject", {
        "participant_id": pid
    }, admin=True)
    if data.get("status") == "ok":
        await message.answer(f"Заявка #{pid} отклонена.")
        try:
            p = data.get("participant") or {}
            player_tg = p.get("telegram_id")
            if player_tg:
                title = p.get("tournament_title") or ""
                await bot.send_message(
                    player_tg,
                    f"❌ Твоя заявка на турнир «{title}» отклонена.\n"
                    f"Если ты перевёл взнос — свяжись с организатором."
                )
        except Exception as e:
            logging.error(f"notify reject error: {e}")
    else:
        await message.answer(f"Ошибка: {data.get('message')}")


@dp.message(Command("result"))
@admin_only
async def cmd_result(message: Message, state: FSMContext):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /result <id_турнира>")
        return
    tid = int(args[1])
    await _start_result_flow(message, state, tid, force=False)


@dp.message(Command("editresult"))
@admin_only
async def cmd_editresult(message: Message, state: FSMContext):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /editresult <id_турнира>")
        return
    tid = int(args[1])
    await _start_result_flow(message, state, tid, force=True)


async def _start_result_flow(message: Message, state: FSMContext, tid: int, force: bool):
    data = await api_get(f"/api/tournaments/{tid}")
    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return
    t = data["tournament"]
    if t["status"] == "cancelled":
        await message.answer("Турнир отменён — результаты ввести нельзя.")
        return
    if t["status"] == "finished" and not force:
        await message.answer(
            "Турнир уже завершён.\n"
            "Чтобы переписать результаты — /editresult " + str(tid)
        )
        return
    ps = data.get("participants", [])
    paid = [p for p in ps if p["status"] == "paid"]
    if not paid:
        await message.answer("В турнире нет оплаченных участников.")
        return
    prizes = {p["place"]: p["prize"] for p in data.get("prizes", [])}
    await state.set_state(ResultFlow.entering_place)
    await state.update_data(
        tid=tid,
        title=t["title"],
        paid=paid,
        prizes=prizes,
        index=0,
        assigned={},
        used_places={},
        force=force,
    )
    first = paid[0]
    prefix = "⚠️ Перезапись результатов" if force else "Ввод результатов"
    text = (
        f"{prefix} турнира #{tid} «{t['title']}».\n"
        f"Участников: {len(paid)}.\n\n"
        f"Введи место (1–9) для игрока:\n"
        f"1 из {len(paid)}: {first['bs_nick']} ({first['bs_tag']})\n\n"
        f"/cancel — отменить"
    )
    await message.answer(text)


@dp.message(ResultFlow.entering_place)
async def step_place(message: Message, state: FSMContext):
    txt = message.text.strip()
    if not txt.isdigit():
        await message.answer("Введи число (место 1–9).")
        return
    place = int(txt)
    if place < 1 or place > 9:
        await message.answer("Место должно быть 1–9. Попробуй ещё:")
        return
    data = await state.get_data()
    used = data.get("used_places", {})
    if place in used:
        await message.answer(f"Место {place} уже занято игроком {used[place]}. Введи другое.")
        return
    paid = data["paid"]
    index = data["index"]
    assigned = data.get("assigned", {})
    prizes = data.get("prizes", {})
    force = data.get("force", False)
    current = paid[index]
    assigned[str(current["telegram_id"])] = place
    used[place] = current["bs_nick"]
    index += 1
    if index >= len(paid):
        results = []
        for tg_id_str, pl in assigned.items():
            tg_id = int(tg_id_str)
            prize_val = prizes.get(pl, 0)
            results.append({"telegram_id": tg_id, "place": pl, "prize": prize_val})
        await state.clear()
        res = await api_post(f"/api/admin/tournaments/{data['tid']}/result", {
            "results": results,
            "force": force
        }, admin=True)
        if res.get("status") != "ok":
            await message.answer(f"Ошибка сохранения: {res.get('message')}")
            return
        lines = [f"✅ Турнир #{data['tid']} «{data['title']}» сохранён.\n"]
        lines.append("Результаты:")
        sorted_results = sorted(results, key=lambda x: x["place"])
        nick_by_tg = {p["telegram_id"]: p["bs_nick"] for p in paid}
        for r in sorted_results:
            nick = nick_by_tg.get(r["telegram_id"], "—")
            lines.append(f"{r['place']} место — {nick} (+{r['prize']} ₽)")
        await message.answer("\n".join(lines))
        result_lines = []
        for r in sorted_results:
            nick = nick_by_tg.get(r["telegram_id"], "—")
            suffix = f" ({r['prize']} ₽)" if r["prize"] > 0 else ""
            result_lines.append(f"{r['place']} место — {nick}{suffix}")
        results_text = "\n".join(result_lines)
        for p in paid:
            try:
                await bot.send_message(
                    p["telegram_id"],
                    f"🏁 Турнир «{data['title']}» завершён!\n\n"
                    f"Результаты:\n{results_text}"
                )
            except Exception as e:
                logging.error(f"notify all results error: {e}")
        for r in sorted_results:
            prize_val = r["prize"]
            if prize_val > 0:
                try:
                    await bot.send_message(
                        r["telegram_id"],
                        f"🏆 Поздравляем! Ты занял {r['place']} место в турнире «{data['title']}».\n"
                        f"Приз: {prize_val} ₽\n\n"
                        f"⚠️ Чтобы получить вознаграждение, открой Mini App → Профиль → «Реквизиты для получения приза» и укажи, куда перевести деньги."
                    )
                except Exception as e:
                    logging.error(f"notify winner error: {e}")
        return
    await state.update_data(index=index, assigned=assigned, used_places=used)
    nxt = paid[index]
    await message.answer(
        f"Принято: {current['bs_nick']} — {place} место.\n\n"
        f"Введи место (1–9) для игрока:\n"
        f"{index+1} из {len(paid)}: {nxt['bs_nick']} ({nxt['bs_tag']})"
    )


@dp.message(Command("payouts"))
@admin_only
async def cmd_payouts(message: Message):
    args = message.text.split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: /payouts <id_турнира>")
        return
    tid = int(args[1])
    data = await api_get(f"/api/admin/tournaments/{tid}/payouts", admin=True)
    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return
    payouts = data.get("payouts", [])
    if not payouts:
        await message.answer("Нет призовых выплат по этому турниру.")
        return
    lines = [f"💸 Выплаты по турниру #{tid}:"]
    total = 0
    for p in payouts:
        details = p.get("payout_details") or "❌ не указаны"
        mark = "✅ выплачено" if p.get("prize_paid") else "⏳ ожидает"
        lines.append(
            f"\n{p['place']} место — {p['bs_nick']} ({p['bs_tag']}) — {p['prize']} ₽  [{mark}]\n"
            f"   Реквизиты: {details}"
        )
        total += p["prize"]
    lines.append(f"\nИтого к выплате: {total} ₽")
    lines.append("\nОтметить выплату: /paid <id_турнира> <место>")
    await message.answer("\n".join(lines))


@dp.message(Command("paid"))
@admin_only
async def cmd_paid(message: Message):
    args = message.text.split()
    if len(args) < 3 or not args[1].isdigit() or not args[2].isdigit():
        await message.answer(
            "Использование:\n"
            "/paid <id_турнира> <место> — отметить приз выплаченным\n"
            "/paid <id_турнира> <место> off — снять отметку\n"
            "Пример: /paid 5 1"
        )
        return
    tid = int(args[1])
    place = int(args[2])
    if place < 1 or place > 9:
        await message.answer("Место должно быть 1-9.")
        return
    paid = True
    if len(args) >= 4 and args[3].lower() in ("off", "нет", "снять"):
        paid = False

    data = await api_post("/api/admin/tournaments/mark_paid", {
        "tournament_id": tid,
        "place": place,
        "paid": paid
    }, admin=True)

    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return

    if paid:
        await message.answer(
            f"✅ Приз за {place} место в турнире #{tid} отмечен как выплаченный.\n"
            f"Игрок: {data.get('bs_nick')} — {data.get('prize')} ₽"
        )
    else:
        await message.answer(
            f"↩️ Отметка о выплате снята: {place} место в турнире #{tid}."
        )


@dp.message(Command("lobby"))
@admin_only
async def cmd_lobby(message: Message):
    args = message.text.split()
    if len(args) < 3 or not args[1].isdigit():
        await message.answer(
            "Использование: /lobby <id_турнира> <код_лобби> [<ссылка>]\n"
            "Пример: /lobby 5 ABC123 https://link.brawlstars.com/...\n"
            "Или: /lobby 5 ABC123 (без ссылки)"
        )
        return
    tid = int(args[1])
    lobby_id = args[2].strip()
    lobby_link = args[3].strip() if len(args) >= 4 else None

    data = await api_post("/api/admin/tournaments/lobby", {
        "tournament_id": tid,
        "lobby_id": lobby_id,
        "lobby_link": lobby_link
    }, admin=True)

    if data.get("status") != "ok":
        await message.answer(f"Ошибка: {data.get('message')}")
        return

    title = data.get("title", "")
    participants = data.get("participants", [])

    sent = 0
    text_parts = [f"🎮 Лобби для турнира «{title}» создано!\n"]
    text_parts.append(f"ID лобби: {lobby_id}")
    if lobby_link:
        text_parts.append(f"Ссылка: {lobby_link}")
    text_parts.append(f"\nЗаходи в Brawl Stars и присоединяйся.")
    notify_text = "\n".join(text_parts)

    kb = None
    if lobby_link:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть лобби в Brawl Stars", url=lobby_link)]
        ])

    for p_tg in participants:
        try:
            await bot.send_message(p_tg, notify_text, reply_markup=kb)
            sent += 1
        except Exception as e:
            logging.error(f"lobby notify error to {p_tg}: {e}")

    await message.answer(
        f"✅ Лобби сохранено и разослано.\n"
        f"ID: {lobby_id}\n"
        f"Ссылка: {lobby_link or '—'}\n"
        f"Уведомлено участников: {sent}/{len(participants)}"
    )


async def health_check(request):
    return web.Response(text="ok")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info(f"Health check server on port {port}")


async def main():
    logging.info("RIFT BOT запущен на хостинге!")
    asyncio.create_task(poll_pending())
    asyncio.create_task(start_web_server())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

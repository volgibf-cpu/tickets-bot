import json
import os
import sqlite3
import time
import urllib.error
import urllib.request

CATEGORIES = {
    "laptop": "💻 Ноутбук / компьютер",
    "broken": "🔧 Что-то сломалось",
    "client": "❓ Непонятный вопрос клиента",
    "other": "📝 Другое",
}
PROMPTS = {
    "laptop": "Опишите, что случилось с компьютером. Укажите ваш кабинет.",
    "broken": "Что сломалось и где это находится?",
    "client": "Напишите вопрос клиента, имя клиента и когда нужен ответ.",
    "other": "Опишите ваш запрос.",
}
STATUSES = {"new": "🆕 Новая", "work": "🛠 В работе",
            "done": "✅ Решена", "rejected": "⛔ Отклонена"}
NEW_BUTTON = "➕ Новая заявка"
MY_BUTTON = "📋 Мои заявки"
MENU = {"keyboard": [[{"text": NEW_BUTTON}, {"text": MY_BUTTON}]],
        "resize_keyboard": True}
MAX_TEXT = 2000
ATTACHMENTS = ("photo", "video", "document", "voice", "video_note", "audio")

drafts = {}  # user_id -> категория незаконченной заявки


class ApiError(Exception):
    def __init__(self, code, description, retry_after=0):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.retry_after = retry_after


def api(method, **params):
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/{method}"
    request = urllib.request.Request(
        url, data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            return json.load(response)["result"]
    except urllib.error.HTTPError as error:
        try:
            body = json.load(error)
        except ValueError:
            body = {}
        raise ApiError(
            error.code, body.get("description", error.reason),
            body.get("parameters", {}).get("retry_after", 0)) from None


def send(chat_id, text, **extra):
    return api("sendMessage", chat_id=chat_id, text=text, **extra)


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, author TEXT, category TEXT, text TEXT,
            status TEXT DEFAULT 'new', worker_id INTEGER, worker TEXT,
            chat_id INTEGER,
            created TEXT DEFAULT CURRENT_TIMESTAMP);
        -- по этой таблице ответы (reply) связываются с заявкой
        CREATE TABLE IF NOT EXISTS links(
            chat_id INTEGER, message_id INTEGER, ticket_id INTEGER,
            PRIMARY KEY(chat_id, message_id));
    """)
    return db


def staff_chats():
    main_chat = os.getenv("SUPPORT_CHAT_ID")
    client_chat = os.getenv("CLIENT_CHAT_ID") or main_chat
    return {"main": int(main_chat) if main_chat else None,
            "client": int(client_chat) if client_chat else None}


def link(db, chat_id, message_id, ticket_id):
    with db:
        db.execute("INSERT OR REPLACE INTO links VALUES (?,?,?)",
                   (chat_id, message_id, ticket_id))


def full_name(user):
    name = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
    return name + (f" (@{user['username']})" if user.get("username") else "")


def card(ticket):
    lines = [f"Заявка №{ticket['id']} — {STATUSES[ticket['status']]}",
             CATEGORIES[ticket["category"]],
             f"От: {ticket['author']}"]
    if ticket["worker"]:
        lines.append(f"Исполнитель: {ticket['worker']}")
    return "\n".join(lines) + f"\n\n{ticket['text']}"


def buttons(ticket_id, status):
    row = []
    if status == "new":
        row.append(("🛠 Взять в работу", "work"))
    if status in ("new", "work"):
        row += [("✅ Решена", "done"), ("⛔ Отклонить", "rejected")]
    return {"inline_keyboard": [
        [{"text": title, "callback_data": f"st:{ticket_id}:{code}"}]
        for title, code in row]}


def get_ticket(db, ticket_id):
    return db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()


def create_ticket(db, message, category):
    user = message["from"]
    text = (message.get("text") or message.get("caption")
            or "(описание во вложении)")[:MAX_TEXT]
    chat_id = staff_chats()["client" if category == "client" else "main"]
    with db:
        ticket_id = db.execute(
            "INSERT INTO tickets(user_id, author, category, text, chat_id) "
            "VALUES (?,?,?,?,?)",
            (user["id"], full_name(user), category, text, chat_id)).lastrowid
    try:
        sent = send(chat_id, card(get_ticket(db, ticket_id)),
                    reply_markup=buttons(ticket_id, "new"))
    except (ApiError, OSError) as error:
        print("Заявка не доставлена в группу:", error)
        with db:
            db.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))
        send(user["id"], "Не удалось отправить заявку. Попробуйте ещё раз позже.")
        return
    drafts.pop(user["id"], None)
    link(db, chat_id, sent["message_id"], ticket_id)
    if any(key in message for key in ATTACHMENTS):
        try:
            copy = api("copyMessage", chat_id=chat_id,
                       from_chat_id=user["id"],
                       message_id=message["message_id"],
                       reply_parameters={"message_id": sent["message_id"]})
            link(db, chat_id, copy["message_id"], ticket_id)
        except (ApiError, OSError) as error:
            print("Вложение не переслано:", error)
            send(user["id"], "⚠️ Вложение не дошло, отправьте его ответом "
                             "на следующее сообщение.")
    reply = send(user["id"],
                 f"Заявка №{ticket_id} принята. Я сообщу, когда статус изменится.\n"
                 "Чтобы дополнить её, ответьте (reply) на это сообщение.",
                 reply_markup=MENU)
    link(db, user["id"], reply["message_id"], ticket_id)


def forward_reply(db, message):
    """Пересылает ответ между сотрудником и группой. False, если это не заявка."""
    chat_id = message["chat"]["id"]
    row = db.execute(
        "SELECT ticket_id FROM links WHERE chat_id=? AND message_id=?",
        (chat_id, message["reply_to_message"]["message_id"])).fetchone()
    if not row:
        return False
    ticket = get_ticket(db, row["ticket_id"])
    from_author = message["chat"]["type"] == "private"
    target = ticket["chat_id"] if from_author else ticket["user_id"]
    header = send(target, f"💬 Заявка №{ticket['id']}, "
                          f"{full_name(message['from'])}:\n"
                          "(чтобы ответить, используйте reply)")
    link(db, target, header["message_id"], ticket["id"])
    copy = api("copyMessage", chat_id=target, from_chat_id=chat_id,
               message_id=message["message_id"])
    link(db, target, copy["message_id"], ticket["id"])
    send(chat_id, "Отправлено ✔️")
    return True


def on_message(db, message):
    chat = message["chat"]
    chat_id = chat["id"]
    user = message.get("from", {})
    text = message.get("text", "").strip()
    command = text.split()[0].split("@")[0] if text.startswith("/") else ""

    if command == "/chatid":
        send(chat_id, f"ID этого чата: {chat_id}")
        return
    if chat["type"] != "private":
        if chat_id not in staff_chats().values():
            return
        if command == "/open":
            rows = db.execute(
                "SELECT * FROM tickets WHERE chat_id=? AND status IN "
                "('new','work') ORDER BY id LIMIT 30", (chat_id,)).fetchall()
            send(chat_id, "\n".join(
                f"№{t['id']} {STATUSES[t['status']]} — {t['text'][:60]}"
                for t in rows) or "Открытых заявок нет 🎉")
        elif "reply_to_message" in message:
            forward_reply(db, message)
        return

    if not db.execute("SELECT 1 FROM users WHERE id=?", (user["id"],)).fetchone():
        code = os.environ["ACCESS_CODE"]
        if text in (code, f"/start {code}"):
            with db:
                db.execute("INSERT INTO users VALUES (?)", (user["id"],))
            send(chat_id, "Доступ открыт. Нажмите «Новая заявка».",
                 reply_markup=MENU)
        else:
            send(chat_id, "Это служебный бот. Отправьте код доступа, "
                          "который вам выдали в фирме.")
        return

    if not staff_chats()["main"]:
        send(chat_id, "Бот ещё не настроен: не задана группа поддержки.")
    elif command in ("/start", "/help"):
        drafts.pop(user["id"], None)
        send(chat_id, "Здесь можно оставить заявку: поломка, вопрос клиента "
                      "и другое.", reply_markup=MENU)
    elif command == "/new" or text == NEW_BUTTON:
        drafts.pop(user["id"], None)
        send(chat_id, "Выберите тип заявки:", reply_markup={"inline_keyboard": [
            [{"text": title, "callback_data": f"cat:{key}"}]
            for key, title in CATEGORIES.items()]})
    elif command == "/my" or text == MY_BUTTON:
        rows = db.execute(
            "SELECT * FROM tickets WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (user["id"],)).fetchall()
        send(chat_id, "\n".join(
            f"№{t['id']} {STATUSES[t['status']]} — {t['text'][:60]}"
            for t in rows) or "У вас пока нет заявок.")
    elif command == "/cancel":
        drafts.pop(user["id"], None)
        send(chat_id, "Отменено.", reply_markup=MENU)
    elif "reply_to_message" in message and forward_reply(db, message):
        return
    elif user["id"] in drafts:
        if "text" in message or any(key in message for key in ATTACHMENTS):
            create_ticket(db, message, drafts[user["id"]])
        else:
            send(chat_id, "Отправьте текст, фото, файл или голосовое.")
    else:
        send(chat_id, "Сначала нажмите «Новая заявка».", reply_markup=MENU)


def on_callback(db, query):
    user = query["from"]
    chat_id = query.get("message", {}).get("chat", {}).get("id")
    parts = query.get("data", "").split(":")
    notice = ""

    if parts[0] == "cat" and len(parts) == 2 and parts[1] in CATEGORIES:
        if db.execute("SELECT 1 FROM users WHERE id=?", (user["id"],)).fetchone():
            drafts[user["id"]] = parts[1]
            send(user["id"], PROMPTS[parts[1]] + "\nМожно приложить фото или "
                 "голосовое (одним сообщением). Отмена: /cancel")
    elif parts[0] == "st" and len(parts) == 3:
        ticket = get_ticket(db, int(parts[1]))
        status = parts[2]
        # менять статус можно только из группы, куда пришла заявка
        if not ticket or ticket["chat_id"] != chat_id or status not in STATUSES:
            notice = "Заявка недоступна."
        elif ticket["status"] in ("done", "rejected") or ticket["status"] == status:
            notice = "Статус уже изменён."
        else:
            with db:
                db.execute(
                    "UPDATE tickets SET status=?, worker_id=?, worker=? WHERE id=?",
                    (status, user["id"], full_name(user), ticket["id"]))
            ticket = get_ticket(db, ticket["id"])
            api("editMessageText", chat_id=chat_id,
                message_id=query["message"]["message_id"], text=card(ticket),
                reply_markup=buttons(ticket["id"], status))
            note = send(ticket["user_id"],
                        f"Заявка №{ticket['id']}: {STATUSES[status]}\n"
                        f"Сотрудник: {full_name(user)}")
            link(db, ticket["user_id"], note["message_id"], ticket["id"])
            notice = "Статус обновлён."
    api("answerCallbackQuery", callback_query_id=query["id"], text=notice)


def load_env(path=".env"):
    """Читает строки ИМЯ=значение; уже заданные переменные не меняет."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as file:
        for line in file:
            name, separator, value = line.strip().partition("=")
            if separator and value and not name.startswith("#"):
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def main():
    load_env()
    for name in ("BOT_TOKEN", "ACCESS_CODE"):
        if not os.getenv(name):
            raise SystemExit(f"Задайте переменную окружения {name}")
    db = connect(os.getenv("DB_PATH", "tickets.db"))
    offset = 0
    print("Бот заявок запущен. Остановить: Ctrl+C")
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=30,
                          allowed_updates=["message", "callback_query"])
        except ApiError as error:
            if error.code in (401, 404):
                raise SystemExit("Неверный BOT_TOKEN")
            print("Ошибка Telegram:", error)
            time.sleep(error.retry_after or 5)
            continue
        except OSError as error:
            print("Ошибка сети:", error)
            time.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "message" in update:
                    on_message(db, update["message"])
                elif "callback_query" in update:
                    on_callback(db, update["callback_query"])
            except Exception as error:  # один сбой не должен ронять бота
                print("Ошибка обработки:", error)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nБот остановлен.")

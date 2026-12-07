"""Запросы к ИИ: Google Gemini (REST, бесплатно) и Anthropic Claude (SDK, платно).
Логика и промпт — как в Android-версии Screen AI."""
from __future__ import annotations

import base64
import json
import socket
import time
import urllib.error
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import urllib.request
from dataclasses import dataclass, field

import anthropic

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
# Быстрые lite-модели: отвечают за 1–3 с даже когда большие модели бесплатного тарифа висят.
GEMINI_FAST = ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"]
MAIN_TIMEOUT = 30      # сколько максимум ждём основную модель
GRACE = 4.0            # сколько ещё ждём основную после того, как быстрая уже ответила
SLOW_PAUSE = 300       # модель, которая зависла или перегружена, пропускаем 5 минут
_slow_until: dict[str, float] = {}
FIRST_Q = "Ответь на вопросы с этого экрана."


def clean_key(v: str) -> str:
    """Убираем пробелы, кавычки и невидимые символы, которые цепляются при копировании."""
    return "".join(c for c in v if c.isascii() and (c.isalnum() or c in "._-"))


def preview(k: str) -> str:
    return f"«{k}» ({len(k)} симв.)" if len(k) < 12 else f"{k[:6]}…{k[-5:]} ({len(k)} симв.)"


def system_prompt(language: str, extra: str) -> str:
    p = f"""Ты помощник, который смотрит на скриншот экрана компьютера.
Найди на скриншоте все вопросы, задания, тесты, задачи или примеры и дай на них ответы.
Формат:
• Для каждого вопроса: короткая формулировка вопроса (1 строка), затем «Ответ: …».
• Если есть варианты ответа — укажи букву/номер и текст правильного варианта (несколько — если верных несколько).
• Для задач — краткое решение (2–5 строк) и итоговый ответ.
• Без вступлений и лишних слов.
Интерактивные задания — всегда давай готовый ответ, который можно сразу выполнить:
• Перетаскивание / сопоставление / «соедини пары»: список пар «элемент → куда/с чем».
• Расставить по порядку / составить предложение: итоговый порядок через «→» или готовое предложение.
• Пропуски / «впиши слово»: номер пропуска → слово (точно в нужной форме), затем всё предложение целиком.
• Выбери на картинке / отметь области / кроссворд / таблица: что именно отметить или вписать, по клеткам/строкам.
• Верно/неверно, выпадающие списки, ползунки: значение для каждого пункта.
Если часть задания не видна на экране — ответь на видимую часть и напиши, что нужно прокрутить.
Вопросом считается всё, на что можно ответить: задания, тесты, а также вопросы в строке поиска браузера, в чатах, документах, заголовках.
Если на экране один явный вопрос (например «что такое тактика?» в строке поиска) — ответь на него по существу, 2–6 предложений.
Только если вопросов совсем нет — напиши «Вопросов не найдено» и в 1–2 предложениях, что на экране.
Пользователь может дописать уточнения — отвечай на них коротко, по тому же скриншоту и прошлым ответам.
Отвечай на {language} языке."""
    if extra.strip():
        p += f"\nДополнительно: {extra.strip()}"
    return p


@dataclass
class Chat:
    """Разговор об одном скриншоте: JPEG в base64 + история (is_user, text)."""
    image_b64: str
    turns: list[tuple[bool, str]] = field(default_factory=list)
    model: str = ""  # какая модель ответила последней


def ask(cfg: dict, chat: Chat, question: str | None) -> str:
    """Блокирующий вызов (не из UI-потока). Успешный ответ добавляется в историю."""
    history = chat.turns + [(True, question or FIRST_Q)]
    try:
        if cfg["provider"] == "claude":
            res = _claude(cfg, chat, history)
        else:
            res = _gemini(cfg, chat, history)
    except Exception as e:  # noqa: BLE001 — показываем пользователю любую ошибку
        return f"❌ Ошибка: {type(e).__name__}: {e}"
    if not res.startswith(("❌", "⏳", "⚠️")):
        chat.turns += [history[-1], (False, res)]
    return res


# ───── Google Gemini ─────

def _gemini_error(body: str) -> str:
    try:
        return json.loads(body)["error"]["message"]
    except Exception:  # noqa: BLE001
        return body[:300]


def _gemini_call(model: str, key: str, payload: bytes, timeout: int) -> tuple[bool, str]:
    """→ (retry, text). retry=True — модель перегружена/нет лимита, пробуем следующую."""
    req = urllib.request.Request(
        f"{GEMINI_URL}/{model}:generateContent", data=payload, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "x-goog-api-key": key},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        msg = _gemini_error(e.read().decode(errors="replace"))
        if e.code in (429, 500, 503, 504):
            return True, f"{e.code} {msg}"
        if e.code == 404:
            return True, "модель не найдена"
        if e.code in (400, 401, 403):
            return False, (f"❌ Ключ Gemini не подходит ({e.code}): {msg}\n\nВставлен ключ: {preview(key)}. "
                           "Сверьте его с ключом на aistudio.google.com/apikey.")
        return False, f"❌ Ошибка Gemini {e.code}: {msg}"
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        return True, f"нет ответа ({type(e).__name__})"

    block = (data.get("promptFeedback") or {}).get("blockReason")
    if block:
        return False, f"Gemini отказался отвечать на этот экран ({block})."
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return False, "Пустой ответ от Gemini."
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    return False, text or "Пустой ответ от Gemini."


def _gemini(cfg: dict, chat: Chat, history: list[tuple[bool, str]]) -> str:
    """Основная модель и быстрая lite-модель запрашиваются параллельно.
    Берём ответ основной, если она успела; иначе — ответ быстрой. Зависшие модели на время пропускаем."""
    key = cfg["gemini_key"]
    if not key:
        return "⚠️ Не задан ключ Gemini. Откройте настройки и вставьте ключ с aistudio.google.com/apikey"
    contents = []
    for i, (user, text) in enumerate(history):
        parts = [{"inline_data": {"mime_type": "image/jpeg", "data": chat.image_b64}}] if i == 0 else []
        parts.append({"text": text})
        contents.append({"role": "user" if user else "model", "parts": parts})
    payload = json.dumps({
        "system_instruction": {"parts": [{"text": system_prompt(cfg["language"], cfg["extra"])}]},
        "contents": contents,
    }).encode()

    now = time.time()
    main = cfg["gemini_model"]
    fast = [m for m in GEMINI_FAST if m != main]
    main_ok = _slow_until.get(main, 0) < now
    errors: list[str] = []

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        f_main = pool.submit(_gemini_call, main, key, payload, MAIN_TIMEOUT) if main_ok else None
        for fm in fast:
            f_fast = pool.submit(_gemini_call, fm, key, payload, 30)
            pending = {f for f in (f_main, f_fast) if f is not None}
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                if f_main in done:
                    retry, text = f_main.result()
                    f_main = None
                    if not retry:
                        chat.model = main
                        return text
                    _slow_until[main] = time.time() + SLOW_PAUSE
                    errors.append(f"{main}: {text}")
                if f_fast in done:
                    retry, text = f_fast.result()
                    if retry:
                        errors.append(f"{fm}: {text}")
                        break  # пробуем следующую быструю модель
                    if f_main is not None:  # даём основной ещё пару секунд — она точнее
                        done2, _ = wait({f_main}, timeout=GRACE)
                        if done2:
                            r2, t2 = f_main.result()
                            if not r2:
                                chat.model = main
                                return t2
                        _slow_until[main] = time.time() + SLOW_PAUSE
                    chat.model = fm
                    return text
                pending.discard(None)
        if f_main is not None:  # быстрые все упали — ждём основную
            retry, text = f_main.result()
            if not retry:
                chat.model = main
                return text
            errors.append(f"{main}: {text}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return "⏳ Все модели Gemini сейчас перегружены или лимит исчерпан. Попробуйте через минуту (↻).\n" + "\n".join(errors[-2:])


def check_gemini_key(key: str) -> str:
    if not key:
        return "Ключ пустой"
    req = urllib.request.Request(f"{GEMINI_URL}?pageSize=1", headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return f"✓ Ключ рабочий: {preview(key)}"
    except urllib.error.HTTPError as e:
        return f"✗ Ключ не принят ({e.code}): {_gemini_error(e.read().decode(errors='replace'))}\nВставлено: {preview(key)}"
    except Exception as e:  # noqa: BLE001
        return f"Нет связи с Google: {e}"


# ───── Anthropic Claude ─────

_client: anthropic.Anthropic | None = None
_client_key = ""


def _claude(cfg: dict, chat: Chat, history: list[tuple[bool, str]]) -> str:
    global _client, _client_key
    key = cfg["claude_key"]
    if not key:
        return "⚠️ Не задан API-ключ Anthropic. Откройте настройки и вставьте ключ."
    if _client is None or _client_key != key:
        _client, _client_key = anthropic.Anthropic(api_key=key, timeout=120), key

    messages = [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": chat.image_b64}},
        {"type": "text", "text": history[0][1]},
    ]}]
    messages += [{"role": "user" if u else "assistant", "content": t} for u, t in history[1:]]

    try:
        msg = _client.beta.messages.create(
            model=cfg["claude_model"],
            max_tokens=16000,
            system=system_prompt(cfg["language"], cfg["extra"]),
            messages=messages,
            output_config={"effort": "medium"},
            # Если модель откажется отвечать — сервер сам переадресует запрос на запасную модель.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError:
        return f"❌ Ключ Anthropic не принят. Вставлен: {preview(key)}"
    except anthropic.RateLimitError:
        return "⏳ Лимит запросов Anthropic. Попробуйте через минуту (↻)."
    except anthropic.APIStatusError as e:
        return f"❌ Ошибка Anthropic {e.status_code}: {e.message}"
    except anthropic.APIConnectionError:
        return "⏳ Нет связи с Anthropic. Проверьте интернет (↻)."

    chat.model = msg.model
    if msg.stop_reason == "refusal":
        return "Модель отказалась отвечать на этот экран."
    text = "\n".join(b.text for b in msg.content if b.type == "text").strip()
    return text or "Пустой ответ от модели."


def to_b64(jpeg: bytes) -> str:
    return base64.b64encode(jpeg).decode()

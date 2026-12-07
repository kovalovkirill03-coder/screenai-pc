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

from . import i18n
from .i18n import t

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
# Быстрые lite-модели: отвечают за 1–3 с даже когда большие модели бесплатного тарифа висят.
GEMINI_FAST = ["gemini-3.5-flash-lite", "gemini-flash-lite-latest", "gemini-3.1-flash-lite"]
MAIN_TIMEOUT = 30      # сколько максимум ждём основную модель
GRACE = 4.0            # сколько ещё ждём основную после того, как быстрая уже ответила
SLOW_PAUSE = 300       # модель, которая зависла или перегружена, пропускаем 5 минут
_slow_until: dict[str, float] = {}
FIRST_Q = "Answer the questions on this screen."


def clean_key(v: str) -> str:
    """Убираем пробелы, кавычки и невидимые символы, которые цепляются при копировании."""
    return "".join(c for c in v if c.isascii() and (c.isalnum() or c in "._-"))


def preview(k: str) -> str:
    n = f"{len(k)} {t('chars')}"
    return f"«{k}» ({n})" if len(k) < 12 else f"{k[:6]}…{k[-5:]} ({n})"


def system_prompt(language: str, extra: str) -> str:
    p = f"""You are an assistant looking at a screenshot of a computer screen.
Find all questions, tasks, tests, problems or exercises in the screenshot and answer them.
Format:
• For each question: a short wording of the question (1 line), then "Answer: …".
• If there are answer options, give the letter/number and text of the correct option (several if several are correct).
• For problems: a short solution (2–5 lines) and the final answer.
• No introductions or filler.
Interactive tasks — always give a ready answer that can be done right away:
• Drag and drop / matching / "connect the pairs": a list of pairs "item → where/with what".
• Put in order / build a sentence: the final order joined with "→" or the finished sentence.
• Gaps / "fill in the word": gap number → word (in exactly the right form), then the whole sentence.
• Select on a picture / mark areas / crossword / table: exactly what to mark or fill in, by cell/row.
• True/false, dropdowns, sliders: the value for each item.
If part of a task is not visible, answer the visible part and say what needs scrolling.
Anything that can be answered counts as a question: tasks, tests, and also questions in a browser search bar, chats, documents, headings.
If there is one clear question on screen (e.g. "what is tactics?" in a search bar), answer it properly in 2–6 sentences.
Only if there are no questions at all, say "No questions found" and describe the screen in 1–2 sentences.
The user may add follow-up questions — answer them briefly, based on the same screenshot and previous answers.
Respond in {i18n.answer_language(language)}."""
    if extra.strip():
        p += f"\nAdditional instructions: {extra.strip()}"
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
        return t("error", e=f"{type(e).__name__}: {e}")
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
            return True, t("model_not_found")
        if e.code in (400, 401, 403):
            return False, t("gem_bad_key", code=e.code, msg=msg, key=preview(key))
        return False, t("gem_error", code=e.code, msg=msg)
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        return True, t("no_reply", e=type(e).__name__)

    block = (data.get("promptFeedback") or {}).get("blockReason")
    if block:
        return False, t("gem_blocked", b=block)
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return False, t("gem_empty")
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    return False, text or t("gem_empty")


def _gemini(cfg: dict, chat: Chat, history: list[tuple[bool, str]]) -> str:
    """Основная модель и быстрая lite-модель запрашиваются параллельно.
    Берём ответ основной, если она успела; иначе — ответ быстрой. Зависшие модели на время пропускаем."""
    key = cfg["gemini_key"]
    if not key:
        return t("gem_no_key")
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
    return t("gem_busy") + "\n" + "\n".join(errors[-2:])


def check_gemini_key(key: str) -> str:
    if not key:
        return t("key_empty")
    req = urllib.request.Request(f"{GEMINI_URL}?pageSize=1", headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return t("key_ok", key=preview(key))
    except urllib.error.HTTPError as e:
        return t("key_bad", code=e.code, msg=_gemini_error(e.read().decode(errors='replace')), key=preview(key))
    except Exception as e:  # noqa: BLE001
        return t("no_google", e=e)


# ───── Anthropic Claude ─────

_client: anthropic.Anthropic | None = None
_client_key = ""


def _claude(cfg: dict, chat: Chat, history: list[tuple[bool, str]]) -> str:
    global _client, _client_key
    key = cfg["claude_key"]
    if not key:
        return t("cl_no_key")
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
        return t("cl_bad_key", key=preview(key))
    except anthropic.RateLimitError:
        return t("cl_rate")
    except anthropic.APIStatusError as e:
        return t("cl_error", code=e.status_code, msg=e.message)
    except anthropic.APIConnectionError:
        return t("cl_offline")

    chat.model = msg.model
    if msg.stop_reason == "refusal":
        return t("refused")
    text = "\n".join(b.text for b in msg.content if b.type == "text").strip()
    return text or t("empty")


def to_b64(jpeg: bytes) -> str:
    return base64.b64encode(jpeg).decode()

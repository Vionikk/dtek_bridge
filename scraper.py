#!/usr/bin/env python3
"""Скрейпер графіка відключень ДТЕК КРЕМ (dtek-krem.com.ua) для GitHub Actions.

Навіщо окремо від BlackoutBite: сайт ДТЕК за Imperva/Incapsula і блокує автоматичний
доступ ПО IP (перевірено багато разів з домашньої мережі/Pi — завжди заглушка). Але
раннери GitHub Actions Imperva не чіпає, тож звичайний headless-Playwright там
відкриває сторінку нормально, без жодного обходу челенджу (той самий підхід, що й у
mr-devboy/dtek-schedule, який так крутиться 6000+ разів). Цей скрипт запускається
НА раннері GitHub, а Pi лише читає опублікований schedule.json (public raw URL) —
див. providers/dtek_krem_bridge_http.py у BlackoutBite.

Дані на сторінці лежать вбудованим JS-обʼєктом `fact = {...}` (той самий прийом, що й
ng-state у alerts.energy). Беремо його, розбираємо на інтервали й пишемо компактний
schedule.json. Паралельно зберігаємо СИРИЙ fact (raw_fact.json) — щоб структуру й
семантику пів-годин можна було звірити з alerts.energy та за потреби підправити
мапінг нижче (див. _STATE напис).

Запуск локально (для розробки — з мережі, де ДТЕК не блокує):
    pip install -r requirements.txt && python -m playwright install chromium
    python scraper.py --region kr --groups 1.1,1.2,2.1,2.2,... --out schedule.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

KYIV_TZ = ZoneInfo("Europe/Kyiv")

# {region: URL}. Поки лише Київська обл. (kr) — єдина, що потрібна BlackoutBite.
REGION_URLS = {
    "kr": "https://www.dtek-krem.com.ua/ua/shutdowns",
}

# `... fact = { ... }` — як у mr-devboy (SHUTDOWNS_DATA_MATCHER). Межі обʼєкта
# знаходимо балансуванням дужок (надійніше за жадібний regex до останньої `}`).
_FACT_RE = re.compile(r"\bfact\s*=\s*\{")

# Стан години -> (чи є відключення, зміщення початку хв, зміщення кінця хв від :00).
# ПРИПУЩЕННЯ (за назвами станів ДТЕК; звіряємо з alerts.energy на 1-му запуску):
#   "yes"    = світло є весь час  -> без відключення
#   "no"     = світла нема весь час
#   "first"  = нема в ПЕРШІ 30 хв (HH:00–HH:30)
#   "second" = нема в ДРУГІ 30 хв (HH:30–HH+1:00)
_STATE = {
    "no": (0, 60),
    "first": (0, 30),
    "second": (30, 60),
}


# Оголошення про аварійні/екстрені відключення у видимому тексті сторінки.
_EMERGENCY_RE = re.compile(r"(?:аварійн|екстрен)[^.!?\n]{0,60}?(?:відключен|вимкнен)", re.IGNORECASE)

# Чинне оголошення, а не просто згадка (пункт меню, довідка, новина): поряд зі згадкою
# аварійних має бути або "введено", або "графіки не діють". Живий текст 2026-12-29:
# "За наказом НЕК Укренерго введені екстрені відключення електроенергії. Графіки
# відключень при цьому не діють."
_ACTIVE_RE = re.compile(r"введен|запроваджен|застосован|графік[^.!?]{0,60}не ді(?:ють|є)", re.IGNORECASE)
_CANCELLED_RE = re.compile(r"скасован|припинен|завершен", re.IGNORECASE)

# Оголошення буває картинкою (2026-12-29) — тоді зачіпка лише в alt або імені файлу.
_EMERGENCY_IMAGE_RE = re.compile(r"аварійн|екстрен|avari[ij]|ekstren|emergency", re.IGNORECASE)

# Видимі великі зображення, найбільші першими (іконки й лічильники відсіяно).
_IMAGES_JS = """() => [...document.images]
  .map(i => ({src: i.currentSrc || i.src, alt: i.alt, r: i.getBoundingClientRect()}))
  .filter(i => i.r.width >= 200 && i.r.height >= 100)
  .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)
  .map(i => `${i.src.slice(0, 200)} alt=${i.alt}`)"""


class EmergencyOutagesError(Exception):
    """Графіка (`fact`) немає, є лише непряма згадка аварійних (картинка, меню) — для
    публікації цього замало, запуск пропускаємо."""


def find_emergency_notice(text: str) -> str | None:
    """Уривок тексту навколо оголошення про аварійні відключення або None."""
    m = _EMERGENCY_RE.search(text)
    if m is None:
        return None
    return " ".join(text[max(0, m.start() - 60) : m.end() + 100].split())


def find_active_emergency(text: str) -> str | None:
    """Оголошення про ЧИННІ аварійні відключення або None. Суворіше за
    find_emergency_notice(): за цим результатом бот пише в канал, тож сама згадка чи
    новина про скасування сюди потрапити не має."""
    for m in _EMERGENCY_RE.finditer(text):
        around = " ".join(text[max(0, m.start() - 60) : m.end() + 100].split())
        if _ACTIVE_RE.search(around) and not _CANCELLED_RE.search(around):
            return around
    return None


def find_emergency_image(images: list[str]) -> str | None:
    """Перше зображення, чиї src/alt вказують на аварійні відключення, або None."""
    return next((i for i in images if _EMERGENCY_IMAGE_RE.search(i)), None)


def _annotate(level: str, message: str) -> None:
    """Анотація GitHub Actions: видно на сторінці запуску, не відкриваючи лог."""
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{escaped}")


def _looks_blocked(html: str) -> bool:
    low = html.lower()
    return "_incapsula_resource" in low or "incapsula" in low or "request unsuccessful" in low


# Скільки чекати, поки JS-челендж Incapsula сам себе пройде (cookie + reload).
CHALLENGE_WAIT_MS = 25_000

# Ховаємо типові ознаки автоматизації, по яких Imperva відрізняє headless від людини.
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['uk-UA', 'uk', 'en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""


def _new_context(browser):
    """Контекст, схожий на звичайний десктопний Chrome з України. Headless Chromium
    за замовчуванням шле "HeadlessChrome" в User-Agent — найочевидніша ознака бота.
    Мажорну версію беремо з реального браузера, щоб UA не розходився з рушієм."""
    major = (browser.version or "141").split(".")[0]
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    context = browser.new_context(
        user_agent=ua,
        locale="uk-UA",
        timezone_id="Europe/Kyiv",
        viewport={"width": 1366, "height": 768},
        extra_http_headers={"Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7"},
    )
    context.add_init_script(_STEALTH_JS)
    return context


def _wait_challenge(page, timeout_ms: int) -> str:
    """Чекати, поки заглушка Imperva зміниться на справжню сторінку. Повертає
    актуальний HTML (може й далі бути заглушкою — тоді вирішує викликач)."""
    deadline = time.monotonic() + timeout_ms / 1000
    html = page.content()
    while time.monotonic() < deadline:
        page.wait_for_timeout(2_000)
        try:
            html = page.content()
        except PlaywrightError:
            continue  # сторінка саме перезавантажується
        if not _looks_blocked(html):
            break
    return html


def scrape_fact(region: str, attempts: int = 3, timeout_ms: int = 60_000) -> tuple[dict | None, str | None]:
    """(fact, оголошення про чинні аварійні) із кількома спробами; хоча б одне не None. Дані вбудовані у HTML, тож networkidle не
    обовʼязковий (на сторінці ДТЕК бувають довгі запити/реклама, що не дають йому
    настати) — чекаємо його мʼяко, далі коротка пауза на можливий JS-челендж. Якщо
    прийшла заглушка Imperva — перезавантажуємо. Фінальний збій — із діагностикою в
    лог Actions (title/довжина/incapsula), щоб було ясно, що саме не так."""
    url = REGION_URLS[region]
    last_err = "невідомо"
    with sync_playwright() as p:
        # AutomationControlled вимикає navigator.webdriver-ознаку на рівні Blink.
        browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        context = None
        try:
            for attempt in range(1, attempts + 1):
                # Свіжий контекст на кожну спробу: якщо Imperva видала "погану" cookie,
                # вона не тягнеться в наступну спробу.
                if context is not None:
                    context.close()
                context = _new_context(browser)
                page = context.new_page()
                try:
                    # Не "load": під час аварійних сайт перевантажений, і подія load через
                    # один завислий ресурс не настає й за 60 с, хоча HTML уже є.
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    try:
                        page.wait_for_load_state("networkidle", timeout=15_000)
                    except PlaywrightTimeoutError:
                        pass
                    page.wait_for_timeout(3_000)
                    html = page.content()
                    if _looks_blocked(html):
                        # JS-челендж Incapsula сам ставить cookie й перезавантажує сторінку —
                        # даємо йому час замість одразу робити новий goto().
                        html = _wait_challenge(page, CHALLENGE_WAIT_MS)
                    if _looks_blocked(html):
                        last_err = "сторінка схожа на заглушку Imperva/Incapsula"
                        print(f"[спроба {attempt}/{attempts}] {last_err} — нова спроба з чистим контекстом…")
                        print(f"    заглушка ({len(html)} байт): {' '.join(html.split())[:400]}")
                        time.sleep(5)
                        continue
                    # inner_text — тільки видимий текст, без прихованих блоків і скриптів.
                    text = page.inner_text("body")
                    active = find_active_emergency(text)
                    if _FACT_RE.search(html) is not None:
                        # Чинне оголошення важливіше за графік, навіть якщо той лишився
                        # на сторінці; сама згадка аварійних (меню) його не ховає.
                        return extract_fact(html), active
                    if active is not None:
                        return None, active
                    hint = find_emergency_notice(text) or find_emergency_image(page.evaluate(_IMAGES_JS))
                    if hint is not None:
                        raise EmergencyOutagesError(hint)
                    return extract_fact(html), None  # кине ValueError -> повторна спроба
                except (PlaywrightError, ValueError) as e:
                    # PlaywrightError — база і для TimeoutError, і для мережевих
                    # net::ERR_* з goto(): вони теж варті повторної спроби.
                    last_err = f"{type(e).__name__}: {e}"
                    print(f"[спроба {attempt}/{attempts}] не вдалось — {last_err}")
                    # Не page.wait_for_timeout(): на впалій сторінці він сам кине Error.
                    time.sleep(5)
            try:
                html = page.content()
                diag = f"title={page.title()!r}, html_len={len(html)}, incapsula={_looks_blocked(html)}"
                diag += f", текст={' '.join(page.inner_text('body').split())[:300]!r}"
                diag += f", зображення={page.evaluate(_IMAGES_JS)[:5]}"
                # Заглушка Imperva крихітна (~1 КБ) — показуємо її цілком: incident ID
                # означає жорсткий блок по IP, скрипт із cookie — непройдений JS-челендж.
                diag += f", html={' '.join(html.split())[:1000]!r}"
            except Exception:
                diag = "сторінку не вдалося прочитати"
            raise RuntimeError(f"не отримав fact за {attempts} спроб ({last_err}); {diag}")
        finally:
            if context is not None:
                context.close()
            browser.close()


def extract_fact(html: str) -> dict:
    """Витягти обʼєкт `fact = {...}` балансуванням фігурних дужок (з урахуванням
    рядків/екранування), щоб не залежати від того, що йде після нього на сторінці."""
    m = _FACT_RE.search(html)
    if m is None:
        raise ValueError("на сторінці немає `fact = {` (змінився формат або прийшла заглушка Imperva)")
    start = m.end() - 1  # позиція першої '{'
    depth, in_str, esc = 0, False, False
    for i in range(start, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start : i + 1])
    raise ValueError("незбалансовані дужки в `fact` — обʼєкт не закрито")


def _data_by_date(fact: dict) -> dict:
    """fact["data"] орієнтований day-first, але ключ дня — Unix-timestamp
    (підтверджено наживо 2026-10-27: fact={"data":{"<ts>":{"GPV2.2":{...}}},
    "today":<ts>,"update":...}). Повертає {date: піддерево_дня}, розкодувавши
    timestamp у київську дату — надійніше за fact["today"] і коректно для DST."""
    data = fact.get("data")
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    for ts, day in data.items():
        if not isinstance(day, dict):
            continue
        try:
            d = datetime.fromtimestamp(int(ts), KYIV_TZ).date()
        except (ValueError, TypeError, OSError):
            continue
        out[d] = day
    return out


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Склеїти суміжні (кінець == початок наступного)."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and merged[-1][1] == start:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def parse_group_day(day_dict: dict | None, group: str) -> list[str] | None:
    """Список інтервалів "HH:MM-HH:MM" для черги на один день. None — день не
    опубліковано (нема піддерева/черги). [] — опубліковано, відключень нема."""
    if day_dict is None:
        return None
    # Черги в fact — з префіксом "GPV" (GPV2.2), не голий номер.
    hours = day_dict.get(f"GPV{group}")
    if not isinstance(hours, dict):
        return None
    raw: list[tuple[float, float]] = []
    for hour in range(24):
        # ДТЕК кодує години ключами "1".."24" (зі зміщенням +1), значення — стан.
        state = hours.get(str(hour + 1))
        info = _STATE.get(str(state).lower()) if state is not None else None
        if info is None:
            continue
        start_min, end_min = info
        raw.append((hour + start_min / 60, hour + end_min / 60))
    return [f"{_fmt(s)}-{_fmt(e)}" for s, e in _merge(raw)]


def _fmt(hour: float) -> str:
    h = int(hour)
    m = int(round((hour - h) * 60))
    return f"{h:02d}:{m:02d}"


def build_schedule(
    fact: dict | None, region: str, groups: list[str], now: datetime, emergency_notice: str | None = None
) -> dict:
    """emergency_notice не None — діють аварійні відключення: сьогоднішній графік не діє
    (today=null), завтрашній лишається, якщо його опубліковано."""
    today = now.date()
    tomorrow = today + timedelta(days=1)
    by_date = _data_by_date(fact or {})
    emergency = emergency_notice is not None
    today_dict = None if emergency else by_date.get(today)
    tomorrow_dict = by_date.get(tomorrow)
    return {
        "version": 1,
        "updated_at": now.isoformat(),
        "source": "dtek-krem.com.ua",
        "region": region,
        "today_date": today.isoformat(),
        "tomorrow_date": tomorrow.isoformat(),
        "emergency": emergency,
        "emergency_notice": emergency_notice,
        "groups": {
            g: {
                "today": parse_group_day(today_dict, g),
                "tomorrow": parse_group_day(tomorrow_dict, g),
            }
            for g in groups
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="kr", choices=sorted(REGION_URLS))
    ap.add_argument("--groups", default="1.1,1.2,2.1,2.2,3.1,3.2,4.1,4.2,5.1,5.2,6.1,6.2")
    ap.add_argument("--out", default="schedule.json")
    ap.add_argument("--raw-out", default="raw_fact.json", help="сирий fact — для звірки структури")
    args = ap.parse_args()

    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    try:
        fact, emergency_notice = scrape_fact(args.region)
    except EmergencyOutagesError as e:
        # Не збій: файли не пишемо, а workflow за цим прапорцем пропускає публікацію.
        _annotate("notice", f"Графіка немає, є лише згадка аварійних відключень — пропускаю. На сайті: {e}")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as f:
                f.write("skipped=true\n")
        return
    except RuntimeError as e:
        _annotate("error", str(e))
        raise

    with open(args.raw_out, "w", encoding="utf-8") as f:
        json.dump(fact or {}, f, ensure_ascii=False, indent=2)

    schedule = build_schedule(fact, args.region, groups, datetime.now(KYIV_TZ), emergency_notice)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)

    # Коротка діагностика в лог Actions — одразу видно, чи розпарсилось.
    if emergency_notice is not None:
        _annotate("notice", f"Діють аварійні відключення — публікую emergency=true. На сайті: {emergency_notice}")
    print(f"OK: {args.out} — top-level fact keys: {sorted(fact or {})[:6]}")
    for g in groups:
        gd = schedule["groups"][g]
        print(f"  {g}: today={gd['today']} tomorrow={gd['tomorrow']}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本伙伴 · Orange Pi Zero 3 单文件版

一台记得你答应过什么的桌面实体。一个进程，一个文件：
- ST7789 320x240 SPI 屏
- APA102 8 灯环（软件 SPI，避开屏的 SPI1）
- 两个轻触按键
- SQLite 本地账本
- 可选 USB 麦克风录音 + 云端 ASR；没有 ASR 时用演示语句
- 没有 numpy / pandas / opencv；Pillow 只用于 320x240 文本渲染

运行：
    sudo python3 ledger_pi.py --gpio auto
    sudo python3 ledger_pi.py --gpio lgpio --spi /dev/spidev1.0
    python3 ledger_pi.py --self-test

全部项目路径都从本文件所在目录用 os.path.join 拼接，不依赖当前工作目录。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except Exception:  # pragma: no cover - 只在没装 Pillow 的板子上发生
    PIL_OK = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "ledger.db")
VOICE_DIR = os.path.join(BASE_DIR, "assets", "voice")
TMP_WAV = os.path.join(DATA_DIR, "asr.wav")
LOG_PATH = os.path.join(DATA_DIR, "ledger.log")

SCREEN_W = 320
SCREEN_H = 240
BG = (16, 16, 20)
TEXT = (237, 234, 227)
MUTED = (138, 135, 129)
GREEN = (63, 185, 80)
AMBER = (217, 162, 39)
RED = (180, 69, 58)
LED_COUNT = 8
DAILY_QUOTA = 3
MAX_DISTINCT_ITEMS = 2
SLEEP_AFTER = 120.0
SCAN_INTERVAL = 30.0
LISTEN_LIMIT = 3.0
PARSE_DELAY = 0.55
SETTLE_HOLD = 1.8
ASK_OPTIONS_AFTER = 8.0
ASK_TIMEOUT = 60.0
RENDER_INTERVAL = 0.15
LED_INTERVAL = 0.12
BUTTON_DEBOUNCE = 0.03
RIGHT_LONG = 2.0

# 26 pin header: physical pin -> H618 GPIO line
ZERO3_BOARD = {
    3: 229, 5: 228, 7: 73, 8: 226, 10: 227, 11: 70, 12: 75,
    13: 69, 15: 72, 16: 79, 18: 78, 19: 231, 21: 232, 22: 71,
    23: 230, 24: 233, 26: 74,
}

# 逻辑名 -> 各后端的编号。物理引脚与 wPi 号来自 Zero 3 的 26 pin 表。
PINS = {
    "left":     {"wiringpi": 5,  "lgpio": 70, "opi": 11},  # PC6, 物理 11
    "right":    {"wiringpi": 7,  "lgpio": 69, "opi": 13},  # PC5, 物理 13
    "dc":       {"wiringpi": 8,  "lgpio": 72, "opi": 15},  # PC8, 物理 15
    "rst":      {"wiringpi": 9,  "lgpio": 79, "opi": 16},  # PC15, 物理 16
    "bl":       {"wiringpi": 10, "lgpio": 78, "opi": 18},  # PC14, 物理 18
    "led_data": {"wiringpi": 2,  "lgpio": 73, "opi": 7},   # PC9, 物理 7
    "led_clk":  {"wiringpi": 6,  "lgpio": 75, "opi": 12},  # PC11, 物理 12
}

FONT_CANDIDATES = [
    os.path.join("/usr", "share", "fonts", "truetype", "wqy", "wqy-zenhei.ttc"),
    os.path.join("/usr", "share", "fonts", "truetype", "wqy", "wqy-microhei.ttc"),
    os.path.join("/usr", "share", "fonts", "opentype", "noto", "NotoSansCJK-Regular.ttc"),
    os.path.join("/usr", "share", "fonts", "truetype", "noto", "NotoSansCJK-Regular.ttc"),
    os.path.join("/usr", "share", "fonts", "truetype", "arphic", "uming.ttc"),
]

VOICE_LINES = {
    "record": "记下了。",
    "clarify": "给我一个时间就好。",
    "ask_first": "有件事，想问你一句。",
    "ask_again": "要不要换个时间？",
    "ask_quiet": "不着急，想起来再说。",
    "settle_done": "这件清了。",
    "settle_drop": "那就放下吧。",
    "not_now": "好，这次不该问。",
    "empty": "账上还没有事。",
    "query": "账上有三条。",
    "error": "我没听清，再说一遍。",
    "wake": "我在。",
}


def log_setup() -> logging.Logger:
    os.makedirs(DATA_DIR, exist_ok=True)
    logger = logging.getLogger("ledger")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
        file_handler = RotatingFileHandler(LOG_PATH, maxBytes=200_000, backupCount=1, encoding="utf-8")
        stream_handler = logging.StreamHandler(sys.stderr)
        file_handler.setFormatter(fmt)
        stream_handler.setFormatter(fmt)
        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)
    return logger


LOG = log_setup()


# ---------------------------------------------------------------------------
# 时间与中文显示
# ---------------------------------------------------------------------------
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def logical_day(moment: datetime) -> str:
    if moment.hour < 4:
        moment = moment - timedelta(days=1)
    return moment.strftime("%Y-%m-%d")


def at_time(day: datetime, hour: int = 9, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def upcoming_weekday(now: datetime, weekday: int, hour: int = 9, minute: int = 0, week_offset: int = 0) -> datetime:
    if week_offset:
        days = (7 - now.weekday()) + weekday
        return at_time(now + timedelta(days=days), hour, minute)
    delta = (weekday - now.weekday()) % 7
    candidate = at_time(now + timedelta(days=delta), hour, minute)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def this_week_anchor(now: datetime, weekday: int, hour: int = 20) -> datetime:
    candidate = at_time(now + timedelta(days=(weekday - now.weekday()) % 7), hour, 0)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def tonight(now: datetime) -> datetime:
    candidate = at_time(now, 20, 0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def next_weekend(now: datetime) -> datetime:
    return upcoming_weekday(now, 5, 10, 0)


def format_due(due: datetime | None, now: datetime) -> str:
    if due is None:
        return "未定期"
    days = (due.date() - now.date()).days
    clock = due.strftime("%H:%M")
    if days == 0:
        return "今天 " + clock
    if days == 1:
        return "明天 " + clock
    if days == -1:
        return "昨天 " + clock
    if 1 < days < 7:
        return WEEKDAYS[due.weekday()] + " " + clock
    return f"{due.month}/{due.day} {clock}"


def format_age(said_at: datetime, now: datetime) -> str:
    days = max(0, (now.date() - said_at.date()).days)
    return "今天记的" if days == 0 else f"挂了 {days} 天"


def format_top_date(now: datetime) -> str:
    return f"{now.month}月{now.day:02d}日 {WEEKDAYS[now.weekday()]}"


def ellipsis(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    chars = list(text)
    if len(chars) <= limit:
        return text
    return "".join(chars[: limit - 1]) + "…"


def is_latin(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text)) and not re.search(r"[\u3400-\u9fff]", text)


def wrap_text(text: str, width: int = 12, max_lines: int = 2) -> list[str]:
    text = " ".join(str(text).split())
    if not text:
        return [""]
    if is_latin(text):
        width *= 2
        words = text.split(" ")
        lines: list[str] = []
        line = ""
        for word in words:
            if not line:
                line = word
            elif len(line) + 1 + len(word) <= width:
                line += " " + word
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = ellipsis(lines[-1], width)
        return lines
    lines = [text[i:i + width] for i in range(0, len(text), width)]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: width - 1] + "…"
    return lines


def blend(color: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    factor = max(0.0, min(1.0, factor))
    return tuple(int(BG[i] + (color[i] - BG[i]) * factor) for i in range(3))


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------
@dataclass
class Commitment:
    id: int
    raw: str
    due: datetime | None
    weight: int
    said_at: datetime
    n_ask: int = 0
    n_ignore: int = 0
    last_touch: datetime | None = None
    state: str = "open"

    @property
    def silent(self) -> bool:
        return self.n_ignore >= 3


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Store:
    def __init__(self, path: str = DB_PATH):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=5)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=3000")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS commitments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                raw TEXT NOT NULL,
                due TEXT,
                weight INTEGER NOT NULL DEFAULT 2,
                said_at TEXT NOT NULL,
                n_ask INTEGER NOT NULL DEFAULT 0,
                n_ignore INTEGER NOT NULL DEFAULT 0,
                last_touch TEXT,
                state TEXT NOT NULL DEFAULT 'open'
            );
            CREATE INDEX IF NOT EXISTS idx_open ON commitments(state, due);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def _row(self, row: sqlite3.Row) -> Commitment:
        return Commitment(
            id=int(row["id"]), raw=row["raw"], due=_dt(row["due"]),
            weight=int(row["weight"]), said_at=_dt(row["said_at"]) or datetime.now(),
            n_ask=int(row["n_ask"]), n_ignore=int(row["n_ignore"]),
            last_touch=_dt(row["last_touch"]), state=row["state"],
        )

    def add(self, raw: str, due: datetime | None, weight: int, said_at: datetime | None = None) -> Commitment:
        moment = said_at or datetime.now()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO commitments(raw,due,weight,said_at) VALUES(?,?,?,?)",
                (raw.strip(), _iso(due), weight, _iso(moment)),
            )
        return self.get(int(cur.lastrowid))

    def get(self, item_id: int) -> Commitment | None:
        row = self.conn.execute("SELECT * FROM commitments WHERE id=?", (item_id,)).fetchone()
        return self._row(row) if row else None

    def list_open(self) -> list[Commitment]:
        rows = self.conn.execute(
            "SELECT * FROM commitments WHERE state='open' ORDER BY said_at"
        ).fetchall()
        return [self._row(row) for row in rows]

    def count_open(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM commitments WHERE state='open'").fetchone()[0])

    def settle(self, item_id: int, dropped: bool = False) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE commitments SET state=?, last_touch=? WHERE id=?",
                ("dropped" if dropped else "done", _iso(datetime.now()), item_id),
            )

    def set_due(self, item_id: int, due: datetime | None) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE commitments SET due=?, last_touch=? WHERE id=?",
                (_iso(due), _iso(datetime.now()), item_id),
            )

    def mark_asked(self, item_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE commitments SET n_ask=n_ask+1 WHERE id=?", (item_id,))

    def mark_ignored(self, item_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE commitments SET n_ignore=n_ignore+1,last_touch=? WHERE id=?",
                (_iso(datetime.now()), item_id),
            )

    def reset_ignore(self, item_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE commitments SET n_ignore=0,last_touch=? WHERE id=?",
                (_iso(datetime.now()), item_id),
            )

    def meta_get(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def meta_set(self, key: str, value) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def daily(self, now: datetime | None = None) -> dict:
        now = now or datetime.now()
        day = logical_day(now)
        state = self.meta_get("daily")
        if not isinstance(state, dict) or state.get("day") != day:
            previous = int(state.get("ignored", 0)) if isinstance(state, dict) else 0
            state = {
                "day": day, "asks": 0, "item_ids": [], "ignored": 0,
                "settled": 0, "tone": "gentle" if previous else "normal",
                "last_interaction": None,
            }
            self.meta_set("daily", state)
        state.setdefault("asks", 0)
        state.setdefault("item_ids", [])
        state.setdefault("ignored", 0)
        state.setdefault("settled", 0)
        state.setdefault("tone", "normal")
        return state

    def save_daily(self, state: dict) -> None:
        self.meta_set("daily", state)

    def seed_demo(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        if self.count_open() > 0 or self.conn.execute("SELECT COUNT(*) FROM commitments").fetchone()[0]:
            return
        math_due = upcoming_weekday(now, 2, 15, 0)
        lab_due = upcoming_weekday(now, 4, 15, 0)
        self.add("这周把高数第四章看完", math_due, 3, now - timedelta(days=6))
        self.add("帮同学改简历", None, 2, now - timedelta(days=5))
        self.add("周五下午三点交实验报告", lab_due, 3, now - timedelta(days=1))

    def reset_demo(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        with self.conn:
            self.conn.execute("DELETE FROM commitments")
            self.conn.execute("DELETE FROM sqlite_sequence WHERE name='commitments'")
        self.meta_set("daily", {
            "day": logical_day(now), "asks": 0, "item_ids": [], "ignored": 0,
            "settled": 0, "tone": "normal", "last_interaction": None,
        })
        self.seed_demo(now)


# ---------------------------------------------------------------------------
# 规则解析与优先级
# ---------------------------------------------------------------------------
CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
          "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}
PERIOD_HOUR = {"凌晨": 1, "清晨": 7, "早上": 8, "上午": 9, "中午": 12,
               "下午": 15, "傍晚": 18, "晚上": 20, "夜里": 21, "今晚": 20, "明晚": 20}
WEEK_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
CLOCK_RE = re.compile(r"(凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|夜里|今晚|明晚)?\s*"
                      r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*"
                      r"(?:点|時|时|[:：])\s*"
                      r"([0-9]{1,2}|[零〇一二两三四五六七八九十]{1,3}|半|一刻|三刻)?")
WEEKDAY_RE = re.compile(r"(下)?(?:个)?(?:周|星期|礼拜)([一二三四五六日天])")
VAGUE_WEEK_RE = re.compile(r"(这|本|下)(?:个)?(?:周|星期|礼拜)")


@dataclass
class Anchor:
    label: str
    due: datetime


@dataclass
class ParseResult:
    raw: str
    intent: str
    due: datetime | None
    weight: int
    needs_clarification: bool
    question: str | None = None
    anchors: list[Anchor] = field(default_factory=list)
    kind: str = "explicit"


def _number(value: str | None) -> int | None:
    if not value:
        return None
    if value == "半":
        return 30
    if value == "一刻":
        return 15
    if value == "三刻":
        return 45
    if value.isdigit():
        return int(value)
    return CN_NUM.get(value)


def _resolve_hour(hour: int, period: str | None) -> int:
    if period in ("下午", "傍晚", "晚上", "夜里", "今晚", "明晚") and hour < 12:
        return hour + 12
    if period == "中午" and hour < 11:
        return hour + 12
    if period in ("凌晨", "清晨", "早上", "上午"):
        return hour
    if 1 <= hour <= 6:
        return hour + 12
    return hour


def _weight(text: str) -> int:
    if re.search(r"重要|必须|一定|千万|截止|ddl|deadline|答辩|面试|考试|报名", text, re.I):
        return 3
    if re.search(r"报告|作业|实验|组会|交|发|做完|看完|准备", text):
        return 3
    if "帮" in text:
        return 2
    if re.search(r"顺手|有空|不着急|随便|改天|看看|考虑", text):
        return 1
    return 2


def parse_utterance(text: str, now: datetime | None = None) -> ParseResult:
    now = now or datetime.now()
    raw = " ".join(text.strip().split())
    if not raw:
        return ParseResult("", "record", None, 2, False)
    intent = "record"
    if re.search(r"有什么|还剩|几条|查账|看看账|账上|今天要", raw):
        intent = "query"
    if re.search(r"做完了|结了|清了|搞定|完成了", raw):
        intent = "settle"
    weight = _weight(raw)
    match = CLOCK_RE.search(raw)
    hour = minute = None
    period = None
    if match:
        period = match.group(1)
        hour = _number(match.group(2))
        minute = _number(match.group(3)) or 0
    text_period = next((p for p in PERIOD_HOUR if p in raw), None)

    wm = WEEKDAY_RE.search(raw)
    if wm:
        is_next = bool(wm.group(1))
        if hour is None:
            resolved_hour = PERIOD_HOUR.get(period or "", 9)
        else:
            resolved_hour = _resolve_hour(hour, period or text_period)
        due = upcoming_weekday(now, WEEK_MAP[wm.group(2)], resolved_hour, minute or 0, 1 if is_next else 0)
        return ParseResult(raw, intent, due, weight, False)

    day = None
    day_period = None
    if "大后天" in raw:
        day = now + timedelta(days=3)
    elif "后天" in raw:
        day = now + timedelta(days=2)
    elif "明晚" in raw:
        day, day_period = now + timedelta(days=1), "晚上"
    elif "明早" in raw:
        day, day_period = now + timedelta(days=1), "早上"
    elif "明天" in raw or "明日" in raw:
        day = now + timedelta(days=1)
    elif "今晚" in raw:
        day, day_period = now, "晚上"
    elif "今早" in raw:
        day, day_period = now, "早上"
    elif "今天" in raw or "今日" in raw:
        day = now
    if day is not None:
        effective = period or day_period or text_period
        resolved_hour = PERIOD_HOUR.get(effective or "", 9) if hour is None else _resolve_hour(hour, effective)
        return ParseResult(raw, intent, at_time(day, resolved_hour, minute or 0), weight, False)

    if period is not None and hour is not None:
        due = at_time(now, _resolve_hour(hour, period), minute or 0)
        if due <= now:
            due += timedelta(days=1)
        return ParseResult(raw, intent, due, weight, False)

    if "周末" in raw:
        return ParseResult(raw, intent, None, weight, True, "周六，还是周日？", [
            Anchor("周六", upcoming_weekday(now, 5, 10, 0)),
            Anchor("周日", upcoming_weekday(now, 6, 10, 0)),
        ], "vague")
    vague = VAGUE_WEEK_RE.search(raw)
    if vague:
        if vague.group(1) == "下":
            question = "下周三，还是下周日？"
            anchors = [Anchor("下周三", upcoming_weekday(now, 2, 20, 0, 1)),
                       Anchor("下周日", upcoming_weekday(now, 6, 20, 0, 1))]
        else:
            question = "周三，还是周日？"
            anchors = [Anchor("周三", this_week_anchor(now, 2, 20)),
                       Anchor("周日", this_week_anchor(now, 6, 20))]
        return ParseResult(raw, intent, None, weight, True, question, anchors, "vague")

    return ParseResult(raw, intent, None, weight, True, "今晚，还是周末？", [
        Anchor("今晚", tonight(now)),
        Anchor("周末", next_weekend(now)),
    ], "none")


def score(item: Commitment, now: datetime) -> float:
    age = max(0, (now.date() - item.said_at.date()).days)
    value = item.weight * 100 + min(age, 30) * 4
    if item.due:
        hours = (item.due - now).total_seconds() / 3600
        if hours < 0:
            value += 130 + min(240, -hours) * 0.6
        elif hours <= 24:
            value += 95
        elif hours <= 72:
            value += 45
    return value - item.n_ignore * 32


def select_focus(items: list[Commitment], now: datetime) -> Commitment | None:
    if not items:
        return None
    return max(items, key=lambda item: score(item, now))


def followup_question(item: Commitment, now: datetime) -> str:
    if item.n_ignore >= 2:
        return "要不要换个时间？"
    if item.due and item.due <= now:
        return "还算数吗？"
    if item.due and (item.due - now).total_seconds() <= 12 * 3600:
        return "今天还做吗？"
    return "还算数吗？"


def quote_said(item: Commitment) -> str:
    return f"你{WEEKDAYS[item.said_at.weekday()]}说的『{item.raw}』"


# ---------------------------------------------------------------------------
# GPIO 后端：wiringOP-Python / lgpio / OPi.GPIO / 空
# ---------------------------------------------------------------------------
class GpioBase:
    name = "none"

    def setup_input(self, name: str) -> None:
        pass

    def setup_output(self, name: str, value: int = 0) -> None:
        pass

    def read(self, name: str) -> int:
        return 1

    def write(self, name: str, value: int) -> None:
        pass

    def close(self) -> None:
        pass

    def pin(self, name: str):
        return PINS[name][self.name]


class NullGpio(GpioBase):
    name = "none"


class WiringPiGpio(GpioBase):
    name = "wiringpi"

    def __init__(self):
        import wiringpi
        self.w = wiringpi
        self.w.wiringPiSetup()

    def setup_input(self, name):
        pin = self.pin(name)
        self.w.pinMode(pin, 0)
        try:
            self.w.pullUpDnControl(pin, 2)  # PUD_UP
        except Exception:
            pass

    def setup_output(self, name, value=0):
        pin = self.pin(name)
        self.w.pinMode(pin, 1)
        self.w.digitalWrite(pin, int(value))

    def read(self, name):
        return int(self.w.digitalRead(self.pin(name)))

    def write(self, name, value):
        self.w.digitalWrite(self.pin(name), int(value))

    def close(self):
        pass


class LgpioGpio(GpioBase):
    name = "lgpio"

    def __init__(self, chip: int = 0):
        import lgpio
        self.l = lgpio
        self.h = lgpio.gpiochip_open(chip)
        self.claimed = set()

    def setup_input(self, name):
        line = self.pin(name)
        try:
            self.l.gpio_claim_input(self.h, line, self.l.SET_PULL_UP)
        except Exception:
            self.l.gpio_claim_input(self.h, line)
        self.claimed.add(line)

    def setup_output(self, name, value=0):
        line = self.pin(name)
        self.l.gpio_claim_output(self.h, line, int(value))
        self.claimed.add(line)

    def read(self, name):
        return int(self.l.gpio_read(self.h, self.pin(name)))

    def write(self, name, value):
        self.l.gpio_write(self.h, self.pin(name), int(value))

    def close(self):
        for line in list(self.claimed):
            try:
                self.l.gpio_free(self.h, line)
            except Exception:
                pass
        try:
            self.l.gpiochip_close(self.h)
        except Exception:
            pass


class OpiGpio(GpioBase):
    name = "opi"

    def __init__(self):
        if not os.path.isdir("/sys/class/gpio"):
            raise RuntimeError("/sys/class/gpio is unavailable on this kernel")
        import OPi.GPIO as GPIO
        self.GPIO = GPIO
        GPIO.setwarnings(False)
        GPIO.setmode(ZERO3_BOARD)

    def setup_input(self, name):
        self.GPIO.setup(self.pin(name), self.GPIO.IN, pull_up_down=self.GPIO.PUD_UP)

    def setup_output(self, name, value=0):
        self.GPIO.setup(self.pin(name), self.GPIO.OUT, initial=int(value))

    def read(self, name):
        return int(self.GPIO.input(self.pin(name)))

    def write(self, name, value):
        self.GPIO.output(self.pin(name), int(value))

    def close(self):
        try:
            self.GPIO.cleanup()
        except Exception:
            pass


def open_gpio(preference: str = "auto", chip: int = 0) -> GpioBase:
    order = ["wiringpi", "lgpio", "opi"] if preference == "auto" else [preference]
    if preference == "none":
        return NullGpio()
    for name in order:
        try:
            if name == "wiringpi":
                backend = WiringPiGpio()
            elif name == "lgpio":
                backend = LgpioGpio(chip)
            elif name == "opi":
                backend = OpiGpio()
            else:
                continue
            LOG.info("GPIO backend: %s", name)
            return backend
        except Exception as exc:
            LOG.warning("GPIO backend %s unavailable: %s", name, exc)
    LOG.warning("No GPIO backend; running without buttons/display control")
    return NullGpio()


class Button:
    def __init__(self, gpio: GpioBase, name: str, active_low: bool = True):
        self.gpio = gpio
        self.name = name
        self.active_low = active_low
        self.stable = 1 if active_low else 0
        self.raw = self.stable
        self.changed = time.monotonic()
        try:
            if gpio.name != "none":
                gpio.setup_input(name)
                self.raw = self.stable = gpio.read(name)
        except Exception as exc:
            LOG.warning("button %s setup failed: %s", name, exc)
            self.gpio = NullGpio()

    def _pressed(self, value: int) -> bool:
        return value == 0 if self.active_low else value == 1

    def poll(self, now: float) -> str | None:
        if self.gpio.name == "none":
            return None
        try:
            value = self.gpio.read(self.name)
        except Exception as exc:
            LOG.warning("button %s read failed: %s", self.name, exc)
            return None
        if value != self.raw:
            self.raw = value
            self.changed = now
        if now - self.changed >= BUTTON_DEBOUNCE and value != self.stable:
            self.stable = value
            return "press" if self._pressed(value) else "release"
        return None


# ---------------------------------------------------------------------------
# APA102
# ---------------------------------------------------------------------------
class Apa102:
    def __init__(self, gpio: GpioBase, enabled: bool = True):
        self.gpio = gpio
        self.ok = False
        if not enabled or gpio.name == "none":
            return
        # OPi.GPIO 每次 output 都走 sysfs，8 灯软件 SPI 会太慢；默认关灯。
        if gpio.name == "opi":
            LOG.warning("APA102 software SPI disabled on OPi.GPIO (sysfs too slow). Use wiringpi/lgpio or hardware SPI.")
            return
        try:
            gpio.setup_output("led_data", 0)
            gpio.setup_output("led_clk", 0)
            self.ok = True
        except Exception as exc:
            LOG.warning("APA102 setup failed: %s", exc)

    def _byte(self, value: int) -> None:
        for bit in range(7, -1, -1):
            self.gpio.write("led_data", (value >> bit) & 1)
            self.gpio.write("led_clk", 1)
            self.gpio.write("led_clk", 0)

    def show(self, levels: list[float], color: tuple[int, int, int]) -> None:
        if not self.ok:
            return
        try:
            for _ in range(4):
                self._byte(0)
            for index in range(LED_COUNT):
                level = max(0.0, min(1.0, levels[index] if index < len(levels) else 0.0))
                r = int(color[0] * level)
                g = int(color[1] * level)
                b = int(color[2] * level)
                self._byte(0xE0 | 31)
                self._byte(b)
                self._byte(g)
                self._byte(r)
            for _ in range(4):
                self._byte(0)
        except Exception as exc:
            LOG.warning("APA102 write failed; disabling: %s", exc)
            self.ok = False

    @staticmethod
    def levels_for(state: str, elapsed: float, energy: float, silent: bool = False, sleep: bool = False):
        energy = max(0.0, min(1.0, energy))
        levels = [0.0] * LED_COUNT
        color = GREEN
        if state == "S0":
            level = 0.20 * (0.45 + 0.55 * energy)
            if silent:
                level *= 0.35
            levels = [level] * LED_COUNT
        elif state == "S1":
            cycle = 1.2
            head = (elapsed % cycle) / cycle * LED_COUNT
            breath = 0.62 + 0.38 * math.sin((elapsed / cycle) * 6.283185307179586 - 1.5707963267948966)
            for index in range(LED_COUNT):
                distance = (index - head) % LED_COUNT
                pulse = max(0.0, 1.0 - distance / 2.8)
                levels[index] = min(1.0, (0.10 + 0.88 * (pulse ** 1.7)) * breath)
        elif state == "S2":
            levels = [0.0] * LED_COUNT
        elif state == "S3":
            color = AMBER
            levels = [0.55 * (0.55 + 0.45 * energy)] * LED_COUNT
        elif state == "S4":
            level = 1.0 if elapsed < 0.22 else 0.35 if elapsed < 0.42 else 0.0
            levels = [level] * LED_COUNT
        elif state == "S5":
            color = AMBER
            levels = [0.0 if sleep else 0.06 * (0.5 + 0.5 * energy)] * LED_COUNT
        return levels, color


# ---------------------------------------------------------------------------
# ST7789：18-bit RGB666，免去 numpy / 逐像素 RGB565 转换
# ---------------------------------------------------------------------------
class St7789:
    def __init__(self, gpio: GpioBase, spi_path: str = "/dev/spidev1.0", speed: int = 24_000_000,
                 madctl: int = 0x60, invert: bool = True):
        import spidev
        match = re.search(r"spidev(\d+)\.(\d+)$", spi_path)
        if not match:
            raise ValueError("SPI path must look like /dev/spidev1.0")
        bus, device = int(match.group(1)), int(match.group(2))
        self.gpio = gpio
        self.madctl = madctl
        self.invert = invert
        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = speed
        self.spi.mode = 0
        gpio.setup_output("dc", 1)
        gpio.setup_output("rst", 1)
        try:
            gpio.setup_output("bl", 1)
        except Exception:
            pass
        self._reset()
        self._init()

    def _reset(self) -> None:
        self.gpio.write("rst", 0)
        time.sleep(0.05)
        self.gpio.write("rst", 1)
        time.sleep(0.12)

    def _cmd(self, command: int, data: bytes = b"") -> None:
        self.gpio.write("dc", 0)
        self.spi.writebytes([command])
        if data:
            self.gpio.write("dc", 1)
            self.spi.writebytes(list(data))

    def _init(self) -> None:
        self._cmd(0x01)
        time.sleep(0.12)
        self._cmd(0x11)
        time.sleep(0.12)
        self._cmd(0x3A, b"\x66")          # 18-bit RGB666
        self._cmd(0x36, bytes([self.madctl]))  # 320x240 横屏默认 0x60；颜色/方向不对再调
        self._cmd(0xB2, b"\x0C\x0C\x00\x33\x33")
        self._cmd(0xB7, b"\x35")
        self._cmd(0xBB, b"\x19")
        self._cmd(0xC0, b"\x2C")
        self._cmd(0xC2, b"\x01")
        self._cmd(0xC3, b"\x12")
        self._cmd(0xC4, b"\x20")
        self._cmd(0xC6, b"\x0F")
        self._cmd(0xD0, b"\xA4\xA1")
        self._cmd(0xE0, b"\xD0\x04\x0D\x11\x13\x2B\x3F\x54\x4C\x18\x0D\x0B\x1F\x23")
        self._cmd(0xE1, b"\xD0\x04\x0C\x11\x13\x2C\x3F\x44\x51\x2F\x1F\x1F\x20\x23")
        if self.invert:
            self._cmd(0x21)                   # IPS 常见反显
        self._cmd(0x13)
        self._cmd(0x29)
        time.sleep(0.05)

    def _window(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self._cmd(0x2A, struct.pack(">HH", x0, x1))
        self._cmd(0x2B, struct.pack(">HH", y0, y1))
        self._cmd(0x2C)

    def show(self, image) -> None:
        self._window(0, 0, SCREEN_W - 1, SCREEN_H - 1)
        self.gpio.write("dc", 1)
        payload = image.tobytes()  # RGB888, 18-bit panel data
        try:
            self.spi.writebytes2(payload)
        except AttributeError:
            self.spi.writebytes(list(payload))

    def close(self) -> None:
        try:
            self.gpio.write("bl", 0)
        except Exception:
            pass
        try:
            self.spi.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 320x240 画面
# ---------------------------------------------------------------------------
@dataclass
class ScreenAsk:
    quote: str
    question: str
    options: list[tuple[str, str]]
    elapsed: float
    options_visible: bool


@dataclass
class ScreenSettle:
    item: Commitment
    action: str
    elapsed: float


@dataclass
class Snapshot:
    state: str
    now: datetime
    focus: Commitment | None
    asks: int
    energy: int
    elapsed: float
    listen_elapsed: float
    parsed: ParseResult | None
    parse_ready: bool
    ask: ScreenAsk | None
    settle: ScreenSettle | None
    rest: str
    demo: bool


class Screen:
    def __init__(self, font_path: str | None = None):
        if not PIL_OK:
            raise RuntimeError("Pillow is not installed")
        self.font_path = font_path or next((p for p in FONT_CANDIDATES if os.path.exists(p)), None)
        if self.font_path:
            self.f24 = ImageFont.truetype(self.font_path, 24)
            self.f14 = ImageFont.truetype(self.font_path, 14)
            self.f12 = ImageFont.truetype(self.font_path, 12)
        else:
            LOG.warning("No CJK font found; install fonts-wqy-zenhei. Using PIL default font.")
            self.f24 = self.f14 = self.f12 = ImageFont.load_default()

    def _text(self, draw: ImageDraw.ImageDraw, xy, text, font, fill, align="left") -> None:
        width = draw.textlength(text, font=font)
        x, y = xy
        if align == "right":
            x -= width
        elif align == "center":
            x -= width / 2
        draw.text((x, y), text, font=font, fill=fill)

    def _top(self, draw, snap: Snapshot, fg, muted, green, amber, red) -> None:
        self._text(draw, (16, 4), format_top_date(snap.now), self.f12, muted)
        remaining = max(0, DAILY_QUOTA - snap.asks)
        for index in range(3):
            cx = 148 + index * 11
            box = (cx - 2.6, 9.4, cx + 2.6, 14.6)
            if index < remaining:
                draw.ellipse(box, fill=green)
            else:
                draw.ellipse(box, outline=muted)
        active = int(round(snap.energy / 100 * 8))
        color = green if snap.energy > 55 else amber if snap.energy > 25 else red
        for index in range(8):
            x = 245 + index * 7.5
            box = (x, 8, x + 6, 16)
            if index < active:
                draw.rectangle(box, fill=color)
            else:
                draw.rectangle(box, outline=muted)
        draw.line((1, 24, 319, 24), fill=blend(muted, 0.35), width=1)

    def _bottom(self, draw, left: str, right: str, left_fill, right_fill) -> None:
        draw.line((1, 200, 319, 200), fill=blend(MUTED, 0.3), width=1)
        if left:
            self._text(draw, (16, 212), left, self.f12, left_fill)
        if right:
            self._text(draw, (304, 212), right, self.f12, right_fill, "right")

    def render(self, snap: Snapshot):
        image = Image.new("RGB", (SCREEN_W, SCREEN_H), BG)
        draw = ImageDraw.Draw(image)
        factor = 1.0
        if snap.state == "S5":
            factor = 0.30
        elif snap.focus and snap.focus.silent:
            factor = 0.65
        fg = blend(TEXT, factor)
        muted = blend(MUTED, factor)
        green = blend(GREEN, factor)
        amber = blend(AMBER, factor)
        red = blend(RED, factor)

        if snap.state == "S5" and snap.rest == "sleep":
            self._text(draw, (160, 116), "按任意键", self.f12, blend(MUTED, 0.5), "center")
            return image
        if snap.state == "S1":
            self._text(draw, (160, 90), "在听…", self.f24, fg, "center")
            progress = max(0.0, min(1.0, 1.0 - snap.listen_elapsed / LISTEN_LIMIT))
            draw.rectangle((40, 164, 280, 168), outline=muted)
            draw.rectangle((40, 164, 40 + int(240 * progress), 168), fill=green)
            return image

        self._top(draw, snap, fg, muted, green, amber, red)
        if snap.state == "S0":
            self._idle(draw, snap, fg, muted, green)
        elif snap.state == "S2":
            self._entry(draw, snap, fg, muted)
        elif snap.state == "S3":
            self._ask(draw, snap, fg, muted)
        elif snap.state == "S4":
            self._settle(draw, snap, fg, muted, green)
        elif snap.state == "S5":
            self._tired(draw, snap, fg, muted)
        return image

    def _idle(self, draw, snap: Snapshot, fg, muted, green) -> None:
        item = snap.focus
        if item is None:
            self._text(draw, (160, 82), "今天没有挂账", self.f24, fg, "center")
            self._text(draw, (160, 122), "说一句，就记下", self.f14, muted, "center")
            self._bottom(draw, "按住左键 说一句", "", muted, muted)
            return
        lines = wrap_text(item.raw, 12, 2)
        block_h = len(lines) * 34 + 24
        top = 24 + (176 - block_h) // 2
        for index, line in enumerate(lines):
            self._text(draw, (16, top + index * 34), line, self.f24, fg)
        meta_y = top + len(lines) * 34 + 10
        self._text(draw, (16, meta_y), format_due(item.due, snap.now), self.f14, muted)
        self._text(draw, (304, meta_y), format_age(item.said_at, snap.now), self.f14, muted, "right")
        self._bottom(draw, "按住左键 说一句", "右键 结清", muted, muted)

    def _entry(self, draw, snap: Snapshot, fg, muted) -> None:
        ready = snap.parse_ready and snap.parsed is not None
        parsed = snap.parsed
        raw = ellipsis(parsed.raw, 12) if ready else "…"
        due = format_due(parsed.due, snap.now) if ready else "…"
        weight = ("重要" if parsed.weight == 3 else "不急" if parsed.weight == 1 else "一般") if ready else "…"
        self._text(draw, (16, 45), "事项", self.f12, muted)
        self._text(draw, (16, 63), raw, self.f24, fg)
        self._text(draw, (16, 118), "时间", self.f12, muted)
        self._text(draw, (72, 118), due, self.f14, fg if ready else muted)
        self._text(draw, (16, 151), "重要度", self.f12, muted)
        self._text(draw, (72, 151), weight, self.f14, fg if ready else muted)
        self._bottom(draw, "左键 再说一遍" if ready else "正在记下…", "自动入账" if ready else "…", muted, muted)

    def _ask(self, draw, snap: Snapshot, fg, muted) -> None:
        ask = snap.ask
        if not ask:
            return
        self._text(draw, (16, 38), ellipsis(ask.quote, 20), self.f14, muted)
        lines = wrap_text(ask.question, 12, 2)
        top = 78 if len(lines) == 1 else 68
        for index, line in enumerate(lines):
            self._text(draw, (16, top + index * 34), line, self.f24, fg)
        if ask.options_visible and len(ask.options) >= 2:
            draw.line((1, 200, 319, 200), fill=blend(MUTED, 0.3), width=1)
            self._text(draw, (80, 212), "左键  " + ask.options[0][0], self.f12, fg, "center")
            self._text(draw, (240, 212), "右键  " + ask.options[1][0], self.f12, muted, "center")
            draw.line((160, 206, 160, 234), fill=blend(MUTED, 0.3), width=1)

    def _settle(self, draw, snap: Snapshot, fg, muted, green) -> None:
        if not snap.settle:
            return
        item = snap.settle.item
        elapsed = snap.settle.elapsed
        line = ellipsis(item.raw, 12)
        top = 83
        self._text(draw, (16, top), line, self.f24, fg)
        progress = max(0.0, min(1.0, elapsed / 0.30))
        draw.line((16, top + 17, 16 + int(288 * progress), top + 17), fill=fg, width=2)
        meta_y = top + 44
        self._text(draw, (16, meta_y), format_due(item.due, snap.now), self.f14, muted)
        self._text(draw, (304, meta_y), format_age(item.said_at, snap.now), self.f14, muted, "right")
        if snap.settle.action == "dropped":
            self._bottom(draw, "那就放下吧", "", muted, muted)
        else:
            self._bottom(draw, "这件清了", "", green, muted)

    def _tired(self, draw, snap: Snapshot, fg, muted) -> None:
        item = snap.focus
        if item is None:
            self._text(draw, (160, 82), "今天没有挂账", self.f24, fg, "center")
            self._bottom(draw, "按住左键 说一句", "", muted, muted)
            return
        self._text(draw, (16, 82), ellipsis(item.raw, 8), self.f24, fg)
        self._text(draw, (16, 137), format_due(item.due, snap.now), self.f14, muted)
        self._bottom(draw, "按住左键 说一句", "", muted, muted)


# ---------------------------------------------------------------------------
# 录音 / 可选云端 ASR / 预录播报
# ---------------------------------------------------------------------------
class Recorder:
    def __init__(self, path: str = TMP_WAV):
        self.path = path
        self.arecord = shutil.which("arecord")
        self.proc: subprocess.Popen | None = None

    def start(self) -> bool:
        if not self.arecord:
            LOG.warning("arecord not found; install alsa-utils. Using demo phrase.")
            return False
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self.proc = subprocess.Popen(
                [self.arecord, "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", self.path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            LOG.warning("arecord failed: %s", exc)
            self.proc = None
            return False

    def stop(self) -> str | None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return None
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        if os.path.exists(self.path) and os.path.getsize(self.path) > 100:
            return self.path
        return None


class CloudAsr:
    """OpenAI-compatible /audio/transcriptions. 不装任何第三方库。"""
    def __init__(self):
        self.url = os.environ.get("ASR_URL", "").strip()
        self.key = os.environ.get("ASR_API_KEY", "").strip()
        self.model = os.environ.get("ASR_MODEL", "whisper-1")

    @property
    def available(self) -> bool:
        return bool(self.url)

    def transcribe(self, path: str) -> str | None:
        if not self.url or not os.path.exists(path):
            return None
        boundary = "----ledger" + str(int(time.time() * 1000))
        with open(path, "rb") as handle:
            audio = handle.read()
        body = bytearray()
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="model"\r\n\r\n')
        body.extend(self.model.encode() + b"\r\n")
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n')
        body.extend(b"Content-Type: audio/wav\r\n\r\n")
        body.extend(audio)
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        request = urllib.request.Request(self.url, data=bytes(body), method="POST")
        request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        if self.key:
            request.add_header("Authorization", "Bearer " + self.key)
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                data = json.loads(response.read().decode("utf-8", "replace"))
            text = data.get("text") or data.get("result")
            return str(text).strip() if text else None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            LOG.warning("ASR failed: %s", exc)
            return None


class Voice:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.aplay = shutil.which("aplay")
        self.proc: subprocess.Popen | None = None
        if enabled and not self.aplay:
            LOG.warning("aplay not found; install alsa-utils. Sound disabled.")

    def say(self, key: str) -> None:
        if not self.enabled or not self.aplay:
            return
        path = os.path.join(VOICE_DIR, key + ".wav")
        if not os.path.exists(path):
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        try:
            self.proc = subprocess.Popen(
                [self.aplay, "-q", path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            LOG.warning("aplay failed: %s", exc)

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------
@dataclass
class Ask:
    item_id: int
    quote: str
    question: str
    options: list[tuple[str, str, datetime | None]]
    kind: str
    started: float
    options_visible: bool = False
    ignore_counted: bool = False
    auto_default: bool = False


@dataclass
class Settle:
    item: Commitment
    action: str
    started: float


class LedgerApp:
    def __init__(self, store: Store, gpio: GpioBase, screen: Screen | None, display: St7789 | None,
                 led: Apa102, voice: Voice, recorder: Recorder, asr: CloudAsr):
        self.store = store
        self.gpio = gpio
        self.screen = screen
        self.display = display
        self.led = led
        self.voice = voice
        self.recorder = recorder
        self.asr = asr
        self.left = Button(gpio, "left")
        self.right = Button(gpio, "right")
        self.state = "S0"
        self.state_started = time.monotonic()
        self.rest = "tired"
        self.focus: Commitment | None = None
        self.ask: Ask | None = None
        self.settle: Settle | None = None
        self.parsed: ParseResult | None = None
        self.parse_ready = True
        self.parse_at = 0.0
        self.commit_at: float | None = None
        self.pending = ""
        self.listen_started: float | None = None
        self.listen_finished_at: float | None = None
        self.last_interaction = time.monotonic()
        self.next_scan = self.last_interaction + SCAN_INTERVAL
        self.right_down_at: float | None = None
        self.right_long_done = False
        self.demo_index = 0
        self.dirty = True
        self.last_render = 0.0
        self.last_led = 0.0
        self._console_sig = None
        self._console_at = 0.0
        self.running = True
        self.demo = True
        self.refresh_focus()

    # ---------------------------------------------------------------- helpers
    def now(self) -> datetime:
        return datetime.now()

    def quota(self) -> int:
        return max(0, DAILY_QUOTA - int(self.store.daily().get("asks", 0)))

    def energy(self) -> int:
        daily = self.store.daily()
        return max(8, min(100, 100 - int(daily.get("asks", 0)) * 18 - int(daily.get("ignored", 0)) * 9))

    def note(self) -> None:
        self.last_interaction = time.monotonic()
        daily = self.store.daily()
        daily["last_interaction"] = self.now().isoformat(timespec="seconds")
        self.store.save_daily(daily)
        self.dirty = True

    def refresh_focus(self) -> None:
        self.focus = select_focus(self.store.list_open(), self.now())
        self.dirty = True

    def set_state(self, state: str, rest: str | None = None) -> None:
        self.state = state
        self.state_started = time.monotonic()
        if rest:
            self.rest = rest
        self.dirty = True

    def after_action(self) -> None:
        self.note()
        self.next_scan = max(self.next_scan, time.monotonic() + SCAN_INTERVAL)
        self.refresh_focus()
        if self.state == "S0" and (self.quota() <= 0 or self.energy() <= 22):
            self.set_state("S5", "tired")
        self.store.seed_demo()
        self.store.seed_demo()

    def demo_phrase(self) -> str:
        phrases = ["明天下午三点交实验报告", "这周把高数第四章看完",
                   "我答应帮同学改简历", "今晚把海报初稿发群里"]
        phrase = phrases[self.demo_index % len(phrases)]
        self.demo_index += 1
        return phrase

    # ---------------------------------------------------------------- buttons
    def on_left_down(self) -> None:
        if self._wake():
            return
        if self.state == "S3":
            self.answer(0)
            return
        if self.state in ("S1", "S4"):
            return
        if self.state == "S2":
            self.discard()
        self.recorder.start()
        self.listen_started = time.monotonic()
        self.listen_finished_at = None
        self.set_state("S1")
        self.note()
        LOG.info("listening")

    def on_left_up(self) -> None:
        if self.state != "S1":
            return
        self.finish_listen()

    def on_right_down(self) -> None:
        if self._wake():
            return
        self.right_down_at = time.monotonic()
        self.right_long_done = False
        self.note()

    def on_right_up(self) -> None:
        if self.right_down_at is None:
            return
        was_long = self.right_long_done
        self.right_down_at = None
        self.right_long_done = False
        if not was_long:
            self.right_short()

    def check_right_long(self) -> None:
        if self.right_down_at is None or self.right_long_done:
            return
        if time.monotonic() - self.right_down_at >= RIGHT_LONG:
            self.right_long_done = True
            self.right_long()

    def right_short(self) -> None:
        if self.state == "S3":
            self.answer(1)
        elif self.state in ("S0", "S5") and not (self.state == "S5" and self.rest == "sleep"):
            self.settle_current()

    def right_long(self) -> None:
        if self.state == "S3" and self.ask:
            drop_index = next((i for i, option in enumerate(self.ask.options) if option[1] == "drop"), None)
            if drop_index is not None:
                self.answer(drop_index)
                return
            self.ask = None
            self._gentle()
            self.set_state("S0")
            self.voice.say("not_now")
            self.note()
            self.next_scan = time.monotonic() + 60
            return
        if self.state in ("S0", "S5"):
            self._gentle()
            self.voice.say("not_now")
            self.note()
            self.next_scan = time.monotonic() + 60

    def _gentle(self) -> None:
        daily = self.store.daily()
        daily["tone"] = "gentle"
        self.store.save_daily(daily)

    # ---------------------------------------------------------------- listening
    def finish_listen(self, auto: bool = False) -> None:
        if self.state != "S1":
            return
        elapsed = time.monotonic() - (self.listen_started or time.monotonic())
        self.listen_started = None
        path = self.recorder.stop()
        if elapsed < 0.25:
            self.set_state("S0")
            return
        self.parsed = None
        self.parse_ready = False
        self.pending = ""
        self.set_state("S2")
        self.dirty = True
        self._draw_once()
        text = self.asr.transcribe(path) if path else None
        if not text:
            text = self.demo_phrase()
            LOG.info("ASR unavailable; demo phrase: %s", text)
        self.pending = text.strip()
        self.parse_at = time.monotonic() + PARSE_DELAY
        self.commit_at = None
        self.note()

    def discard(self) -> None:
        self.pending = ""
        self.parsed = None
        self.parse_ready = True
        self.commit_at = None

    # ---------------------------------------------------------------- state transitions
    def parse_pending(self) -> None:
        result = parse_utterance(self.pending, self.now())
        if result.intent == "query":
            count = self.store.count_open()
            self.set_state("S0")
            self.voice.say("query")
            LOG.info("query: %s items", count)
            self.after_action()
            return
        if result.intent == "settle":
            self.set_state("S0")
            self.settle_current()
            return
        self.parsed = result
        self.parse_ready = True
        self.commit_at = time.monotonic() + 2.0
        self.dirty = True

    def commit_pending(self) -> None:
        if not self.parsed:
            return
        result = self.parsed
        item = self.store.add(result.raw, result.due, result.weight)
        self.parsed = None
        self.parse_ready = True
        self.commit_at = None
        if result.needs_clarification:
            options = [(anchor.label, "anchor", anchor.due) for anchor in result.anchors]
            self.ask = Ask(item.id, f"你刚说的『{result.raw}』", result.question or "什么时候？",
                           options, "clarify", time.monotonic(),
                           auto_default=result.kind == "none")
            self.set_state("S3")
            self.voice.say("clarify")
            self.note()
            return
        self.set_state("S0")
        self.voice.say("record")
        self.after_action()

    def trigger_ask(self) -> None:
        if self.state in ("S1", "S2", "S3", "S4"):
            return
        if self._wake():
            return
        daily = self.store.daily()
        if self.quota() <= 0:
            return
        asked = set(daily.get("item_ids", []))
        pool = [item for item in self.store.list_open() if not item.silent]
        if len(asked) >= MAX_DISTINCT_ITEMS:
            pool = [item for item in pool if item.id in asked]
        else:
            pool = [item for item in pool if item.id not in asked]
        candidate = select_focus(pool, self.now())
        if candidate is None:
            return
        if candidate.n_ignore >= 2:
            options = [("换个时间", "later", None), ("先放下", "drop", None)]
        else:
            options = [("这就做", "accept", None), ("换个时间", "later", None)]
        self.ask = Ask(candidate.id, quote_said(candidate), followup_question(candidate, self.now()),
                       options, "followup", time.monotonic())
        daily["asks"] = int(daily.get("asks", 0)) + 1
        if candidate.id not in daily["item_ids"]:
            daily["item_ids"].append(candidate.id)
        self.store.save_daily(daily)
        self.store.mark_asked(candidate.id)
        self.focus = candidate
        self.set_state("S3")
        if candidate.n_ignore >= 2:
            self.voice.say("ask_again")
        elif daily.get("tone") == "gentle":
            self.voice.say("ask_quiet")
        else:
            self.voice.say("ask_first")
        self.note()
        self.next_scan = time.monotonic() + SCAN_INTERVAL

    def reveal_ask(self) -> None:
        if not self.ask:
            return
        self.ask.options_visible = True
        if self.ask.kind == "followup" and not self.ask.ignore_counted:
            item = self.store.get(self.ask.item_id)
            if item:
                self.store.mark_ignored(item.id)
                daily = self.store.daily()
                daily["ignored"] = int(daily.get("ignored", 0)) + 1
                self.store.save_daily(daily)
            self.ask.ignore_counted = True
        self.note()

    def default_ask(self) -> None:
        if not self.ask:
            return
        self.ask = None
        self.set_state("S0")
        self.voice.say("not_now")
        self.after_action()

    def answer(self, index: int) -> None:
        if not self.ask or not self.ask.options:
            return
        option = self.ask.options[min(index, len(self.ask.options) - 1)]
        item = self.store.get(self.ask.item_id)
        if not item:
            self.ask = None
            self.set_state("S0")
            return
        if option[1] == "drop":
            self.ask = None
            self.settle_item(item, True)
            return
        if option[1] == "anchor":
            self.store.set_due(item.id, option[2])
            self.store.reset_ignore(item.id)
            self.voice.say("record")
        elif option[1] == "later":
            if not self.ask.ignore_counted:
                self.store.mark_ignored(item.id)
                daily = self.store.daily()
                daily["ignored"] = int(daily.get("ignored", 0)) + 1
                self.store.save_daily(daily)
            base = item.due if item.due and item.due > self.now() else self.now()
            target = at_time(base + timedelta(days=2), 20, 0)
            if target <= self.now():
                target += timedelta(days=1)
            self.store.set_due(item.id, target)
            self.voice.say("ask_again")
        else:
            self.store.reset_ignore(item.id)
        self.ask = None
        self.set_state("S0")
        self.after_action()

    def settle_current(self) -> None:
        item = self.focus or select_focus(self.store.list_open(), self.now())
        if not item:
            self.voice.say("empty")
            return
        self.settle_item(item, False)

    def settle_item(self, item: Commitment, dropped: bool) -> None:
        self.store.settle(item.id, dropped)
        self.ask = None
        self.settle = Settle(item, "dropped" if dropped else "done", time.monotonic())
        self.set_state("S4")
        self.voice.say("settle_drop" if dropped else "settle_done")
        self.note()

    def finish_settle(self) -> None:
        self.settle = None
        self.set_state("S0")
        self.after_action()

    def enter_sleep(self) -> None:
        self.ask = None
        self.settle = None
        self.set_state("S5", "sleep")
        self.note()

    def _wake(self) -> bool:
        if self.state == "S5" and self.rest == "sleep":
            self.set_state("S5", "tired")
            self.voice.say("wake")
            self.note()
            return True
        return False

    # ---------------------------------------------------------------- loop
    def tick(self) -> None:
        now = time.monotonic()
        self.check_right_long()
        if self.state == "S1" and self.listen_started and now - self.listen_started >= LISTEN_LIMIT:
            self.finish_listen(auto=True)
        if self.state == "S2":
            if not self.parse_ready and now >= self.parse_at:
                self.parse_pending()
            elif self.parse_ready and self.commit_at and now >= self.commit_at:
                self.commit_pending()
        if self.state == "S3" and self.ask:
            if not self.ask.options_visible and now - self.ask.started >= ASK_OPTIONS_AFTER:
                self.reveal_ask()
            elif now - self.ask.started >= ASK_TIMEOUT:
                self.default_ask()
        if self.state == "S4" and self.settle and now - self.settle.started >= SETTLE_HOLD:
            self.finish_settle()
        if self.state in ("S0", "S5") and not (self.state == "S5" and self.rest == "sleep"):
            if now - self.last_interaction >= SLEEP_AFTER:
                self.enter_sleep()
        if self.state == "S0" and now >= self.next_scan and now - self.last_interaction >= 15:
            self.next_scan = now + SCAN_INTERVAL
            self.trigger_ask()

    def snapshot(self) -> Snapshot:
        ask = None
        if self.ask:
            ask = ScreenAsk(
                self.ask.quote, self.ask.question,
                [(option[0], option[1]) for option in self.ask.options],
                max(0.0, time.monotonic() - self.ask.started),
                self.ask.options_visible,
            )
        settle = None
        if self.settle:
            settle = ScreenSettle(
                self.settle.item, self.settle.action,
                max(0.0, time.monotonic() - self.settle.started),
            )
        focus = self.focus
        if self.state == "S3" and self.ask:
            focus = self.store.get(self.ask.item_id)
        elif self.state == "S4" and self.settle:
            focus = self.settle.item
        return Snapshot(
            self.state, self.now(), focus, int(self.store.daily().get("asks", 0)),
            self.energy(), max(0.0, time.monotonic() - self.state_started),
            max(0.0, time.monotonic() - (self.listen_started or time.monotonic())),
            self.parsed, self.parse_ready, ask, settle, self.rest, self.demo,
        )

    def _draw_once(self) -> None:
        if self.screen is None or self.display is None:
            return
        try:
            image = self.screen.render(self.snapshot())
            self.display.show(image)
        except Exception as exc:
            LOG.warning("display failed: %s", exc)
            self.display = None

    def render(self) -> None:
        now = time.monotonic()
        if now - self.last_render < RENDER_INTERVAL and not self.dirty:
            return
        self.last_render = now
        self.dirty = False
        if self.screen is not None and self.display is not None:
            self._draw_once()
        else:
            self._console_snapshot()
        if now - self.last_led >= LED_INTERVAL:
            self.last_led = now
            snap = self.snapshot()
            levels, color = Apa102.levels_for(
                snap.state, snap.elapsed, snap.energy / 100.0,
                bool(snap.focus and snap.focus.silent), snap.state == "S5" and snap.rest == "sleep",
            )
            self.led.show(levels, color)

    def _console_snapshot(self) -> None:
        snap = self.snapshot()
        sig = (snap.state, snap.focus.id if snap.focus else None,
               snap.asks, snap.energy, snap.rest)
        now = time.monotonic()
        if sig == self._console_sig and now - self._console_at < 10.0:
            return
        self._console_sig = sig
        self._console_at = now
        item = snap.focus.raw if snap.focus else "（空）"
        LOG.info("screen=%s item=%s due=%s age=%s quota=%s/%s energy=%s",
                 snap.state, item,
                 format_due(snap.focus.due, snap.now) if snap.focus else "-",
                 format_age(snap.focus.said_at, snap.now) if snap.focus else "-",
                 snap.asks, DAILY_QUOTA, snap.energy)

    def run(self) -> None:
        LOG.info("ledger_pi started; Ctrl+C to stop")
        try:
            while self.running:
                now = time.monotonic()
                event = self.left.poll(now)
                if event == "press":
                    self.on_left_down()
                elif event == "release":
                    self.on_left_up()
                event = self.right.poll(now)
                if event == "press":
                    self.on_right_down()
                elif event == "release":
                    self.on_right_up()
                self.tick()
                self.render()
                time.sleep(0.02)
        except KeyboardInterrupt:
            pass
        finally:
            self.close()

    def close(self) -> None:
        self.running = False
        try:
            self.recorder.stop()
        except Exception:
            pass
        try:
            self.voice.close()
        except Exception:
            pass
        try:
            if self.display:
                self.display.close()
        except Exception:
            pass
        try:
            self.gpio.close()
        except Exception:
            pass
        self.store.close()


# ---------------------------------------------------------------------------
# 自检与启动
# ---------------------------------------------------------------------------
def self_test(font_path: str | None = None) -> int:
    now = datetime(2026, 12, 7, 19, 0)
    for text in ["明天下午三点交实验报告", "这周把高数第四章看完",
                 "我答应帮同学改简历", "今晚把海报初稿发群里"]:
        result = parse_utterance(text, now)
        LOG.info("parse %s -> due=%s weight=%s clarify=%s q=%s",
                 text, result.due, result.weight, result.needs_clarification, result.question)
    store = Store(os.path.join(DATA_DIR, "selftest.db"))
    store.reset_demo(now)
    focus = select_focus(store.list_open(), now)
    LOG.info("focus=%s quota=%s", focus.raw if focus else None, DAILY_QUOTA)
    if PIL_OK:
        screen = Screen(font_path)
        app = LedgerApp(store, NullGpio(), screen, None, Apa102(NullGpio(), False),
                        Voice(False), Recorder(), CloudAsr())
        image = screen.render(app.snapshot())
        out = os.path.join(DATA_DIR, "selftest.png")
        image.save(out)
        LOG.info("screen rendered: %s", out)
    store.close()
    try:
        os.remove(os.path.join(DATA_DIR, "selftest.db"))
        os.remove(os.path.join(DATA_DIR, "selftest.db-wal"))
        os.remove(os.path.join(DATA_DIR, "selftest.db-shm"))
    except OSError:
        pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="账本伙伴 · Orange Pi Zero 3 单文件版")
    parser.add_argument("--gpio", choices=["auto", "wiringpi", "lgpio", "opi", "none"], default="auto")
    parser.add_argument("--gpio-chip", type=int, default=0, help="lgpio chip number, default 0")
    parser.add_argument("--spi", default="/dev/spidev1.0", help="ST7789 SPI device, default /dev/spidev1.0")
    parser.add_argument("--spi-speed", type=int, default=24_000_000)
    parser.add_argument("--madctl", type=lambda value: int(value, 0), default=0x60,
                        help="ST7789 MADCTL, default 0x60 (320x240 landscape)")
    parser.add_argument("--no-invert", action="store_true")
    parser.add_argument("--no-display", action="store_true")
    parser.add_argument("--no-led", action="store_true")
    parser.add_argument("--no-audio", action="store_true")
    parser.add_argument("--font", default=None, help="CJK TTF/TTC path; default auto-detect")
    parser.add_argument("--reset-demo", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return self_test(args.font)

    store = Store()
    if args.reset_demo:
        store.reset_demo()
    else:
        store.seed_demo()
    gpio = open_gpio(args.gpio, args.gpio_chip)
    screen = Screen(args.font) if PIL_OK else None
    if screen is None:
        LOG.warning("Pillow not installed; screen falls back to console logs")
    display = None
    if not args.no_display and gpio.name != "none":
        try:
            display = St7789(gpio, args.spi, args.spi_speed, args.madctl, not args.no_invert)
            LOG.info("ST7789 ready on %s", args.spi)
        except Exception as exc:
            LOG.warning("ST7789 unavailable: %s", exc)
    elif not args.no_display:
        LOG.warning("No GPIO backend; display disabled")
    led = Apa102(gpio, enabled=not args.no_led)
    voice = Voice(enabled=not args.no_audio)
    app = LedgerApp(store, gpio, screen, display, led, voice, Recorder(), CloudAsr())
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

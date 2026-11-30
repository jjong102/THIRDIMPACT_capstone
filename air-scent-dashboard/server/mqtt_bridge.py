#!/usr/bin/env python3
"""HiveMQ 공기질 분류 MQTT → HTTP 브리지 (방/와드별)."""

from __future__ import annotations

import json
import os
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tts_speak import ODOR_DEPART, scent_weak, speak  # noqa: E402

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover
    mqtt = None  # type: ignore

PORT = int(os.environ.get("MQTT_BRIDGE_PORT", "5175"))
MQTT_BROKER = os.environ.get("MQTT_BROKER", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
# GDM과 동일: sensor/air_quality 또는 sensor/air_quality/<room_id>
MQTT_TOPIC = os.environ.get("MQTT_TOPIC", "sensor/air_quality/#")
MQTT_BROKER_LAVENDER = os.environ.get("MQTT_BROKER_LAVENDER", MQTT_BROKER)

PAYLOAD_RE = re.compile(r"([A-Za-z가-힣_][A-Za-z가-힣_ ]*?)\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\)")
FRESH_RE = re.compile(r"fresh|clean|무취|청정|air", re.IGNORECASE)
# 센서(ESP32 BME688)는 학습 모델의 클래스 이름을 그대로 보내는데, 이 이름이 실제 향과 어긋나 있다
# (ward_bme688 학습 라벨 뒤바뀜). 센서를 다시 굽기 전까지 옛 라벨은 여기서만 해석한다.
#   "woody" · "citrus" → orange   "musk" → mint
#   "floral" · "odor" · "악취" → odor    "lavender" · "라벤더" → lavender
# 프론트 src/utils/sensorLabels.js 와 같은 규칙. 새 이름(orange / mint / lavender)도 알아듣는다.
SENSOR_TONE_RULES = (
    ("orange", re.compile(r"orange|오렌지|woody|citrus", re.IGNORECASE)),
    ("odor", re.compile(r"odor|악취|floral|vinegar|식초", re.IGNORECASE)),
    ("lavender", re.compile(r"lavender|라벤더", re.IGNORECASE)),
    ("mint", re.compile(r"mint|민트|musk", re.IGNORECASE)),
)

latest_lock = threading.Lock()
latest: dict = {
    "raw": None,
    "label": None,
    "confidence": None,
    "is_orange": False,
    "tone": "unknown",
    "received_at": None,
    "room_id": "default",
}
rooms: dict[str, dict] = {}
mqtt_connected = False
mqtt_error: str | None = None
mqtt_brokers_up: set[str] = set()
TOPIC_BASE = MQTT_TOPIC.split("/#")[0].rstrip("/")
# 새 와드(온디바이스 판정) — 시연 탭 수신 로그에만 쓴다. 옛 sensor/air_quality 흐름(방 상태·악취 안내)은 그대로.
WARD_TOPIC = os.environ.get("WARD_TOPIC", "diffuser/+/inference_ward")
WARD_STATE_KO = {"WARMUP": "준비 중", "CLEAN": "깨끗함", "SCENT": "향기", "MALODOR": "악취",
                 "UNKNOWN": "모르는 냄새", "HOLD": "약함"}
WARD_LABEL_KO = {"Peppermint": "페퍼민트", "Lavender": "라벤더", "Orange": "오렌지", "Vinegar": "식초"}
WARD_SCENT_KO = {"peppermint": "페퍼민트", "mint": "페퍼민트", "lavender": "라벤더", "orange": "오렌지"}
MAX_LOGS = 160
EVENT_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".event-logs.json")
event_logs: deque[dict] = deque(maxlen=MAX_LOGS)
_log_seq = 0
_log_dirty = False


def _load_event_logs() -> None:
    """브리지가 다시 켜져도 통합 로그가 비지 않게 파일에서 이어 읽는다."""
    global _log_seq
    try:
        with open(EVENT_LOG_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    rows = data.get("logs")
    if not isinstance(rows, list):
        return
    try:
        _log_seq = max(0, int(data.get("seq") or 0))
    except (TypeError, ValueError):
        _log_seq = 0
    for row in rows[-MAX_LOGS:]:
        if not isinstance(row, dict) or not row.get("text"):
            continue
        try:
            row_id = int(row.get("id") or 0)
        except (TypeError, ValueError):
            row_id = 0
        if row_id > _log_seq:
            _log_seq = row_id
        event_logs.append(
            {
                "id": row_id or (_log_seq + 1),
                "kind": str(row.get("kind") or "demo"),
                "text": str(row.get("text")),
                "time": str(row.get("time") or ""),
            }
        )


def _persist_event_logs_locked() -> None:
    global _log_dirty
    payload = {"seq": _log_seq, "logs": list(event_logs)}
    try:
        temporary = EVENT_LOG_PATH + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(temporary, EVENT_LOG_PATH)
        _log_dirty = False
    except OSError as exc:
        print(f"[mqtt-bridge] 이벤트 로그 저장 실패: {exc}", file=sys.stderr)


def _append_log_locked(kind: str, text: str) -> None:
    global _log_seq, _log_dirty
    _log_seq += 1
    event_logs.append(
        {
            "id": _log_seq,
            "kind": kind,
            "text": text,
            "time": datetime.now().strftime("%H:%M:%S"),
        }
    )
    _log_dirty = True
    # 재시작 직후 로그가 날아가지 않게 바로 남긴다.
    _persist_event_logs_locked()


def append_log(kind: str, text: str) -> None:
    with latest_lock:
        _append_log_locked(kind, text)


_load_event_logs()


LIVING_ROOM_IDS = ("default", "room_1", "room1")
# 더보기 시연 버튼 id → 시연 중 보여 줄 라벨 (MQTT 로 내보내지 않고 대시보드 안에서만 쓴다)
DEMO_LABELS = {
    "fresh": "무향",
    "fresh air": "무향",
    "air": "무향",
    "무향": "무향",
    "odor": "odor",
    "orange": "Orange",
    "mint": "Mint",
    "peppermint": "Mint",
    "페퍼민트": "Mint",
    "lavender": "Lavender",
    "라벤더": "Lavender",
}
demo_generation = 0
# 식초 시연과 70% 하강은 곡선을 같이 쓰지 않는다. 한쪽이 화면을 잡는 동안 다른 쪽은 숫자를 쓰지 않는다.
demo_owner: str | None = None
demo_override: dict | None = None
# 더보기 악취 버튼으로 켠 숫자만 와드 MQTT 퍼센트를 가린다.
demo_from_button = False
# LLM이 향을 고른 뒤, 청정이 끝나 무향이 되기 전까지 화면의 현재 향을 유지한다.
demo_hold_scent = False
demo_held_label: str | None = None
demo_held_confidence: int | None = None
# 켜면 실제 MQTT가 거실 화면을 유지한다. 시연 곡선은 돌아가도 수신 값을 덮지 않는다.
mqtt_priority = True
ward_rx_monotonic = 0.0
ward_rx_state = ""
ward_rx_label = ""
# 도착 시나리오(15% 하강 → 무향 → 발향)가 도는 동안에는 식초 MQTT가 화면을 다시 덮지 않는다.
demo_script_until = 0.0
TTS_URL = os.environ.get("TTS_SPEAK_URL", "http://127.0.0.1:5180/api/tts/speak")
TTS_STOP_URL = os.environ.get("TTS_STOP_URL", "http://127.0.0.1:5180/api/tts/stop")
_odor_tts_lock = threading.Lock()
_odor_tts_generation = 0
_live_odor_active = False


def classify_tone(label: str | None) -> str:
    if not label:
        return "unknown"
    # Fresh Air / air 단독을 향 라벨보다 먼저
    if re.search(r"fresh\s*air|fresh|clean|무취|무향|청정|(?<![A-Za-z])air(?![A-Za-z])", label, re.IGNORECASE):
        return "fresh"
    for tone, pattern in SENSOR_TONE_RULES:
        if pattern.search(label):
            return tone
    return "other"


def parse_payload(payload: str) -> dict:
    text = payload.strip()
    # Fresh Air(100%) / mint(98%) / 라벨 ( 90 % )
    match = re.search(
        r"(.+?)\s*\(\s*(\d+(?:\.\d+)?)\s*%\s*\)\s*$",
        text,
    )

    if match:
        label = match.group(1).strip()
        confidence = float(match.group(2))
        if confidence == int(confidence):
            confidence = int(confidence)
    else:
        label = text
        confidence = None

    if re.fullmatch(r"air|fresh(?:\s*air)?", label, re.IGNORECASE):
        label = "Fresh Air"

    tone = classify_tone(label)
    return {
        "raw": text,
        "label": label,
        "confidence": confidence,
        "is_orange": tone == "orange",
        "tone": tone,
    }


def room_id_from_topic(topic: str) -> str:
    if topic == TOPIC_BASE:
        return "default"
    suffix = topic[len(TOPIC_BASE) :].lstrip("/") if topic.startswith(TOPIC_BASE) else ""
    return suffix or "default"


def _demo_entry(label: str, confidence: int | None) -> dict:
    tone = classify_tone(label)
    stamp = datetime.now(timezone.utc).isoformat()
    raw = label if confidence is None else f"{label} ({confidence}%)"
    return {
        "raw": raw,
        "label": label,
        "confidence": confidence,
        "is_orange": tone == "orange",
        "tone": tone,
        "room_id": "default",
        "topic": "demo/living",
        "received_at": stamp,
        "demo": True,
    }


def _pick_live_living_locked() -> dict | None:
    for key in ("live:default", "live:room_1", "live:room1"):
        entry = rooms.get(key)
        if isinstance(entry, dict) and not entry.get("demo"):
            return dict(entry)
    for room_id in LIVING_ROOM_IDS:
        entry = rooms.get(room_id)
        if isinstance(entry, dict) and not entry.get("demo"):
            return dict(entry)
    return None


def _ward_mqtt_fresh_locked() -> bool:
    return bool(ward_rx_monotonic) and (time.monotonic() - ward_rx_monotonic) < 30.0


def _is_malodor_text(label: str | None, state: str | None = None) -> bool:
    if str(state or "").upper() == "MALODOR":
        return True
    return bool(re.search(r"odor|악취|vinegar|식초", str(label or ""), re.IGNORECASE))


def _entry_is_malodor(entry: dict | None) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("tone") == "odor":
        return True
    return _is_malodor_text(entry.get("label") or entry.get("raw"))


def _script_holding_locked() -> bool:
    return time.monotonic() < demo_script_until


def arm_demo_script(seconds: float) -> None:
    global demo_script_until
    with latest_lock:
        demo_script_until = time.monotonic() + max(0.0, float(seconds))


def _mqtt_priority_holds_locked() -> bool:
    """시연이 화면을 잡고 있으면 실시간 식초가 그 숫자를 덮거나 70% 출동을 막지 않는다."""
    if demo_owner in ("vinegar", "scent") or _script_holding_locked():
        return False
    if not mqtt_priority or not isinstance(demo_override, dict):
        return False
    if _ward_mqtt_fresh_locked() and _is_malodor_text(ward_rx_label, ward_rx_state):
        return True
    return _entry_is_malodor(_pick_live_living_locked())


def _release_demo_paint_locked() -> None:
    """MQTT 우선일 때 시연이 칠해 둔 거실 값을 지운다. 실제 수신이 있으면 그 값으로 되돌린다."""
    global latest
    live = _pick_live_living_locked()
    if live:
        live["demo"] = False
        _paint_living_locked(live)
        return
    if isinstance(latest, dict) and latest.get("demo"):
        latest = {
            **latest,
            "raw": None,
            "label": None,
            "confidence": None,
            "is_orange": False,
            "tone": "unknown",
            "demo": False,
        }
    for room_id in LIVING_ROOM_IDS:
        entry = rooms.get(room_id)
        if isinstance(entry, dict) and entry.get("demo"):
            rooms.pop(room_id, None)


def _paint_living_locked(entry: dict) -> None:
    global latest
    latest = dict(entry)
    for room_id in LIVING_ROOM_IDS:
        copied = dict(entry)
        copied["room_id"] = room_id
        rooms[room_id] = copied


def _apply_demo(label: str, confidence: int | None, announce: bool = True) -> dict:
    global demo_override
    entry = _demo_entry(label, confidence)
    demo_override = dict(entry)
    if _mqtt_priority_holds_locked():
        _release_demo_paint_locked()
        if announce:
            _append_log_locked("demo", f"[시연] {entry['raw']} · MQTT 우선")
        return entry
    _paint_living_locked(entry)
    if announce:
        _append_log_locked("demo", f"[시연] {entry['raw']}")
    return entry


def set_mqtt_priority(enabled: bool) -> bool:
    """켜면 거실 화면을 마지막 실제 수신으로 되돌린다. 끄면 진행 중인 시연 값으로 다시 덮는다."""
    global mqtt_priority
    with latest_lock:
        mqtt_priority = bool(enabled)
        if mqtt_priority:
            _release_demo_paint_locked()
            _append_log_locked("demo", "[시연] MQTT 우선 켜짐")
        else:
            if isinstance(demo_override, dict):
                _paint_living_locked(dict(demo_override))
            _append_log_locked("demo", "[시연] MQTT 우선 꺼짐")
        return mqtt_priority


# 시연 향: 17~18에서 오른 뒤 70을 지나 계속 내려간다.
# 13%보다 낮아지면 10%에 고정하지 않고 무향으로 바꾼다. 분사가 시작되면 화면 숫자에서 다시 올라간다.
DEMO_RISE_SEC = 30
DEMO_FALL_SEC = 200
DEMO_PURIFY_SEC = 30
DEMO_FALL_TO = 70
DEMO_HOLD_SEC = 5
DEMO_DETECT_SEC = 10
DEMO_TIMING_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".demo-timing.json")
demo_rise_sec = DEMO_RISE_SEC
demo_fall_sec = DEMO_FALL_SEC
demo_purify_sec = DEMO_PURIFY_SEC
demo_fall_to = DEMO_FALL_TO
demo_hold_sec = DEMO_HOLD_SEC
demo_detect_sec = DEMO_DETECT_SEC


def _clamp_demo_seconds(value, default: int, low: int, high: int) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _load_demo_timing() -> None:
    global demo_rise_sec, demo_fall_sec, demo_purify_sec, demo_fall_to, demo_hold_sec, demo_detect_sec
    try:
        with open(DEMO_TIMING_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    demo_rise_sec = _clamp_demo_seconds(data.get("riseSec"), DEMO_RISE_SEC, 5, 60)
    demo_fall_sec = _clamp_demo_seconds(data.get("fallSec"), DEMO_FALL_SEC, 20, 200)
    demo_purify_sec = _clamp_demo_seconds(data.get("purifySec"), DEMO_PURIFY_SEC, 5, 60)
    # 하강 중 이 %에 닿으면 재발향 출동. fallTo / dispatchPct 둘 다 받는다.
    raw_fall_to = data.get("fallTo", data.get("dispatchPct"))
    demo_fall_to = _clamp_demo_seconds(raw_fall_to, DEMO_FALL_TO, 20, 90)
    demo_hold_sec = _clamp_demo_seconds(data.get("holdSec"), DEMO_HOLD_SEC, 0, 60)
    demo_detect_sec = _clamp_demo_seconds(data.get("detectSec"), DEMO_DETECT_SEC, 0, 60)


def demo_timing_snapshot() -> dict:
    return {
        "riseSec": int(demo_rise_sec),
        "fallSec": int(demo_fall_sec),
        "purifySec": int(demo_purify_sec),
        "fallTo": int(demo_fall_to),
        "holdSec": int(demo_hold_sec),
        "detectSec": int(demo_detect_sec),
    }


def set_demo_timing(patch: dict) -> dict:
    global demo_rise_sec, demo_fall_sec, demo_purify_sec, demo_fall_to, demo_hold_sec, demo_detect_sec
    if "riseSec" in patch:
        demo_rise_sec = _clamp_demo_seconds(patch.get("riseSec"), int(demo_rise_sec), 5, 60)
    if "fallSec" in patch:
        demo_fall_sec = _clamp_demo_seconds(patch.get("fallSec"), int(demo_fall_sec), 20, 200)
    if "purifySec" in patch:
        demo_purify_sec = _clamp_demo_seconds(patch.get("purifySec"), int(demo_purify_sec), 5, 60)
    if "fallTo" in patch or "dispatchPct" in patch:
        raw = patch.get("fallTo", patch.get("dispatchPct"))
        demo_fall_to = _clamp_demo_seconds(raw, int(demo_fall_to), 20, 90)
    if "holdSec" in patch:
        demo_hold_sec = _clamp_demo_seconds(patch.get("holdSec"), int(demo_hold_sec), 0, 60)
    if "detectSec" in patch:
        demo_detect_sec = _clamp_demo_seconds(patch.get("detectSec"), int(demo_detect_sec), 0, 60)
    try:
        temporary = DEMO_TIMING_PATH + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(demo_timing_snapshot(), handle)
        os.replace(temporary, DEMO_TIMING_PATH)
    except OSError as exc:
        print(f"[mqtt-bridge] 시연 시간 저장 실패: {exc}", file=sys.stderr)
    return demo_timing_snapshot()


_load_demo_timing()
DEMO_FLOOR = 10
DEMO_ODOR_DECLINE_FLOOR = 13
DEMO_ODOR_BUTTON_PERCENT = 63
DEMO_TICK_SEC = 1.0
# 악취 시연만: 공기청정기가 켜지면 25초 동안 15%까지 내린다. 그 시점에 화면은 무향이 된다.
DEMO_ODOR_CLEAR_SEC = 25
DEMO_ODOR_CLEAR_TO = 15
NAV_UI_URL = os.environ.get("NAV_UI_URL", "http://127.0.0.1:5179/api/nav/ui")
NAV_GOAL_URL = os.environ.get("NAV_GOAL_URL", "http://127.0.0.1:5179/api/nav/goal")
NAV_CANCEL_URL = os.environ.get("NAV_CANCEL_URL", "http://127.0.0.1:5179/api/nav/cancel")
# 이 라벨만 70%에 닿으면 그 향으로 발향하러 출발한다.
DEMO_SPRAY_CHANNEL = {"Orange": "orange", "Lavender": "lavender", "Mint": "mint"}
DEMO_CHANNEL_LABEL = {channel: label for label, channel in DEMO_SPRAY_CHANNEL.items()}
FRAGRANCE_STATE_URL = os.environ.get(
    "FRAGRANCE_STATE_URL", "http://127.0.0.1:5174/api/fragrance/state"
)
# 이번에 요청한 향. 저장된 블렌드가 다른 향이어도 이 요청을 덮어쓰지 않는다.
_demo_spray_channel: str | None = None
_blend_cache_at = 0.0
_blend_cache_channel: str | None = None
_demo_rise = threading.Event()
_demo_purify = threading.Event()
_demo_scent = threading.Event()
_demo_scent_name: str | None = None
_demo_rise_peak: int | None = None


def _smoothstep(amount: float) -> float:
    t = max(0.0, min(1.0, amount))
    return t * t * (3.0 - 2.0 * t)


def _noisy_recognition_rise(
    progress: float,
    from_level: float,
    to_level: float,
    prev: float,
) -> float:
    """와드 인식처럼 들쭉날쭉하게 오른다. 매끈한 그래프 곡선은 쓰지 않는다."""
    span = max(1.0, to_level - from_level)
    # 진행도는 앞·뒤로 살짝 흔들리게 해서 일정 속도 느낌을 없앤다.
    wobble = progress + random.uniform(-0.06, 0.08)
    wobble = max(0.0, min(1.0, wobble))
    guide = from_level + span * wobble
    roll = random.random()
    if roll < 0.16:
        # 잠깐 같은 값에 머무름 (센서가 확정 못 한 느낌)
        nxt = prev
    elif roll < 0.28:
        # 살짝 내려갔다가 다시 잡히는 느낌
        nxt = prev - random.uniform(0.4, 2.8)
    elif roll < 0.48:
        # 갑자기 확 뛰어 오름
        nxt = prev + random.uniform(2.2, 6.5)
    else:
        # 조금씩 올라가되 목표선 근처로 붙는다
        pull = guide - prev
        nxt = prev + pull * random.uniform(0.15, 0.55) + random.uniform(-0.8, 2.4)
    # 전체 추세는 위로: 너무 처지면 가이드 근처로 끌어올린다.
    floor = from_level + span * max(0.0, progress - 0.12) - 3.0
    nxt = max(floor, nxt)
    return max(from_level, min(to_level, nxt))


def _noisy_recognition_fall(
    progress: float,
    from_level: float,
    to_level: float,
    prev: float,
) -> float:
    """향이 옅어질 때도 일정 속도로 안 내리고, 흔들리며 내려가게 한다."""
    span = max(1.0, from_level - to_level)
    wobble = progress + random.uniform(-0.05, 0.07)
    wobble = max(0.0, min(1.0, wobble))
    guide = from_level - span * wobble
    roll = random.random()
    if roll < 0.18:
        # 잠깐 유지
        nxt = prev
    elif roll < 0.30:
        # 잠깐 되살아나는 느낌
        nxt = prev + random.uniform(0.3, 2.4)
    elif roll < 0.52:
        # 한 번에 확 떨어짐
        nxt = prev - random.uniform(1.6, 5.2)
    else:
        pull = guide - prev
        nxt = prev + pull * random.uniform(0.18, 0.58) + random.uniform(-2.4, 0.9)
    # 전체 추세는 아래로: 너무 다시 올라가면 눌러 둔다.
    ceiling = from_level - span * max(0.0, progress - 0.1) + 3.5
    nxt = min(ceiling, nxt)
    return max(to_level, min(from_level, nxt))


def _demo_bounds() -> tuple[int, int]:
    return random.randint(17, 18), random.randint(92, 97)


def _resolve_demo_label(raw_label: str) -> str | None:
    key = str(raw_label or "").strip().lower()
    return DEMO_LABELS.get(key) or DEMO_LABELS.get(key.replace(" ", ""))


def _dominant_spray_channel() -> str | None:
    """블렌드가 한 향으로 정해져 있을 때만 그 채널. 기본 40/35/25 는 향이 정해진 게 아니다."""
    global _blend_cache_at, _blend_cache_channel
    now = time.monotonic()
    if now - _blend_cache_at < 2.0:
        return _blend_cache_channel
    channel = None
    try:
        with urllib.request.urlopen(FRAGRANCE_STATE_URL, timeout=1.5) as response:
            body = json.loads(response.read().decode("utf-8"))
        blend = (body.get("state") or {}).get("fragranceBlend") or {}
        scores = {
            name: float(blend.get(name) or 0)
            for name in ("mint", "lavender", "orange")
        }
        best = max(scores, key=scores.get)
        rest = max(score for name, score in scores.items() if name != best)
        if scores[best] >= 80 or (scores[best] > 0 and rest <= 0):
            channel = best
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, TypeError, ValueError):
        channel = _blend_cache_channel
    _blend_cache_at = now
    _blend_cache_channel = channel
    return channel


def _remember_spray_channel(channel: str) -> None:
    global _demo_spray_channel, _blend_cache_at, _blend_cache_channel
    _demo_spray_channel = channel
    _blend_cache_channel = channel
    _blend_cache_at = time.monotonic()


def _live_spray_channel(fallback: str | None) -> str | None:
    """요청한 향이 있으면 그 채널. 없을 때만 저장된 블렌드를 본다."""
    if fallback in DEMO_CHANNEL_LABEL:
        _remember_spray_channel(fallback)
        return fallback
    live = _dominant_spray_channel()
    if live in DEMO_CHANNEL_LABEL:
        _remember_spray_channel(live)
        return live
    return None


def _nav_json(url: str, payload: dict, method: str) -> dict | None:
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else {"ok": True}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        print(f"[mqtt-bridge] 주행 요청 실패: {exc}", file=sys.stderr)
        return None


def _ui_nav_state() -> dict | None:
    try:
        with urllib.request.urlopen(NAV_UI_URL, timeout=2) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None
    state = data.get("state") if isinstance(data, dict) else None
    return state if isinstance(state, dict) else None


def _name_tag_channel(state: dict) -> str | None:
    """주방 와드를 뺀 핀 이름표 향. 이름표가 없으면 None."""
    fragrance_channel = {
        "mint": "mint",
        "peppermint": "mint",
        "페퍼민트": "mint",
        "민트": "mint",
        "lavender": "lavender",
        "라벤더": "lavender",
        "orange": "orange",
        "오렌지": "orange",
    }
    wards = [ward for ward in (state.get("wards") or []) if isinstance(ward, dict)]

    def kitchen(ward: dict) -> bool:
        ward_id = str(ward.get("id") or "").strip().lower().replace("-", "_")
        name = str(ward.get("name") or "").strip()
        return ward_id in ("room_2", "room2", "ward_home_2") or name == "주방"

    ward = next((item for item in wards if not kitchen(item)), None)
    if ward is None and wards:
        ward = wards[0]
    if ward is None:
        return None
    scents = state.get("wardScents") if isinstance(state.get("wardScents"), dict) else {}
    saved = scents.get(str(ward.get("id") or ""))
    if isinstance(saved, dict) and saved.get("unset") is True:
        return None
    fragrance = str((saved or {}).get("fragrance") or "").strip().lower()
    return fragrance_channel.get(fragrance)


def _stale_retrip_reason(channel: str | None) -> str | None:
    """이미 다른 향으로 바뀌었으면 예전 곡선의 70% 출동과 안내를 하지 않는다."""
    if channel not in DEMO_CHANNEL_LABEL:
        return None
    state = _ui_nav_state()
    if state is None:
        return None
    names = {"mint": "페퍼민트", "lavender": "라벤더", "orange": "오렌지"}
    named = _name_tag_channel(state)
    if named in names and named != channel:
        return f"이름표가 {names[named]}라 {names[channel]} 재발향은 하지 않음"
    active = str(state.get("sprayChannel") or "").strip().lower()
    leaving = bool(state.get("isNavigating") or state.get("sprayFirst") or state.get("clearBeforeSpray"))
    if active in names and active != channel and leaving:
        return f"이미 {names[active]}로 출발 중이라 {names[channel]} 재발향은 하지 않음"
    return None


def _seventy_yield_reason() -> str | None:
    """70% 재발향은 악취 시연과 향 설정 시연이 로봇을 잡고 있으면 나가지 않는다."""
    state = _ui_nav_state()
    if state is None:
        return None
    phase = str((state.get("arrivalSequence") or {}).get("phase") or "")
    active = bool(
        state.get("isNavigating")
        or state.get("missionPhase") == "return"
        or phase in ("purify", "unscented", "spray")
    )
    if not active:
        return None
    mission = str(state.get("demoMission") or "")
    if mission == "odor":
        return "악취 시연이 진행 중이라 70% 출동은 보류"
    if mission == "scent" or state.get("clearBeforeSpray"):
        return "향 설정 시연이 진행 중이라 70% 출동은 보류"
    return None


def _depart_to_spray(channel: str) -> bool:
    """70%가 되면 그 채널로 발향부터 하도록 표시하고, 저장된 와드 목표로 출발한다."""
    blocked = _seventy_yield_reason()
    if blocked:
        append_log("demo", f"[시연] {blocked}")
        return False
    marked = _nav_json(
        NAV_UI_URL,
        {"sprayFirst": True, "sprayChannel": channel, "clearBeforeSpray": False},
        "PUT",
    )
    if not marked or marked.get("ok") is False:
        return False
    sent = _nav_json(
        NAV_GOAL_URL,
        {"x": 0, "y": 0, "yaw": 0, "frame_id": "map", "mission": "seventy"},
        "POST",
    )
    if sent and sent.get("ok"):
        speak(scent_weak(channel))
        return True
    state = _ui_nav_state() or {}
    if str(state.get("demoMission") or "") in ("odor", "scent"):
        return False
    _nav_json(NAV_UI_URL, {"sprayFirst": False, "sprayChannel": None}, "PUT")
    return False


def _depart_to_purify() -> bool:
    """악취는 발향부터가 아니라, 도착 후 청정부터 하도록 표시를 지우고 출발한다."""
    cleared = _nav_json(
        NAV_UI_URL,
        {"sprayFirst": False, "sprayChannel": None},
        "PUT",
    )
    if not cleared or cleared.get("ok") is False:
        return False
    sent = _nav_json(
        NAV_GOAL_URL,
        {"x": 0, "y": 0, "yaw": 0, "frame_id": "map", "mission": "odor"},
        "POST",
    )
    ok = bool(sent and sent.get("ok"))
    if ok:
        speak(ODOR_DEPART)
    return ok


def _dispatch_demo(channel: str | None) -> None:
    if demo_owner == "vinegar":
        append_log("demo", "[시연] 식초 시연 중이라 70% 출동은 보류")
        return
    sent = _depart_to_spray(channel) if channel else _depart_to_purify()
    with latest_lock:
        if sent:
            action = "발향" if channel else "청정"
            _append_log_locked("demo", f"[시연] {demo_fall_to}% — 와드로 출발해 {action}")
        else:
            _append_log_locked("demo", f"[시연] {demo_fall_to}% — 출발하지 못했습니다")


def _notify_demo_peak(peak: int) -> None:
    """97%에 닿으면 정찰을 알린다. 도착 순서가 살아 있으면 그쪽이 보내고, 없으면 여기서 보낸다."""
    def send() -> None:
        url = os.environ.get("NAV_DEMO_PEAK_URL", "http://127.0.0.1:5179/api/nav/demo-peak")
        body = json.dumps({"peak": peak}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            print(f"[mqtt-bridge] {peak}% 정찰 알림 실패: {exc!r}", file=sys.stderr, flush=True)

    threading.Thread(target=send, name="demo-peak-patrol", daemon=True).start()


def _run_demo_curve(
    generation: int,
    label: str,
    start: int,
    peak: int,
    depart: bool,
    channel: str | None,
    owner: str = "scent",
    hold_at_peak: bool = False,
    initial_phase: str = "rise",
) -> None:
    """향: 오름 30초 → 70까지 200초 → 분사 때 다시 상승 → 다시 200초 하강.
    악취: 청정기가 켜지면 25초 동안 15%로 내린 뒤 무향이 되고,
    발향이 시작되면 그 향이 다시 오른다."""
    level = float(start)
    shown = start
    phase = initial_phase if initial_phase in ("rise", "fall", "peak") else "rise"
    rise_from = float(start)
    rise_i = 0
    fall_from = float(start if phase == "fall" else peak)
    fall_i = 0
    clear_from = float(start)
    clear_i = 0
    dispatched = False
    patrol_sent = False
    hold_logged = False
    stale_logged = False
    yield_logged = False
    tick = 0
    odor = label == "odor"
    shown_label = label

    while True:
        rising_now = _demo_rise.wait(DEMO_TICK_SEC)
        purify_now = _demo_purify.is_set()
        scent_now = _demo_scent.is_set()
        if generation != demo_generation or demo_owner not in (None, owner):
            return
        if scent_now:
            _demo_scent.clear()
            next_label = _demo_scent_name
            if next_label:
                shown_label = next_label
                odor = False
                # 이미 출동해 뿌린 뒤라 70%에서 다시 출발하지 않는다. 숫자만 내려간다.
                depart = False
                phase = "rise"
                rise_from = level
                rise_i = 0
                patrol_sent = False
                peak = random.randint(95, 96)
                dispatched = False
                with latest_lock:
                    _append_log_locked(
                        "demo",
                        f"[시연] 15% 이후 {shown_label} 발향 — {peak}%까지 오른 뒤 70% 아래로 하강",
                    )
        if purify_now and odor and phase not in ("clear", "hold"):
            _demo_purify.clear()
            phase = "clear"
            clear_from = level
            clear_i = 0
            with latest_lock:
                _append_log_locked(
                    "demo",
                    f"[시연] 청정기 가동 — 악취 {DEMO_ODOR_CLEAR_SEC}초 동안 {DEMO_ODOR_CLEAR_TO}%",
                )
        elif purify_now:
            _demo_purify.clear()
        if rising_now:
            _demo_rise.clear()
            if not odor:
                phase = "rise"
                rise_from = level
                rise_i = 0
                patrol_sent = False
                forced = _demo_rise_peak
                peak = forced if forced else random.randint(92, 97)
                if peak <= level:
                    peak = 97 if level >= 97 else int(round(level)) + 1
                dispatched = False
                with latest_lock:
                    _append_log_locked("demo", f"[시연] 분사 시작 — {shown_label} 다시 상승")

        if not odor:
            live = _live_spray_channel(channel)
            if live:
                channel = live

        tick += 1
        if phase == "clear":
            clear_i += 1
            if clear_i >= DEMO_ODOR_CLEAR_SEC:
                level = float(DEMO_ODOR_CLEAR_TO)
                phase = "hold"
            else:
                level = clear_from + (DEMO_ODOR_CLEAR_TO - clear_from) * _smoothstep(
                    clear_i / DEMO_ODOR_CLEAR_SEC
                )
        elif phase == "hold":
            level = float(DEMO_ODOR_CLEAR_TO)
        elif phase == "rise":
            rise_i += 1
            if rise_i >= max(1, int(demo_rise_sec)):
                level = float(peak)
                if not patrol_sent:
                    patrol_sent = True
                    _notify_demo_peak(int(round(level)))
                if hold_at_peak:
                    phase = "peak"
                else:
                    phase = "fall"
                    fall_from = level
                    fall_i = 0
            else:
                level = _noisy_recognition_rise(
                    rise_i / max(1, int(demo_rise_sec)),
                    rise_from,
                    float(peak),
                    level,
                )
        elif phase == "peak":
            level = float(peak)
        elif hold_at_peak or owner == "vinegar":
            level = float(peak)
        else:
            fall_to = int(demo_fall_to)
            floor = float(DEMO_FLOOR)
            fall_i += 1
            # 재발향 기준까지는 fallSec 비율로, 이후에도 같은 흔들림으로 바닥까지 이어진다.
            total = max(1, int(demo_fall_sec))
            if phase == "drift":
                progress = min(1.0, 0.55 + 0.45 * (fall_i / max(1, int(total * 0.85))))
            else:
                progress = min(1.0, fall_i / total)
            level = _noisy_recognition_fall(progress, fall_from, floor, level)
            if int(round(level)) < 13:
                with latest_lock:
                    if generation != demo_generation:
                        return
                    _apply_demo("무향", None, announce=False)
                    _append_log_locked("demo", "[시연] 13% 아래 — 무향")
                release_scent_hold()
                _forget_demo_curve()
                return
            if level <= fall_to:
                phase = "drift"
            if depart:
                stale = _stale_retrip_reason(channel)
                if stale:
                    depart = False
                    if not stale_logged:
                        stale_logged = True
                        append_log("demo", f"[시연] {stale}")
            if depart and not dispatched and level <= fall_to:
                yielded = _seventy_yield_reason()
                if yielded:
                    if not yield_logged:
                        yield_logged = True
                        append_log("demo", f"[시연] {yielded}")
                else:
                    yield_logged = False
                    with latest_lock:
                        blocked = _mqtt_priority_holds_locked()
                    if blocked:
                        if not hold_logged:
                            hold_logged = True
                            append_log("demo", f"[시연] {fall_to}% — 식초 판정이 있어 출동 대기")
                    else:
                        dispatched = True
                        _dispatch_demo(channel)
                if generation != demo_generation:
                    return

        nxt = int(round(level))
        milestone = tick % 15 == 0 or (phase == "fall" and fall_i == 0)
        shown = nxt
        with latest_lock:
            if generation != demo_generation:
                return
            _apply_demo(shown_label, shown, announce=milestone)
        _remember_demo_curve(shown_label, shown, owner, phase=phase)


def hold_current_scent() -> dict:
    """지금 화면의 향을 기억한다. 청정 후 무향으로 바꾸기 전에는 다른 향으로 덮지 않는다."""
    global demo_hold_scent, demo_held_label, demo_held_confidence
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else None
        label = str(current.get("label") or "") if current else ""
        raw = current.get("confidence") if current else None
        demo_hold_scent = True
        demo_held_label = label or None
        demo_held_confidence = raw if isinstance(raw, int) else None
        shown = label or "없음"
        if isinstance(demo_held_confidence, int):
            shown = f"{shown} {demo_held_confidence}%"
        _append_log_locked("demo", f"[시연] 현재 향 유지 — {shown}")
        return current or {}


def restore_held_scent() -> dict:
    """유지 중인 향이 무향으로 지워졌으면 다시 칠한다."""
    with latest_lock:
        if not demo_hold_scent or not demo_held_label or demo_held_label == "무향":
            return dict(demo_override) if isinstance(demo_override, dict) else {}
        return _apply_demo(demo_held_label, demo_held_confidence, announce=False)


def release_scent_hold() -> None:
    global demo_hold_scent, demo_held_label, demo_held_confidence
    with latest_lock:
        demo_hold_scent = False
        demo_held_label = None
        demo_held_confidence = None


def _scent_hold_blocks(raw_label: str | None) -> bool:
    """청정 전 유지를 다른 향·무향·시연 해제가 지우지 못하게 한다."""
    if not demo_hold_scent:
        return False
    if raw_label is None:
        return True
    resolved = _resolve_demo_label(raw_label) or str(raw_label)
    if resolved == "무향":
        return True
    if demo_held_label and resolved != demo_held_label:
        return True
    return False


def start_living_demo(
    raw_label: str,
    target: int | None = None,
    keep: bool = False,
    peak: int | None = None,
    owner: str | None = None,
    hold_at_peak: bool = False,
    start_level: int | None = None,
    initial_phase: str = "rise",
    from_button: bool = False,
    depart_enabled: bool = True,
) -> dict:
    global demo_generation, demo_owner, demo_from_button
    del target  # 저장해 둔 목표 퍼센트 대신 아래 곡선으로 올린다.
    label = _resolve_demo_label(raw_label)
    if not label:
        raise ValueError("지원하지 않는 향입니다")
    if _scent_hold_blocks(label):
        with latest_lock:
            current = dict(demo_override) if isinstance(demo_override, dict) else None
        return current or {"label": demo_held_label, "demo": True}

    channel = DEMO_SPRAY_CHANNEL.get(label)
    if channel:
        live = _live_spray_channel(channel)
        if live:
            channel = live
            label = DEMO_CHANNEL_LABEL[live]

    if keep:
        with latest_lock:
            current = dict(demo_override) if isinstance(demo_override, dict) else None
        if current and current.get("demo") and current.get("label") == label:
            return current

    bounds_start, bounds_peak = _demo_bounds()
    if isinstance(start_level, int):
        start = max(1, min(100, int(start_level)))
    else:
        start = bounds_start
    if peak is not None:
        bounds_peak = max(int(peak), start + 1 if start < 100 else start)
    peak = bounds_peak
    if owner not in ("vinegar", "scent"):
        owner = "vinegar" if hold_at_peak else "scent"
    if owner == "vinegar":
        hold_at_peak = True
    phase = initial_phase if initial_phase in ("rise", "fall", "peak") else "rise"
    depart = (
        depart_enabled
        and phase != "peak"
        and not hold_at_peak
        and (bool(channel) or label == "odor")
    )
    unscented = label == "무향"
    _demo_rise.clear()
    _demo_purify.clear()
    _demo_scent.clear()
    with latest_lock:
        if not unscented:
            demo_owner = owner
        demo_from_button = bool(from_button and label == "odor")
        demo_generation += 1
        generation = demo_generation
        entry = _apply_demo(label, None if unscented else start)

    if unscented:
        return entry

    _remember_demo_curve(label, start, owner)
    worker = threading.Thread(
        target=_run_demo_curve,
        args=(generation, label, start, peak, depart, channel, owner, hold_at_peak, phase),
        name="mqtt-demo-curve",
        daemon=True,
    )
    worker.start()
    if re.search(r"odor|악취|vinegar|식초", label, re.IGNORECASE):
        global _live_odor_active
        with latest_lock:
            _live_odor_active = True
    return entry


def start_odor_button() -> dict:
    """시연 악취 버튼: 와드가 63%를 보낸 것과 같은 출동이다."""
    global demo_generation, demo_owner, demo_from_button
    _demo_rise.clear()
    _demo_purify.clear()
    _demo_scent.clear()
    with latest_lock:
        demo_owner = "vinegar"
        demo_from_button = True
        demo_generation += 1
        entry = _apply_demo("악취", DEMO_ODOR_BUTTON_PERCENT, announce=False)
        _append_log_locked("demo", "[시연] 악취 버튼 — 63% 수신으로 보고 실제 출동과 같게")
    _nav_json(NAV_UI_URL, {"skipSprayDone": False}, "PUT")
    if not _depart_to_purify():
        append_log("demo", "[시연] 악취 버튼 — 출발하지 못했습니다")
    return entry


def follow_configured_scent(raw_label: str) -> dict:
    """LLM이 고른 향은 기억만 한다. 방 시연은 도착해 발향이 시작된 뒤에 켠다."""
    label = _resolve_demo_label(raw_label)
    channel = DEMO_SPRAY_CHANNEL.get(label or "")
    if not channel:
        raise ValueError("지원하지 않는 향입니다")
    _remember_spray_channel(channel)
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else None
    return current or {"label": DEMO_CHANNEL_LABEL[channel], "demo": False}


def signal_demo_scent(raw_label: str) -> dict | None:
    """악취가 15%가 된 뒤, 설정된 향으로 95~96%까지 올린 다음 70% 아래로 내린다."""
    global _demo_scent_name
    label = _resolve_demo_label(raw_label)
    if not label or label in ("odor", "무향"):
        return None
    channel = DEMO_SPRAY_CHANNEL.get(label)
    live = _live_spray_channel(channel) if channel else None
    if live:
        label = DEMO_CHANNEL_LABEL[live]
    _demo_scent_name = label
    _demo_scent.set()
    with latest_lock:
        return dict(demo_override) if isinstance(demo_override, dict) else None


def signal_demo_purify() -> dict | None:
    """악취 시연 중에 공기청정기가 켜지면 25초 동안 15%로 내린다. 다른 향은 건드리지 않는다."""
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else None
    if not current or not current.get("demo") or current.get("label") != "odor":
        return current
    _demo_purify.set()
    return current


def _run_odor_decline(generation: int, start: int, floor: int, seconds: float) -> None:
    """청정 시작 후 holdSec초는 유지, 이후 남은 시간 비율로 floor까지 내린다. 70% 출동은 하지 않는다."""
    ticks = max(1, int(round(seconds / DEMO_TICK_SEC)))
    hold_ticks = min(int(demo_hold_sec), max(0, ticks - 1))
    for _ in range(hold_ticks):
        time.sleep(DEMO_TICK_SEC)
        if generation != demo_generation or demo_owner != "vinegar":
            return
        with latest_lock:
            if generation != demo_generation:
                return
            _apply_demo("악취", start, announce=False)
    remain = max(1, ticks - hold_ticks)
    for i in range(1, remain + 1):
        time.sleep(DEMO_TICK_SEC)
        if generation != demo_generation or demo_owner != "vinegar":
            return
        level = start + (floor - start) * (i / remain)
        shown = max(floor, int(round(level)))
        with latest_lock:
            if generation != demo_generation:
                return
            _apply_demo("악취", shown, announce=(i == remain or i % 15 == 0))


def _run_scent_decline(generation: int, label: str, start: int, floor: int, seconds: float) -> None:
    """다른 향을 지울 때 holdSec초 유지 후, 남은 청정 시간 동안 13%까지 내린다."""
    ticks = max(1, int(round(seconds / DEMO_TICK_SEC)))
    hold_ticks = min(int(demo_hold_sec), max(0, ticks - 1))
    for _ in range(hold_ticks):
        time.sleep(DEMO_TICK_SEC)
        if generation != demo_generation:
            return
        with latest_lock:
            if generation != demo_generation:
                return
            _apply_demo(label, start, announce=False)
        _remember_demo_curve(label, start, "scent")
    remain = max(1, ticks - hold_ticks)
    for i in range(1, remain + 1):
        time.sleep(DEMO_TICK_SEC)
        if generation != demo_generation:
            return
        level = start + (floor - start) * (i / remain)
        shown = max(floor, int(round(level)))
        with latest_lock:
            if generation != demo_generation:
                return
            _apply_demo(label, shown, announce=False)
        _remember_demo_curve(label, shown, "scent")


def start_scent_decline(seconds: float = 30.0) -> dict:
    """설정된 향과 다른 향이 있을 때, 청정 시간 동안 그 퍼센트를 13%까지 내린다."""
    global demo_generation, demo_owner
    span = max(DEMO_TICK_SEC, float(seconds))
    release_scent_hold()
    _demo_rise.clear()
    _demo_purify.clear()
    _demo_scent.clear()
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else {}
        label = str(current.get("label") or "")
        raw = current.get("confidence")
        try:
            start = int(round(float(raw)))
        except (TypeError, ValueError):
            start = DEMO_ODOR_DECLINE_FLOOR
        start = max(0, min(100, start))
        floor = min(start, DEMO_ODOR_DECLINE_FLOOR)
        demo_owner = "scent"
        demo_generation += 1
        generation = demo_generation
        if label not in DEMO_SPRAY_CHANNEL:
            entry = dict(current)
        else:
            entry = _apply_demo(label, start, announce=False)
            _append_log_locked(
                "demo",
                f"[시연] 청정 {span:.0f}초 — {label} {start}% {int(demo_hold_sec)}초 유지 후 {floor}%까지",
            )
    if label in DEMO_SPRAY_CHANNEL:
        threading.Thread(
            target=_run_scent_decline,
            args=(generation, label, start, floor, span),
            name="mqtt-scent-decline",
            daemon=True,
        ).start()
    return entry


def start_odor_decline(seconds: float = 30.0) -> dict:
    """악취 시연 버튼이 켠 숫자만 30초 동안 13%까지 내린다."""
    global demo_generation, demo_owner, demo_from_button
    span = max(DEMO_TICK_SEC, float(seconds))
    _demo_rise.clear()
    _demo_purify.clear()
    _demo_scent.clear()
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else None
        raw = current.get("confidence") if isinstance(current, dict) else None
        start = raw if isinstance(raw, int) else DEMO_ODOR_DECLINE_FLOOR
        start = max(0, min(100, start))
        floor = min(start, DEMO_ODOR_DECLINE_FLOOR)
        demo_owner = "vinegar"
        demo_from_button = True
        demo_generation += 1
        generation = demo_generation
        entry = _apply_demo("악취", start, announce=False)
        _append_log_locked(
            "demo",
            f"[시연] 청정 {span:.0f}초 — 악취 {start}% {int(demo_hold_sec)}초 유지 후 {floor}%까지 하강",
        )
    worker = threading.Thread(
        target=_run_odor_decline,
        args=(generation, start, floor, span),
        name="mqtt-odor-decline",
        daemon=True,
    )
    worker.start()
    return entry


def apply_odor_percent(shown: int, force: bool = False) -> dict:
    """청정 중 악취 %를 시간 비율로 내린다. vinegar 시연이거나 force 이면 화면을 갱신한다."""
    global demo_owner
    shown = max(0, min(100, int(shown)))
    with latest_lock:
        allow = (
            force
            or demo_from_button
            or demo_owner == "vinegar"
            or (isinstance(demo_override, dict) and _entry_is_malodor(demo_override))
        )
        if not allow:
            return dict(demo_override) if isinstance(demo_override, dict) else {}
        demo_owner = "vinegar"
        return _apply_demo("악취", shown, announce=False)


def claim_demo_owner(owner: str, confidence: int | None = None) -> dict:
    """식초·향 시연 중 하나만 곡선을 움직인다.

    와드 MQTT로 받은 악취 퍼센트는 화면에서 바꾸지 않는다.
    출동 중 70% 하강만 멈추고, 퍼센트는 와드가 보낸 값을 그대로 둔다.
    """
    global demo_generation, demo_owner, demo_from_button
    if owner not in ("vinegar", "scent"):
        raise ValueError("owner 는 vinegar 또는 scent")
    if owner == "vinegar":
        release_scent_hold()
    _demo_rise.clear()
    _demo_purify.clear()
    _demo_scent.clear()
    with latest_lock:
        demo_owner = owner
        if isinstance(confidence, int):
            demo_from_button = False
        demo_generation += 1
        if owner == "vinegar":
            shown = confidence if isinstance(confidence, int) else None
            if shown is None and isinstance(demo_override, dict) and _entry_is_malodor(demo_override):
                value = demo_override.get("confidence")
                if isinstance(value, int):
                    shown = value
            entry = _apply_demo("악취", shown, announce=False)
            text = f"[시연] 식초 시연이 화면을 악취로 고정"
            if isinstance(shown, int):
                text += f" {shown}%"
            _append_log_locked("demo", text)
            return entry
        _append_log_locked("demo", "[시연] 향 시연이 화면을 가져감")
        return dict(demo_override) if isinstance(demo_override, dict) else {}


def release_vinegar_to_scent() -> dict | None:
    """식초 시연이 97%까지 끝난 뒤에만 70% 하강을 시작한다."""
    global demo_owner
    with latest_lock:
        if demo_owner != "vinegar":
            return dict(demo_override) if isinstance(demo_override, dict) else None
        current = dict(demo_override) if isinstance(demo_override, dict) else None
    label = (current or {}).get("label")
    level = (current or {}).get("confidence")
    if label in DEMO_SPRAY_CHANNEL and isinstance(level, int) and level > demo_fall_to:
        append_log(
            "demo",
            f"[시연] 식초 시연 끝 — {label} {level}%에서 {demo_fall_to}% 하강 시작",
        )
        return start_living_demo(
            label,
            peak=level,
            owner="scent",
            start_level=level,
            initial_phase="fall",
        )
    with latest_lock:
        demo_owner = "scent"
        _append_log_locked(
            "demo",
            f"[시연] 식초 시연 끝 — {demo_fall_to}% 하강은 아직 시작하지 않음",
        )
        return dict(demo_override) if isinstance(demo_override, dict) else None


def signal_demo_rise(
    raw_label: str | None,
    peak: int | None = None,
    owner: str | None = None,
    hold: bool = False,
    start_level: int | None = None,
) -> dict | None:
    """분사가 시작되면 내려가던 곡선을 끊고, 지금 숫자에서 목표까지 다시 올린다."""
    global _demo_rise_peak
    if peak is not None:
        _demo_rise_peak = max(1, min(100, int(peak)))
    else:
        _demo_rise_peak = None
    label = None
    if raw_label:
        key = str(raw_label).strip().lower()
        label = DEMO_LABELS.get(key) or DEMO_LABELS.get(key.replace(" ", ""))
        if not label:
            raise ValueError("지원하지 않는 향입니다")
    if owner not in ("vinegar", "scent"):
        owner = "vinegar" if hold else (demo_owner or "scent")
    with latest_lock:
        current = dict(demo_override) if isinstance(demo_override, dict) else None
        if demo_owner == "vinegar" and owner != "vinegar":
            _append_log_locked("demo", "[시연] 식초 시연 중이라 향 상승은 보류")
            return current
        level = current.get("confidence") if isinstance(current, dict) else None
    if isinstance(level, float) and level == int(level):
        level = int(level)
    if not isinstance(level, int):
        level = None
    if isinstance(start_level, int):
        level = max(1, min(100, int(start_level)))
    if not label or label == "무향":
        if isinstance(current, dict) and current.get("label") in DEMO_SPRAY_CHANNEL:
            label = str(current.get("label"))
        else:
            return current
    return start_living_demo(
        label,
        peak=_demo_rise_peak,
        owner=owner,
        hold_at_peak=hold or owner == "vinegar",
        start_level=level,
    )


def _trigger_odor_tts() -> None:
    global _odor_tts_generation
    with _odor_tts_lock:
        _odor_tts_generation += 1
        tts_gen = _odor_tts_generation
    threading.Thread(
        target=_announce_living_odor,
        args=(tts_gen,),
        name="mqtt-odor-tts",
        daemon=True,
    ).start()


def _note_live_odor(is_odor: bool) -> bool:
    global _live_odor_active
    if not is_odor:
        _live_odor_active = False
        return False
    if _live_odor_active:
        return False
    _live_odor_active = True
    return True


def _speak_tts(text: str) -> bool:
    try:
        req = urllib.request.Request(
            TTS_URL,
            data=json.dumps({"text": text}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=3).read()
        return True
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"[mqtt-bridge] TTS 실패: {exc}", file=sys.stderr)
        return False


def _stop_tts() -> None:
    try:
        req = urllib.request.Request(TTS_STOP_URL, data=b"{}", method="POST")
        urllib.request.urlopen(req, timeout=2).read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return


def _announce_living_odor(tts_gen: int) -> None:
    if tts_gen != _odor_tts_generation:
        return
    _stop_tts()
    if tts_gen != _odor_tts_generation:
        return
    lines = (
        ODOR_DEPART,
    )
    for text in lines:
        if tts_gen != _odor_tts_generation:
            return
        if not _speak_tts(text):
            return


def _resume_patrol() -> None:
    """시연 취소는 복귀·대기·발향 중이어도 정찰로 되돌린다."""
    try:
        req = urllib.request.Request(
            NAV_CANCEL_URL,
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            body = response.read().decode("utf-8")
        result = json.loads(body) if body else {}
        ok = bool(result.get("ok"))
        detail = "" if ok else f" ({result.get('error') or '실패'})"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        print(f"[mqtt-bridge] 시연 취소 후 정찰 복귀 실패: {exc}", file=sys.stderr)
        ok = False
        detail = ""
    append_log("demo", "[시연] 정찰로 복귀" if ok else f"[시연] 정찰 복귀 실패{detail}")


def clear_living_demo() -> None:
    global demo_generation, demo_override, demo_owner, demo_from_button, latest
    if demo_hold_scent:
        restore_held_scent()
        return
    with latest_lock:
        was_demo = demo_override is not None or any(
            isinstance(rooms.get(room_id), dict) and rooms[room_id].get("demo")
            for room_id in LIVING_ROOM_IDS
        )
        demo_generation += 1
        demo_owner = None
        demo_from_button = False
        demo_override = None
        live = None
        for key in ("live:default", "live:room_1", "live:room1"):
            entry = rooms.get(key)
            if entry and not entry.get("demo"):
                live = dict(entry)
                live["demo"] = False
                break
        if live:
            latest = live
            for room_id in LIVING_ROOM_IDS:
                copied = dict(live)
                copied["room_id"] = room_id
                rooms[room_id] = copied
        else:
            if isinstance(latest, dict):
                latest = {**latest, "demo": False}
            for room_id in LIVING_ROOM_IDS:
                entry = rooms.get(room_id)
                if isinstance(entry, dict):
                    rooms[room_id] = {**entry, "demo": False}
        if was_demo:
            _append_log_locked("demo", "[시연] 해제")
    _forget_demo_curve()
    _stop_tts()
    threading.Thread(target=_resume_patrol, name="demo-cancel-patrol", daemon=True).start()


def snapshot_air_quality():
    with latest_lock:
        snapshot = dict(latest)
        room_snapshot = {key: dict(value) for key, value in rooms.items()}
        logs = [
            item
            for item in event_logs
            if item.get("kind") in {"mqtt", "demo", "arduino"}
        ]
        priority = mqtt_priority
        armed = isinstance(demo_override, dict)
        demo_label = demo_override.get("label") if armed else None
        scripting = _script_holding_locked()
        button = bool(demo_from_button)
        if _mqtt_priority_holds_locked():
            live = _pick_live_living_locked()
            if live:
                live["demo"] = False
                snapshot.update(live)
                for room_id in LIVING_ROOM_IDS:
                    copied = dict(live)
                    copied["room_id"] = room_id
                    copied["demo"] = False
                    room_snapshot[room_id] = copied
            else:
                if snapshot.get("demo"):
                    snapshot.update(
                        {
                            "raw": None,
                            "label": None,
                            "confidence": None,
                            "is_orange": False,
                            "tone": "unknown",
                            "demo": False,
                        }
                    )
                for room_id in LIVING_ROOM_IDS:
                    entry = room_snapshot.get(room_id)
                    if isinstance(entry, dict) and entry.get("demo"):
                        room_snapshot.pop(room_id, None)
        elif demo_override:
            entry = dict(demo_override)
            snapshot.update(entry)
            for room_id in LIVING_ROOM_IDS:
                copied = dict(entry)
                copied["room_id"] = room_id
                room_snapshot[room_id] = copied
    return snapshot, room_snapshot, logs, priority, armed, demo_label, scripting, button


def _broker_tag(userdata) -> str:
    if isinstance(userdata, dict):
        return str(userdata.get("tag") or userdata.get("broker") or "main")
    return "main"


def on_connect(client, userdata, flags, rc) -> None:
    global mqtt_connected, mqtt_error

    tag = _broker_tag(userdata)
    if rc == 0:
        mqtt_brokers_up.add(tag)
        mqtt_connected = True
        mqtt_error = None
        client.subscribe(MQTT_TOPIC)
        print(f"[mqtt-bridge] 구독: {MQTT_TOPIC} ({tag})", file=sys.stderr)
        if WARD_TOPIC:
            client.subscribe(WARD_TOPIC)
            print(f"[mqtt-bridge] 구독: {WARD_TOPIC} ({tag}, 시연 탭 로그)", file=sys.stderr)
        return

    mqtt_brokers_up.discard(tag)
    mqtt_connected = bool(mqtt_brokers_up)
    mqtt_error = f"MQTT 연결 실패 (rc={rc}, {tag})"
    print(f"[mqtt-bridge] {mqtt_error}", file=sys.stderr)


_retry_log_at: dict[str, float] = {}


def _log_retry(tag: str, message: str) -> None:
    now = time.monotonic()
    last = _retry_log_at.get(tag, 0.0)
    if last and now - last < 30:
        return
    _retry_log_at[tag] = now
    print(message, file=sys.stderr)


def on_connect_fail(client, userdata) -> None:
    global mqtt_connected, mqtt_error

    tag = _broker_tag(userdata)
    mqtt_brokers_up.discard(tag)
    mqtt_connected = bool(mqtt_brokers_up)
    mqtt_error = f"MQTT 연결 실패, 재시도 중 ({tag})"
    _log_retry(tag, f"[mqtt-bridge] {mqtt_error}")


def on_disconnect(client, userdata, rc) -> None:
    global mqtt_connected, mqtt_error

    tag = _broker_tag(userdata)
    mqtt_brokers_up.discard(tag)
    mqtt_connected = bool(mqtt_brokers_up)
    if rc != 0:
        mqtt_error = f"MQTT 연결 끊김, 재시도 중 (rc={rc}, {tag})"
        _log_retry(tag, f"[mqtt-bridge] {mqtt_error}")


def _ward_batt_text(d: dict) -> str:
    """와드 배터리 (11/15 펌웨어부터). 전압으로 어림한 % — 3.6V 아래면 충전 경고."""
    v = d.get("batt_v")
    if not isinstance(v, (int, float)) or v < 0:
        return ""
    warn = " ⚠ 충전 필요" if v < 3.6 else ""
    return f" · 배터리 {v:.2f}V ({d.get('batt_pct')}%){warn}"


def _ward_log_text(topic: str, payload: str) -> str:
    """와드 판정 JSON → 한 줄. 예: ward-01 · 악취(식초) · 세기 40% · 표 8/8 · 청정기 ON ◀ 출동"""
    try:
        d = json.loads(payload)
    except ValueError:
        return payload[:160]
    parts = topic.split("/")
    ward = str(d.get("device_id") or (parts[1] if len(parts) > 1 else "ward"))
    state = str(d.get("state") or "")
    head = WARD_STATE_KO.get(state, state)
    if state == "WARMUP":
        return f"{ward} · {head} (켜진 지 {d.get('uptime_s')}초)" + _ward_batt_text(d)
    name = WARD_LABEL_KO.get(str(d.get("label") or ""), "")
    if name and state == "SCENT":
        head += f"({name} 추정)"
    elif name and state == "MALODOR":
        head += f"({name})"
    text = f"{ward} · {head}"
    if d.get("strength_pct") is not None:
        text += f" · 세기 {d.get('strength_pct')}%"
    elif d.get("mag") is not None:
        text += f" · 세기 {float(d.get('mag')):.2f}"
    if d.get("votes") is not None:
        text += f" · 표 {d.get('votes')}/{d.get('n')}"
    if d.get("purifier") == "on":
        text += " · 청정기 ON"
    if d.get("spraying"):
        sp = str(d.get("spraying"))
        text += f" · 뿌리는 향 {WARD_SCENT_KO.get(sp.lower(), sp)}"
    if d.get("event") == "ON":
        text += " ◀ 출동"
    elif d.get("event") == "OFF":
        text += " ◀ 회복"
    return text + _ward_batt_text(d)


def on_message(client, userdata, msg) -> None:
    global latest

    payload = msg.payload.decode("utf-8", errors="replace")
    if msg.topic.endswith("/inference_ward"):
        global ward_rx_monotonic, ward_rx_state, ward_rx_label
        try:
            ward_body = json.loads(payload)
        except ValueError:
            ward_body = {}
        with latest_lock:
            ward_rx_monotonic = time.monotonic()
            ward_rx_state = str(ward_body.get("state") or "")
            ward_rx_label = str(ward_body.get("label") or "")
        append_log("mqtt", _ward_log_text(msg.topic, payload))
        return
    parsed = parse_payload(payload)
    room_id = room_id_from_topic(msg.topic)
    stamp = datetime.now(timezone.utc).isoformat()
    entry = {
        **parsed,
        "room_id": room_id,
        "topic": msg.topic,
        "received_at": stamp,
    }
    is_odor = parsed.get("tone") == "odor"
    start_tts = False

    with latest_lock:
        _append_log_locked("mqtt", payload)
        if room_id in LIVING_ROOM_IDS:
            rooms[f"live:{room_id}"] = entry
        # 시연 + MQTT 우선: 악취만 화면을 덮는다. 우리 향 3종은 시연 값을 유지한다.
        keep_demo = bool(demo_override) and room_id in LIVING_ROOM_IDS and (
            demo_owner in ("vinegar", "scent")
            or _script_holding_locked()
            or not mqtt_priority
            or not is_odor
        )
        if keep_demo:
            print(f"[mqtt-bridge] ← [{room_id}] {payload} (시연 중 유지)", file=sys.stderr)
        else:
            rooms[room_id] = entry
            latest = dict(entry)
            if demo_override and room_id in LIVING_ROOM_IDS:
                print(f"[mqtt-bridge] ← [{room_id}] {payload} (MQTT 우선)", file=sys.stderr)
            else:
                print(f"[mqtt-bridge] ← [{room_id}] {payload}", file=sys.stderr)
        if room_id in LIVING_ROOM_IDS:
            start_tts = _note_live_odor(is_odor)

    if start_tts:
        print("[mqtt-bridge] 악취 TTS 안내", file=sys.stderr)
        _trigger_odor_tts()


def _run_mqtt_client(broker: str, tag: str) -> None:
    global mqtt_error

    if mqtt is None:
        mqtt_error = "paho-mqtt 미설치 (pip install paho-mqtt)"
        print(f"[mqtt-bridge] {mqtt_error}", file=sys.stderr)
        return

    # 동일 client_id 중복 시 HiveMQ가 한쪽을 끊음 → pid·브로커로 고유화
    client = mqtt.Client(
        client_id=f"Dashboard_MQTT_Bridge_{os.getpid()}_{tag}",
        protocol=mqtt.MQTTv311,
    )
    client.user_data_set({"broker": broker, "tag": tag})
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.tls_set(cert_reqs=ssl.CERT_NONE)
    client.tls_insecure_set(True)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    # DNS가 부팅 직후 실패해도 connect()에서 스레드가 죽지 않게 비동기 연결 + 백오프
    client.reconnect_delay_set(min_delay=2, max_delay=30)
    client.connect_async(broker, MQTT_PORT, keepalive=60)
    client.loop_forever(retry_first_connection=True)


def start_mqtt_client() -> None:
    global mqtt_error
    if not MQTT_BROKER:
        mqtt_error = "MQTT_BROKER 환경 변수가 설정되지 않았습니다 (.env.local 확인)"
        print(f"[mqtt-bridge] {mqtt_error}", file=sys.stderr)
        return

    brokers = [(MQTT_BROKER, "main")]
    if MQTT_BROKER_LAVENDER and MQTT_BROKER_LAVENDER != MQTT_BROKER:
        brokers.append((MQTT_BROKER_LAVENDER, "lavender"))

    for broker, tag in brokers[1:]:
        worker = threading.Thread(
            target=_run_mqtt_client,
            args=(broker, tag),
            name=f"mqtt-{tag}",
            daemon=True,
        )
        worker.start()

    _run_mqtt_client(*brokers[0])


class MqttBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/mqtt/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "connected": mqtt_connected,
                    "topic": MQTT_TOPIC,
                    "broker": MQTT_BROKER,
                    "error": mqtt_error,
                },
            )
            return

        if self.path == "/api/mqtt/air-quality":
            snapshot, room_snapshot, logs, priority, armed, demo_label, scripting, button = snapshot_air_quality()
            self._send_json(
                200,
                {
                    "ok": True,
                    "connected": mqtt_connected or bool(snapshot.get("demo")),
                    "mqtt_connected": mqtt_connected,
                    "mqtt_priority": priority,
                    "demo_armed": armed,
                    "demo_label": demo_label,
                    "demo_script": scripting,
                    "demo_button": button,
                    "demo_timing": demo_timing_snapshot(),
                    "scent_hold": demo_hold_scent,
                    "held_label": demo_held_label,
                    "held_confidence": demo_held_confidence,
                    "error": mqtt_error,
                    "rooms": room_snapshot,
                    "logs": logs,
                    **snapshot,
                },
            )
            return

        self._send_json(404, {"ok": False})

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/mqtt/priority":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._send_json(400, {"ok": False, "error": "잘못된 JSON입니다"})
                return
            enabled = payload.get("enabled")
            if enabled is None:
                enabled = payload.get("mqttPriority")
            if not isinstance(enabled, bool):
                self._send_json(400, {"ok": False, "error": "enabled 가 필요합니다"})
                return
            current = set_mqtt_priority(enabled)
            self._send_json(200, {"ok": True, "mqtt_priority": current})
            return

        if self.path not in {"/api/mqtt/demo-scent", "/api/mqtt/air-quality/demo"}:
            self._send_json(404, {"ok": False})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send_json(400, {"ok": False, "error": "잘못된 JSON입니다"})
            return

        label = payload.get("label")
        if isinstance(payload.get("timing"), dict):
            saved = set_demo_timing(payload["timing"])
            self._send_json(200, {"ok": True, "timing": saved})
            return
        if payload.get("holdScent"):
            entry = hold_current_scent()
            self._send_json(200, {"ok": True, "holdScent": True, **entry})
            return
        if payload.get("restoreHold"):
            entry = restore_held_scent()
            self._send_json(200, {"ok": True, "restoreHold": True, **entry})
            return
        if payload.get("releaseHold"):
            release_scent_hold()
            if set(payload.keys()) <= {"releaseHold"}:
                self._send_json(200, {"ok": True, "releaseHold": True})
                return
        note = payload.get("note")
        if isinstance(note, str) and note.strip():
            kind = str(payload.get("kind") or "demo")
            if kind not in ("demo", "mqtt", "arduino"):
                kind = "demo"
            append_log(kind, note.strip()[:180])
            if not (set(payload.keys()) - {"note", "kind"}):
                self._send_json(200, {"ok": True, "note": True})
                return
        if payload.get("odorPercent") is not None:
            try:
                shown = int(round(float(payload.get("odorPercent"))))
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "odorPercent 가 필요합니다"})
                return
            shown = max(0, min(100, shown))
            entry = apply_odor_percent(shown, force=payload.get("owner") == "vinegar")
            self._send_json(200, {"ok": True, "odorPercent": shown, **(entry or {})})
            return
        if payload.get("releaseOwner") == "vinegar":
            entry = release_vinegar_to_scent()
            self._send_json(200, {"ok": True, "demo": True, "owner": "scent", **(entry or {})})
            return
        if payload.get("scentDecline"):
            try:
                seconds = float(payload.get("seconds") or demo_purify_sec)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "seconds 가 필요합니다"})
                return
            entry = start_scent_decline(seconds)
            self._send_json(200, {"ok": True, "demo": True, "scentDecline": True, **entry})
            return
        if payload.get("odorDecline"):
            try:
                seconds = float(payload.get("seconds") or 30)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "seconds 가 필요합니다"})
                return
            entry = start_odor_decline(seconds)
            if payload.get("scriptSec") is not None:
                try:
                    arm_demo_script(float(payload.get("scriptSec")))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "scriptSec 가 필요합니다"})
                    return
            self._send_json(200, {"ok": True, "demo": True, "odorDecline": True, **entry})
            return
        if payload.get("claimOnly") and payload.get("owner") in ("vinegar", "scent"):
            raw_conf = payload.get("confidence")
            conf = None
            if payload.get("owner") == "vinegar" and raw_conf is not None:
                try:
                    conf = int(float(raw_conf))
                except (TypeError, ValueError):
                    conf = None
            try:
                entry = claim_demo_owner(str(payload.get("owner")), confidence=conf)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            if payload.get("scriptSec") is not None:
                try:
                    arm_demo_script(float(payload.get("scriptSec")))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "scriptSec 가 필요합니다"})
                    return
            self._send_json(200, {"ok": True, "demo": True, "owner": payload.get("owner"), **entry})
            return
        if payload.get("scriptSec") is not None:
            try:
                arm_demo_script(float(payload.get("scriptSec")))
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error": "scriptSec 가 필요합니다"})
                return
            if payload.get("scriptOnly"):
                self._send_json(200, {"ok": True, "demo_script": float(payload.get("scriptSec")) > 0})
                return
        if payload.get("scentRise"):
            entry = signal_demo_scent("" if label is None else str(label))
            if not entry:
                self._send_json(200, {"ok": True, "demo": False})
                return
            self._send_json(200, {"ok": True, "demo": True, "scentRise": True, **entry})
            return
        if payload.get("purify"):
            entry = signal_demo_purify()
            if not entry:
                self._send_json(200, {"ok": True, "demo": False})
                return
            self._send_json(200, {"ok": True, "demo": True, "purify": True, **entry})
            return
        if payload.get("rise"):
            raw_peak = payload.get("peak")
            try:
                peak_n = int(raw_peak) if raw_peak is not None else None
            except (TypeError, ValueError):
                peak_n = None
            raw_owner = payload.get("owner")
            owner = raw_owner if raw_owner in ("vinegar", "scent") else None
            raw_start = payload.get("start")
            start_n = None
            if raw_start is not None:
                try:
                    start_n = int(round(float(raw_start)))
                except (TypeError, ValueError):
                    start_n = None
            try:
                entry = signal_demo_rise(
                    None if label is None else str(label),
                    peak=peak_n,
                    owner=owner,
                    hold=bool(payload.get("hold")),
                    start_level=start_n,
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            if not entry:
                self._send_json(200, {"ok": True, "demo": False})
                return
            self._send_json(200, {"ok": True, "demo": True, "rise": True, **entry})
            return
        if payload.get("follow"):
            try:
                entry = follow_configured_scent("" if label is None else str(label))
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            self._send_json(200, {"ok": True, "demo": True, "follow": True, **(entry or {})})
            return

        if label is None or str(label).strip().lower() in {"", "off", "clear", "live", "real"}:
            clear_living_demo()
            self._send_json(200, {"ok": True, "cleared": True})
            return

        if bool(payload.get("button")) and _resolve_demo_label(str(label)) == "odor":
            entry = start_odor_button()
            self._send_json(200, {"ok": True, "demo": True, **entry})
            return

        target = payload.get("target")
        if target is None:
            target = payload.get("intensity")
        try:
            target_n = int(float(target)) if target is not None else 54
        except (TypeError, ValueError):
            target_n = 54
        start_level = None
        phase = "rise"
        if payload.get("start") is not None:
            try:
                start_level = int(float(payload.get("start")))
            except (TypeError, ValueError):
                start_level = None
        if payload.get("phase") in ("rise", "fall", "peak"):
            phase = str(payload.get("phase"))
        raw_owner = payload.get("owner")
        owner = raw_owner if raw_owner in ("vinegar", "scent") else None
        try:
            entry = start_living_demo(
                str(label),
                target_n,
                keep=bool(payload.get("keep")),
                peak=start_level if phase == "fall" and start_level else None,
                owner=owner,
                start_level=start_level,
                initial_phase=phase,
                from_button=bool(payload.get("button")),
            )
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        self._send_json(200, {"ok": True, "demo": True, **entry})


DEMO_CURVE_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".demo-curve-state.json")
_demo_saved_key: tuple | None = None


def _remember_demo_curve(
    label: str,
    confidence: int | None,
    owner: str | None,
    phase: str | None = None,
) -> None:
    """설정한 향 숫자를 파일에 남긴다. 서버가 다시 켜져도 무향으로 풀리지 않게 한다."""
    global _demo_saved_key
    if label not in DEMO_SPRAY_CHANNEL or not isinstance(confidence, int):
        return
    phase_name = phase if phase in ("rise", "fall", "peak", "hold", "clear") else "hold"
    key = (label, int(confidence), owner or "scent", phase_name)
    if key == _demo_saved_key:
        return
    _demo_saved_key = key
    payload = {
        "label": label,
        "confidence": int(confidence),
        "owner": owner or "scent",
        "phase": phase_name,
        "at": time.time(),
    }
    try:
        temporary = DEMO_CURVE_STATE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temporary, DEMO_CURVE_STATE)
    except OSError as exc:
        print(f"[mqtt-bridge] 향 곡선 저장 실패: {exc}", file=sys.stderr)


def _forget_demo_curve() -> None:
    global _demo_saved_key
    _demo_saved_key = None
    try:
        os.remove(DEMO_CURVE_STATE)
    except FileNotFoundError:
        return
    except OSError as exc:
        print(f"[mqtt-bridge] 향 곡선 삭제 실패: {exc}", file=sys.stderr)


def _fragrance_misting() -> bool:
    """아두이노 발향이 켜져 있으면 True. 주행 상태보다 먼저 본다."""
    try:
        with urllib.request.urlopen(FRAGRANCE_STATE_URL, timeout=1.5) as response:
            body = json.loads(response.read().decode("utf-8"))
        state = body.get("state") if isinstance(body, dict) else None
        if not isinstance(state, dict):
            return False
        if state.get("fragranceOn") or state.get("fragranceDiffusing"):
            return True
        channels = state.get("fragranceChannels")
        return isinstance(channels, dict) and any(bool(v) for v in channels.values())
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, TypeError):
        return False


def _restore_blocked_by_live_show() -> str | None:
    """발향·청정·이동 중이면 재시작 복원이 그 작업을 끊지 않게 막는다."""
    if _fragrance_misting():
        return "발향 중"
    state = _ui_nav_state()
    if state is None:
        return None
    phase = str((state.get("arrivalSequence") or {}).get("phase") or "")
    if phase in ("purify", "unscented", "spray"):
        return f"도착 시연({phase}) 중"
    if state.get("isNavigating") or state.get("missionPhase") == "return":
        return "이동 중"
    if state.get("fragranceOn") or state.get("fragranceDiffusing"):
        return "발향 중"
    channels = state.get("fragranceChannels")
    if isinstance(channels, dict) and any(bool(v) for v in channels.values()):
        return "발향 중"
    return None


def _hold_demo_percent(label: str, level: int, note: str) -> None:
    """곡선(하강)을 다시 켜지 않고 숫자만 화면에 둔다."""
    global demo_owner, demo_generation
    with latest_lock:
        demo_owner = "scent"
        demo_generation += 1
        _apply_demo(label, level, announce=False)
        _append_log_locked("demo", note)
    _remember_demo_curve(label, level, "scent", phase="hold")


def restore_saved_demo_curve() -> None:
    """브리지가 다시 켜지면 마지막 향 퍼센트를 이어 보여 준다.

    발향·상승 중에는 하강을 절대 다시 걸지 않는다. 출동도 다시 걸지 않는다.
    """
    try:
        with open(DEMO_CURVE_STATE, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    label = str(data.get("label") or "")
    if label not in DEMO_SPRAY_CHANNEL:
        return
    owner = str(data.get("owner") or "scent")
    if owner == "vinegar":
        append_log("demo", "[시연] 연결 복구 — 식초 시연 숫자는 복원하지 않음")
        return
    try:
        level = int(data.get("confidence"))
        saved_at = float(data.get("at") or 0)
    except (TypeError, ValueError):
        return
    if time.time() - saved_at > 30 * 60:
        return
    level = max(1, min(100, level))
    saved_phase = str(data.get("phase") or "hold")
    blocked = _restore_blocked_by_live_show()
    # 발향·도착 시연이 돌 때는 화면·곡선에 손대지 않는다.
    # (숫자만 유지하려다 generation 이 올라가 상승이 끊기고, 분무만 남는 문제가 있었다.)
    if blocked:
        append_log(
            "demo",
            f"[시연] 연결 복구 — {blocked}이라 시연 숫자는 건드리지 않음 (도착 순서가 이어감)",
        )
        return
    if saved_phase in ("rise", "peak", "hold", "clear"):
        _hold_demo_percent(
            label,
            level,
            f"[시연] 연결 복구 — 저장 단계 {saved_phase}이라 {label} {level}% 숫자만 유지 (하강 안 함)",
        )
        return
    if level < 13:
        append_log("demo", "[시연] 연결 복구 — 13% 아래라 무향")
        _forget_demo_curve()
        start_living_demo("무향")
        return
    append_log(
        "demo",
        f"[시연] 연결 복구 — {label} {level}%에서 숫자만 이어 내림 (출동 없음)",
    )
    start_living_demo(
        label,
        peak=level,
        owner="scent",
        start_level=level,
        initial_phase="fall",
        depart_enabled=False,
    )


def main() -> None:
    restore_saved_demo_curve()
    mqtt_thread = threading.Thread(target=start_mqtt_client, daemon=True)
    mqtt_thread.start()

    server = ThreadingHTTPServer(("127.0.0.1", PORT), MqttBridgeHandler)
    print(
        f"[mqtt-bridge] http://127.0.0.1:{PORT} ← mqtt://{MQTT_BROKER}:{MQTT_PORT}/{MQTT_TOPIC}",
        file=sys.stderr,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()

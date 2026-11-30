#!/usr/bin/env python3
"""NVIDIA NIM Llama API → 향 추천 HTTP 브리지 + 규칙 검증 + MQTT 제어."""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover
    mqtt = None  # type: ignore

PORT = int(os.environ.get("LLM_BRIDGE_PORT", "5176"))
NIM_BASE_URL = os.environ.get(
    "NIM_BASE_URL", "https://integrate.api.nvidia.com/v1"
).rstrip("/")
NIM_MODEL = os.environ.get("NIM_MODEL", "google/gemma-4-31b-it")
if NIM_MODEL in {
    "meta/llama-3.1-8b-instruct",
    "meta/llama-3.1-70b-instruct",
    "meta/llama-3.2-3b-instruct",
    "nvidia/nemotron-3-nano-30b-a3b",
}:
    NIM_MODEL = "google/gemma-4-31b-it"
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "")

MQTT_BROKER = os.environ.get("MQTT_BROKER", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "8883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
MQTT_CONTROL_TOPIC = os.environ.get(
    "MQTT_CONTROL_TOPIC", "device/fragrance/command"
)

MAX_DURATION_SECONDS = 60
MAX_CONTINUOUS_SPRAY_SECONDS = 30
MIN_COOLDOWN_SECONDS = 120
MIN_CARTRIDGE_PERCENT = 10

RECIPES_PATH = Path(__file__).with_name("scent_recipes.json")

mqtt_client = None
mqtt_connected = False
mqtt_error: str | None = None
mqtt_lock = threading.Lock()
_last_recipe_id: str | None = None


def load_recipes() -> list[dict]:
    with RECIPES_PATH.open(encoding="utf-8") as fp:
        return json.load(fp)


def recipe_by_id(recipe_id: str) -> dict | None:
    for recipe in load_recipes():
        if recipe["id"] == recipe_id:
            return recipe
    return None


def build_system_prompt(recipes: list[dict]) -> str:
    catalog = json.dumps(
        [
            {
                "id": r["id"],
                "name": r["displayName"],
                "tags": r["tags"],
                "description": r["description"],
            }
            for r in recipes
        ],
        ensure_ascii=False,
    )

    return f"""당신은 실내 향기 추천 AI입니다.

기준은 사용자_말에 실제로 적힌 단어뿐입니다. 시간, 날씨, 온도, 습도, 공기질은 알 수 없습니다. 추측해서 고르지 마세요.
확인 질문(어떠세요, 이걸로 하실래요)은 하지 마세요.
사용자_말에 없는 장면이나 기분을 사용자가 말했다고 쓰지 마세요.

## 우선순위
1. 사용자_말에 아래 단어가 있으면 그 향을 고르세요.
   - 꽃, 꽃밭, 정원, 라벤더, 쉬고, 피곤, 따뜻, 차분, 포근 → Lavender(R002)
   - 페퍼민트, 민트, 시원, 상쾌, 집중, 머리, 맑게, 숲 → Mint(R001)
   - 오렌지, 귤, 레몬, 자몽, 상큼, 활력, 기분 → Orange(R003)
2. 위 단어가 없으면 말한 내용의 분위기에 가장 가까운 향 하나를 고르세요.

## 규칙
- 반드시 아래 등록된 레시피 중 하나의 recipe_id만 선택하세요.
- 세 가지를 나열하며 고르라고 하지 마세요.
- intensity는 1~3 정수. 세기를 안 말하면 2.
- duration_seconds는 5~30 정수.
- reason은 반드시 ok 만 쓰세요. 이유 문장은 서버가 사용자_말을 그대로 넣어서 만듭니다.
- 확인 질문은 넣지 마세요.

## 등록된 레시피
{catalog}

## 응답 형식 (JSON만, 다른 텍스트 금지)
{{
  "recipe_id": "R001",
  "intensity": 2,
  "duration_seconds": 15,
  "reason": "ok"
}}"""


def build_user_prompt(payload: dict) -> str:
    return json.dumps(
        {
            "지시": "사용자_말에 적힌 단어만 보고 recipe_id를 고르세요. 사용자_말에 없는 장면은 만들지 마세요. reason은 ok 만 쓰세요.",
            "사용자_말": _user_spoken(payload),
        },
        ensure_ascii=False,
    )


def _is_local_llm() -> bool:
    host = NIM_BASE_URL.lower()
    return host.startswith(
        ("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost")
    )


def _llm_ready() -> bool:
    return bool(NVIDIA_API_KEY) or _is_local_llm()


def extract_json(text: str) -> dict:
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise ValueError("LLM 응답에서 JSON을 찾을 수 없습니다.") from None
        return json.loads(match.group(0))


def _call_local_chat(messages: list[dict]) -> str:
    root = NIM_BASE_URL.removesuffix("/v1").rstrip("/")
    body = json.dumps(
        {
            "model": NIM_MODEL,
            "messages": messages,
            "think": False,
            "stream": False,
            "options": {
                "temperature": 0.3,
                "num_ctx": 2048,
                "num_predict": 256,
            },
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{root}/api/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = json.loads(response.read().decode("utf-8"))
    message = payload.get("message") or {}
    return message.get("content") or ""


def call_nim_chat(messages: list[dict]) -> str:
    if _is_local_llm():
        return _call_local_chat(messages)

    if not NVIDIA_API_KEY:
        raise RuntimeError("NVIDIA_API_KEY 환경 변수가 설정되지 않았습니다.")

    body = json.dumps(
        {
            "model": NIM_MODEL,
            "messages": messages,
            "temperature": 0.3,
            "max_tokens": 512,
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        f"{NIM_BASE_URL}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {NVIDIA_API_KEY}",
        },
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode("utf-8"))

    return payload["choices"][0]["message"]["content"]


def _user_spoken(payload: dict) -> str:
    user = payload.get("userInput", {})
    return str(
        user.get("needNow") or user.get("desiredState") or user.get("currentMood") or ""
    )


def infer_recipe_from_speech(spoken: str) -> str | None:
    text = str(spoken or "")
    if not text.strip():
        return None

    if any(
        k in text
        for k in ["꽃밭", "꽃길", "꽃", "라벤더", "장미", "벚꽃", "정원", "수국"]
    ):
        return "R002"
    if any(k in text for k in ["페퍼민트", "민트", "박하", "숲속", "숲", "나무", "편백"]):
        return "R001"
    if any(k in text for k in ["오렌지", "귤", "레몬", "자몽", "라임", "유자"]):
        return "R003"
    if any(
        k in text
        for k in ["쉬고", "휴식", "수면", "피곤", "졸려", "스트레스", "불안", "편하게"]
    ):
        return "R002"
    if any(k in text for k in ["따뜻", "차분", "안정", "포근", "묵직"]):
        return "R002"
    if any(k in text for k in ["시원", "상쾌", "집중", "공부", "맑게", "더워", "더움", "답답", "탁해"]):
        return "R001"
    if any(k in text for k in ["상큼", "활력", "기분 전환", "기분전환", "깨고", "산뜻"]):
        return "R003"
    return None


def _reason_from_speech(spoken: str, recipe_name: str) -> str:
    spoken_short = " ".join(str(spoken).split())
    if len(spoken_short) > 40:
        spoken_short = spoken_short[:40].rstrip() + "…"
    if spoken_short:
        return f"{spoken_short}라고 하셔서 {recipe_name} 향이 좋을 것 같아요."
    return f"{recipe_name} 향이 지금 맞을 것 같아요."


def reason_from_user_speech(payload: dict, result: dict) -> dict:
    """화면에 읽는 이유는 모델 문장을 쓰지 않는다. 예시 문장을 사용자 말처럼 베끼기 때문이다."""
    spoken = _user_spoken(payload).strip()
    recipe_name = str(result.get("recipe_name") or "향")
    updated = dict(result)
    if spoken:
        updated["reason"] = _reason_from_speech(spoken, recipe_name)
    else:
        updated["reason"] = f"{recipe_name} 향이 지금 맞을 것 같아요."
    return updated


def prefer_speech_recipe(payload: dict, result: dict) -> dict:
    global _last_recipe_id
    spoken = _user_spoken(payload)
    speech_id = infer_recipe_from_speech(spoken)
    if not speech_id or speech_id == result.get("recipe_id"):
        return result

    recipe = recipe_by_id(speech_id)
    if recipe is None:
        return result

    print(
        f"[llm-bridge] 말 우선 {result.get('recipe_id')} → {speech_id}",
        file=sys.stderr,
    )
    _last_recipe_id = speech_id
    return normalize_recommendation(
        {
            "recipe_id": speech_id,
            "intensity": result.get("intensity", 2),
            "duration_seconds": result.get("duration_seconds", 15),
            "reason": _reason_from_speech(spoken, recipe["displayName"]),
            "source": result.get("source", "nim"),
        }
    )


def mock_recommendation(payload: dict) -> dict:
    global _last_recipe_id
    spoken = _user_spoken(payload)

    recipe_id = infer_recipe_from_speech(spoken) or "R002"
    _last_recipe_id = recipe_id

    intensity = parse_intensity_from_text(spoken)
    recipe = recipe_by_id(recipe_id)
    return {
        "recipe_id": recipe_id,
        "intensity": intensity,
        "duration_seconds": 15,
        "reason": _reason_from_speech(spoken, recipe["displayName"]),
        "source": "mock",
    }


def parse_intensity_from_text(text: str) -> int:
    normalized = str(text or "").replace(" ", "")
    if any(k in normalized for k in ["약", "은은", "가볍", "살짝"]):
        return 1
    if any(k in normalized for k in ["강", "진하게", "많이"]):
        return 3
    return 2


def _english_scent_reason(reason: str) -> str:
    text = str(reason or "")
    return (
        text.replace("라벤더", "Lavender")
        .replace("오렌지", "Orange")
        .replace("페퍼민트", "Peppermint")
    )


def normalize_recommendation(raw: dict) -> dict:
    recipe_id = str(raw.get("recipe_id", "")).strip()
    recipe = recipe_by_id(recipe_id)
    if recipe is None:
        raise ValueError(f"유효하지 않은 recipe_id: {recipe_id}")

    intensity = min(3, max(1, int(raw.get("intensity", 2))))
    duration = min(
        MAX_CONTINUOUS_SPRAY_SECONDS,
        max(5, int(raw.get("duration_seconds", 15))),
    )

    return {
        "recipe_id": recipe_id,
        "recipe_name": recipe["displayName"],
        "intensity": intensity,
        "duration_seconds": duration,
        "reason": _english_scent_reason(
            str(raw.get("reason", "")).strip() or recipe["description"]
        ),
        "source": raw.get("source", "nim"),
    }


def recommend(payload: dict) -> dict:
    if not _llm_ready():
        return reason_from_user_speech(
            payload, normalize_recommendation(mock_recommendation(payload))
        )

    recipes = load_recipes()
    messages = [
        {"role": "system", "content": build_system_prompt(recipes)},
        {
            "role": "user",
            "content": build_user_prompt(payload),
        },
    ]

    try:
        content = call_nim_chat(messages)
        parsed = extract_json(content)
        parsed["source"] = "local" if _is_local_llm() else "nim"
        result = prefer_speech_recipe(payload, normalize_recommendation(parsed))
        global _last_recipe_id
        _last_recipe_id = result["recipe_id"]
        return reason_from_user_speech(payload, result)
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"[llm-bridge] NIM 오류, 폴백 사용: {exc}", file=sys.stderr)
        return reason_from_user_speech(
            payload, normalize_recommendation(mock_recommendation(payload))
        )


def validate_dispense(payload: dict) -> dict:
    recipe_id = payload.get("recipe_id")
    intensity = payload.get("intensity", 2)
    duration = payload.get("duration_seconds", 15)
    cartridge = payload.get("cartridgeRemaining", {})
    last_dispense_at = payload.get("lastDispenseAt")
    context = payload.get("context", {})

    errors: list[str] = []
    warnings: list[str] = []

    recipe = recipe_by_id(str(recipe_id))
    if recipe is None:
        return {
            "valid": False,
            "errors": [f"등록되지 않은 레시피 ID: {recipe_id}"],
            "warnings": [],
            "adjustedDuration": 0,
        }

    level = min(3, max(1, int(intensity)))
    adj_duration = min(MAX_DURATION_SECONDS, max(5, int(duration)))

    if adj_duration > MAX_CONTINUOUS_SPRAY_SECONDS:
        warnings.append(
            f"연속 분사 {adj_duration}초 → {MAX_CONTINUOUS_SPRAY_SECONDS}초로 조정"
        )
        adj_duration = MAX_CONTINUOUS_SPRAY_SECONDS

    if last_dispense_at:
        try:
            last = datetime.fromisoformat(last_dispense_at.replace("Z", "+00:00"))
            elapsed = (datetime.now(timezone.utc) - last.astimezone(timezone.utc)).total_seconds()
            if elapsed < MIN_COOLDOWN_SECONDS:
                errors.append(
                    f"쿨다운 중 ({int(MIN_COOLDOWN_SECONDS - elapsed)}초 남음)"
                )
        except ValueError:
            pass

    bme = context.get("bme688", {})
    if bme.get("humidity") is not None and bme["humidity"] < 30 and recipe_id == "R003":
        errors.append("습도 낮음 — 오렌지 향 사용 불가")

    for channel, share in recipe["blend"].items():
        if share <= 0:
            continue
        remaining = cartridge.get(channel)
        if remaining is not None and remaining < MIN_CARTRIDGE_PERCENT:
            errors.append(f"{channel} 카트리지 부족 ({remaining}%)")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "adjustedDuration": adj_duration,
        "intensity": level,
        "recipe": recipe,
    }


def blend_to_weights(blend: dict) -> str:
    channels = ["mint", "lavender", "orange"]
    values = [blend.get(ch, 0) for ch in channels]
    total = sum(values) or 1
    raw = [v / total * 9 for v in values]
    weights = [int(v) for v in raw]
    remainder = 9 - sum(weights)
    order = sorted(range(3), key=lambda i: raw[i] - weights[i], reverse=True)
    for i in range(remainder):
        weights[order[i % 3]] += 1
    return "".join(str(w) for w in weights)


def publish_mqtt_command(command: dict) -> bool:
    global mqtt_client, mqtt_connected, mqtt_error

    if mqtt is None:
        mqtt_error = "paho-mqtt 미설치"
        return False

    with mqtt_lock:
        if mqtt_client is None or not mqtt_connected:
            mqtt_error = "MQTT 미연결"
            return False

        payload = json.dumps(command, ensure_ascii=False)
        result = mqtt_client.publish(MQTT_CONTROL_TOPIC, payload, qos=1)
        result.wait_for_publish(timeout=5)
        print(f"[llm-bridge] MQTT → {MQTT_CONTROL_TOPIC}: {payload}", file=sys.stderr)
        return result.rc == mqtt.MQTT_ERR_SUCCESS


def on_mqtt_connect(client, userdata, flags, rc) -> None:
    global mqtt_connected, mqtt_error

    if rc == 0:
        mqtt_connected = True
        mqtt_error = None
        print("[llm-bridge] MQTT 제어 클라이언트 연결됨", file=sys.stderr)
        return

    mqtt_connected = False
    mqtt_error = f"MQTT 연결 실패 (rc={rc})"


_mqtt_retry_log_at = 0.0


def _log_mqtt_retry(message: str) -> None:
    global _mqtt_retry_log_at
    now = time.monotonic()
    if _mqtt_retry_log_at and now - _mqtt_retry_log_at < 30:
        return
    _mqtt_retry_log_at = now
    print(message, file=sys.stderr)


def on_mqtt_connect_fail(client, userdata) -> None:
    global mqtt_connected, mqtt_error
    mqtt_connected = False
    mqtt_error = "MQTT 연결 실패, 재시도 중"
    _log_mqtt_retry(f"[llm-bridge] {mqtt_error}")


def on_mqtt_disconnect(client, userdata, rc) -> None:
    global mqtt_connected, mqtt_error
    mqtt_connected = False
    if rc != 0:
        mqtt_error = f"MQTT 연결 끊김, 재시도 중 (rc={rc})"
        _log_mqtt_retry(f"[llm-bridge] {mqtt_error}")


def start_mqtt_publisher() -> None:
    global mqtt_client, mqtt_error

    if mqtt is None:
        mqtt_error = "paho-mqtt 미설치"
        return
    if not MQTT_BROKER:
        mqtt_error = "MQTT_BROKER 환경 변수가 설정되지 않았습니다 (.env.local 확인)"
        print(f"[llm-bridge] {mqtt_error}", file=sys.stderr)
        return

    client = mqtt.Client(client_id="Dashboard_LLM_Control", protocol=mqtt.MQTTv311)
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.tls_set(cert_reqs=ssl.CERT_NONE)
    client.tls_insecure_set(True)
    client.on_connect = on_mqtt_connect
    client.on_connect_fail = on_mqtt_connect_fail
    client.on_disconnect = on_mqtt_disconnect
    client.reconnect_delay_set(min_delay=2, max_delay=30)
    client.connect_async(MQTT_BROKER, MQTT_PORT, keepalive=60)
    mqtt_client = client
    client.loop_start()


class LlmBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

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
        if self.path == "/api/llm/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "nimConfigured": _llm_ready(),
                    "model": NIM_MODEL,
                    "backend": "local" if _is_local_llm() else "nim",
                    "mqttConnected": mqtt_connected,
                    "mqttTopic": MQTT_CONTROL_TOPIC,
                    "mqttError": mqtt_error,
                },
            )
            return

        if self.path == "/api/llm/recipes":
            self._send_json(200, {"ok": True, "recipes": load_recipes()})
            return

        self._send_json(404, {"ok": False})

    def do_POST(self) -> None:  # noqa: N802
        try:
            body = self._read_json()
        except json.JSONDecodeError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if self.path == "/api/llm/recommend":
            try:
                result = recommend(body)
                self._send_json(200, {"ok": True, **result})
            except ValueError as exc:
                self._send_json(422, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if self.path == "/api/llm/validate":
            result = validate_dispense(body)
            self._send_json(200, {"ok": True, **result})
            return

        if self.path == "/api/llm/dispense":
            validation = validate_dispense(body)
            if not validation["valid"]:
                self._send_json(
                    422,
                    {"ok": False, "validation": validation},
                )
                return

            recipe = validation["recipe"]
            intensity = validation["intensity"]
            duration = validation["adjustedDuration"]
            weights = blend_to_weights(recipe["blend"])

            mqtt_command = {
                "action": "dispense",
                "recipe_id": recipe["id"],
                "recipe_name": recipe["displayName"],
                "level": intensity,
                "weights": weights,
                "duration_seconds": duration,
                "commands": [f"LVL{intensity}", f"ON{weights}"],
                "issued_at": datetime.now(timezone.utc).isoformat(),
            }

            sent = publish_mqtt_command(mqtt_command)
            self._send_json(
                200,
                {
                    "ok": True,
                    "validation": validation,
                    "mqtt": {"sent": sent, "topic": MQTT_CONTROL_TOPIC},
                    "command": mqtt_command,
                },
            )
            return

        self._send_json(404, {"ok": False})


def main() -> None:
    start_mqtt_publisher()

    server = ThreadingHTTPServer(("127.0.0.1", PORT), LlmBridgeHandler)
    print(
        f"[llm-bridge] http://127.0.0.1:{PORT} ({'local' if _is_local_llm() else 'NIM'}: {NIM_MODEL}, key={'set' if NVIDIA_API_KEY else 'mock'})",
        file=sys.stderr,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()

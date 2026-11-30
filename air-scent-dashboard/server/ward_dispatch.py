#!/usr/bin/env python3
"""ward_dispatch.py — 와드가 악취를 판정하면 /go_to_goal (UI Jetson, ros_nav_bridge 가 부른다)

  와드 MQTT diffuser/+/inference_ward  ──event:"ON" (악취 MALODOR 3라운드 연속)──▶  /go_to_goal
  모르는 냄새(UNKNOWN)는 출동·악취 UI 모두 무시하고 무향으로 둔다.
  → 주행 Jetson 이 저장 목표(= 와드)로 정밀 복귀 → /arrival_at_goal → arrival_sequence(청정·발향·전부 끔·/go_around)

출동하지 않는 경우 (로그에 이유를 남긴다):
  - 도착 후 청정·발향 순서가 도는 중 / 이미 복귀 중(isNavigating·missionPhase return) / 수동 조작 중
  - 마지막 출동 뒤 WARD_DISPATCH_COOLDOWN 초 안 (기본 60)
판정마다 화면 상태 wardState 에 최근 판정을 넣는다 (/api/nav/ui).
설정: WARD_DISPATCH(1/0) · WARD_DISPATCH_COOLDOWN · MQTT_BROKER/USER/PASS/PORT (.env.local) · ARRIVAL_LOG
"""

from __future__ import annotations

import collections
import json
import os
import ssl
import sys
import threading
import time
import urllib.request

from tts_speak import ODOR_DEPART, speak


class WardDispatch:
    def __init__(self, dispatch, snapshot_ui, merge_ui, is_sequence_running, log_path=None):
        self.dispatch = dispatch                    # () -> bool  (publish_goal: /go_to_goal + 화면 상태)
        self.snapshot_ui = snapshot_ui
        self.merge_ui = merge_ui
        self.is_sequence_running = is_sequence_running
        self.enabled = os.environ.get("WARD_DISPATCH", "1").strip() not in ("0", "false", "no", "")
        self.cooldown = float(os.environ.get("WARD_DISPATCH_COOLDOWN", "60") or 60)
        self.log_path = log_path or os.environ.get("ARRIVAL_LOG", "/tmp/arrival_sequence.log")
        self._last_dispatch = 0.0
        self._lock = threading.Lock()
        self._client = None
        # 화면 막대그래프용 최근 판정 (약 10초마다 1개 → 12개 ≈ 2분)
        self._history: collections.deque = collections.deque(maxlen=12)
        # 무향으로 바꾸기 직전까지는 나중 MQTT가 악취 표시를 지우지 못한다.
        self._malodor_hold: dict | None = None
        # 청정기가 켜지기 전까지 받은 악취 퍼센트 중 가장 높은 값.
        self._odor_peak: int | None = None
        # 출동 전에 이미 화면을 악취 %로 덮었는지.
        self._ui_odor_claimed = False
        # 식초 시연이 무향·발향으로 넘긴 뒤, 와드가 아직 식초여도 그 판정은 무시한다.
        # 깨끗해지거나 새 event ON 이 오면 푼다.
        self._ignore_live_malodor = False

    def history(self) -> list:
        """최근 판정 (오래된 것 → 최신)."""
        return list(self._history)

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} [ward-dispatch] {msg}"
        print(line, file=sys.stderr, flush=True)
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------ 시작
    def start(self) -> None:
        if not self.enabled:
            self.log("꺼짐 (WARD_DISPATCH=0)")
            return
        broker = os.environ.get("MQTT_BROKER", "")
        if not broker:
            self.log("MQTT_BROKER 없음 — 와드 출동 감시 안 함")
            return
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            self.log("paho-mqtt 없음 — 와드 출동 감시 안 함")
            return
        c = mqtt.Client(client_id=f"WardDispatch_{os.getpid()}", protocol=mqtt.MQTTv311)
        c.username_pw_set(os.environ.get("MQTT_USER", ""), os.environ.get("MQTT_PASS", ""))
        c.tls_set(cert_reqs=ssl.CERT_NONE)
        c.tls_insecure_set(True)
        c.reconnect_delay_set(min_delay=2, max_delay=30)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.connect_async(broker, int(os.environ.get("MQTT_PORT", "8883")), 60)
        c.loop_start()
        self._client = c
        global _active_dispatch
        _active_dispatch = self
        self.log(f"와드 출동 감시 시작 (쿨다운 {self.cooldown:.0f}초)")

    def _on_connect(self, client, _userdata, _flags, rc, *_rest):
        if rc == 0:
            client.subscribe("diffuser/+/inference_ward", qos=0)
            client.subscribe("diffuser/+/status", qos=1)   # 11/17 펌웨어: online / LWT offline
            self.log("MQTT 연결 → diffuser/+/inference_ward 구독")
        else:
            self.log(f"MQTT 연결 실패 rc={rc}")

    # ------------------------------------------------------------ 판정 받기
    def _on_message(self, _client, _userdata, msg):
        try:
            d = json.loads(msg.payload.decode("utf-8", "replace"))
        except ValueError:
            return
        if msg.topic.endswith("/status"):
            # 와드 연결 상태 (retained). 꺼지거나 끊기면 브로커가 LWT 로 online:false 를 남긴다 (약 20초 안)
            online = bool(d.get("online"))
            try:
                self.merge_ui({"wardOnline": {"ward_id": str(d.get("device_id") or msg.topic.split("/")[1]),
                                              "online": online, "fw": d.get("fw"), "sleep": bool(d.get("sleep")), "at": time.time()}})
            except Exception:  # noqa: BLE001
                pass
            if not msg.retain:
                self.log(f"와드 {'연결됨' if online else ('꺼짐 (SLEEP)' if d.get('sleep') else '연결 끊김 (LWT)')}" + (f" fw {d.get('fw')}" if d.get('fw') else ""))
            return
        ward = str(d.get("device_id") or msg.topic.split("/")[1])
        state = str(d.get("state") or "")
        entry = {
            "ward_id": ward, "state": d.get("state"), "label": d.get("label"),
            "label_note": d.get("label_note"), "strength_pct": d.get("strength_pct"),
            "votes": d.get("votes"), "n": d.get("n"),
            "purifier": d.get("purifier"), "event": d.get("event"), "spraying": d.get("spraying"),
            "uptime_s": d.get("uptime_s"), "batt_v": d.get("batt_v"), "batt_pct": d.get("batt_pct"),
            "rx_time": time.time()}
        self._history.append(entry)
        # 모르는 냄새는 악취가 아니다. 출동·악취 UI 없이 무향으로만 보여 준다.
        if state == "UNKNOWN":
            if self._malodor_hold is not None:
                frozen = dict(self._malodor_hold)
                frozen["rx_time"] = time.time()
                frozen["event"] = ""
                try:
                    self.merge_ui({"wardState": frozen})
                except Exception:  # noqa: BLE001
                    pass
                return
            if self._ui_odor_claimed and not self._purify_started():
                self._show_unscented()
                self._ui_odor_claimed = False
            clean = dict(entry)
            clean["state"] = "CLEAN"
            clean["label"] = "Air"
            clean["strength_pct"] = 0
            clean["event"] = ""
            try:
                self.merge_ui({"wardState": clean})
            except Exception:  # noqa: BLE001
                pass
            if d.get("event") == "ON":
                self.log(f"{ward} 모르는 냄새 — 무시, 무향 유지")
            return
        if state != "MALODOR":
            self._ignore_live_malodor = False
            self._odor_peak = None
        if self._malodor_hold is not None:
            frozen = dict(self._malodor_hold)
            frozen["rx_time"] = time.time()
            frozen["event"] = ""
            peak = self._note_odor_peak(d)
            if peak is not None:
                frozen["strength_pct"] = peak
                self._malodor_hold["strength_pct"] = peak
            if state == "MALODOR" and d.get("label"):
                frozen["label"] = d.get("label")
                self._malodor_hold["label"] = d.get("label")
            try:
                self.merge_ui({"wardState": frozen})
            except Exception:  # noqa: BLE001
                pass
            return
        # 식초 시연이 무향·발향으로 넘긴 뒤 남은 식초 판정은 새 출동(event ON) 전까지 화면에서 뺀다.
        if self._ignore_live_malodor and state == "MALODOR" and d.get("event") != "ON":
            return
        if d.get("event") == "ON" and state == "MALODOR":
            self._ignore_live_malodor = False
        peak = self._note_odor_peak(d)
        if peak is not None and state == "MALODOR":
            entry["strength_pct"] = peak
        try:
            self.merge_ui({"wardState": entry})
        except Exception:  # noqa: BLE001
            pass
        # 출동 성공을 기다리지 않고, 식초가 보이는 순간 악취 %로 화면을 덮는다.
        if state == "MALODOR" and not self._purify_started() and not self._demo_button():
            shown = peak if isinstance(peak, int) else d.get("strength_pct")
            if not self._ui_odor_claimed:
                self._claim_vinegar_demo(shown)
                self._ui_odor_claimed = True
                self.log(f"악취 UI 즉시 반영 — {shown}% (출동 전)")
        if d.get("event") != "ON":
            return
        if state != "MALODOR":
            self.log(f"{ward} event ON 이지만 state={state} — 무시")
            return
        threading.Thread(target=self._try_dispatch, args=(ward, d), daemon=True).start()

    def _try_dispatch(self, ward: str, d: dict) -> None:
        with self._lock:
            what = f"{ward} 악취 {d.get('label')} 세기 {d.get('strength_pct')}% (표 {d.get('votes')}/{d.get('n')})"
            now = time.time()
            ui = {}
            try:
                ui = self.snapshot_ui() or {}
            except Exception:  # noqa: BLE001
                pass
            shown = self._odor_peak if isinstance(self._odor_peak, int) else d.get("strength_pct")
            # 쿨다운·출동 실패와 관계없이 화면은 악취로 유지한다.
            self._claim_vinegar_demo(shown)
            self._ui_odor_claimed = True
            mission = str(ui.get("demoMission") or "")
            phase = str((ui.get("arrivalSequence") or {}).get("phase") or "")
            busy = (
                self.is_sequence_running()
                or bool(ui.get("isNavigating"))
                or ui.get("missionPhase") == "return"
                or phase in ("purify", "unscented", "spray")
            )
            if busy and mission == "odor":
                self.log(f"{what} — 이미 악취 시연 중")
                return
            if busy and mission == "scent":
                self.log(f"{what} — 향 설정보다 악취가 우선이라 그 작업을 멈추고 출동")
            elif busy and mission == "seventy":
                self.log(f"{what} — 70% 재발향보다 악취가 우선이라 그 작업을 멈추고 출동")
            elif busy:
                self.log(f"{what} — 진행 중인 이동보다 악취가 우선이라 출동")
            if now - self._last_dispatch < self.cooldown:
                self.log(f"{what} — 마지막 출동 {now - self._last_dispatch:.0f}초 전, 쿨다운 {self.cooldown:.0f}초")
                return
            ok = False
            try:
                ok = bool(self.dispatch())
            except Exception as exc:  # noqa: BLE001
                self.log(f"{what} — /go_to_goal 실패: {exc!r}")
                return
            if ok:
                self._last_dispatch = now
                try:
                    self.merge_ui({"skipSprayDone": False})
                except Exception:  # noqa: BLE001
                    pass
                if str(d.get("state") or "") == "MALODOR":
                    self._malodor_hold = {
                        "ward_id": ward, "state": "MALODOR", "label": d.get("label"),
                        "label_note": d.get("label_note"), "strength_pct": shown,
                        "votes": d.get("votes"), "n": d.get("n"),
                        "purifier": d.get("purifier"), "event": "ON", "spraying": d.get("spraying"),
                        "uptime_s": d.get("uptime_s"), "batt_v": d.get("batt_v"), "batt_pct": d.get("batt_pct"),
                        "rx_time": time.time(),
                    }
                    try:
                        self.merge_ui({"wardState": dict(self._malodor_hold)})
                    except Exception:  # noqa: BLE001
                        pass
                    self.log(f"악취 표시 고정 — 청정 전까지 최고 {shown}%")
                self.log(f"{what} → /go_to_goal 출동")
                speak(ODOR_DEPART)
            else:
                self.log(f"{what} — /go_to_goal 못 보냄 (ROS 준비 안 됨?)")

    def _purify_started(self) -> bool:
        try:
            ui = self.snapshot_ui() or {}
        except Exception:  # noqa: BLE001
            return False
        phase = str((ui.get("arrivalSequence") or {}).get("phase") or "")
        return phase in ("purify", "unscented", "spray", "done", "stopped")

    def _note_odor_peak(self, d: dict) -> int | None:
        """청정이 시작되기 전까지만 최고 퍼센트를 올린다."""
        if self._purify_started():
            return self._odor_peak
        if str(d.get("state") or "") != "MALODOR":
            return self._odor_peak
        raw = d.get("strength_pct")
        if not isinstance(raw, (int, float)):
            return self._odor_peak
        strength = max(0, min(100, int(round(float(raw)))))
        if self._odor_peak is not None and strength <= self._odor_peak:
            return self._odor_peak
        self._odor_peak = strength
        if self._malodor_hold is not None and not self._demo_button():
            self._claim_vinegar_demo(strength)
            self.log(f"악취 최고 {strength}%로 고정 — 청정 시작 전까지")
        return self._odor_peak

    def _demo_button(self) -> bool:
        url = os.environ.get("MQTT_AIR_URL", "http://127.0.0.1:5175/api/mqtt/air-quality")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                data = json.loads(response.read().decode("utf-8"))
            return bool(data.get("demo_button"))
        except Exception:  # noqa: BLE001
            return False

    def _claim_vinegar_demo(self, strength=None) -> None:
        """악취 출동 동안 70% 하강 곡선이 숫자를 깎거나 다시 출발하지 않게 한다."""
        url = os.environ.get("MQTT_DEMO_URL", "http://127.0.0.1:5175/api/mqtt/demo-scent")
        payload = {"owner": "vinegar", "claimOnly": True, "label": "odor"}
        if isinstance(strength, (int, float)):
            payload["confidence"] = int(strength)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=2).read()
            self.log("식초 시연이 화면을 가져감 — 70% 하강 멈춤")
        except Exception as exc:  # noqa: BLE001
            self.log(f"식초 시연 화면 분리 실패: {exc!r}")

    def _show_unscented(self) -> None:
        """모르는 냄새로 잘못 칠해 둔 악취 표시를 무향으로 되돌린다."""
        url = os.environ.get("MQTT_DEMO_URL", "http://127.0.0.1:5175/api/mqtt/demo-scent")
        body = json.dumps({"label": "fresh"}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=2).read()
            self.log("모르는 냄새 — 악취 표시를 무향으로 되돌림")
        except Exception as exc:  # noqa: BLE001
            self.log(f"무향 표시 실패: {exc!r}")

    def release_malodor_hold(self) -> None:
        """무향으로 바꾸기 직전에 고정한 악취 표시를 푼다."""
        if self._malodor_hold is None and self._odor_peak is None and not self._ignore_live_malodor:
            return
        self._malodor_hold = None
        self._odor_peak = None
        self._ui_odor_claimed = False
        self._ignore_live_malodor = True
        self.log("악취 표시 고정 해제 — 남은 식초 판정은 새 출동 전까지 무시")


_active_dispatch: WardDispatch | None = None


def release_malodor_hold() -> None:
    if _active_dispatch is not None:
        _active_dispatch.release_malodor_hold()

#!/usr/bin/env python3
"""arrival_sequence.py — 와드 도착 뒤 자동 청정·발향 (UI Jetson, ros_nav_bridge 가 부른다)

  /arrival_at_goal ─▶ ① 청정  : 청정기 ON (FAN ON)                     ARRIVAL_PURIFY_SEC 초
                      ② 발향  : 고른 향 채널 분무 (청정기는 꺼 둠)        ARRIVAL_SPRAY_SEC 초
                                (세 향 동시 — 펌웨어가 0.3초씩 늦춰 켬)
                                + 와드에 MQTT "SPRAY <초> <이름>" → 와드가 발향 중 + 3분 재출동 안 함
                      ③ 정리  : 청정기·발향 전부 끔 (FAN OFF + MIST OFF) → /go_around (정찰 재개)

- 화면(브라우저)이 꺼져 있어도 돈다. 중간에 멈추면(취소·정찰 재개·stop) ③의 '전부 끔'은 항상 한다.
- 악취 도착 후 분무 향은 핀 오른쪽 이름표와 같다. 와드에 저장한 향(wardScents)을 읽고,
  비어 있으면 이름표 기본값인 페퍼민트. fragranceBlend 는 보지 않는다.
- 설정(환경변수): ARRIVAL_SEQUENCE(1/0) · ARRIVAL_PURIFY_SEC(10) · ARRIVAL_SPRAY_SEC(30) ·
  ARRIVAL_SCENT(즉시 발향에서 채널이 없을 때만) · ARRIVAL_PURIFIER_DURING_SPRAY(0) · FRAGRANCE_BRIDGE_URL · WARD_DEVICE_ID(ward-01)
- 화면 '발향 중지' → stop_mist(): 순서가 돌면 멈추고 전부 끔, 아니면 분무만 끔.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.request

from tts_speak import PURIFY_AND_SPRAY_START, SPRAY_START, speak_wait
from ward_dispatch import release_malodor_hold

DEMO_SCENT_URL = os.environ.get("MQTT_DEMO_URL", "http://127.0.0.1:5175/api/mqtt/demo-scent")
AIR_QUALITY_URL = os.environ.get("MQTT_AIR_URL", "http://127.0.0.1:5175/api/mqtt/air-quality")
NAV_UI_URL = os.environ.get("NAV_UI_URL", "http://127.0.0.1:5179/api/nav/ui")
DEMO_FILL_PEAK = 97
DEMO_FALL_TO = 70
CHANNELS = ("mint", "lavender", "orange")            # MIST1 · MIST2 · MIST3 (fragranceCommand.js MIST_CHANNELS)
WARD_NAME = {"mint": "peppermint", "lavender": "lavender", "orange": "orange"}
MIST_NAME = {"mint": "MNT", "lavender": "LVD", "orange": "ORG"}   # 펌웨어 air_control 2.1 채널 이름
# 핀 오른쪽 이름표(Mint/Lavender/Orange) → 분무 채널. 이름표가 없으면 페퍼민트.
FRAGRANCE_CHANNEL = {
    "mint": "mint",
    "peppermint": "mint",
    "페퍼민트": "mint",
    "민트": "mint",
    "lavender": "lavender",
    "라벤더": "lavender",
    "orange": "orange",
    "오렌지": "orange",
}


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def _is_kitchen_ward(ward: dict) -> bool:
    """지도 이름표와 같이 주방 와드는 빼고 집 와드 향을 본다."""
    ward_id = str(ward.get("id") or "").strip().lower().replace("-", "_")
    sensor = str(ward.get("sensorId") or ward.get("sensor_id") or "").strip().lower().replace("-", "_")
    name = str(ward.get("name") or "").strip()
    compact = name.lower().replace(" ", "")
    return (
        ward_id in ("room_2", "room2", "ward_home_2")
        or sensor in ("room_2", "room2")
        or name == "주방"
        or compact == "room2"
    )


def _fan_confirmed(replies: list) -> bool:
    """아두이노가 청정기를 켠 상태라고 답했는지. 명령 메아리(입력값:)는 제외."""
    for line in replies:
        text = str(line).strip()
        if text.startswith("입력값"):
            continue
        if "FAN 이미 ON" in text or text.startswith("FAN ON"):
            return True
    return False


def _mist_confirmed(replies: list, command: str) -> bool:
    """아두이노가 분무 명령을 받았는지. 이 시각부터 시연 로그 초를 센다."""
    needle = f"[{command}]"
    for line in replies:
        text = str(line).strip()
        if needle in text:
            return True
        if text.startswith("입력값"):
            continue
        if text.startswith("MIST ") and "OFF" not in text:
            return True
    return False


class ArrivalSequence:
    def __init__(self, merge_ui, publish_go_around, log=None):
        self.merge_ui = merge_ui
        self.publish_go_around = publish_go_around
        self.log = log or self._default_log
        self.log_path = os.environ.get("ARRIVAL_LOG", "/tmp/arrival_sequence.log")
        self.enabled = os.environ.get("ARRIVAL_SEQUENCE", "1").strip() not in ("0", "false", "no", "")
        self.purify_sec = _env_float("ARRIVAL_PURIFY_SEC", 10.0)
        self.spray_sec = _env_float("ARRIVAL_SPRAY_SEC", 30.0)
        self.scent = os.environ.get("ARRIVAL_SCENT", "all").strip().lower()
        self.purifier_during_spray = os.environ.get("ARRIVAL_PURIFIER_DURING_SPRAY", "0").strip() == "1"
        self.fragrance_url = os.environ.get("FRAGRANCE_BRIDGE_URL", "http://127.0.0.1:5174").rstrip("/")
        self.device = os.environ.get("WARD_DEVICE_ID", "ward-01")
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._status: dict = {"phase": "idle"}

    def _default_log(self, msg: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} [arrival-seq] {msg}"
        print(line, file=sys.stderr, flush=True)
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------ 외부에서 부르는 것
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def start(self, purify_sec: float | None = None, spray_sec: float | None = None,
              reason: str = "arrival", go_around: bool = True, spray_first: bool = False,
              channel: str | None = None, clear_before: bool = False) -> dict:
        if self.running():
            return {"ok": False, "error": "이미 진행 중", "status": self.status()}
        self._stop.clear()
        p = self.purify_sec if purify_sec is None else max(0.0, float(purify_sec))
        s = self.spray_sec if spray_sec is None else max(0.0, float(spray_sec))
        scent = channel if channel in CHANNELS else None
        self._thread = threading.Thread(
            target=self._run,
            args=(p, s, reason, go_around, bool(spray_first), scent, bool(clear_before)),
            name="arrival-sequence",
            daemon=True,
        )
        self._thread.start()
        return {"ok": True, "purify_sec": 0 if spray_first else p, "spray_sec": s,
                "reason": reason, "spray_first": bool(spray_first), "channel": scent}

    def stop(self, wait: float = 5.0) -> dict:
        """진행 중이면 멈추고 청정기·발향을 끈다. 안 돌 때는 아무것도 안 한다 (/go_around 는 부른 쪽이 정한다)."""
        was = self.running()
        if was:
            import traceback
            caller = " ← ".join(f"{fr.name}:{fr.lineno}" for fr in traceback.extract_stack()[-4:-1])
            self.log(f"멈춤 요청 ({caller})")
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=wait)
        # 순서가 돌던 경우엔 스레드 finally 에서 이미 전부 끔.
        # 안 돌 때는 아무것도 끄지 않는다 — 손으로 켠 청정기·발향을 정찰 재개·취소가 꺼 버리던 문제(11/15).
        return {"ok": True, "was_running": was, "status": self.status()}

    def stop_mist(self) -> dict:
        """화면 '발향 중지'. 도착 후 순서가 돌면 멈추고 전부 끈다. 아니면 분무만 끈다."""
        if self.running():
            self.log("화면 발향 중지 → 도착 순서 멈춤")
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout=8)  # 스레드 finally 에서 전부 끔
            return {"ok": True, "stopped_sequence": True}

        self.log("화면 발향 중지 → 분무만 끔")
        mist_off = {"fragranceOn": False, "fragranceDiffusing": False,
                    "fragranceChannels": {c: False for c in CHANNELS}}
        replies = self._fragrance_replies(["MIST OFF"], mist_off)
        ok = any(str(r).strip() == "MIST OFF" for r in replies)
        return {"ok": ok, "stopped_sequence": False, "command": "MIST OFF",
                "error": None if ok else "아두이노가 MIST OFF 를 답하지 않았습니다"}

    def finish_patrol_if_idle(self) -> dict:
        """시연 퍼센트가 97%에 닿았는데 이 순서가 이미 없으면 끄고 정찰로 보낸다."""
        if self.running():
            return {"ok": True, "skipped": True}
        self.log("시연 97% 도달 — 도착 순서가 없어서 정찰로 복귀")
        release_malodor_hold()
        self._post_demo({"releaseOwner": "vinegar"}, "식초 시연 끝 — 70% 하강으로 넘김")
        self._post_demo({"scriptSec": 0, "scriptOnly": True}, "시연 표시 유지 해제")
        self._all_off("97% 도달")
        try:
            result = self.publish_go_around()
            self.log(f"③ /go_around → {result.get('ok')}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"/go_around 실패: {exc!r}")
            result = {"ok": False, "error": repr(exc)}
        self._set("done", reason="demo-peak")
        return result

    def _fragrance_replies(self, commands: list[str], state: dict) -> list:
        self.log(f"  → 아두이노 {commands}")
        body = json.dumps({"commands": commands, "state": state}).encode("utf-8")
        req = urllib.request.Request(f"{self.fragrance_url}/api/fragrance/command", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                res = json.loads(r.read().decode("utf-8"))
            self.log(f"  ← sent={res.get('sent')} replies={res.get('replies')}")
            return list(res.get("replies") or []) if res.get("sent") else []
        except Exception as exc:  # noqa: BLE001
            self.log(f"  ⚠ fragrance_bridge 연결 실패 {commands}: {exc!r}")
            return []

    # ------------------------------------------------------------ 순서
    def _run(self, purify_sec: float, spray_sec: float, reason: str, go_around: bool,
             spray_first: bool = False, channel: str | None = None,
             clear_before: bool = False) -> None:
        finished = False
        vinegar_show = False
        timing = self._demo_timing()
        try:
            if not spray_first and self._scent_repeat():
                spray_first = True
                clear_before = False
                self.log("70% 반복 — 무향으로 바꾸지 않고 지금 숫자에서 97%까지")
            if spray_first:
                self.log(f"발향부터 시작 ({reason})")
            else:
                # 악취 도착: 청정 전 최고값을 고정하고, 청정 시간 동안 그 값에서 13%까지 내린다.
                purify_sec = float(timing["purify"])
                scent_fill_delay = float(timing.get("detect", 10))
                if not self._speak_then(PURIFY_AND_SPRAY_START):
                    return
                # 안내가 끝난 뒤 청정기를 켜고, 켜진 것이 확인된 시각부터 청정 시간을 센다.
                if not self._ensure_purifier_on():
                    return
                vinegar_show = True
                hold_number = self._skip_spray_done()
                locked = self._demo_confidence()
                if locked is None:
                    locked = 63 if self._demo_button() else None
                if not hold_number:
                    claim = {
                        "owner": "vinegar",
                        "claimOnly": True,
                        "scriptSec": purify_sec + scent_fill_delay + 40.0,
                    }
                    if isinstance(locked, int):
                        claim["confidence"] = locked
                    self._post_demo(
                        claim,
                        f"청정 {purify_sec:.0f}초 — 악취 {locked if locked is not None else '와드'}% 고정 후 하강",
                    )
                self._set("purify", until=time.time() + purify_sec, reason=reason)
                self.log(f"① 청정기 켜짐 — 여기서부터 {purify_sec:.0f}초 ({reason})")
                start_pct = locked if isinstance(locked, int) else (63 if self._demo_button() else None)
                hold_sec = int(timing.get("hold", 5))
                self.log(
                    f"악취 시연 — 청정 {purify_sec:.0f}초: "
                    f"{start_pct if start_pct is not None else '현재값'}% {hold_sec}초 유지 후 → 13%"
                )
                if self._decline_odor_over_purify(purify_sec, start=start_pct, hold_sec=hold_sec):
                    return
                scent_name = self._designated_channel()
                mist_cmd = "MIST " + MIST_NAME[scent_name]
                if hold_number:
                    self.log(f"② 청정 {purify_sec:.0f}초 종료 — 숫자는 63% 유지, 청정기 끄고 [{scent_name}] 발향")
                else:
                    self.log(f"② 청정 {purify_sec:.0f}초 종료 — 악취 표시를 풀고 화면은 무향, 청정기 끄고 [{scent_name}] 발향")
                release_malodor_hold()
                if not hold_number:
                    self._post_demo({"label": "fresh"}, "무향으로 전환")
                if not self._ensure_mist_on(
                    ["FAN OFF", mist_cmd],
                    self._spray_state([scent_name], airPurifierOn=False),
                ):
                    return
                self._set("unscented", until=time.time() + scent_fill_delay, reason=reason, scent=[scent_name])
                self._ward_cmd(f"SPRAY {int(scent_fill_delay + 32)} {WARD_NAME[scent_name]}")
                if self._wait_timed("발향", scent_fill_delay):
                    return
                if hold_number:
                    self.log("악취 버튼 — 숫자는 63% 고정, 발향만 진행하고 완료 안내는 없음")
                    self._set("spray", until=time.time() + 32.0, reason=reason, scent=[scent_name])
                    if self._wait_timed("발향", 32.0):
                        return
                    finished = True
                    return
                self._set("spray", until=time.time() + 32.0, reason=reason, scent=[scent_name])
                self.log(
                    f"③ 발향 {scent_fill_delay:.0f}초 인식 대기 후 — 향 수치 {DEMO_FILL_PEAK}%까지 상승"
                )
                self._post_demo(
                    {
                        "label": scent_name,
                        "rise": True,
                        "peak": DEMO_FILL_PEAK,
                        "owner": "vinegar",
                        "hold": True,
                    },
                    f"{scent_name} 시연 시작, {DEMO_FILL_PEAK}%까지 — 식초 시연은 여기서 70%로 내려가지 않음",
                )
                if self._wait_demo_peak(DEMO_FILL_PEAK, float(timing["rise"])):
                    return
                finished = True
                return

            # 출발 때 따로 넘긴 채널은 쓰지 않는다. 핀 오른쪽 이름표(와드 저장 향)와 같은 향만 뿌린다.
            scent_name = self._designated_channel()
            if channel and channel != scent_name:
                self.log(f"  출발 채널 {channel} 무시 → 와드 저장 향 {scent_name}")
            chosen = [scent_name]
            # 동시 발향: 펌웨어(air_control 2.1)가 채널을 0.3초씩 늦춰 켜서 돌입 전류를 피하고,
            # 켜진 채널은 끊김 없이 계속 분무한다.
            fan_cmd = "FAN ON" if self.purifier_during_spray else "FAN OFF"
            mist_cmd = "MIST ALL" if len(chosen) == len(CHANNELS) else "MIST " + "+".join(MIST_NAME[c] for c in chosen)
            screen_channel = self._screen_scent_channel()
            cleared = False
            if screen_channel and screen_channel != scent_name:
                clear_before = True
                cleared = True
                self.log(f"화면 {screen_channel} ≠ 설정 {scent_name} — 청정 후 무향, 그다음 새 향")
                if not self._speak_then(PURIFY_AND_SPRAY_START):
                    return
                if not self._ensure_purifier_on():
                    return
                self._post_demo(
                    {"scentDecline": True, "seconds": float(timing["purify"])},
                    "청정 동안 지금 향을 13%까지 내림",
                )
                if self._wait_timed("청정", float(timing["purify"])):
                    return
                self._fragrance(
                    ["FAN OFF"],
                    {"airPurifierOn": False, "fragranceOn": False, "fragranceDiffusing": False,
                     "fragranceChannels": {c: False for c in CHANNELS}},
                )
                self._post_demo({"label": "fresh", "releaseHold": True}, "무향으로 전환")
                self._demo_note("무향 — 새 향 발향을 시작")
            elif clear_before and self._needs_clear_before_spray():
                clear_before = True
                cleared = True
                self.log("남아 있는 향 — 청정 후 무향, 그다음 새 향")
                if not self._speak_then(PURIFY_AND_SPRAY_START):
                    return
                if not self._ensure_purifier_on():
                    return
                self._post_demo(
                    {"scentDecline": True, "seconds": float(timing["purify"])},
                    "청정 동안 남아 있는 향을 13%까지 내림",
                )
                if self._wait_timed("청정", float(timing["purify"])):
                    return
                self._fragrance(
                    ["FAN OFF"],
                    {"airPurifierOn": False, "fragranceOn": False, "fragranceDiffusing": False,
                     "fragranceChannels": {c: False for c in CHANNELS}},
                )
                self._post_demo({"label": "fresh", "releaseHold": True}, "무향으로 전환")
                self._demo_note("무향 — 새 향 발향을 시작")
            elif clear_before:
                self._post_demo({"releaseHold": True}, "이미 무향 — 바로 발향")
            # 청정을 이미 안내했으면 '발향을 시작합니다'는 다시 말하지 않는다.
            if spray_first and not cleared and not self._speak_then(SPRAY_START):
                return
            detect_sec = float(timing.get("detect", 10))
            spray_total = float(timing["rise"])
            self.log(
                f"② 발향 인식 {detect_sec:.0f}초 + 상승 {spray_total:.0f}초 "
                f"{chosen} → {fan_cmd}, {mist_cmd}"
            )
            if not self._ensure_mist_on(
                [fan_cmd, mist_cmd],
                self._spray_state(chosen, airPurifierOn=self.purifier_during_spray),
            ):
                return
            self._post_demo(
                {"owner": "scent", "claimOnly": True, "scriptSec": detect_sec + spray_total + 8.0},
                "향 시연이 화면을 가져감 — 인식 대기 후 상승",
            )
            name = WARD_NAME[chosen[0]] if len(chosen) == 1 else "mix"
            self._ward_cmd(f"SPRAY {int(detect_sec + spray_total)} {name}")
            resume_at = None if clear_before else self._resume_scent_level()
            if detect_sec > 0 and resume_at is None:
                # 분무는 켜졌지만, 와드가 향을 잡을 때까지 화면 숫자는 올리지 않는다.
                # 이전에 남아 있던 향 % 곡선이 인식 대기 중에 보이지 않게 무향으로 고정한다.
                self._set("unscented", until=time.time() + detect_sec, reason=reason, scent=chosen)
                self._post_demo(
                    {"label": "fresh", "releaseHold": True},
                    "발향 인식 대기 — 이전 숫자는 지우고 무향 유지",
                )
                if self._wait_timed("인식", detect_sec):
                    return
            elif detect_sec > 0:
                self._set("spray", until=time.time() + detect_sec, reason=reason, scent=chosen)
                self.log(f"재발향 인식 대기 {detect_sec:.0f}초 — 지금 {resume_at}% 유지")
                if self._wait_timed("인식", detect_sec):
                    return
            self._set("spray", until=time.time() + spray_total, reason=reason, scent=chosen)
            if resume_at is not None:
                self.log(f"재발향 — 지금 {resume_at}%에서 {DEMO_FILL_PEAK}%까지")
                self._post_demo(
                    {"releaseHold": True},
                    f"재발향 — {resume_at}%에서 올리고, 무향으로 바꾸지 않음",
                )
            if len(chosen) == 1:
                self._show_demo_scent(chosen[0], resume_at)
            else:
                self._signal_demo_rise()
            if self._wait_demo_peak(DEMO_FILL_PEAK, spray_total):
                return
            finished = True
        except Exception as exc:  # noqa: BLE001
            self.log(f"오류: {exc!r}")
        finally:
            release_malodor_hold()
            if vinegar_show:
                if finished:
                    self._post_demo({"releaseOwner": "vinegar"}, "식초 시연 끝 — 70% 하강으로 넘김")
                else:
                    self._post_demo(
                        {"owner": "scent", "claimOnly": True},
                        "식초 시연 중단 — 70% 하강은 다시 시작하지 않음",
                    )
            self._post_demo({"scriptSec": 0, "scriptOnly": True}, "시연 표시 유지 해제")
            self._all_off("완료" if finished else "중단")
            if finished and go_around:
                try:
                    result = self.publish_go_around()
                    self.log(f"③ /go_around → {result.get('ok')}")
                except Exception as exc:  # noqa: BLE001
                    self.log(f"/go_around 실패: {exc!r}")
            self._set("done" if finished else "stopped", reason=reason)

    def _scent_repeat(self) -> bool:
        """70~97 반복 중인 향 숫자. 이 도착을 악취 도착으로 보면 무향이 되고 반복이 끊긴다."""
        data = self._air()
        label = str(data.get("demo_label") or data.get("label") or "")
        return bool(re.search(r"mint|lavender|orange|페퍼|라벤더|오렌지", label, re.IGNORECASE))

    def _resume_scent_level(self) -> int | None:
        """재발향은 무향으로 지우지 않고, 화면의 향 퍼센트에서 97%로 올린다."""
        data = self._air()
        label = str(data.get("demo_label") or data.get("label") or "")
        if not re.search(r"mint|lavender|orange|페퍼|라벤더|오렌지", label, re.IGNORECASE):
            return None
        value = data.get("confidence")
        if isinstance(value, bool) or value is None:
            return None
        try:
            shown = int(round(float(value)))
        except (TypeError, ValueError):
            return None
        return max(1, min(100, shown))

    def _skip_spray_done(self) -> bool:
        """악취 시연 버튼으로 출발한 차례는 완료 안내를 하지 않는다."""
        try:
            with urllib.request.urlopen(NAV_UI_URL, timeout=2) as response:
                state = json.loads(response.read().decode("utf-8")).get("state") or {}
            return bool(state.get("skipSprayDone"))
        except Exception:  # noqa: BLE001
            return False

    def _speak_then(self, text: str) -> bool:
        """안내를 끝까지 읽은 뒤에 다음 동작을 한다. 중간에 멈추면 False."""
        if self._stop.is_set():
            return False
        self.log(f"안내: {text}")
        speak_wait(text)
        return not self._stop.is_set()

    # ------------------------------------------------------------ 도우미
    def _set(self, phase: str, **extra) -> None:
        with self._lock:
            self._status = {"phase": phase, "at": time.time(), **extra}
            snap = dict(self._status)
        try:
            patch = {"arrivalSequence": snap}
            if phase in ("done", "stopped"):
                patch.update({"isNavigating": False, "scentMission": False})
            self.merge_ui(patch)
        except Exception as exc:  # noqa: BLE001
            self.log(f"화면 상태 갱신 실패: {exc!r}")

    def _all_off(self, why: str) -> None:
        self.log(f"청정기·발향 전부 끔 ({why})")
        self._fragrance(["FAN OFF", "MIST OFF"], {"airPurifierOn": False, "fragranceOn": False, "fragranceDiffusing": False,
                                     "fragranceChannels": {c: False for c in CHANNELS}})

    def _show_demo_scent(self, channel: str, start: int | None = None) -> None:
        """분사 시작 뒤 방 시연을 그 향으로 97%까지 올린다. start가 있으면 그 숫자에서 잇는다."""
        payload = {"label": channel, "rise": True, "peak": DEMO_FILL_PEAK, "owner": "scent"}
        if isinstance(start, int):
            payload["start"] = start
        shown = f"{start}%" if isinstance(start, int) else "현재"
        self._post_demo(payload, f"시연 향 상승: {channel} {shown} → {DEMO_FILL_PEAK}%")

    def _air(self) -> dict:
        try:
            with urllib.request.urlopen(AIR_QUALITY_URL, timeout=2) as response:
                data = json.loads(response.read().decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _screen_scent_channel(self) -> str | None:
        """지금 화면에 보이는 향. 무향이면 None."""
        data = self._air()
        label = str(data.get("demo_label") or data.get("label") or "")
        if data.get("scent_hold"):
            held = str(data.get("held_label") or "")
            if held:
                label = held
        if re.search(r"lavender|라벤더", label, re.IGNORECASE):
            return "lavender"
        if re.search(r"orange|오렌지", label, re.IGNORECASE):
            return "orange"
        if re.search(r"mint|peppermint|페퍼", label, re.IGNORECASE):
            return "mint"
        return None

    def _label_is_unscented(self, label: str) -> bool:
        text = str(label or "").strip()
        if not text:
            return True
        if re.search(r"mint|peppermint|페퍼|lavender|라벤더|orange|오렌지|악취|odor|vinegar|식초", text, re.IGNORECASE):
            return False
        return bool(re.search(r"무향|fresh|clean|깨끗|무취|(^|[^a-z])air([^a-z]|$)", text, re.IGNORECASE))

    def _needs_clear_before_spray(self) -> bool:
        """설정 버튼을 누를 때의 향이 무향이 아니면 청정부터 한다."""
        data = self._air()
        if data.get("scent_hold"):
            held = str(data.get("held_label") or "")
            self.log(f"  설정 직전 화면 — {held or '없음'}")
            return not self._label_is_unscented(held)
        label = str(data.get("demo_label") or data.get("label") or "").strip()
        self.log(f"  도착 화면 — {label or '없음'}")
        return not self._label_is_unscented(label)

    def _room_is_fresh(self) -> bool:
        """화면이 무향이면 청정 없이 새 향으로 간다."""
        data = self._air()
        label = str(data.get("demo_label") or data.get("label") or "").strip()
        return self._label_is_unscented(label)

    def _demo_button(self) -> bool:
        try:
            with urllib.request.urlopen(AIR_QUALITY_URL, timeout=2) as response:
                data = json.loads(response.read().decode("utf-8"))
            return bool(data.get("demo_button"))
        except Exception:  # noqa: BLE001
            return False

    def _decline_odor_over_purify(
        self,
        seconds: float,
        start: int | None = None,
        floor: int = 13,
        hold_sec: int = 5,
    ) -> bool:
        """청정 시작 후 hold_sec초는 고정, 이후 남은 청정 시간 비율로 floor까지 내린다. 멈추면 True."""
        if start is None:
            start = self._demo_confidence()
        if start is None:
            start = 63 if self._demo_button() else 100
        start = max(0, min(100, int(start)))
        end = min(start, floor)
        total = max(1, int(round(seconds)))
        hold = min(max(0, int(hold_sec)), max(0, total - 1))
        self._set_odor_percent(start)
        for i in range(1, hold + 1):
            if self._stop.wait(1.0):
                return True
            self._set_odor_percent(start)
            self._demo_note(f"청정 {i}/{total}초 · 악취 {start}% 유지")
        remain = total - hold
        if remain <= 0:
            return False
        for i in range(1, remain + 1):
            if self._stop.wait(1.0):
                return True
            level = start + (end - start) * (i / remain)
            shown = max(end, int(round(level)))
            self._set_odor_percent(shown)
            self._demo_note(f"청정 {hold + i}/{total}초 · 악취 {shown}%")
        return False

    def _set_odor_percent(self, shown: int) -> None:
        body = json.dumps({"odorPercent": shown, "owner": "vinegar"}).encode("utf-8")
        req = urllib.request.Request(
            DEMO_SCENT_URL,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=2).read()
        except Exception:  # noqa: BLE001
            self.log(f"악취 퍼센트 {shown}% 반영 실패")

    def _wait_timed(self, phase: str, seconds: float) -> bool:
        """청정·발향 초를 1초마다 시연 로그에 퍼센트와 같이 남긴다. 멈추면 True."""
        total = max(1, int(round(seconds)))
        for i in range(1, total + 1):
            if self._stop.wait(1.0):
                return True
            self._demo_note(f"{phase} {i}/{total}초 · {self._demo_reading()}")
        return False

    def _demo_note(self, text: str) -> None:
        if not text.startswith("[시연]"):
            text = f"[시연] {text}"
        body = json.dumps({"note": text}).encode("utf-8")
        req = urllib.request.Request(
            DEMO_SCENT_URL,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=2).read()
        except Exception:  # noqa: BLE001
            self.log(text)

    def _demo_reading(self) -> str:
        try:
            with urllib.request.urlopen(AIR_QUALITY_URL, timeout=2) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return "—"
        label = str(data.get("demo_label") or data.get("label") or "")
        value = data.get("confidence")
        names = {
            "악취": "악취",
            "odor": "악취",
            "무향": "무향",
            "Mint": "페퍼민트",
            "Lavender": "라벤더",
            "Orange": "오렌지",
        }
        name = names.get(label, label or "향")
        if value is None:
            return "무향" if name in ("무향", "향") else name
        try:
            return f"{name} {int(value)}%"
        except (TypeError, ValueError):
            return name

    def _demo_timing(self) -> dict:
        """더보기 슬라이더. 청정·발향 상승·하강 초."""
        data = self._air()
        raw = data.get("demo_timing") if isinstance(data.get("demo_timing"), dict) else {}

        def pick(key: str, default: int, low: int, high: int) -> int:
            try:
                value = int(round(float(raw.get(key))))
            except (TypeError, ValueError):
                return default
            return max(low, min(high, value))

        return {
            "purify": pick("purifySec", 30, 5, 60),
            "rise": pick("riseSec", 30, 5, 60),
            "fall": pick("fallSec", 200, 20, 200),
            "hold": pick("holdSec", 5, 0, 60),
            "detect": pick("detectSec", 10, 0, 60),
        }

    def _demo_confidence(self) -> int | None:
        try:
            with urllib.request.urlopen(AIR_QUALITY_URL, timeout=2) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        value = data.get("confidence")
        if value is None:
            rooms = data.get("rooms") or {}
            for key in ("default", "room_1", "room1"):
                entry = rooms.get(key)
                if isinstance(entry, dict) and entry.get("confidence") is not None:
                    value = entry.get("confidence")
                    break
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def _wait_demo_peak(self, peak: int, seconds: float = 30.0) -> bool:
        """아두이노가 켜진 뒤 시연 로그 30초가 끝날 때까지 분무를 유지한다. 멈추면 True."""
        del peak
        total = max(1, int(round(seconds)))
        for i in range(1, total + 1):
            if self._stop.wait(1.0):
                return True
            self._demo_note(f"상승 {i}/{total}초 · {self._demo_reading()}")
        self.log(f"시연 상승 {total}/{total}초 — 아두이노 분무를 끝냄")
        return False

    def _signal_demo_rise(self) -> None:
        self._post_demo({"rise": True, "peak": DEMO_FILL_PEAK}, f"시연 퍼센트 {DEMO_FILL_PEAK}%까지 상승")

    def _signal_demo_purify(self) -> None:
        self._post_demo({"purify": True}, "악취 시연 15%로 하강")

    def _arm_demo_script(self, seconds: float) -> None:
        self._post_demo({"scriptSec": seconds, "scriptOnly": True}, f"시연 표시 {seconds:.0f}초 유지")

    def _post_demo(self, payload: dict, ok_log: str) -> None:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            DEMO_SCENT_URL,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=2).read()
            self.log(ok_log)
        except Exception as exc:  # noqa: BLE001
            self.log(f"시연 향 표시 실패: {exc!r}")

    def _ensure_purifier_on(self) -> bool:
        """FAN ON 응답으로 청정기가 켜진 뒤에만 True. 30초는 이 시점부터 센다."""
        state = {
            "airPurifierOn": True,
            "fragranceOn": False,
            "fragranceDiffusing": False,
            "fragranceChannels": {c: False for c in CHANNELS},
        }
        for attempt in range(1, 4):
            if self._stop.is_set():
                return False
            replies = self._fragrance_replies(["FAN ON", "MIST OFF"], state)
            if _fan_confirmed(replies):
                self.log("  청정기 켜짐 확인")
                return True
            self.log(f"  청정기가 아직 안 켜짐 — 다시 보냄 {attempt}/3")
            if self._stop.wait(0.6):
                return False
        self.log("  청정기를 켜지 못해 30초를 시작하지 않음")
        return False

    def _ensure_mist_on(self, commands: list[str], state: dict) -> bool:
        """분무가 켜진 응답 뒤에만 True. 시연 로그 초는 이 시각부터 센다."""
        mist_cmd = next((str(cmd) for cmd in commands if str(cmd).startswith("MIST ")), "")
        for attempt in range(1, 4):
            if self._stop.is_set():
                return False
            replies = self._fragrance_replies(commands, state)
            if mist_cmd and _mist_confirmed(replies, mist_cmd):
                self.log("  아두이노 분무 켜짐 확인 — 여기서부터 시연 로그")
                return True
            self.log(f"  분무가 아직 안 켜짐 — 다시 보냄 {attempt}/3")
            if self._stop.wait(0.6):
                return False
        self.log("  아두이노 분무를 켜지 못해 시연 초를 시작하지 않음")
        return False

    def _fragrance(self, commands: list[str], state: dict) -> bool:
        self.log(f"  → 아두이노 {commands}")
        body = json.dumps({"commands": commands, "state": state}).encode("utf-8")
        req = urllib.request.Request(f"{self.fragrance_url}/api/fragrance/command", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                res = json.loads(r.read().decode("utf-8"))
            self.log(f"  ← sent={res.get('sent')} replies={res.get('replies')}")
            return bool(res.get("sent"))
        except Exception as exc:  # noqa: BLE001
            self.log(f"  ⚠ fragrance_bridge 연결 실패 {commands}: {exc!r}")
            return False

    def _spray_state(self, chosen: list[str], *, airPurifierOn: bool) -> dict:
        """한 향만 뿌릴 때는 블렌드도 그 향으로 남긴다. 다음 자동 발향이 예전 향을 다시 읽지 않게."""
        state = {
            "airPurifierOn": airPurifierOn,
            "fragranceOn": True,
            "fragranceDiffusing": True,
            "fragranceChannels": {c: c in chosen for c in CHANNELS},
        }
        if len(chosen) == 1:
            only = chosen[0]
            state["fragranceBlend"] = {c: (100 if c == only else 0) for c in CHANNELS}
        return state

    def _designated_channel(self) -> str:
        """핀 오른쪽 이름표와 같은 와드 저장 향. 없으면 이름표 기본값인 페퍼민트."""
        try:
            channel = self._ward_label_channel()
        except Exception as exc:  # noqa: BLE001
            self.log(f"  와드 향 읽기 실패 → mint: {exc!r}")
            return "mint"
        if channel:
            self.log(f"  와드 저장 향 → {channel}")
            return channel
        self.log("  와드 저장 향 없음 → 이름표 기본 페퍼민트")
        return "mint"

    def _ward_label_channel(self) -> str | None:
        """지도가 그리는 와드(주방 제외)의 wardScents. 이름표가 꺼져 있으면 None."""
        with urllib.request.urlopen(NAV_UI_URL, timeout=3) as response:
            state = (json.loads(response.read().decode("utf-8")).get("state") or {})
        wards = [ward for ward in (state.get("wards") or []) if isinstance(ward, dict)]
        scents = state.get("wardScents") if isinstance(state.get("wardScents"), dict) else {}
        ward = next((item for item in wards if not _is_kitchen_ward(item)), None)
        if ward is None and wards:
            ward = wards[0]
        if ward is None:
            return None
        saved = scents.get(str(ward.get("id") or ""))
        if isinstance(saved, dict) and saved.get("unset") is True:
            return None
        fragrance = str((saved or {}).get("fragrance") or "Mint")
        return FRAGRANCE_CHANNEL.get(fragrance.strip().lower())

    def _choose_channels(self) -> list[str]:
        if self.scent == "all":
            return list(CHANNELS)
        if self.scent in CHANNELS:
            return [self.scent]
        try:
            with urllib.request.urlopen(f"{self.fragrance_url}/api/fragrance/state", timeout=5) as r:
                blend = (json.loads(r.read().decode("utf-8")).get("state") or {}).get("fragranceBlend") or {}
            chosen = [c for c in CHANNELS if float(blend.get(c) or 0) > 0]
            if chosen:
                return chosen
        except Exception as exc:  # noqa: BLE001
            self.log(f"  화면 향 읽기 실패 → 기본 lavender: {exc!r}")
        return ["lavender"]

    def _ward_cmd(self, text: str) -> None:
        """와드에 명령 1개 (retained 아님). 실패해도 순서는 계속한다."""
        broker = os.environ.get("MQTT_BROKER", "")
        if not broker:
            self.log("  와드 SPRAY 생략 (MQTT_BROKER 없음)")
            return
        try:
            import paho.mqtt.client as mqtt
            c = mqtt.Client(client_id=f"ArrivalSeq_{os.getpid()}", protocol=mqtt.MQTTv311)
            c.username_pw_set(os.environ.get("MQTT_USER", ""), os.environ.get("MQTT_PASS", ""))
            c.tls_set(cert_reqs=ssl.CERT_NONE)
            c.tls_insecure_set(True)
            c.connect(broker, int(os.environ.get("MQTT_PORT", "8883")), 30)
            c.loop_start()
            info = c.publish(f"diffuser/{self.device}/cmd", text, qos=1, retain=False)
            info.wait_for_publish(timeout=5)
            c.loop_stop()
            c.disconnect()
            self.log(f"  와드 ← {text}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"  와드 명령 실패 ({text}): {exc!r}")

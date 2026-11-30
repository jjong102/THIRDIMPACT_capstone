#!/usr/bin/env python3
"""HTTP ↔ 다른 젯슨 임무 노드.

사람이 넣는 명령은 Empty 토픽이다.
  /go_to_goal, /go_around, /save_goal,
  /third_impact/save_boundary, /third_impact/save_region

화면 반응은 임무 노드가 보내는 토픽을 본다.
  /arrival_at_goal, /third_impact/status, /third_impact/events,
  /third_impact/localization, /third_impact/manual_control,
  /third_impact/goal, /amcl_pose

/cmd_vel 은 임무 노드가 낸다. 이 브리지는 속도를 덮어쓰지 않는다.
위치 추정만 /initialpose 로 위치 추정 노드에 넘긴다.
"""

from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from arrival_sequence import ArrivalSequence  # noqa: E402  도착 후 자동 청정·발향
from tts_speak import SPRAY_DONE, speak  # noqa: E402  발향 완료 → 정찰 안내
from ward_dispatch import WardDispatch  # noqa: E402  와드 악취 → /go_to_goal
from robot_launch import RobotLaunchWatch  # noqa: E402  주행 launch 켜짐/꺼짐 감시

PORT = int(os.environ.get("ROS_NAV_BRIDGE_PORT", "5179"))
INITIAL_TOPIC = os.environ.get("ROS_INITIAL_POSE_TOPIC", "initialpose")
AMCL_TOPIC = os.environ.get("ROS_AMCL_POSE_TOPIC", "amcl_pose")
FRAME_ID = os.environ.get("ROS_GOAL_FRAME_ID", "map")
GO_TO_GOAL_TOPIC = os.environ.get("ROS_GO_TO_GOAL_TOPIC", "go_to_goal")
GO_AROUND_TOPIC = os.environ.get("ROS_GO_AROUND_TOPIC", "go_around")
SAVE_GOAL_TOPIC = os.environ.get("ROS_SAVE_GOAL_TOPIC", "save_goal")
SAVE_BOUNDARY_TOPIC = os.environ.get(
    "ROS_SAVE_BOUNDARY_TOPIC", "third_impact/save_boundary"
)
SAVE_REGION_TOPIC = os.environ.get(
    "ROS_SAVE_REGION_TOPIC", "third_impact/save_region"
)
ARRIVAL_TOPIC = os.environ.get("ROS_ARRIVAL_TOPIC", "arrival_at_goal")
IMPACT_STATUS_TOPIC = os.environ.get(
    "ROS_IMPACT_STATUS_TOPIC", "third_impact/status"
)
IMPACT_EVENTS_TOPIC = os.environ.get(
    "ROS_IMPACT_EVENTS_TOPIC", "third_impact/events"
)
LOCALIZATION_TOPIC = os.environ.get(
    "ROS_LOCALIZATION_TOPIC", "third_impact/localization"
)
MANUAL_TOPIC = os.environ.get(
    "ROS_MANUAL_CONTROL_TOPIC", "third_impact/manual_control"
)
IMPACT_GOAL_TOPIC = os.environ.get("ROS_IMPACT_GOAL_TOPIC", "third_impact/goal")
EMPTY_COMMANDS = {
    "go_to_goal": GO_TO_GOAL_TOPIC,
    "go_around": GO_AROUND_TOPIC,
    "save_goal": SAVE_GOAL_TOPIC,
    "save_boundary": SAVE_BOUNDARY_TOPIC,
    "save_region": SAVE_REGION_TOPIC,
}
UI_STATE_PATH = Path(
    os.environ.get(
        "ROS_NAV_UI_STATE_PATH",
        Path(__file__).resolve().parent / ".move-ui-state.json",
    )
)
MAX_UI_WARDS = 1

# RViz 2D Pose Estimate defaults (x, y, yaw variance)
DEFAULT_COVARIANCE = [0.0] * 36
DEFAULT_COVARIANCE[0] = 0.25
DEFAULT_COVARIANCE[7] = 0.25
DEFAULT_COVARIANCE[35] = 0.06853891945200942

rclpy = None
PoseStamped = None
PoseWithCovarianceStamped = None
Empty = None
String = None
Bool = None
InteractiveMarkerFeedback = None
QoSProfile = None
ReliabilityPolicy = None
HistoryPolicy = None
DurabilityPolicy = None

_node = None
_initial_pub = None
_amcl_sub = None
_empty_pubs: dict = {}
_zone_feedback_pubs: dict = {}
_zone_pub = None
_teach_lock = threading.Lock()
_impact_subs: list = []
_interfaces_ready = False
_lock = threading.Lock()
_init_lock = threading.Lock()
_spin_thread = None
# 브리지 전용 ROS 컨텍스트. 끊기면 새로 만든다 (기본 컨텍스트는 한 번 끊기면 다시 init 불가).
_ctx = None
_last_error: str | None = None
_goal_count = 0
_initial_count = 0
_cancel_count = 0
_command_counts: dict[str, int] = {}
_amcl_pose: dict | None = None
_manual_control = False
_goal_gate = threading.Lock()
_pending_goal = False
_arrival_hold_until = 0.0
_last_arrival_at = 0.0
_last_status_key: tuple | None = None
_pending_motion: dict | None = None
_impact_goal: dict | None = None

ALLOWED_NAV_STATUS = {
    "EXECUTING",
    "XY_ARRIVED",
    "SUCCEEDED",
    "CANCELED",
    "ABORTED",
}
LOC_STATUS_VALUES = {"not_localized", "localized"}
MISSION_PHASES = {"patrol", "return", "wait", "setup", "idle", "manual"}
ARRIVAL_HOLD_SEC = 4.0


def _import_ros() -> bool:
    global rclpy, PoseStamped, PoseWithCovarianceStamped
    global Empty, String, Bool, InteractiveMarkerFeedback
    global QoSProfile, ReliabilityPolicy, HistoryPolicy, DurabilityPolicy
    try:
        import rclpy as _rclpy
        from geometry_msgs.msg import PoseStamped as _PoseStamped
        from geometry_msgs.msg import PoseWithCovarianceStamped as _PoseCov
        from rclpy.qos import DurabilityPolicy as _DurabilityPolicy
        from rclpy.qos import HistoryPolicy as _HistoryPolicy
        from rclpy.qos import QoSProfile as _QoSProfile
        from rclpy.qos import ReliabilityPolicy as _ReliabilityPolicy
        from std_msgs.msg import Bool as _Bool
        from std_msgs.msg import Empty as _Empty
        from std_msgs.msg import String as _String
        from visualization_msgs.msg import InteractiveMarkerFeedback as _Feedback

        rclpy = _rclpy
        PoseStamped = _PoseStamped
        PoseWithCovarianceStamped = _PoseCov
        Empty = _Empty
        String = _String
        Bool = _Bool
        InteractiveMarkerFeedback = _Feedback
        QoSProfile = _QoSProfile
        ReliabilityPolicy = _ReliabilityPolicy
        HistoryPolicy = _HistoryPolicy
        DurabilityPolicy = _DurabilityPolicy
        return True
    except Exception as exc:  # noqa: BLE001
        global _last_error
        _last_error = f"rclpy import failed: {exc}"
        print(f"[ros-nav-bridge] {_last_error}", file=sys.stderr)
        return False


def _quat_to_yaw(x: float, y: float, z: float, w: float) -> float:
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


def _on_amcl_pose(msg) -> None:
    global _amcl_pose
    pose = msg.pose.pose
    yaw = _quat_to_yaw(
        pose.orientation.x,
        pose.orientation.y,
        pose.orientation.z,
        pose.orientation.w,
    )
    with _lock:
        _amcl_pose = {
            "live": True,
            "source": "amcl",
            "frame_id": msg.header.frame_id or FRAME_ID,
            "x_m": float(pose.position.x),
            "y_m": float(pose.position.y),
            "yaw": float(yaw),
            "stamp": time.time(),
        }


def _topic_name(name: str) -> str:
    return name if str(name).startswith("/") else f"/{name}"


def _merge_if_changed(patch: dict) -> bool:
    current = snapshot_ui()
    changed = any(current.get(key) != value for key, value in patch.items())
    if changed:
        merge_ui(patch)
    return changed


def _phase_from_text(text: str) -> str | None:
    blob = str(text or "").lower()
    if any(token in blob for token in ("setup", "setting", "config", "설정")):
        return "setup"
    if any(token in blob for token in ("return", "go_to_goal", "homing", "복귀")):
        return "return"
    if any(token in blob for token in ("patrol", "around", "scout", "explore", "정찰")):
        return "patrol"
    if any(token in blob for token in ("wait", "block", "hold", "pause", "대기", "차단")):
        return "wait"
    if any(token in blob for token in ("manual", "joystick", "수동")):
        return "manual"
    if any(token in blob for token in ("idle", "stop", "정지", "none")):
        return "idle"
    return None


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        for key in ("ok", "ready", "aligned", "success", "localized"):
            if isinstance(value.get(key), bool):
                return bool(value.get(key))
        missing = value.get("missing") or value.get("missing_topics")
        if isinstance(missing, list):
            return len(missing) == 0
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "ok", "ready", "aligned", "success"}:
            return True
        if low in {"0", "false", "no", "not_ready", "fail", "failed"}:
            return False
    return None


def _pick(payload: dict, keys: tuple[str, ...]) -> object:
    for key in keys:
        if key in payload:
            return payload[key]
    return None


def _interpret_localization(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    parsed: object = text
    if text[:1] in "[{":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = text
    if isinstance(parsed, dict):
        flag = _as_bool(
            _pick(
                parsed,
                ("localized", "success", "ok", "ready", "result", "status", "state"),
            )
        )
        if flag is True:
            return "localized"
        if flag is False:
            return "not_localized"
        parsed = json.dumps(parsed, ensure_ascii=False)
    blob = str(parsed).strip().lower()
    if blob in {"localized", "ok", "success", "succeeded", "found", "done", "ready"}:
        return "localized"
    if blob in {
        "not_localized",
        "lost",
        "failed",
        "failure",
        "searching",
        "search",
        "init",
        "initializing",
        "none",
        "unknown",
    }:
        return "not_localized"
    if "not" in blob and "local" in blob:
        return "not_localized"
    if any(token in blob for token in ("fail", "failed", "failure", "lost", "실패", "못찾")):
        return "not_localized"
    if any(token in blob for token in ("local", "success", "성공", "완료")):
        return "localized"
    if any(token in blob for token in ("search", "searching", "탐색", "initializing")):
        return "not_localized"
    return None


def _status_fields(payload: object) -> tuple[str | None, bool | None, bool | None]:
    if isinstance(payload, str):
        return _phase_from_text(payload), None, None
    if not isinstance(payload, dict):
        return None, None, None
    if payload.get("setup") is True or payload.get("setting_mode") is True:
        phase = "setup"
    else:
        # intent/state are the live mission. Scanning the whole status matches
        # the nested "return" object and shows a patrol as a goal return.
        phase = None
        intent = payload.get("intent")
        state = payload.get("state")
        if isinstance(intent, str) and intent.strip():
            phase = _phase_from_text(intent)
        if phase is None and isinstance(state, str) and state.strip():
            phase = _phase_from_text(state)
        if phase is None:
            mission = _pick(payload, ("mission", "task", "phase", "mode", "state", "임무"))
            if isinstance(mission, dict):
                mission = " ".join(
                    str(mission.get(key))
                    for key in ("name", "state", "mode", "phase", "status")
                    if mission.get(key) is not None
                )
            phase = _phase_from_text(str(mission or ""))
            if phase is None:
                phase = _phase_from_text(json.dumps(payload, ensure_ascii=False))
    ready = _as_bool(_pick(payload, ("ready", "readiness", "prepared", "준비")))
    aligned = _as_bool(_pick(payload, ("alignment", "align", "aligned", "정렬")))
    return phase, ready, aligned


def _select_home_ward(patch: dict) -> None:
    state = snapshot_ui()
    if state.get("selectedId"):
        return
    wards = state.get("wards") or []
    if wards and isinstance(wards[0], dict) and wards[0].get("id"):
        patch["selectedId"] = str(wards[0]["id"])


def _on_arrival(_msg) -> None:
    global _arrival_hold_until, _last_arrival_at
    now = time.time()
    if now - _last_arrival_at < 1.0:
        return
    _last_arrival_at = now
    _arrival_hold_until = now + ARRIVAL_HOLD_SEC
    state = snapshot_ui()
    patch = {
        "navStatus": "SUCCEEDED",
        "isNavigating": False,
        "xyArrived": True,
        "goalStatus": "succeeded",
        "scentMission": True,
        "missionPhase": "wait",
        "arrivalId": int(state.get("arrivalId") or 0) + 1,
    }
    _select_home_ward(patch)
    seq = _get_sequence()
    spray_first = bool(state.get("sprayFirst"))
    clear_before = bool(state.get("clearBeforeSpray"))
    channel = str(state.get("sprayChannel") or "").strip().lower()
    if channel not in ("mint", "lavender", "orange"):
        channel = None
    if seq.enabled:
        patch["scentMission"] = False   # 브라우저의 옛 도착 흐름(useScentMission)과 겹치지 않게
        patch["sprayFirst"] = False
        patch["sprayChannel"] = None
        patch["clearBeforeSpray"] = False
    merge_ui(patch)
    print("[ros-nav-bridge] arrival_at_goal", file=sys.stderr)
    if seq.enabled:
        started = seq.start(
            reason="llm-spray" if spray_first else "arrival",
            spray_first=spray_first,
            channel=channel if spray_first else None,
            clear_before=clear_before and spray_first,
        )
        print(f"[ros-nav-bridge] 도착 → {'발향부터' if spray_first else '자동 청정·발향'} {started}", file=sys.stderr)


def _motion_patch(phase: str | None, manual: bool) -> dict:
    patch: dict = {}
    if phase == "setup":
        patch["isNavigating"] = False
        patch["navStatus"] = None
        patch["scentMission"] = False
        patch["missionPhase"] = "setup"
        return patch
    if manual or phase == "manual":
        patch["isNavigating"] = False
        patch["missionPhase"] = "manual"
        return patch
    if phase == "return":
        patch["isNavigating"] = True
        patch["navStatus"] = "EXECUTING"
        patch["scentMission"] = True
        patch["xyArrived"] = False
        _select_home_ward(patch)
        return patch
    if phase == "patrol":
        patch["isNavigating"] = False
        patch["navStatus"] = None
        patch["scentMission"] = False
        return patch
    if phase == "wait":
        patch["isNavigating"] = False
        return patch
    patch["isNavigating"] = False
    patch["navStatus"] = None
    return patch


def _flush_arrival_hold() -> None:
    global _pending_motion
    if _pending_motion is None or time.time() < _arrival_hold_until:
        return
    pending = _pending_motion
    _pending_motion = None
    _merge_if_changed(pending)


def _on_impact_status(msg) -> None:
    global _last_status_key, _pending_motion, _manual_control
    raw = str(getattr(msg, "data", "") or "").strip()
    if not raw:
        return
    payload: object = raw
    if raw[:1] in "[{":
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
    phase, ready, aligned = _status_fields(payload)
    robot_mode = None
    detail = None
    loc_state = None
    loc_ready = None
    nav_active = None
    manual = _manual_control
    release_goal = False
    if isinstance(payload, dict):
        robot_mode = str(payload.get("mode") or "").strip().lower() or None
        detail_raw = payload.get("detail")
        if isinstance(detail_raw, str):
            detail = detail_raw.strip()[:180] or None
        loc = payload.get("localization")
        if isinstance(loc, dict):
            loc_state = str(loc.get("state") or "").strip().upper() or None
            # 로봇은 READY 뿐 아니라 DEGRADED 에서도 ready=true 로 주행한다. 이름 말고 ready 를 본다.
            loc_ready = _as_bool(loc.get("ready"))
            if loc.get("fresh") is False:
                loc_ready = False
        nav = payload.get("navigation")
        if isinstance(nav, dict):
            nav_active = str(nav.get("phase") or "") in ("requesting", "executing")
        if "manual" in payload:
            manual = bool(payload.get("manual"))
            release_goal = _note_manual_control(manual)
        if robot_mode == "teach":
            phase = "setup"
        elif manual:
            phase = "manual"
    elif manual:
        phase = "manual"
    key = (phase, ready, aligned, manual, robot_mode, detail, loc_state, loc_ready, nav_active)
    if key == _last_status_key and _pending_motion is None:
        return
    _last_status_key = key
    shown = phase if phase in MISSION_PHASES else None
    display = {
        "missionPhase": shown,
        "missionReady": ready,
        "missionAligned": aligned,
        "manualControl": manual,
    }
    if robot_mode:
        display["robotMode"] = robot_mode
    if detail:
        display["robotDetail"] = detail
        display["lastEvent"] = detail
    if nav_active is not None:
        display["navActive"] = nav_active
    if loc_state:
        display["localizationState"] = loc_state
        if loc_ready is None:
            loc_ready = loc_state == "READY"
        display["locStatus"] = "localized" if loc_ready else "not_localized"
    motion = _motion_patch(shown, manual)
    if time.time() < _arrival_hold_until:
        _pending_motion = motion
        changed = _merge_if_changed(display)
    else:
        _pending_motion = None
        changed = _merge_if_changed({**display, **motion})
    if changed:
        print(
            f"[ros-nav-bridge] status phase={display.get('missionPhase')} "
            f"ready={ready} loc={loc_state} detail={detail}",
            file=sys.stderr,
        )
    if release_goal:
        _release_pending_goal()


def _on_impact_event(msg) -> None:
    text = str(getattr(msg, "data", "") or "").strip()
    if not text:
        return
    if text[:1] in "[{":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            picked = _pick(payload, ("message", "event", "text", "name", "status"))
            if picked:
                text = str(picked)
    _merge_if_changed({"lastEvent": text[:180]})


# 주행 노드가 직전에 확정한 위치. RViz 화살표와 같은 /initialpose 로 한 번만 넘긴다.
_SAVED_POSE_PATH = os.environ.get(
    "ROS_SAVED_POSE_PATH",
    "/home/moonshot/.ros/third_impact/goal.localization.json",
)
_hint_lock = threading.Lock()
_hint_inflight = False
_hint_armed = True
_hint_next_at = 0.0


_GOAL_STATE_PATH = os.environ.get(
    "ROS_GOAL_STATE_PATH",
    "/home/moonshot/.ros/third_impact/goal.json",
)
_ZONE_TTL_SEC = 3.0
_zones_lock = threading.Lock()
_zones_cache: dict = {"at": 0.0, "inflight": False, "zones": None}


def _rect_or_none(value: object) -> list[float] | None:
    if not isinstance(value, list) or len(value) != 5:
        return None
    try:
        nums = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(num) for num in nums) or min(nums[3], nums[4]) <= 0:
        return None
    return nums


def _read_patrol_zones() -> dict | None:
    """주행 젯슨 goal.json 의 한계(boundary)·정찰제한(rectangle). 점군은 읽지 않는다."""
    code = (
        "import json; "
        f"d=json.load(open({json.dumps(_GOAL_STATE_PATH)})); "
        "print(json.dumps({'boundary': d.get('boundary'), 'rectangle': d.get('rectangle')}))"
    )
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "robot",
                f"python3 -c {shlex.quote(code)}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[ros-nav-bridge] 구역 읽기 실패: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        print(f"[ros-nav-bridge] 구역 없음: {detail}", file=sys.stderr)
        return None
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except json.JSONDecodeError:
        print("[ros-nav-bridge] 구역 형식이 아닙니다", file=sys.stderr)
        return None
    if not isinstance(payload, dict):
        return None
    return {
        "boundary": _rect_or_none(payload.get("boundary")),
        "rectangle": _rect_or_none(payload.get("rectangle")),
    }


def patrol_zones() -> dict:
    """중심·방향·가로·세로(m). 화면이 지도 좌표로 바꾼다."""
    empty = {"boundary": None, "rectangle": None}
    now = time.time()
    with _zones_lock:
        cached = _zones_cache["zones"]
        if (
            isinstance(cached, dict)
            and now - float(_zones_cache["at"]) < _ZONE_TTL_SEC
        ):
            return cached
        if _zones_cache["inflight"]:
            return cached if isinstance(cached, dict) else empty
        _zones_cache["inflight"] = True

    zones = _read_patrol_zones()
    with _zones_lock:
        _zones_cache["inflight"] = False
        _zones_cache["at"] = time.time()
        if zones is not None:
            _zones_cache["zones"] = zones
        current = _zones_cache["zones"]
        return current if isinstance(current, dict) else empty


def _read_saved_pose() -> tuple[float, float, float, float] | None:
    try:
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "robot",
                f"cat {_SAVED_POSE_PATH}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[ros-nav-bridge] 저장 위치 읽기 실패: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        print(f"[ros-nav-bridge] 저장 위치 없음: {detail}", file=sys.stderr)
        return None
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
        pose = payload.get("pose")
        saved_at = float(payload.get("saved_at"))
        x, y, yaw = (float(pose[0]), float(pose[1]), float(pose[2]))
    except (json.JSONDecodeError, TypeError, ValueError, IndexError, KeyError):
        print("[ros-nav-bridge] 저장 위치 형식이 아닙니다", file=sys.stderr)
        return None
    if not all(math.isfinite(value) for value in (x, y, yaw, saved_at)):
        return None
    return saved_at, x, y, yaw


def _seed_saved_pose_once() -> None:
    global _hint_inflight, _hint_armed, _hint_next_at
    try:
        saved = _read_saved_pose()
        if saved is None:
            _hint_next_at = time.time() + 20.0
            _hint_armed = True
            return
        _saved_at, x, y, yaw = saved
        if not publish_initial_pose(x, y, yaw, FRAME_ID):
            _hint_next_at = time.time() + 20.0
            _hint_armed = True
            print("[ros-nav-bridge] 저장 위치 전달 실패", file=sys.stderr)
            return
        _hint_armed = False
        print(
            f"[ros-nav-bridge] 저장 위치를 초기 위치로 전달 "
            f"x={x:.3f} y={y:.3f} yaw={yaw:.3f}",
            file=sys.stderr,
        )
    finally:
        with _hint_lock:
            _hint_inflight = False


def _schedule_saved_pose_seed(raw: str) -> None:
    """지도 전체 검색이 실패하면, RViz 화살표 대신 마지막 확정 위치를 한 번 보낸다.

    주행 런치를 다시 켜면 위치 노드가 준비 대기로 돌아오므로, 그때는 같은 저장 위치를 다시 보낸다.
    """
    global _hint_inflight, _hint_armed
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(parsed, dict):
        return
    state = str(parsed.get("state") or "")
    if parsed.get("ready") is True or state in {
        "WAIT_AMCL",
        "WAIT_SENSORS",
        "WAIT_MAP",
        "INITIALIZING",
    }:
        _hint_armed = True
        return
    if state not in {"SEARCH_FAILED", "AMBIGUOUS"}:
        return
    now = time.time()
    with _hint_lock:
        if _hint_inflight or now < _hint_next_at or not _hint_armed:
            return
        _hint_inflight = True
        _hint_armed = False
    threading.Thread(target=_seed_saved_pose_once, daemon=True).start()


# 로봇 위치 추정 일치율 (화면 표시용). 자주 바뀌므로 UI rev 를 올리지 않고 snapshot 에만 붙인다.
_loc_quality: dict | None = None


def _pct(value) -> int | None:
    try:
        return round(float(value) * 100)
    except (TypeError, ValueError):
        return None


def _parse_loc_quality(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    q = data.get("quality")
    if not isinstance(q, dict):
        return None
    sensors = q.get("sensors") if isinstance(q.get("sensors"), dict) else {}
    front = sensors.get("front") if isinstance(sensors.get("front"), dict) else {}
    rear = sensors.get("rear") if isinstance(sensors.get("rear"), dict) else {}
    need = front.get("min_overlap") or rear.get("min_overlap")
    score = q.get("score")
    return {
        "state": data.get("state"),
        "valid": bool(q.get("valid")),
        "front": _pct(front.get("overlap")),
        "rear": _pct(rear.get("overlap")),
        "need": _pct(need),
        # score = 벽 경계 오차(m)
        "err_cm": round(float(score) * 100, 1) if isinstance(score, (int, float)) else None,
        "at": time.time(),
    }


def _on_localization(msg) -> None:
    global _loc_quality
    raw = str(getattr(msg, "data", "") or "").strip()
    quality = _parse_loc_quality(raw)
    if quality is not None:
        _loc_quality = quality
    loc = _interpret_localization(raw)
    patch = {"localizationText": raw[:180]}
    if loc in LOC_STATUS_VALUES:
        patch["locStatus"] = loc
    if _merge_if_changed(patch):
        print(f"[ros-nav-bridge] localization {loc or raw[:80]}", file=sys.stderr)
    _schedule_saved_pose_seed(raw)


def _note_manual_control(value: bool) -> bool:
    """수동 값이 바뀌면 기록한다. 풀리면서 대기 명령이 있으면 True."""
    global _manual_control, _last_status_key, _pending_goal
    value = bool(value)
    with _goal_gate:
        if value == _manual_control:
            return False
        _manual_control = value
        _last_status_key = None
        flush = (not value) and _pending_goal
        if flush:
            _pending_goal = False
    _merge_if_changed({"manualControl": value})
    print(f"[ros-nav-bridge] manual_control {value}", file=sys.stderr)
    return flush


def _release_pending_goal() -> None:
    print("[ros-nav-bridge] 수동 조작 해제 — 대기 중인 복귀를 시작", file=sys.stderr)
    if not publish_goal():
        print("[ros-nav-bridge] 대기 중이던 복귀를 보내지 못했습니다", file=sys.stderr)


def _on_manual_control(msg) -> None:
    if _note_manual_control(bool(getattr(msg, "data", False))):
        _release_pending_goal()


def _on_impact_goal(msg) -> None:
    global _impact_goal
    pose = msg.pose
    yaw = _quat_to_yaw(
        pose.orientation.x,
        pose.orientation.y,
        pose.orientation.z,
        pose.orientation.w,
    )
    goal = {
        "frame_id": msg.header.frame_id or FRAME_ID,
        "x": round(float(pose.position.x), 3),
        "y": round(float(pose.position.y), 3),
        "yaw": round(float(yaw), 3),
    }
    if goal == _impact_goal:
        return
    _impact_goal = goal
    _merge_if_changed({"goalPose": goal})
    print(
        f"[ros-nav-bridge] goal x={goal['x']:.3f} y={goal['y']:.3f}",
        file=sys.stderr,
    )


def _ensure_mission_interfaces() -> None:
    global _interfaces_ready

    if _node is None or _interfaces_ready:
        return

    assert Empty is not None
    assert String is not None
    assert Bool is not None
    assert PoseStamped is not None
    assert QoSProfile is not None

    for name, topic in EMPTY_COMMANDS.items():
        if name not in _empty_pubs:
            _empty_pubs[name] = _node.create_publisher(Empty, topic, 10)
            print(f"[ros-nav-bridge] → /{topic}", file=sys.stderr)

    volatile = QoSProfile(
        depth=10,
        reliability=ReliabilityPolicy.RELIABLE,
        durability=DurabilityPolicy.VOLATILE,
        history=HistoryPolicy.KEEP_LAST,
    )
    _impact_subs.extend(
        [
            _node.create_subscription(
                Empty, _topic_name(ARRIVAL_TOPIC), _on_arrival, volatile
            ),
            _node.create_subscription(
                String, _topic_name(IMPACT_EVENTS_TOPIC), _on_impact_event, volatile
            ),
            _node.create_subscription(
                String, _topic_name(IMPACT_STATUS_TOPIC), _on_impact_status, volatile
            ),
            _node.create_subscription(
                String, _topic_name(LOCALIZATION_TOPIC), _on_localization, volatile
            ),
            _node.create_subscription(
                Bool,
                _topic_name(MANUAL_TOPIC),
                _on_manual_control,
                QoSProfile(
                    depth=1,
                    reliability=ReliabilityPolicy.RELIABLE,
                    durability=DurabilityPolicy.TRANSIENT_LOCAL,
                    history=HistoryPolicy.KEEP_LAST,
                ),
            ),
            _node.create_subscription(
                PoseStamped, _topic_name(IMPACT_GOAL_TOPIC), _on_impact_goal, volatile
            ),
        ]
    )
    print(
        "[ros-nav-bridge] ← "
        f"/{ARRIVAL_TOPIC} /{IMPACT_STATUS_TOPIC} /{IMPACT_EVENTS_TOPIC} "
        f"/{LOCALIZATION_TOPIC} /{MANUAL_TOPIC} /{IMPACT_GOAL_TOPIC}",
        file=sys.stderr,
    )
    _interfaces_ready = True


def _ros_handles_alive() -> bool:
    return (
        rclpy is not None
        and _ctx is not None
        and _ctx.ok()
        and _node is not None
        and _empty_pubs.get("go_to_goal") is not None
        and _initial_pub is not None
        and _amcl_sub is not None
    )


def _reset_ros_handles() -> None:
    global _node, _initial_pub, _amcl_sub, _interfaces_ready, _zone_pub
    _node = None
    _initial_pub = None
    _amcl_sub = None
    _zone_pub = None
    _empty_pubs.clear()
    _zone_feedback_pubs.clear()
    _impact_subs.clear()
    _interfaces_ready = False


def ensure_ros() -> bool:
    global _node, _initial_pub, _amcl_sub, _spin_thread, _last_error, _ctx

    if _ros_handles_alive():
        return True

    if _initial_pub is not None or _empty_pubs:
        print("[ros-nav-bridge] ROS 컨텍스트가 끊겨 다시 붙입니다", file=sys.stderr)
        _reset_ros_handles()

    if rclpy is None and not _import_ros():
        return False

    assert rclpy is not None
    assert PoseWithCovarianceStamped is not None
    assert QoSProfile is not None
    assert DurabilityPolicy is not None

    with _init_lock:
        if _ros_handles_alive():
            return True

        try:
            if _ctx is None or not _ctx.ok():
                from rclpy.context import Context
                from rclpy.signals import SignalHandlerOptions

                # rclpy 시그널 핸들러를 끈다. 켜 두면 vite 가 보낸 SIGTERM 에
                # 프로세스는 살아 있고 ROS 만 끊겨, 위치·명령이 조용히 멈춘다.
                _ctx = Context()
                rclpy.init(
                    args=None,
                    context=_ctx,
                    signal_handler_options=SignalHandlerOptions.NO,
                )

            _node = rclpy.create_node("dashboard_nav_bridge", context=_ctx)
            _initial_pub = _node.create_publisher(
                PoseWithCovarianceStamped,
                INITIAL_TOPIC,
                QoSProfile(
                    depth=1,
                    reliability=ReliabilityPolicy.RELIABLE,
                    history=HistoryPolicy.KEEP_LAST,
                ),
            )
            _ensure_mission_interfaces()

            amcl_qos = QoSProfile(
                depth=1,
                reliability=ReliabilityPolicy.RELIABLE,
                durability=DurabilityPolicy.TRANSIENT_LOCAL,
                history=HistoryPolicy.KEEP_LAST,
            )
            _amcl_sub = _node.create_subscription(
                PoseWithCovarianceStamped,
                AMCL_TOPIC,
                _on_amcl_pose,
                amcl_qos,
            )
            _node.create_timer(0.5, _flush_arrival_hold)

            from rclpy.executors import SingleThreadedExecutor

            executor = SingleThreadedExecutor(context=_ctx)
            executor.add_node(_node)

            def _spin() -> None:
                try:
                    executor.spin()
                except Exception:  # noqa: BLE001
                    pass

            _spin_thread = threading.Thread(target=_spin, daemon=True)
            _spin_thread.start()
            _last_error = None
            print(
                f"[ros-nav-bridge] → /{GO_TO_GOAL_TOPIC} /{GO_AROUND_TOPIC} "
                f"/ {INITIAL_TOPIC}, ← /{AMCL_TOPIC}",
                file=sys.stderr,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _last_error = str(exc)
            _reset_ros_handles()
            print(f"[ros-nav-bridge] init failed: {_last_error}", file=sys.stderr)
            return False


def yaw_to_quaternion(yaw: float) -> tuple[float, float, float, float]:
    half = yaw * 0.5
    return (0.0, 0.0, math.sin(half), math.cos(half))


_DEMO_RANK = {"seventy": 1, "scent": 2, "odor": 3}
_DEMO_LABEL = {"seventy": "70% 재발향", "scent": "향 설정", "odor": "악취"}


def _arrival_work_phase() -> str:
    seq = _ui_state.get("arrivalSequence")
    if not isinstance(seq, dict):
        return ""
    return str(seq.get("phase") or "")


def _demo_trip_active() -> bool:
    """출발했거나, 도착 후 청정·발향이 아직 돌고 있으면 시연이 로봇을 잡고 있다."""
    if _pending_goal or _ui_state.get("isNavigating") or _ui_state.get("missionPhase") == "return":
        return True
    try:
        if _get_sequence().running():
            return True
    except Exception:  # noqa: BLE001
        pass
    return _arrival_work_phase() in ("purify", "unscented", "spray")


def _preempt_demo_mission(previous: str, kind: str) -> None:
    """더 높은 시연이 들어오면 진행 중인 낮은 시연만 멈춘다. 새 목표 표시는 지우지 않는다."""
    global _pending_goal
    with _goal_gate:
        _pending_goal = False
    try:
        seq = _get_sequence()
        if seq.running():
            seq.stop()
    except Exception as exc:  # noqa: BLE001
        print(f"[ros-nav-bridge] 낮은 시연 중단 실패: {exc}", file=sys.stderr)
    label = _DEMO_LABEL.get(previous) or "진행 중인 이동"
    print(
        f"[ros-nav-bridge] 시연 우선순위 — {_DEMO_LABEL[kind]}가 {label}보다 우선이라 그 작업을 멈춤",
        file=sys.stderr,
    )


def _begin_demo_mission(kind: str) -> bool:
    """악취 > 향 설정 > 70%. 낮은 시연은 높은 시연이 로봇을 잡고 있으면 출발하지 않는다."""
    global _last_error
    if kind not in _DEMO_RANK:
        return True
    current = str(_ui_state.get("demoMission") or "")
    active = _demo_trip_active()
    if active and current == "odor" and kind != "odor":
        _last_error = "악취 시연이 진행 중이라 그 작업이 끝날 때까지 기다립니다"
        print(f"[ros-nav-bridge] {_last_error} ({_DEMO_LABEL[kind]})", file=sys.stderr)
        return False
    if active and current == "scent" and kind == "seventy":
        _last_error = "향 설정 시연이 진행 중이라 70% 재발향은 기다립니다"
        print(f"[ros-nav-bridge] {_last_error}", file=sys.stderr)
        return False
    if active and not current and kind != "odor" and _arrival_work_phase() in ("purify", "unscented", "spray"):
        _last_error = "진행 중인 시연이 있어 출발하지 않습니다"
        print(f"[ros-nav-bridge] {_last_error} ({_DEMO_LABEL[kind]})", file=sys.stderr)
        return False
    if active and current == kind and kind != "scent":
        pass
    elif active and (
        (current == "seventy" and kind in ("scent", "odor"))
        or (current == "scent" and kind in ("odor", "scent"))
        or (not current and kind == "odor")
    ):
        _preempt_demo_mission(current, kind)
    patch: dict = {"demoMission": kind}
    if kind == "odor":
        patch["sprayFirst"] = False
        patch["sprayChannel"] = None
        patch["clearBeforeSpray"] = False
    merge_ui(patch)
    return True


def _arm_goal_ui() -> None:
    patch = {
        "isNavigating": True,
        "navStatus": "EXECUTING",
        "scentMission": True,
        "xyArrived": False,
        "missionPhase": "return",
    }
    _select_home_ward(patch)
    merge_ui(patch)


def publish_goal(
    x: float = 0.0,
    y: float = 0.0,
    yaw: float = 0.0,
    frame_id: str = FRAME_ID,
    mission: str | None = None,
) -> bool:
    """지도에서 고른 좌표 대신, 저장된 목표로 복귀하는 Empty를 보낸다.
    수동 조작 중이면 명령을 기억만 하고, 조이스틱을 놓는 순간 보낸다."""
    global _pending_goal, _goal_count
    del x, y, yaw, frame_id
    kind = str(mission or "").strip().lower()
    if kind in _DEMO_RANK and not _begin_demo_mission(kind):
        return False
    with _goal_gate:
        if _manual_control:
            _pending_goal = True
            queued = True
        else:
            _pending_goal = False
            queued = False
    if queued:
        _arm_goal_ui()
        print("[ros-nav-bridge] 수동 조작 중 — 복귀 명령을 기억함", file=sys.stderr)
        return True
    result = publish_empty_command("go_to_goal")
    if not result.get("ok"):
        return False
    _arm_goal_ui()
    with _lock:
        _goal_count += 1
    return True


def publish_initial_pose(
    x: float, y: float, yaw: float = 0.0, frame_id: str = FRAME_ID
) -> bool:
    global _initial_count, _last_error, _amcl_pose

    if not ensure_ros():
        return False

    assert _node is not None
    assert _initial_pub is not None
    assert PoseWithCovarianceStamped is not None

    # 받는 노드(주행 Jetson 의 위치 추정)가 없으면 보내도 사라진다. 화면에 실패로 알린다.
    if _initial_pub.get_subscription_count() == 0:
        _last_error = "로봇 주행 프로그램이 꺼져 있습니다 (/initialpose 받는 노드 없음)"
        print(f"[ros-nav-bridge] initialpose 안 보냄: {_last_error}", file=sys.stderr)
        return False

    msg = PoseWithCovarianceStamped()
    msg.header.stamp = _node.get_clock().now().to_msg()
    msg.header.frame_id = frame_id or FRAME_ID
    msg.pose.pose.position.x = float(x)
    msg.pose.pose.position.y = float(y)
    msg.pose.pose.position.z = 0.0
    qx, qy, qz, qw = yaw_to_quaternion(float(yaw))
    msg.pose.pose.orientation.x = qx
    msg.pose.pose.orientation.y = qy
    msg.pose.pose.orientation.z = qz
    msg.pose.pose.orientation.w = qw
    msg.pose.covariance = list(DEFAULT_COVARIANCE)

    try:
        _initial_pub.publish(msg)
        _initial_pub.publish(msg)
    except Exception as exc:  # noqa: BLE001
        if "context is invalid" not in str(exc).lower():
            _last_error = str(exc)
            raise
        print("[ros-nav-bridge] initialpose 컨텍스트 끊김, 재연결", file=sys.stderr)
        _reset_ros_handles()
        if not ensure_ros():
            _last_error = str(exc)
            return False
        assert _initial_pub is not None
        _initial_pub.publish(msg)
        _initial_pub.publish(msg)

    with _lock:
        _initial_count += 1
        # UI에 바로 보이게 낙관적 위치 반영 (amcl 갱신 전)
        _amcl_pose = {
            "live": True,
            "source": "initialpose",
            "frame_id": frame_id or FRAME_ID,
            "x_m": float(x),
            "y_m": float(y),
            "yaw": float(yaw),
            "stamp": time.time(),
        }

    print(
        f"[ros-nav-bridge] → /{INITIAL_TOPIC} x={x:.3f} y={y:.3f} yaw={yaw:.3f}",
        file=sys.stderr,
    )
    _last_error = None
    return True


def publish_empty_command(name: str) -> dict:
    global _last_error

    command = str(name or "").strip()
    topic = EMPTY_COMMANDS.get(command)
    if topic is None:
        return {"ok": False, "error": f"unknown command: {command}"}

    if not ensure_ros():
        return {"ok": False, "error": _last_error or "ros not ready"}

    pub = _empty_pubs.get(command)
    if pub is None or Empty is None:
        return {"ok": False, "error": "command publisher missing"}

    try:
        pub.publish(Empty())
    except Exception as exc:  # noqa: BLE001
        if "context is invalid" not in str(exc).lower():
            _last_error = str(exc)
            return {"ok": False, "error": str(exc)}
        _reset_ros_handles()
        if not ensure_ros():
            _last_error = str(exc)
            return {"ok": False, "error": str(exc)}
        pub = _empty_pubs.get(command)
        if pub is None:
            return {"ok": False, "error": "command publisher missing"}
        pub.publish(Empty())

    with _lock:
        _command_counts[command] = int(_command_counts.get(command) or 0) + 1
        count = _command_counts[command]
    print(f"[ros-nav-bridge] → /{topic} Empty ({count})", file=sys.stderr)
    _last_error = None
    return {
        "ok": True,
        "command": command,
        "topic": f"/{topic}",
        "type": "std_msgs/msg/Empty",
        "published": count,
    }


def _yaw_quaternion(yaw: float) -> tuple[float, float]:
    return math.sin(yaw / 2.0), math.cos(yaw / 2.0)


def publish_teach_zone(kind: str, x: float, y: float, yaw: float, width: float, height: float) -> dict:
    """드래그한 구역 좌표를 주행 젯슨 /third_impact/set_zone 으로 보낸다."""
    global _last_error, _zone_pub
    zone = "region" if kind in {"region", "rectangle", "exclusion"} else None
    if kind in {"boundary", "limit"}:
        zone = "boundary"
    if zone is None:
        return {"ok": False, "error": "kind must be region or boundary"}
    if width < 0.2 or height < 0.2:
        return {"ok": False, "error": "zone is too small"}
    if not ensure_ros():
        return {"ok": False, "error": _last_error or "ros not ready"}
    assert _node is not None
    assert String is not None

    if _zone_pub is None:
        _zone_pub = _node.create_publisher(String, "/third_impact/set_zone", 10)
    deadline = time.monotonic() + 3.0
    while _zone_pub.get_subscription_count() < 1 and time.monotonic() < deadline:
        time.sleep(0.1)
    if _zone_pub.get_subscription_count() < 1:
        return {
            "ok": False,
            "error": "주행 젯슨이 구역 저장을 받고 있지 않습니다",
        }
    msg = String()
    msg.data = json.dumps(
        {
            "kind": zone,
            "x": float(x),
            "y": float(y),
            "yaw": float(yaw),
            "width": float(width),
            "height": float(height),
        }
    )
    try:
        _zone_pub.publish(msg)
    except Exception as exc:  # noqa: BLE001
        _last_error = str(exc)
        return {"ok": False, "error": str(exc)}
    print(
        f"[ros-nav-bridge] → /third_impact/set_zone {zone} "
        f"x={x:.2f} y={y:.2f} {width:.2f}x{height:.2f}",
        file=sys.stderr,
    )
    return {"ok": True, "zone": zone, "topic": "/third_impact/set_zone"}


def start_goal_teach() -> dict:
    """주행 젯슨의 임무 런치를 멈추고 make_goal(teach)을 network:=jetson으로 켠다."""
    if not _teach_lock.acquire(blocking=False):
        return {"ok": False, "error": "목표 설정 전환이 이미 진행 중입니다"}
    script = r"""
set -u
source /opt/ros/humble/setup.bash
if [ -f /home/moonshot/capstone_final_ws/install/setup.bash ]; then
  source /home/moonshot/capstone_final_ws/install/setup.bash
fi
if [ -f /tmp/pure_localization_install/setup.bash ]; then
  source /tmp/pure_localization_install/setup.bash
fi
export ROS_DOMAIN_ID=3
stop_group() {
  sig=$1
  sids=$(ps -eo sid,cmd | awk '/ros2 launch third_impact / && $0 !~ /awk/ {print $1}' | sort -u)
  for sid in $sids; do
    kill "-$sig" -- "-$sid" 2>/dev/null || true
  done
}
stop_group INT
for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
  if ! pgrep -f 'ros2 launch third_impact ' >/dev/null; then
    break
  fi
  sleep 1
done
if pgrep -f 'ros2 launch third_impact ' >/dev/null; then
  stop_group KILL
  sleep 1
fi
if pgrep -f '/third_impact/impact_node' >/dev/null; then
  pkill -KILL -f '/third_impact/impact_node' || true
  sleep 1
fi
sleep 2
: > /tmp/make_goal_jetson_launch.log
setsid nohup ros2 launch third_impact make_goal_launch.py network:=jetson >>/tmp/make_goal_jetson_launch.log 2>&1 </dev/null &
echo "LAUNCH $!"
for _ in $(seq 1 40); do
  if grep -q 'Stop the other impact' /tmp/make_goal_jetson_launch.log; then
    echo LOCK
    exit 1
  fi
  if pgrep -f '/third_impact/impact_node' >/dev/null; then
    echo READY
    exit 0
  fi
  sleep 1
done
echo TIMEOUT
exit 1
"""
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "robot", "bash", "-s"],
            input=script,
            text=True,
            capture_output=True,
            timeout=75,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "목표 설정 모드 전환 시간이 초과되었습니다"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        _teach_lock.release()
    output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    if result.returncode == 0 and "READY" in (result.stdout or ""):
        print("[ros-nav-bridge] make_goal teach started", file=sys.stderr)
        return {"ok": True, "mode": "teach"}
    tail = output[-400:]
    print(f"[ros-nav-bridge] make_goal failed: {tail}", file=sys.stderr)
    return {"ok": False, "error": tail or "목표 설정 모드를 켜지 못했습니다"}


def cancel_navigation() -> dict:
    """복귀를 멈추고 정찰을 재개한다. 속도 토픽은 건드리지 않는다."""
    global _cancel_count, _pending_goal
    with _goal_gate:
        _pending_goal = False
    _get_sequence().stop()
    result = publish_empty_command("go_around")
    with _lock:
        _cancel_count += 1
    if result.get("ok"):
        merge_ui(
            {
                "isNavigating": False,
                "navStatus": "CANCELED",
                "scentMission": False,
                "sprayFirst": False,
                "sprayChannel": None,
                "clearBeforeSpray": False,
                "demoMission": None,
                "missionPhase": "patrol",
            }
        )
    result["cancelled"] = [GO_AROUND_TOPIC]
    return result


def publish_diffusion_complete() -> dict:
    """분사가 끝나면 차단 대기를 풀고 정찰을 재개한다."""
    _get_sequence().stop()
    result = publish_empty_command("go_around")
    if result.get("ok"):
        merge_ui(
            {
                "isNavigating": False,
                "navStatus": None,
                "scentMission": False,
                "sprayFirst": False,
                "sprayChannel": None,
                "clearBeforeSpray": False,
                "demoMission": None,
                "missionPhase": "patrol",
            }
        )
    return result


def get_amcl_pose() -> dict:
    ensure_ros()
    with _lock:
        if _amcl_pose is None:
            return {
                "live": False,
                "source": "amcl",
                "error": "no amcl_pose yet",
            }
        return dict(_amcl_pose)


def _parse_pose_body(raw: bytes) -> tuple[float, float, float, str]:
    body = json.loads(raw.decode("utf-8") if raw else "{}")
    x = float(body["x"])
    y = float(body["y"])
    yaw = float(body.get("yaw", 0.0))
    frame_id = str(body.get("frame_id") or FRAME_ID)
    return x, y, yaw, frame_id


def default_ui_state() -> dict:
    return {
        "rev": 0,
        "wards": [],
        "selectedId": None,
        "dropPin": None,
        "navGoal": None,
        "isNavigating": False,
        "navStatus": None,
        "goalStatus": None,
        "xyArrived": False,
        "locStatus": None,
        "missionPhase": None,
        "missionReady": None,
        "missionAligned": None,
        "manualControl": False,
        "navActive": False,
        "arrivalId": 0,
        "lastEvent": None,
        "localizationText": None,
        "robotDetail": None,
        "robotMode": None,
        "localizationState": None,
        "goalPose": None,
        "mode": "select",
        "poseEstimating": False,
        "scentMission": False,
        "fragranceSpraying": False,
        "fragranceWardId": None,
        "sprayFirst": False,
        "sprayChannel": None,
        "clearBeforeSpray": False,
        "demoMission": None,
        "skipSprayDone": False,
        # 와드에 정해 둔 향. 브라우저 localStorage 만 쓰면 다른 PC 화면이 그대로다.
        "wardScents": {},
        "updatedAt": None,
    }


ROOM_NAME_ALIASES = {
    "room_1": "거실",
    "room1": "거실",
    "ward-home-1": "거실",
    "ward_home_1": "거실",
    "room_2": "주방",
    "room2": "주방",
    "ward-home-2": "주방",
    "ward_home_2": "주방",
}

ROOM_NAME_FROM_LABEL = {
    "room1": "거실",
    "room_1": "거실",
    "302호": "거실",
    "room2": "주방",
    "room_2": "주방",
    "집2": "주방",
}


def _display_ward_name(ward_id: str, name: str) -> str:
    key = str(ward_id or "").strip().lower().replace("-", "_")
    if key in ROOM_NAME_ALIASES:
        return ROOM_NAME_ALIASES[key]
    pretty = str(name or "").strip()
    compact = pretty.lower().replace(" ", "").replace("_", "")
    if compact in ROOM_NAME_FROM_LABEL:
        return ROOM_NAME_FROM_LABEL[compact]
    if pretty in ROOM_NAME_FROM_LABEL:
        return ROOM_NAME_FROM_LABEL[pretty]
    return pretty[:12] or "집"


def _normalize_ward(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    ward_id = str(item.get("id") or "").strip()
    if not ward_id:
        return None
    try:
        x = float(item.get("x"))
        y = float(item.get("y"))
    except (TypeError, ValueError):
        return None
    name = _display_ward_name(ward_id, str(item.get("name") or "집"))
    ward = {"id": ward_id, "name": name, "x": x, "y": y}
    sensor = item.get("sensorId") or item.get("sensor_id")
    if sensor:
        ward["sensorId"] = str(sensor)
    return ward


def _normalize_pin(item: object) -> dict | None:
    if not isinstance(item, dict):
        return None
    try:
        x = float(item.get("x"))
        y = float(item.get("y"))
        yaw = float(item.get("yaw") or 0.0)
    except (TypeError, ValueError):
        return None
    drag_px = item.get("dragPx")
    try:
        drag_px_n = float(drag_px) if drag_px is not None else 0.0
    except (TypeError, ValueError):
        drag_px_n = 0.0
    return {"x": x, "y": y, "yaw": yaw, "dragPx": drag_px_n}


_SCENT_IDS = {
    "mint": "Mint",
    "peppermint": "Mint",
    "lavender": "Lavender",
    "orange": "Orange",
}


def _normalize_ward_scents(raw: object) -> dict:
    """와드별 설정 향. 화면 이름표(와드 오른쪽)가 모든 웹에서 같게 서버가 가진다."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for ward_id, item in list(raw.items())[:8]:
        wid = str(ward_id or "").strip()
        if not wid or not isinstance(item, dict):
            continue
        if item.get("unset") is True:
            out[wid] = {"unset": True}
            continue
        key = str(item.get("fragrance") or "").strip().lower()
        fragrance = _SCENT_IDS.get(key)
        if fragrance is None:
            if "lavender" in key or "라벤더" in key:
                fragrance = "Lavender"
            elif "orange" in key or "오렌지" in key:
                fragrance = "Orange"
            elif "mint" in key or "민트" in key:
                fragrance = "Mint"
            else:
                continue
        try:
            level = int(round(float(item.get("level") or 0)))
        except (TypeError, ValueError):
            level = 0
        out[wid] = {"fragrance": fragrance, "level": max(0, min(100, level))}
    return out


def _load_ui_state() -> dict:
    state = default_ui_state()
    try:
        raw = json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            state.update({key: raw[key] for key in state if key in raw})
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    wards = [_normalize_ward(item) for item in (state.get("wards") or [])]
    state["wards"] = [item for item in wards if item][:MAX_UI_WARDS]
    state["dropPin"] = _normalize_pin(state.get("dropPin"))
    state["navGoal"] = _normalize_pin(state.get("navGoal"))
    state["isNavigating"] = bool(state.get("isNavigating"))
    status = str(state.get("navStatus") or "").strip().upper() or None
    state["navStatus"] = status if status in ALLOWED_NAV_STATUS else None
    goal_status = str(state.get("goalStatus") or "").strip().lower() or None
    state["goalStatus"] = goal_status[:32] if goal_status else None
    state["xyArrived"] = bool(state.get("xyArrived"))
    loc_status = str(state.get("locStatus") or "").strip().lower() or None
    state["locStatus"] = loc_status if loc_status in LOC_STATUS_VALUES else None
    phase = str(state.get("missionPhase") or "").strip().lower() or None
    state["missionPhase"] = phase if phase in MISSION_PHASES else None
    state["missionReady"] = (
        state.get("missionReady") if isinstance(state.get("missionReady"), bool) else None
    )
    state["missionAligned"] = (
        state.get("missionAligned")
        if isinstance(state.get("missionAligned"), bool)
        else None
    )
    state["manualControl"] = bool(state.get("manualControl"))
    state["navActive"] = bool(state.get("navActive"))
    try:
        state["arrivalId"] = max(0, int(state.get("arrivalId") or 0))
    except (TypeError, ValueError):
        state["arrivalId"] = 0
    last_event = str(state.get("lastEvent") or "").strip() or None
    state["lastEvent"] = last_event[:180] if last_event else None
    loc_text = str(state.get("localizationText") or "").strip() or None
    state["localizationText"] = loc_text[:180] if loc_text else None
    detail = str(state.get("robotDetail") or "").strip() or None
    state["robotDetail"] = detail[:180] if detail else None
    robot_mode = str(state.get("robotMode") or "").strip().lower() or None
    state["robotMode"] = robot_mode[:24] if robot_mode else None
    loc_state = str(state.get("localizationState") or "").strip().upper() or None
    state["localizationState"] = loc_state[:32] if loc_state else None
    goal_pose = state.get("goalPose")
    if not isinstance(goal_pose, dict):
        state["goalPose"] = None
    else:
        try:
            state["goalPose"] = {
                "frame_id": str(goal_pose.get("frame_id") or FRAME_ID),
                "x": round(float(goal_pose.get("x")), 3),
                "y": round(float(goal_pose.get("y")), 3),
                "yaw": round(float(goal_pose.get("yaw") or 0.0), 3),
            }
        except (TypeError, ValueError):
            state["goalPose"] = None
    state["mode"] = "move" if state.get("mode") == "move" else "select"
    state["poseEstimating"] = bool(state.get("poseEstimating"))
    state["scentMission"] = bool(state.get("scentMission"))
    state["fragranceSpraying"] = bool(state.get("fragranceSpraying"))
    ward_id = state.get("fragranceWardId")
    state["fragranceWardId"] = str(ward_id) if ward_id else None
    state["wardScents"] = _normalize_ward_scents(state.get("wardScents"))
    state["demoMission"] = None
    state["rev"] = int(state.get("rev") or 0)
    return state


def _save_ui_state(state: dict) -> None:
    UI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = UI_STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(UI_STATE_PATH)


_ui_lock = threading.Lock()
_ui_state = _load_ui_state()


_robot_launch: RobotLaunchWatch | None = None
_ward_dispatch: WardDispatch | None = None


def _robot_link_ok() -> bool:
    """UI 에서 주행 노드가 보이는지: /initialpose 받는 노드가 있으면 연결된 것."""
    pub = _initial_pub
    return pub is not None and pub.get_subscription_count() > 0


def snapshot_ui() -> dict:
    with _ui_lock:
        snap = json.loads(json.dumps(_ui_state))
    if _robot_launch is not None:
        snap["robotLaunch"] = _robot_launch.snapshot()
    if _ward_dispatch is not None:
        # 와드 판정 최근 기록 (화면 막대그래프). rev 를 올리지 않는다.
        snap["wardHistory"] = _ward_dispatch.history()
    quality = _loc_quality
    if quality is not None and time.time() - quality.get("at", 0) < 10:
        snap["localizationQuality"] = quality
    for ward in snap.get("wards") or []:
        if isinstance(ward, dict):
            ward["name"] = _display_ward_name(ward.get("id"), ward.get("name"))
    return snap


def _home_scent_channel(state: dict) -> str | None:
    """주방 와드를 뺀 핀 이름표 향."""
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


def _drop_old_scent_trip(old: str, new: str) -> None:
    """향을 바꾸면 이전 향의 70% 출발은 기억에서 지우고, 이미 나갔으면 취소한다."""
    global _pending_goal
    channel = str(_ui_state.get("sprayChannel") or "")
    if channel == new and (_ui_state.get("sprayFirst") or _ui_state.get("clearBeforeSpray")):
        return
    phase = str((_ui_state.get("arrivalSequence") or {}).get("phase") or "")
    if phase not in ("", "done", "stopped"):
        return
    with _goal_gate:
        pending = bool(_pending_goal)
        old_trip = channel == old and (
            bool(_ui_state.get("sprayFirst")) or bool(_ui_state.get("isNavigating")) or pending
        )
        if not old_trip:
            return
        if pending:
            _pending_goal = False
    published = bool(_ui_state.get("isNavigating")) and not pending
    if not published:
        merge_ui(
            {
                "isNavigating": False,
                "navStatus": None,
                "scentMission": False,
                "sprayFirst": False,
                "sprayChannel": None,
                "clearBeforeSpray": False,
                "missionPhase": "manual" if _manual_control else "patrol",
            }
        )
        print(f"[ros-nav-bridge] 향 변경 {old} → {new} — 대기 중이던 {old} 출발 취소", file=sys.stderr)
        return
    print(f"[ros-nav-bridge] 향 변경 {old} → {new} — 진행 중이던 {old} 출발 취소", file=sys.stderr)
    cancel_navigation()


def merge_ui(patch: dict | None) -> dict:
    if not isinstance(patch, dict):
        return snapshot_ui()

    scent_change = None
    with _ui_lock:
        if "wards" in patch:
            wards = [_normalize_ward(item) for item in (patch.get("wards") or [])]
            _ui_state["wards"] = [item for item in wards if item][:MAX_UI_WARDS]
        if "selectedId" in patch:
            selected = patch.get("selectedId")
            _ui_state["selectedId"] = str(selected) if selected else None
        if "dropPin" in patch:
            _ui_state["dropPin"] = _normalize_pin(patch.get("dropPin"))
        if "navGoal" in patch:
            _ui_state["navGoal"] = _normalize_pin(patch.get("navGoal"))
        if "isNavigating" in patch:
            _ui_state["isNavigating"] = bool(patch.get("isNavigating"))
        if "navStatus" in patch:
            status = str(patch.get("navStatus") or "").strip().upper() or None
            _ui_state["navStatus"] = (
                status if status in ALLOWED_NAV_STATUS else None
            )
        if "goalStatus" in patch:
            goal_status = str(patch.get("goalStatus") or "").strip().lower() or None
            _ui_state["goalStatus"] = goal_status[:32] if goal_status else None
        if "xyArrived" in patch:
            _ui_state["xyArrived"] = bool(patch.get("xyArrived"))
        if "locStatus" in patch:
            loc_status = str(patch.get("locStatus") or "").strip().lower() or None
            _ui_state["locStatus"] = (
                loc_status if loc_status in LOC_STATUS_VALUES else None
            )
        if "missionPhase" in patch:
            phase = str(patch.get("missionPhase") or "").strip().lower() or None
            _ui_state["missionPhase"] = phase if phase in MISSION_PHASES else None
        if "demoMission" in patch:
            mission = str(patch.get("demoMission") or "").strip().lower()
            _ui_state["demoMission"] = mission if mission in _DEMO_RANK else None
        if "missionReady" in patch:
            ready = patch.get("missionReady")
            _ui_state["missionReady"] = ready if isinstance(ready, bool) else None
        if "missionAligned" in patch:
            aligned = patch.get("missionAligned")
            _ui_state["missionAligned"] = aligned if isinstance(aligned, bool) else None
        if "manualControl" in patch:
            _ui_state["manualControl"] = bool(patch.get("manualControl"))
        if "navActive" in patch:
            # 로봇이 실제로 주행(목표 요청·실행) 중인지
            _ui_state["navActive"] = bool(patch.get("navActive"))
        if "arrivalId" in patch:
            try:
                _ui_state["arrivalId"] = max(0, int(patch.get("arrivalId") or 0))
            except (TypeError, ValueError):
                _ui_state["arrivalId"] = 0
        if "lastEvent" in patch:
            text = str(patch.get("lastEvent") or "").strip()
            _ui_state["lastEvent"] = text[:180] or None
        if "localizationText" in patch:
            text = str(patch.get("localizationText") or "").strip()
            _ui_state["localizationText"] = text[:180] or None
        if "robotDetail" in patch:
            text = str(patch.get("robotDetail") or "").strip()
            _ui_state["robotDetail"] = text[:180] or None
        if "robotMode" in patch:
            robot_mode = str(patch.get("robotMode") or "").strip().lower()
            _ui_state["robotMode"] = robot_mode[:24] or None
        if "localizationState" in patch:
            loc_state = str(patch.get("localizationState") or "").strip().upper()
            _ui_state["localizationState"] = loc_state[:32] or None
        if "goalPose" in patch:
            goal_pose = patch.get("goalPose")
            if not isinstance(goal_pose, dict):
                _ui_state["goalPose"] = None
            else:
                try:
                    _ui_state["goalPose"] = {
                        "frame_id": str(goal_pose.get("frame_id") or FRAME_ID),
                        "x": round(float(goal_pose.get("x")), 3),
                        "y": round(float(goal_pose.get("y")), 3),
                        "yaw": round(float(goal_pose.get("yaw") or 0.0), 3),
                    }
                except (TypeError, ValueError):
                    _ui_state["goalPose"] = None
        if "wardState" in patch:
            ward = patch.get("wardState")
            _ui_state["wardState"] = ward if isinstance(ward, dict) else None
        if "wardOnline" in patch:   # 11/17 와드 status (online / LWT offline)
            online = patch.get("wardOnline")
            _ui_state["wardOnline"] = online if isinstance(online, dict) else None
        if "arrivalSequence" in patch:
            seq = patch.get("arrivalSequence")
            _ui_state["arrivalSequence"] = seq if isinstance(seq, dict) else None
        if "mode" in patch:
            _ui_state["mode"] = "move" if patch.get("mode") == "move" else "select"
        if "poseEstimating" in patch:
            _ui_state["poseEstimating"] = bool(patch.get("poseEstimating"))
        if "scentMission" in patch:
            _ui_state["scentMission"] = bool(patch.get("scentMission"))
        if "fragranceSpraying" in patch:
            _ui_state["fragranceSpraying"] = bool(patch.get("fragranceSpraying"))
        if "fragranceWardId" in patch:
            ward_id = patch.get("fragranceWardId")
            _ui_state["fragranceWardId"] = str(ward_id) if ward_id else None
        if "sprayFirst" in patch:
            _ui_state["sprayFirst"] = bool(patch.get("sprayFirst"))
        if "clearBeforeSpray" in patch:
            _ui_state["clearBeforeSpray"] = bool(patch.get("clearBeforeSpray"))
        if "skipSprayDone" in patch:
            _ui_state["skipSprayDone"] = bool(patch.get("skipSprayDone"))
        if "sprayChannel" in patch:
            channel = str(patch.get("sprayChannel") or "").strip().lower()
            _ui_state["sprayChannel"] = channel if channel in ("mint", "lavender", "orange") else None
        if "wardScents" in patch:
            before = _home_scent_channel(_ui_state)
            _ui_state["wardScents"] = _normalize_ward_scents(patch.get("wardScents"))
            after = _home_scent_channel(_ui_state)
            scent_change = (before, after) if before and after and before != after else None

        _ui_state["rev"] = int(_ui_state.get("rev") or 0) + 1
        _ui_state["updatedAt"] = time.time()
        _save_ui_state(_ui_state)
        saved = json.loads(json.dumps(_ui_state))
    if scent_change:
        _drop_old_scent_trip(scent_change[0], scent_change[1])
    return saved


class Handler(BaseHTTPRequestHandler):
    timeout = None
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except Exception as exc:  # noqa: BLE001
            print(f"[ros-nav-bridge] send_json 실패: {exc}", file=sys.stderr)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/nav/robot_launch":
            self._send_json(
                200,
                _robot_launch.snapshot() if _robot_launch else {"state": "unknown"},
            )
            return
        if path == "/api/nav/pose":
            self._send_json(200, get_amcl_pose())
            return

        if path == "/api/nav/ui":
            self._send_json(200, {"ok": True, "state": snapshot_ui()})
            return

        if path == "/api/nav/zones":
            self._send_json(200, {"ok": True, "zones": patrol_zones()})
            return

        if path not in ("/api/nav/health", "/api/nav/status"):
            self._send_json(404, {"ok": False})
            return

        ready = ensure_ros()
        pose = get_amcl_pose()
        ui = snapshot_ui()
        self._send_json(
            200,
            {
                "ok": True,
                "ready": ready,
                "go_to_goal_topic": f"/{GO_TO_GOAL_TOPIC}",
                "go_around_topic": f"/{GO_AROUND_TOPIC}",
                "save_goal_topic": f"/{SAVE_GOAL_TOPIC}",
                "save_boundary_topic": f"/{SAVE_BOUNDARY_TOPIC}",
                "save_region_topic": f"/{SAVE_REGION_TOPIC}",
                "arrival_topic": f"/{ARRIVAL_TOPIC}",
                "status_topic": f"/{IMPACT_STATUS_TOPIC}",
                "events_topic": f"/{IMPACT_EVENTS_TOPIC}",
                "localization_topic": f"/{LOCALIZATION_TOPIC}",
                "manual_topic": f"/{MANUAL_TOPIC}",
                "goal_pose_topic": f"/{IMPACT_GOAL_TOPIC}",
                "initial_topic": f"/{INITIAL_TOPIC}",
                "amcl_topic": f"/{AMCL_TOPIC}",
                "frame_id": FRAME_ID,
                "goal_published": _goal_count,
                "initial_published": _initial_count,
                "cancel_published": _cancel_count,
                "commands": dict(_command_counts),
                "mission_phase": ui.get("missionPhase"),
                "mission_ready": ui.get("missionReady"),
                "loc_status": ui.get("locStatus"),
                "manual_control": ui.get("manualControl"),
                "amcl_live": bool(pose.get("live")),
                "error": _last_error,
            },
        )

    def do_PUT(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/api/nav/ui":
            self._send_json(404, {"ok": False})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") if raw else "{}")
            if not isinstance(body, dict):
                raise ValueError("state must be an object")
        except (json.JSONDecodeError, ValueError) as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        patch = body.get("state", body)
        self._send_json(200, {"ok": True, "state": merge_ui(patch)})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/nav/robot_launch":
            # 화면 버튼: {"action": "start" | "stop" | "force_stop"}
            length = int(self.headers.get("Content-Length", "0"))
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except Exception:  # noqa: BLE001
                body = {}
            if _robot_launch is None:
                self._send_json(503, {"ok": False, "error": "감시가 아직 시작되지 않았습니다"})
                return
            result = _robot_launch.control(str(body.get("action") or ""))
            self._send_json(200 if result.get("ok") else 409, result)
            return

        if path == "/api/nav/cancel":
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            try:
                result = cancel_navigation()
            except Exception as exc:  # noqa: BLE001
                print(f"[ros-nav-bridge] cancel handler: {exc}", file=sys.stderr)
                result = {"ok": False, "error": str(exc)}
            self._send_json(200 if result.get("ok") else 503, result)
            return

        if path == "/api/nav/demo-peak":
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            result = _get_sequence().finish_patrol_if_idle()
            self._send_json(200 if result.get("ok") else 503, result)
            return

        if path in ("/api/nav/diffusion_complete", "/api/nav/go_around"):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            result = publish_diffusion_complete()
            self._send_json(200 if result.get("ok") else 503, result)
            return

        if path == "/api/nav/fragrance/stop":
            # 화면 '발향 중지': 도착 순서가 돌면 멈추고, 아니면 분무만 끈다
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            result = _get_sequence().stop_mist()
            self._send_json(200 if result.get("ok") else 502, result)
            return

        if path in ("/api/nav/arrival_sequence/test", "/api/nav/arrival_sequence/stop"):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") if raw else "{}") or {}
            except (json.JSONDecodeError, TypeError, ValueError):
                body = {}
            seq = _get_sequence()
            if path.endswith("/test"):
                result = seq.start(body.get("purify_sec"), body.get("spray_sec"), reason="test",
                                   go_around=bool(body.get("go_around", False)))
            else:
                result = seq.stop()
            self._send_json(200 if result.get("ok") else 409, result)
            return

        if path == "/api/nav/command":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") if raw else "{}")
                command = str(body.get("command") or body.get("name") or "")
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            result = publish_empty_command(command)
            self._send_json(200 if result.get("ok") else 400, result)
            return

        if path == "/api/nav/teach/start":
            result = start_goal_teach()
            self._send_json(200 if result.get("ok") else 500, result)
            return

        if path == "/api/nav/teach/zone":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") if raw else "{}")
                result = publish_teach_zone(
                    str(body.get("kind") or ""),
                    float(body["x"]),
                    float(body["y"]),
                    float(body.get("yaw") or 0.0),
                    float(body["width"]),
                    float(body["height"]),
                )
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            self._send_json(200 if result.get("ok") else 400, result)
            return

        if path not in ("/api/nav/goal", "/api/nav/initialpose"):
            self._send_json(404, {"ok": False})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"

        try:
            x, y, yaw, frame_id = _parse_pose_body(raw)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "error": f"invalid body: {exc}"})
            return

        try:
            if path == "/api/nav/goal":
                mission = None
                try:
                    parsed = json.loads(raw or b"{}")
                    if isinstance(parsed, dict):
                        mission = parsed.get("mission")
                except (json.JSONDecodeError, TypeError, ValueError):
                    mission = None
                sent = publish_goal(x, y, yaw, frame_id, mission=mission)
                topic = f"/{GO_TO_GOAL_TOPIC}"
            else:
                sent = publish_initial_pose(x, y, yaw, frame_id)
                topic = f"/{INITIAL_TOPIC}"
            self._send_json(
                200 if sent else 503,
                {
                    "ok": sent,
                    "sent": sent,
                    "x": x,
                    "y": y,
                    "yaw": yaw,
                    "frame_id": frame_id,
                    "topic": topic,
                    "error": None if sent else _last_error,
                },
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[ros-nav-bridge] {path} 실패: {exc}", file=sys.stderr)
            self._send_json(
                200,
                {
                    "ok": False,
                    "error": str(exc) or "initialpose publish failed",
                    "topic": path,
                },
            )


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True


_sequence: ArrivalSequence | None = None


def _go_around_after_sequence() -> dict:
    """도착 후 청정·발향이 끝나면 정찰 재개 (publish_diffusion_complete 와 같지만 순서를 멈추지 않음)."""
    skip_done = bool(snapshot_ui().get("skipSprayDone"))
    result = publish_empty_command("go_around")
    if result.get("ok"):
        merge_ui({
            "isNavigating": False,
            "navStatus": None,
            "scentMission": False,
            "sprayFirst": False,
            "sprayChannel": None,
            "clearBeforeSpray": False,
            "demoMission": None,
            "skipSprayDone": False,
            "missionPhase": "patrol",
        })
        if not skip_done:
            speak(SPRAY_DONE)
    return result


def _get_sequence() -> ArrivalSequence:
    global _sequence
    if _sequence is None:
        _sequence = ArrivalSequence(merge_ui, _go_around_after_sequence)
    return _sequence


def main() -> None:
    server = Server(("127.0.0.1", PORT), Handler)
    print(
        f"[ros-nav-bridge] http://127.0.0.1:{PORT} "
        f"→ /{GO_TO_GOAL_TOPIC} /{GO_AROUND_TOPIC} /{INITIAL_TOPIC}, "
        f"← /{ARRIVAL_TOPIC} /{IMPACT_STATUS_TOPIC} /{AMCL_TOPIC}",
        file=sys.stderr,
    )
    _import_ros()
    threading.Thread(target=ensure_ros, daemon=True).start()
    global _ward_dispatch
    _ward_dispatch = WardDispatch(
        lambda: publish_goal(mission="odor"),
        snapshot_ui,
        merge_ui,
        lambda: _get_sequence().running(),
    )
    _ward_dispatch.start()
    global _robot_launch
    _robot_launch = RobotLaunchWatch(
        link_check=_robot_link_ok,
        log=lambda msg: print(f"[ros-nav-bridge] {msg}", file=sys.stderr),
    ).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if _ctx is not None and _ctx.ok() and _node is not None:
                _node.destroy_node()
                rclpy.shutdown(context=_ctx)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()

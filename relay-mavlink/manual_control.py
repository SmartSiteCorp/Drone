"""
Pilotage manuel (relay:control / relay:control:stop) reçu via Socket.IO.

Chaque message contient des axes normalisés [-1, 1] (forward, right, vertical, yaw)
convertis en consigne de vitesse MAVLink (SET_POSITION_TARGET_LOCAL_NED, repère BODY).
Le drone doit être armé et en mode GUIDED.
Un watchdog remet les vitesses à zéro si aucun message n'arrive pendant CONTROL_TIMEOUT_S.
"""
import math
import os
import threading
import time
from typing import Any, Dict, Optional

from pymavlink import mavutil

CONTROL_MAX_SPEED_XY = float(os.getenv("CONTROL_MAX_SPEED_XY", "3.0"))  # m/s
CONTROL_MAX_SPEED_Z = float(os.getenv("CONTROL_MAX_SPEED_Z", "1.5"))  # m/s
CONTROL_MAX_YAW_RATE_DEG = float(os.getenv("CONTROL_MAX_YAW_RATE_DEG", "45.0"))  # deg/s
CONTROL_TIMEOUT_S = 0.75

# Ignore position, accélération et yaw absolu : seules les vitesses et le yaw_rate sont utilisés.
_VELOCITY_TYPE_MASK = 1 | 2 | 4 | 64 | 128 | 256 | 1024
_AXES = ("forward", "right", "vertical", "yaw")


class ManualControl:
    def __init__(self, mav_connection: mavutil.mavfile, drone_id: str):
        self.mav = mav_connection
        self.drone_id = drone_id
        self._lock = threading.Lock()
        self._session: Optional[Dict[str, Any]] = None
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="control-watchdog", daemon=True)
        self._watchdog.start()

    def handle_control(self, payload: Any) -> None:
        if not isinstance(payload, dict) or payload.get("droneId") != self.drone_id:
            return

        session_id = payload.get("sessionId")
        seq = payload.get("seq")
        axes = {name: payload.get(name) for name in _AXES}
        if (
            not isinstance(session_id, str)
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or any(
                not isinstance(v, (int, float)) or isinstance(v, bool)
                or not math.isfinite(v) or not -1 <= v <= 1
                for v in axes.values()
            )
        ):
            print("[control] relay:control invalide ignoré")
            return

        with self._lock:
            current = self._session
            # Ignore les messages en retard ou une session déjà expirée.
            if current and current["session_id"] == session_id and (seq <= current["seq"] or current["expired"]):
                return
            if not current or current["session_id"] != session_id:
                print(f"[control] Nouvelle session de pilotage {session_id} (drone {self.drone_id})")
            if any(axes.values()) and (not current or not any(current.get("axes", {}).values())):
                print(f"[control] Mouvement reçu : {axes}")
            self._session = {
                "session_id": session_id,
                "seq": seq,
                "last_update": time.monotonic(),
                "expired": False,
                "axes": axes,
            }

        self._send_velocity(**axes)

    def handle_stop(self, payload: Any) -> None:
        if not isinstance(payload, dict) or payload.get("droneId") != self.drone_id:
            return
        with self._lock:
            if not self._session or self._session["session_id"] != payload.get("sessionId"):
                return
            self._session = None
        self._send_velocity(0, 0, 0, 0)
        print("[control] Pilotage manuel arrêté")

    def _watchdog_loop(self) -> None:
        while True:
            expired = False
            with self._lock:
                s = self._session
                if s and not s["expired"] and time.monotonic() - s["last_update"] > CONTROL_TIMEOUT_S:
                    s["expired"] = True
                    expired = True
            if expired:
                self._send_velocity(0, 0, 0, 0)
                print("[control] Watchdog : plus de consigne reçue, vitesses remises à zéro")
            time.sleep(0.05)

    def _send_velocity(self, forward: float, right: float, vertical: float, yaw: float) -> None:
        self.mav.mav.set_position_target_local_ned_send(
            int(time.monotonic() * 1000) & 0xFFFFFFFF,
            self.mav.target_system,
            self.mav.target_component,
            mavutil.mavlink.MAV_FRAME_BODY_NED,
            _VELOCITY_TYPE_MASK,
            0, 0, 0,
            forward * CONTROL_MAX_SPEED_XY,
            right * CONTROL_MAX_SPEED_XY,
            -vertical * CONTROL_MAX_SPEED_Z,  # NED : z positif vers le bas
            0, 0, 0,
            0,
            yaw * math.radians(CONTROL_MAX_YAW_RATE_DEG),
        )

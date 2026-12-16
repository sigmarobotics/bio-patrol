import asyncio
import logging
import random
import sqlite3
import time
from typing import Any, Dict, List, Optional
from datetime import datetime
from services.fleet_api import FleetAPI
from services.notifications import AnomalyEvent, Severity, Source, dispatcher
from services.notifications.evaluator import (
    BioScanFailureEvaluator, ScanOutcome, VitalsOutOfBandEvaluator, classify_scan,
)
from services import announcer, demo_data
from services.integration import board_publisher
from common_types import (
    Task, TaskStep, TaskStatus, StepStatus, StepResult, StepAction,
    NON_CRITICAL_ACTIONS, get_now,
)
from dependencies import get_bio_sensor_client
from utils.grpc_errors import is_connection_error
from utils.sqlite_wal import connect_db
from settings.config import get_runtime_settings

logger = logging.getLogger("kachaka.task_runtime")

_bio_scan_evaluator = BioScanFailureEvaluator()
_vitals_evaluator = VitalsOutOfBandEvaluator()

# Kachaka puts its shelf down and drives to the charger on its own when the
# battery runs out — the moving-shelf id then disappears exactly like a drop
# and the run gets a CRITICAL "shelf dropped" alarm nobody can act on. Below
# this level a release backed by a charging / return-home signal is read as
# that auto-recharge instead.
LOW_BATTERY_RELEASE_PCT = 20.0

# kachaka_core.get_battery returns power_status as ``str(pb2.PowerSupplyStatus)``
# — a numeric string on firmware 3.16 ("1" CHARGING, "4" FULL). The names are
# accepted too so a toolkit that starts returning them keeps working.
_CHARGING_POWER_STATUSES = {
    "1", "4", "CHARGING", "FULL",
    "POWER_SUPPLY_STATUS_CHARGING", "POWER_SUPPLY_STATUS_FULL",
}

# A robot that stopped answering is not a robot that dropped its shelf
# (2026-08-10 新營: the robot left the network mid-patrol and the failed reads
# became a CRITICAL drop alarm). The state watcher must see this many
# consecutive failed polls before calling the robot gone — a single transient
# gRPC hiccup is normal and stays silent.
DISCONNECT_POLL_THRESHOLD = 3
# A release signal is verified against the robot before it is believed: up to
# this many single get_moving_shelf_id reads (the watcher's own read, 5 s
# deadline, no retry layer), this far apart, so a WiFi blip that raised the
# signal has time to end (板橋 blips last 4–12 s); ~12 s on a dead robot.
SHELF_VERIFY_POLLS = 2
SHELF_VERIFY_INTERVAL = 2.0
# A run's final return_shelf failed with no drop: before deciding the shelf is
# stranded on the robot, wait up to this many command-state reads, this far
# apart, for a still-running placement (TIMEOUT does not cancel it) to end.
# Never a retry of return_shelf itself.
RETURN_SHELF_SETTLE_POLLS = 15
RETURN_SHELF_SETTLE_INTERVAL = 2.0
# return_home refused because furniture is docked: 11501 / 11019 「車上有家具
# 不能充電」 — the firmware's own word that the shelf is still on the robot.
CHARGE_REFUSED_WITH_SHELF = (11501, 11019)
# Move refused because someone pressed the robot's pause (power) button:
# 10107 / 21051 「Kachaka is paused」. A facility-side cause, not a route
# problem — the bed card must not read 未到床邊 (hlg 2026-12-17, 22/22 beds).
ROBOT_PAUSED_CODES = (10107, 21051)
SKIP_DETAIL_UNREACHABLE = "機器人無法移動到床邊"
SKIP_DETAIL_PAUSED = "機器人被按下暫停鍵"
# False release signals tolerated at one step boundary before the next one is
# handled as a drop regardless (a flapping moving-shelf read must not spin
# the run there); progress to another step resets the count.
FALSE_SIGNAL_CAP = 5

# PFR: this pack's BMU has no proper regulation, so motor start/stop swings the
# rail voltage and the reported percentage with it — their own app shows only
# high/medium/low rather than a number. The field record matches: all 11 battery
# aborts up to 2026-09-16 fired while the robot was driving and none during a
# stationary bio_scan dwell, although the robot stood still for 76% of a run.
# So a single in-motion reading is the least trustworthy input we have, and it
# was driving the most irreversible decision in the run. Battery is still READ
# on the old cadence (every sample is logged, in motion or not — that log is how
# the sag gets characterised), but only stationary samples can abort, and only
# this many consecutive ones.
BATTERY_ABORT_CONSECUTIVE = 2

# Motors stop before the dwell starts, but the rail needs a moment to recover
# from the stopping transient — ignore samples taken inside this window.
BATTERY_SETTLE_SECONDS = 5.0

# Steps that put the robot in motion. Everything else (bio_scan, wait, speak,
# play_sound, reset_shelf_pose) leaves it standing still, and so does the gap
# between steps — including a bed whose scan was skipped because its move
# failed. Keying the stationary window off this set rather than off bio_scan
# keeps the abort alive on demo runs (WAIT steps, no bio_scan at all) and on
# runs whose moves keep failing — the two cases that burn the most charge.
MOTION_ACTIONS = frozenset({
    StepAction.MOVE_TO_POSE.value,
    StepAction.MOVE_TO_LOCATION.value,
    StepAction.DOCK_SHELF.value,
    StepAction.UNDOCK_SHELF.value,
    StepAction.MOVE_SHELF.value,
    StepAction.RETURN_SHELF.value,
    StepAction.RETURN_HOME.value,
})


def classify_shelf_release(battery: dict, command_state: dict,
                           *, disconnected: bool = False) -> str:
    """Why the moving-shelf id vanished: ``disconnected`` /
    ``low_battery_return`` / ``drop``.

    ``battery`` is a kachaka_core ``get_battery`` dict
    ({ok, percentage, power_status}); ``command_state`` a ``get_command_state``
    dict ({ok, state, command, is_running}). ``disconnected`` says the robot
    itself is unreachable — then nothing was actually observed, and claiming
    either "dropped" or "did not drop" would be a guess, so the release is
    reported as unknown. A robot that answers keeps the old rules: anything
    unreadable stays a drop, because a missed drop leaves a shelf loose in a
    hospital corridor.
    """
    if disconnected:
        return "disconnected"
    if not battery.get("ok"):
        return "drop"
    pct = battery.get("percentage")
    if not isinstance(pct, (int, float)) or pct > LOW_BATTERY_RELEASE_PCT:
        return "drop"
    if str(battery.get("power_status", "")).upper() in _CHARGING_POWER_STATUSES:
        return "low_battery_return"
    if "return_home_command" in str((command_state or {}).get("command") or ""):
        return "low_battery_return"
    return "drop"

# --- global states ---
tasks_db: Dict[str, Task] = {}
engines: Dict[str, "TaskEngine"] = {}
task_queues: Dict[str, asyncio.Queue] = {}
current_tasks: Dict[str, str] = {}  # robot_id -> task_id


def clear_shelf_dropped_tasks(*, only_disconnect: bool = False,
                              shelf_id: Optional[str] = None,
                              reason: str = "") -> int:
    """Mark SHELF_DROPPED tasks DONE; returns how many were cleared.

    One robot, one shelf: the manual recover-shelf action means a human has
    just re-established the physical situation, so every standing drop alert
    is stale — clear them all. With ``only_disconnect=True`` only
    offline-type alerts (metadata.disconnect) are swept: the same "robot is
    offline" fact never needs N alerts, while a real CRITICAL drop is only
    cleared by a recovery that physically verifies the shelf — the manual
    recover-shelf action, or a later patrol run's successful return_shelf
    (pass ``shelf_id``: only alerts recorded against that exact shelf are
    swept).
    """
    cleared = 0
    for task in tasks_db.values():
        if task.status != TaskStatus.SHELF_DROPPED:
            continue
        meta = task.metadata or {}
        if only_disconnect and meta.get("disconnect") is not True:
            continue
        if shelf_id is not None and meta.get("shelf_id") != shelf_id:
            continue
        task.status = TaskStatus.DONE
        cleared += 1
    if cleared:
        logger.info(f"Cleared {cleared} shelf_dropped task(s) ({reason})")
    return cleared


async def submit_task(task: Task):
    """Submit a task for execution. Routes directly to the robot's queue."""
    robot_id = task.robot_id or "kachaka"
    task.robot_id = robot_id
    if robot_id not in task_queues:
        logger.error(f"Robot '{robot_id}' not registered. Failing task {task.task_id}.")
        task.status = TaskStatus.FAILED
        tasks_db[task.task_id] = task
        return
    task.status = TaskStatus.QUEUED
    tasks_db[task.task_id] = task
    await task_queues[robot_id].put(task)
    logger.info(f"Task {task.task_id} submitted to robot {robot_id}")


async def submit_cleanup_task(robot_id: str,
                              metadata_extra: Optional[dict] = None,
                              force_shelf_id: Optional[str] = None) -> Optional[str]:
    """取消載棚車任務後的收工:身上還有棚車就先歸位,再回充。

    操作者按「停止」的語意是「收工」,不是「原地棄置」。持棚車與否問機器人
    本人(get_moving_shelf)——引擎的 _current_shelf_id 只在 move_shelf 完整
    跑完後才設,第一段移動途中取消會漏抓(2026-08-18 板橋現場)。
    `metadata_extra` 帶原任務的旗標(IT-24 announce_after_home),mode 一律是 cleanup。
    """
    from dependencies import get_fleet
    from common_types import generate_task_id
    shelf_id = None
    try:
        res = await get_fleet().get_moving_shelf(robot_id)
        shelf_id = res.get("shelf_id")
    except Exception as e:
        logger.warning(f"Cleanup: moving-shelf query failed, assuming none held: {e}")
    if not shelf_id and force_shelf_id:
        # The firmware refused to charge 「車上有家具」 while this read said
        # none: trust the refusal and park the named shelf.
        shelf_id = force_shelf_id
    steps = []
    if shelf_id:
        steps.append(TaskStep(
            step_id="cleanup_return_shelf", action=StepAction.RETURN_SHELF.value,
            params={"shelf_id": shelf_id}, status=StepStatus.PENDING))
    steps.append(TaskStep(
        step_id="cleanup_return_home", action=StepAction.RETURN_HOME.value,
        params={}, status=StepStatus.PENDING))
    task = Task(task_id=generate_task_id(), robot_id=robot_id, steps=steps,
                status=TaskStatus.QUEUED,
                metadata={**(metadata_extra or {}), "mode": "cleanup"})
    await submit_task(task)
    logger.info(f"Cleanup task {task.task_id} queued (shelf={shelf_id or 'none'})")
    return task.task_id


class TaskEngine:
    def __init__(self, fleet_api: FleetAPI, robot_id: str):
        self.fleet = fleet_api
        self.robot_id = robot_id
        self._shelf_names: Dict[str, str] = {}
        self._location_names: Dict[str, str] = {}
        self.shelf_drop_event: Optional[asyncio.Event] = None
        self._state_watcher_task: Optional[asyncio.Task] = None
        self._state_watcher_stop = False
        # True while return_shelf is placing the shelf — the moving-shelf id
        # legitimately disappears then, and the watcher must not call it a drop.
        self._shelf_release_expected = False
        # True once the robot stopped answering: the run still pauses, but the
        # shelf state is reported as unknown instead of dropped.
        self._disconnect_suspected = False
        # Set beside shelf_drop_event by the watcher's raise: whether it had
        # seen a shelf on the robot. None for a signal from the controller's
        # own monitor (which fires only after confirming the dock).
        self._signal_shelf_confirmed: Optional[bool] = None
        # False release signals this run; past the cap the next one is
        # handled as a drop so a flapping shelf read cannot spin the run at
        # one step boundary forever.
        self._false_signals = 0
        self._false_signal_step: Optional[int] = None
        # monotonic timestamp of the current stationary window, or None while a
        # motion step is in flight — see MOTION_ACTIONS / BATTERY_ABORT_CONSECUTIVE.
        self._stationary_since: Optional[float] = None
        self._low_battery_streak = 0
        # Consecutive beds whose whole scan window saw no sensor message (IT-23).
        self._silent_streak = 0
        # Set when the abort fires, so a dwell already waiting out its scan
        # window stops now instead of at the next step boundary.
        self._battery_abort_event: Optional[asyncio.Event] = None
        # IT-25: demo runs never reach the whiteboard; set per run in run_task.
        self._board_demo = False
        self._action_handlers: Dict[str, Any] = {
            StepAction.SPEAK.value: self._do_speak,
            StepAction.MOVE_TO_POSE.value: self._do_move_to_pose,
            StepAction.MOVE_TO_LOCATION.value: self._do_move_to_location,
            StepAction.DOCK_SHELF.value: self._do_dock_shelf,
            StepAction.UNDOCK_SHELF.value: self._do_undock_shelf,
            StepAction.MOVE_SHELF.value: self._do_move_shelf,
            StepAction.RETURN_SHELF.value: self._do_return_shelf,
            StepAction.RESET_SHELF_POSE.value: self._do_reset_shelf_pose,
            StepAction.RETURN_HOME.value: self._do_return_home,
            StepAction.BIO_SCAN.value: self._do_bio_scan,
            StepAction.WAIT.value: self._do_wait,
            StepAction.PLAY_SOUND.value: self._do_play_sound,
            StepAction.DEMO_SCAN.value: self._do_demo_scan,
        }

    async def _refresh_name_cache(self):
        """Fetch shelf/location names from robot for readable logs"""
        try:
            shelves_res, locations_res = await asyncio.gather(
                self.fleet.get_shelves(self.robot_id),
                self.fleet.get_locations(self.robot_id),
            )
            if shelves_res.get("ok"):
                self._shelf_names = {s["id"]: s["name"] for s in shelves_res.get("shelves", [])}
            if locations_res.get("ok"):
                self._location_names = {loc["id"]: loc["name"] for loc in locations_res.get("locations", [])}
        except Exception as e:
            logger.warning(f"Failed to refresh name cache: {e}")

    def _format_params(self, params: Dict[str, Any]) -> str:
        """Format step params with resolved names for shelf_id/location_id"""
        if not params:
            return ""
        parts = []
        for k, v in params.items():
            if k == "shelf_id" and v in self._shelf_names:
                parts.append(f"{k}={v}({self._shelf_names[v]})")
            elif k == "location_id" and v in self._location_names:
                parts.append(f"{k}={v}({self._location_names[v]})")
            else:
                parts.append(f"{k}={v}")
        return ", ".join(parts)

    # ── Shelf state watcher ───────────────────────────────────────────

    async def _watch_shelf_state(self):
        """1 Hz safety-net reading get_moving_shelf_id() via the SDK.

        The controller's on_shelf_dropped callback fires only inside
        _execute_command — i.e. during an active move_shelf. This watcher
        covers drops that happen between commands (between move_shelf and
        bio_scan, or after return_shelf), reading via the pooled connection.
        Cached slot.ctrl.state.moving_shelf_id is NOT used: the controller's
        _state_loop stops refreshing it while _monitoring_shelf=True, which
        is exactly the window we need to cover.
        """
        slot = self.fleet._robots.get(self.robot_id)
        if slot is None:
            return
        last_seen_id: Optional[str] = None
        confirmed_docked = False
        fail_streak = 0
        poll_count = 0
        while not self._state_watcher_stop:
            try:
                mid = await asyncio.to_thread(slot.conn.client.get_moving_shelf_id)
                fail_streak = 0
                # Every 10th poll (~30s) — battery moves far slower than the
                # shelf state, and this rides the successful-read path so an
                # unreachable robot never gets a spurious abort.
                if poll_count % 10 == 0:
                    try:
                        await self._maybe_abort_low_battery()
                    except Exception:
                        logger.exception("[BATTERY ABORT] check failed")
                poll_count += 1
                if self._disconnect_suspected:
                    # The robot answers again, so the suspicion is over. Left
                    # sticky it would downgrade a later real drop to "offline".
                    logger.info(
                        f"[STATE WATCHER] Robot {self.robot_id} reachable again — "
                        f"clearing disconnect suspicion"
                    )
                    self._disconnect_suspected = False
                mid = mid or None
                if mid:
                    last_seen_id = mid
                    confirmed_docked = True
                elif confirmed_docked and last_seen_id:
                    released = True
                    if self._shelf_release_expected:
                        # return_shelf is placing the shelf — a legal release,
                        # not a drop (2026-07-23/24 false alarms: both patrol
                        # runs ended with a normal placement flagged as a drop).
                        logger.info(
                            f"[STATE WATCHER] Shelf {last_seen_id} released by "
                            f"return_shelf — normal placement, not a drop"
                        )
                    elif self.shelf_drop_event is not None:
                        released = await self._raise_release(
                            "empty moving-shelf read", shelf_confirmed=True
                        )
                    if released:
                        confirmed_docked = False
                        last_seen_id = None
                    # else: a transient the robot denied — still docked, keep
                    # watching for the real thing.
            except Exception as e:
                # A failed read says nothing about the shelf — only a
                # successful read reporting no shelf can be a drop. Repeated
                # failures mean the robot itself is gone (2026-08-10 新營).
                # Failures while the outage is already raised do not count:
                # once the handler withdraws the suspicion, three fresh
                # failures are needed to raise the next one.
                fail_streak = 0 if self._disconnect_suspected else fail_streak + 1
                logger.debug(
                    f"[STATE WATCHER] Read failed ({fail_streak}x): {e}", exc_info=True
                )
                if (fail_streak >= DISCONNECT_POLL_THRESHOLD
                        and is_connection_error(e)
                        and not self._disconnect_suspected):
                    logger.error(
                        f"[STATE WATCHER] Robot {self.robot_id} unreachable for "
                        f"{fail_streak} polls — shelf state unknown"
                    )
                    # Start a fresh 3-poll count: once the handler verifies the
                    # shelf and withdraws the suspicion, a single further
                    # failed poll must not re-raise the pause on its own.
                    fail_streak = 0
                    raised = await self._raise_release(
                        f"{DISCONNECT_POLL_THRESHOLD} failed polls",
                        shelf_confirmed=confirmed_docked, from_disconnect=True,
                    )
                    if raised:
                        # One signal per release: the empty-read source
                        # must not raise the same one again.
                        confirmed_docked = False
                        last_seen_id = None
            try:
                # 3s matches the legacy _monitor_shelf cadence; in-command
                # drops are caught faster by the controller's on_shelf_dropped.
                await asyncio.sleep(3.0)
            except asyncio.CancelledError:
                break

    @staticmethod
    def _signal_is_false(verdict: str, shelf_confirmed: Optional[bool]) -> Optional[str]:
        """Why a verified release signal is nothing to act on, or None.

        "docked": the robot still carries the shelf. "released" while no
        shelf had been seen on the robot when the signal was raised (before
        the first dock, after return_shelf placed it): it carries none, as
        expected. Shared by the watcher's raise and both handler verifies.
        """
        if verdict == "docked":
            return "the robot still carries the shelf"
        if verdict == "released" and shelf_confirmed is False:
            return "the robot carries no shelf and none was being carried"
        return None

    async def _raise_release(self, source: str, *, shelf_confirmed: bool,
                             from_disconnect: bool = False) -> bool:
        """Raise shelf_drop_event for ``source`` — after asking the robot.
        Returns whether it was raised.

        Verified here, at the source, so every consumer of the event sees a
        signal the robot has already failed to deny. A robot that answers
        and still carries the shelf makes the signal noise: a WiFi blip that
        outlasts three polls (板橋 2026-10-19, 4 s) or a transient empty
        moving-shelf read. A blip while no shelf was being carried
        (``shelf_confirmed`` False: before the first dock, after return_shelf)
        that ends with the robot answering is nothing to report either — a
        "released" verdict only says the robot carries none now.
        """
        if self.shelf_drop_event is None:
            return False
        verdict = await self._verify_shelf_still_docked()
        # A blip overlapping the placement must not become a drop once the
        # placement's own clear has passed: while return_shelf is placing,
        # no shelf is expected on the robot.
        expected = shelf_confirmed and not self._shelf_release_expected
        why = self._signal_is_false(verdict, expected)
        if why:
            logger.warning(
                f"[STATE WATCHER] {source} on robot {self.robot_id}, but {why} — "
                f"release signal ignored"
            )
            self._disconnect_suspected = False
            return False
        # A confirmed empty read stays a drop even if the verify reads then
        # hit a blip — the handler's own reads decide reachability; only the
        # failed-polls source carries the disconnect suspicion.
        self._disconnect_suspected = from_disconnect and verdict == "unreachable"
        # A signal already pending keeps its context: a later raise during
        # the same outage must not downgrade a confirmed shelf to "none".
        if not self.shelf_drop_event.is_set() or expected:
            self._signal_shelf_confirmed = expected
        self.shelf_drop_event.set()
        return True

    async def _maybe_abort_low_battery(self) -> bool:
        """Cancel the running patrol when the battery drops below the abort
        threshold; returns whether the abort fired.

        The 30% start gate cannot catch a long run that starts just above it
        and drains on the way (2026-08-19 板橋榮家: the battery reached 0.89%
        mid-patrol and the firmware put the shelf down in the corridor and
        drove itself to the charger). Cancelling first keeps the shelf-return
        in our hands: the run loop breaks at the next step boundary and
        run_task queues the cleanup task that carries the shelf home.
        """
        from settings.config import get_runtime_settings

        task_id = current_tasks.get(self.robot_id)
        task = tasks_db.get(task_id) if task_id else None
        if task is None or task.status != TaskStatus.IN_PROGRESS:
            return False
        # The cleanup task is the rescue itself — cancelling it would strand
        # the shelf exactly where this check exists to prevent.
        if (task.metadata or {}).get("mode") == "cleanup":
            return False

        # Settings first: with the feature disabled the battery gRPC read
        # would be pure waste — every 30s, on exactly the weak-WiFi sites
        # this code targets.
        threshold = get_runtime_settings().get("patrol_abort_battery_pct", 10)
        if not threshold or threshold <= 0:
            return False

        # Snapshot the window BEFORE the read. get_battery_info hops to a thread
        # and carries @with_retry, so on the weak-WiFi sites this targets it can
        # span many seconds — long enough for a move to finish and open a window
        # while a reading taken under motor load is still in flight. Only a
        # window that was already open and settled when the read started, and is
        # still the same window when it returns, counts as stationary.
        window_before = self._stationary_since
        try:
            battery = await self.fleet.get_battery_info(self.robot_id)
        except Exception as e:
            logger.debug(f"[BATTERY ABORT] Battery read failed: {e}")
            return False
        if not (battery or {}).get("ok"):
            return False
        pct = battery.get("percentage")
        if not isinstance(pct, (int, float)):
            return False

        charging = str(battery.get("power_status", "")).upper() in _CHARGING_POWER_STATUSES
        now = time.monotonic()
        same_window = (window_before is not None
                       and self._stationary_since == window_before)
        settled = same_window and (now - window_before) >= BATTERY_SETTLE_SECONDS
        # Every sample, whatever the robot is doing — this log IS the discharge
        # curve, and without the motion state there is no way to tell a real
        # drain from a load sag.
        if not same_window:
            state = "moving"
        elif settled:
            state = "still"
        else:
            state = "settling"
        logger.info(
            f"[BATTERY] {pct:.1f}% state={state} threshold={threshold}% "
            f"charging={charging} "
            f"streak={self._low_battery_streak}/{BATTERY_ABORT_CONSECUTIVE}"
        )

        if charging:
            # Already on the charger — the firmware took over, nothing to abort.
            self._low_battery_streak = 0
            return False
        if pct > threshold:
            self._low_battery_streak = 0
            return False
        if not settled:
            # Low, but read while the motors could be loading the rail. Not
            # trusted, and deliberately not counted — the streak only advances
            # on samples taken standing still.
            return False
        self._low_battery_streak += 1
        if self._low_battery_streak < BATTERY_ABORT_CONSECUTIVE:
            logger.warning(
                f"[BATTERY] {pct:.1f}% below {threshold}% while stationary "
                f"({self._low_battery_streak}/{BATTERY_ABORT_CONSECUTIVE}) — "
                f"waiting for confirmation before aborting"
            )
            return False
        # The battery read yielded — the run may have finished (or dropped its
        # shelf) meanwhile, and flipping a DONE task to CANCELLED would queue a
        # spurious cleanup and report a completed patrol as 已取消.
        if task.status != TaskStatus.IN_PROGRESS:
            return False

        # No once-only flag needed: the CANCELLED status set below makes the
        # IN_PROGRESS guards above refuse any later call for this run.
        logger.warning(
            f"[BATTERY ABORT] Robot {self.robot_id} at {pct}% (threshold "
            f"{threshold}%, {self._low_battery_streak} consecutive stationary "
            f"samples) — cancelling task {task.task_id} to return the shelf"
        )
        bio_steps = [s for s in task.steps if s.action == StepAction.BIO_SCAN]
        done_beds = sum(1 for s in bio_steps if s.status == StepStatus.SUCCESS)
        try:
            await dispatcher.dispatch(AnomalyEvent(
                severity=Severity.WARN,
                source=Source.LOW_BATTERY_ABORT,
                task_id=task.task_id,
                title="🔋 電量不足，巡房自動收工",
                body=(
                    f"電量 {pct:.0f}%，低於收工門檻 {threshold}%\n"
                    f"已自動取消巡房，貨架歸位後回充\n"
                    f"已量測 {done_beds}/{len(bio_steps)} 床"
                ),
                raw={"battery_pct": pct, "threshold": threshold},
            ))
        except Exception:
            # Notification is best-effort; the shelf must come home regardless.
            logger.exception("Failed to dispatch low-battery abort anomaly")

        task.metadata = {**(task.metadata or {}),
                         "battery_abort": True, "battery_abort_pct": pct}
        task.status = TaskStatus.CANCELLED
        # The abort now fires with no robot command in flight, so cancel_command
        # below has nothing to cancel — what actually has to stop is the scan
        # window the engine is sitting in. run_task breaks on CANCELLED at the
        # next step boundary, and without this that boundary is up to a full
        # bio_scan window away.
        if self._battery_abort_event is not None:
            self._battery_abort_event.set()
        try:
            await self.fleet.cancel_command(self.robot_id)
        except Exception as ce:
            # The step still returns on its own timeout, just later.
            logger.warning(f"[BATTERY ABORT] cancel_command failed: {ce}")
        return True

    async def _abort_sensor_silent(self, bed_key: Optional[str]) -> None:
        """Cancel the patrol after consecutive beds heard nothing from the pad.

        板橋榮家 10/12–10/15: the pad's power bank died mid-run and the patrol
        waited out every remaining bed for nothing. No robot command is in
        flight here (the scan already returned), so no cancel_command: run_task
        breaks on CANCELLED at the step boundary and queues the cleanup that
        carries the shelf home.
        """
        task = tasks_db.get(self.current_task_id)
        if task is None or task.status != TaskStatus.IN_PROGRESS:
            return
        if (task.metadata or {}).get("mode") == "cleanup":
            return
        # A drop tripped while the per-bed alert went out — the drop handler
        # owns the wrap-up and its CRITICAL must not turn into this WARN.
        if self.shelf_drop_event is not None and self.shelf_drop_event.is_set():
            return

        streak = self._silent_streak
        # Commit before any await, so nothing can slip in between.
        # announce_after_home: the cleanup says why once the robot is docked (IT-24).
        task.metadata = {**(task.metadata or {}),
                         "sensor_silent_abort": True, "sensor_silent_beds": streak,
                         "announce_after_home": True}
        task.status = TaskStatus.CANCELLED
        logger.warning(
            f"[SENSOR SILENT] {streak} consecutive beds without a sensor message "
            f"(last {bed_key}) — cancelling task {task.task_id}"
        )
        bio_steps = [s for s in task.steps if s.action == StepAction.BIO_SCAN]
        done_beds = sum(1 for s in bio_steps if s.status == StepStatus.SUCCESS)
        try:
            await dispatcher.dispatch(AnomalyEvent(
                severity=Severity.WARN,
                source=Source.SENSOR_SILENT_ABORT,
                task_id=task.task_id,
                title="🔌 感測器無回應，巡房自動收工",
                body=(
                    f"連續 {streak} 床沒有收到感測墊訊息\n"
                    f"請檢查感測棚車上的行動電源是否沒電或沒接\n"
                    f"已自動取消巡房，貨架歸位後回充\n"
                    f"已量測 {done_beds}/{len(bio_steps)} 床"
                ),
                raw={"silent_beds": streak, "last_bed": bed_key},
            ))
        except Exception:
            # Notification is best-effort; the cancel already stands.
            logger.exception("Failed to dispatch sensor-silent abort anomaly")

    # ── Shelf drop helpers ────────────────────────────────────────────

    async def _query_shelf_pose(self, shelf_id: str) -> Optional[dict]:
        """Query current shelf position from the robot, or None if unknown.

        Read through the raw SDK: kachaka_core's ``list_shelves()`` projects
        only id/name/home_location_id, so the old dict-based read always fell
        back to (0, 0, 0) — which every caller then took for "the shelf is
        lying at the map origin". ``pb2.Shelf`` carries the real pose, and
        ``HasField`` separates "not reported" from "actually at the origin".
        """
        try:
            client = self.fleet.get_raw_client(self.robot_id)
            shelves = await asyncio.to_thread(client.get_shelves)
            for s in shelves:
                if s.id == shelf_id or s.name == shelf_id:
                    if not s.HasField("pose"):
                        logger.warning(
                            f"[SHELF DROP] Shelf {shelf_id} reports no pose — unknown"
                        )
                        return None
                    shelf_pose = {"x": s.pose.x, "y": s.pose.y, "theta": s.pose.theta}
                    logger.info(f"[SHELF DROP] Shelf {shelf_id} pose: {shelf_pose}")
                    return shelf_pose
            logger.warning(f"[SHELF DROP] Shelf {shelf_id} not in shelf list — pose unknown")
        except Exception as e:
            logger.warning(f"[SHELF DROP] Failed to get shelf pose: {e}")
        return None

    def _collect_remaining_beds(self, task: Task, step_index: int,
                                trigger_step: Optional[TaskStep] = None,
                                location_id: str = "") -> List[dict]:
        """Collect remaining unprocessed beds from the task steps."""
        remaining = []
        collected = set()

        # Current bed: from trigger step's skip_on_failure
        if trigger_step and trigger_step.skip_on_failure:
            for skip_id in trigger_step.skip_on_failure:
                step = next((s for s in task.steps if s.step_id == skip_id), None)
                if step and step.action == StepAction.BIO_SCAN:
                    remaining.append({"bed_key": step.params.get("bed_key", ""), "location_id": location_id})
                    collected.add(skip_id)

        # Future unprocessed bio_scan steps
        for future in task.steps[step_index + 1:]:
            if (future.action == StepAction.BIO_SCAN
                    and future.status in (StepStatus.PENDING, StepStatus.SKIPPED)
                    and future.step_id not in collected):
                future_loc = ""
                for ms in task.steps:
                    if ms.action == StepAction.MOVE_SHELF and ms.skip_on_failure and future.step_id in ms.skip_on_failure:
                        future_loc = ms.params.get("location_id", "")
                        break
                remaining.append({"bed_key": future.params.get("bed_key", ""), "location_id": future_loc})

        # The current bed: a scan the signal cut short (trigger), or the
        # pending/executing scan at step_index (loop-top detection).
        current = None
        if self._scan_cut_by_release(trigger_step):
            current = trigger_step
        elif trigger_step is None:
            candidate = task.steps[step_index] if step_index < len(task.steps) else None
            if candidate and candidate.action == StepAction.BIO_SCAN and candidate.status == StepStatus.PENDING:
                current = candidate
        if current is not None and current.step_id not in collected:
            remaining.insert(0, {
                "bed_key": current.params.get("bed_key", ""),
                "location_id": getattr(self, "target_bed", ""),
            })

        return remaining

    def _record_skipped_scan(self, step: TaskStep, details: str,
                             location_id: str = "", extra_data: dict = None):
        """Record a skipped bio_scan step in the database."""
        try:
            client = get_bio_sensor_client()
            if not client:
                logger.warning(f"Cannot record skipped scan {step.step_id} - MQTT client not available")
                return
            data = {
                "status": "N/A",
                "bpm": None,
                "rpm": None,
                "details": details,
                "location_id": location_id or getattr(self, "target_bed", ""),
                "bed_name": step.params.get("bed_key"),
            }
            if extra_data:
                data.update(extra_data)
            client._save_scan_data(
                task_id=self.current_task_id,
                data=data,
                retry_count=0,
                is_valid=False,
            )
            logger.info(f"Recorded skipped bio_scan {step.step_id} in database")
        except Exception as e:
            logger.error(f"Failed to record skipped bio_scan {step.step_id}: {e}")

    async def _board_publish(self, step: TaskStep, status: str, bpm=None, rpm=None) -> None:
        """IT-25: push one bed's final result to the whiteboard (never raises)."""
        await board_publisher.publish_bed_status(
            step.params.get("bed_key"), status, bpm, rpm, demo=self._board_demo,
        )

    # ── Shelf drop handler ────────────────────────────────────────────

    async def _classify_release(self, verdict: Optional[str] = None) -> tuple[str, dict]:
        """Classify the release, reading the robot BEFORE anything is cancelled.

        cancel_command wipes the return-home evidence, so this has to run
        first. Returns ``(kind, battery_dict)``. Both reads coming back as
        connection failures means the robot is gone, not that the shelf fell:
        that is the ``disconnected`` verdict. A robot that answers is
        classified exactly as before.
        """
        battery: dict = {}
        command_state: dict = {}
        battery_err: object = None
        state_err: object = None
        try:
            battery = await self.fleet.get_battery_info(self.robot_id)
            battery_err = (battery or {}).get("error")
        except Exception as e:
            battery_err = e
            logger.warning(f"[SHELF DROP] Battery read failed: {e}")
        try:
            command_state = await self.fleet.get_command_state(self.robot_id)
            state_err = (command_state or {}).get("error")
        except Exception as e:
            state_err = e
            logger.warning(f"[SHELF DROP] Command state read failed: {e}")
        both_failed = is_connection_error(battery_err) and is_connection_error(state_err)
        if verdict is not None:
            # The handler's own verify, passed as a value rather than read
            # back from the shared flag the watcher also writes: unreachable
            # there plus any failed read here is a dead link; two reads that
            # both get through mean the robot is back. A "released" verdict
            # (the robot answered twice: no shelf) stays a drop even if the
            # two reads here then hit a blip — a drop must not be filed as
            # an outage the reconnect sweep clears.
            any_failed = is_connection_error(battery_err) or is_connection_error(state_err)
            if verdict == "released":
                disconnected = False
            else:
                disconnected = both_failed or (verdict == "unreachable" and any_failed)
        else:
            disconnected = self._disconnect_suspected or both_failed
        kind = classify_shelf_release(
            battery or {}, command_state or {}, disconnected=disconnected
        )
        return kind, (battery or {})

    async def _last_known_robot_pose(self) -> Optional[dict]:
        """Last robot pose the controller managed to read, or None.

        RobotController's state loop keeps the last successful pose and stops
        polling while disconnected, so its cached snapshot is exactly the
        "last known position" — no extra cache to maintain here.
        """
        try:
            st = await self.fleet.get_controller_state(self.robot_id)
        except Exception as e:
            logger.warning(f"[SHELF DROP] Last-known pose unavailable: {e}")
            return None
        if not st or not st.get("last_updated"):
            return None
        return {
            "x": st.get("pose_x"),
            "y": st.get("pose_y"),
            "theta": st.get("pose_theta"),
        }

    async def _verify_shelf_still_docked(self) -> str:
        """Ask the robot whether it still carries a shelf, riding out a blip.

        Returns ``"docked"`` (a read reported a moving shelf), ``"released"``
        (two consecutive reads reported none) or ``"unreachable"`` (neither
        within SHELF_VERIFY_POLLS). The release signal has two sources that can lie:
        the watcher's disconnect pause, raised after three failed polls and
        left set when the robot answers again seconds later, and a transient
        empty moving-shelf read. Both ended 板橋 runs as CRITICAL 貨架掉落
        with the shelf still docked (2026-10-02, 2026-10-19 — return_home
        then failed 11501 「車上有家具」 and the robot sat in the corridor
        all night). The robot's own answer, once it answers, decides.
        """
        empty_reads = 0
        attempt = 0
        while True:
            try:
                client = self.fleet.get_raw_client(self.robot_id)
                mid = await asyncio.to_thread(client.get_moving_shelf_id)
                if mid:
                    return "docked"
                # One empty read is the transient the docstring names; two
                # in a row, an interval apart, is a release. One empty read
                # and then silence is not enough to call it.
                empty_reads += 1
                if empty_reads >= 2:
                    return "released"
            except Exception as e:
                empty_reads = 0
                logger.debug(f"[SHELF VERIFY] read {attempt + 1} failed: {e}")
            attempt += 1
            # A single empty read on the last poll earns one more read, so
            # a robot that answered is not reported unreachable.
            if attempt >= SHELF_VERIFY_POLLS + (1 if empty_reads else 0):
                return "unreachable"
            await asyncio.sleep(SHELF_VERIFY_INTERVAL)

    @staticmethod
    def _scan_cut_by_release(step: Optional[TaskStep]) -> bool:
        """The trigger scan the release signal cut short — as opposed to a
        scan that completed (valid, or timed out on its own) and already
        wrote its row."""
        return (step is not None and step.action == StepAction.BIO_SCAN
                and step.result is not None
                and (step.result.data or {}).get("interrupted_by") == "shelf_release")

    async def _handle_shelf_drop(self, task: Task, step_index: int,
                                   trigger_step: Optional[TaskStep] = None,
                                   error_code: int = 0) -> bool:
        """Handle shelf drop: collect remaining beds, notify, record DB, send robot home.

        Returns False when the robot, asked directly, still carries the shelf
        — the release signal was false, the event is cleared and the run
        continues. True means the run is paused (dropped, low battery or
        unreachable). A return_shelf trigger is not re-verified: a failed
        placement with the shelf still on the robot is its own problem.
        """
        if task.status == TaskStatus.CANCELLED:
            # An operator (or the battery abort) already decided this run's
            # ending. A release signal in the cancel window is the firmware's
            # own low-battery put-down or noise from cancel_command cutting a
            # dock short — overwriting CANCELLED here would stop run_task from
            # queueing the cleanup that carries the shelf home (PR #39 review).
            logger.info(
                f"[SHELF DROP] Ignoring release on cancelled task "
                f"{task.task_id} — cleanup owns the wrap-up"
            )
            return True
        # Cleared BEFORE verifying, so a signal the watcher raises while the
        # robot is being asked survives this handler.
        if self.shelf_drop_event is not None:
            self.shelf_drop_event.clear()
        shelf_confirmed = self._signal_shelf_confirmed
        self._signal_shelf_confirmed = None
        verdict: Optional[str] = None
        if self._false_signal_step != step_index:
            # The cap is about one step boundary spinning; progress resets it.
            self._false_signal_step = step_index
            self._false_signals = 0
        if self._false_signals >= FALSE_SIGNAL_CAP:
            if shelf_confirmed is False:
                # Nothing was on the robot when this was raised: still
                # nothing to report, and no verify to spin on.
                logger.warning(
                    f"[SHELF DROP] past the false-signal cap, but no shelf was "
                    f"being carried — nothing to report, resuming task {task.task_id}"
                )
                return False
            logger.error(
                f"[SHELF DROP] {self._false_signals} false release signals at this "
                f"step — handling this one as a drop so the run does not spin"
            )
        elif trigger_step is None or trigger_step.action != StepAction.RETURN_SHELF:
            # Asked again here even though the watcher verified before
            # raising: a robot that was unreachable then may be back by the
            # time the step ends (one instant read when it is), and a signal
            # from the controller's own monitor (armed from move_shelf until
            # return_shelf, polled inside its commands) was never verified.
            verdict = await self._verify_shelf_still_docked()
            if task.status == TaskStatus.CANCELLED:
                # An operator stop (or the battery abort) landed during the
                # verify window; the CANCELLED ending stands.
                logger.info(
                    f"[SHELF DROP] Task {task.task_id} cancelled while verifying — "
                    f"cleanup owns the wrap-up"
                )
                return True
            # Classification below takes the verdict as a value; the flag
            # only keeps the watcher from re-raising the same outage.
            self._disconnect_suspected = verdict == "unreachable"
            why = self._signal_is_false(verdict, shelf_confirmed)
            if why:
                logger.warning(
                    f"[SHELF DROP] {why} — release signal was false, "
                    f"resuming task {task.task_id}"
                )
                self._false_signals += 1
                return False
        kind, battery = await self._classify_release(verdict)
        if verdict == "unreachable" and kind != "disconnected":
            # The robot came back between the verify and the classify reads
            # and has not yet been asked the actual question — one more
            # verify before paging the ward with a CRITICAL it may retract.
            verdict = await self._verify_shelf_still_docked()
            self._disconnect_suspected = verdict == "unreachable"
            why = self._signal_is_false(verdict, shelf_confirmed)
            if why:
                logger.warning(
                    f"[SHELF DROP] robot is back and {why} — release signal was "
                    f"false, resuming task {task.task_id}"
                )
                self._false_signals += 1
                return False
            if verdict == "unreachable":
                # Two verifies in a row could not reach the shelf read: a
                # flapping link. Paused as offline rather than driven home
                # on it — return_home would block for its full timeout and
                # a CRITICAL could not be retracted afterwards.
                kind = "disconnected"
        low_battery = kind == "low_battery_return"
        disconnected = kind == "disconnected"
        battery_pct = battery.get("percentage")

        # Cancel any in-flight robot command
        try:
            await self.fleet.cancel_command(self.robot_id)
            logger.info(f"[SHELF DROP] Cancelled current command on robot {self.robot_id}")
        except Exception as ce:
            logger.debug(f"[SHELF DROP] cancel_command failed (non-critical): {ce}")

        source = f"error {error_code}" if error_code else "state watcher"
        if disconnected:
            logger.warning(
                f"[SHELF DROP] Release via {source} on robot {self.robot_id} came "
                f"from an unreachable robot — shelf state unknown, pausing task"
            )
        elif low_battery:
            logger.warning(
                f"[SHELF DROP] Release via {source} on robot {self.robot_id} is a "
                f"low-battery auto-recharge (battery={battery_pct}), pausing task"
            )
        else:
            logger.error(f"[SHELF DROP] Detected via {source} on robot {self.robot_id}, pausing task")

        # A bio_scan trigger, or none (loop top), carries no location; the
        # bed the robot is parked at is the engine's current target.
        location_id = "unknown"
        if trigger_step is not None and trigger_step.params.get("location_id"):
            location_id = trigger_step.params["location_id"]
        elif trigger_step is None or trigger_step.action == StepAction.BIO_SCAN:
            # Parked at the bed: the engine's current target names it. A
            # return_shelf trigger is en route home — no bed to point at.
            location_id = getattr(self, "target_bed", "") or "unknown"
        shelf_id = trigger_step.params.get("shelf_id", "unknown") if trigger_step else "unknown"
        if shelf_id == "unknown":
            # A bio_scan trigger step carries no shelf, but the run's own
            # move/return steps always do — prefer them over the engine-level
            # _current_shelf_id, which outlives the task that set it.
            shelf_id = next(
                (st.params["shelf_id"] for st in task.steps if st.params.get("shelf_id")),
                getattr(self, "_current_shelf_id", "unknown"),
            )

        shelf_pose = await self._query_shelf_pose(shelf_id)
        # No shelf pose means the map has nothing to point the operator at —
        # the frontend must say "position unknown" instead of "look at the
        # marker", so hand it the robot's last known position to draw instead.
        last_known_robot_pose = None if shelf_pose else await self._last_known_robot_pose()
        if task.status == TaskStatus.CANCELLED:
            # A stop (operator or battery abort) landed during the reads
            # above (the last await before the status is written); the
            # CANCELLED ending stands, the wrap-up parks the shelf, and no
            # drop marker is written for 續巡 to pick up.
            logger.info(
                f"[SHELF DROP] Task {task.task_id} cancelled while classifying — "
                f"cleanup owns the wrap-up"
            )
            return True
        remaining_beds = self._collect_remaining_beds(task, step_index, trigger_step, location_id)

        # Store shelf-drop context in task metadata — merged, so mode
        # (cleanup / demo) survives: a retracted drop on a cleanup run that
        # lost "mode" would make run_task queue another cleanup, forever.
        task.metadata = {
            **{k: v for k, v in (task.metadata or {}).items() if k != "false_drop"},
            "shelf_drop": True,
            "shelf_id": shelf_id,
            "bed_key": location_id,
            "room": location_id,
            "dropped_at": get_now().isoformat(),
            "remaining_beds": remaining_beds,
            "shelf_pose": shelf_pose,
            "pose_unknown": shelf_pose is None,
            "last_known_robot_pose": last_known_robot_pose,
            "low_battery": low_battery,
            "battery_pct": battery_pct,
            "disconnect": disconnected,
        }
        if disconnected:
            # One "robot is offline" fact needs one alert: an older
            # disconnect-type alert is the same outage (or a previous one)
            # already superseded by this task. Real drops are left standing.
            # Swept BEFORE this task turns SHELF_DROPPED, so the status guard
            # naturally skips the current task.
            clear_shelf_dropped_tasks(
                only_disconnect=True, reason="superseded by newer disconnect"
            )
        task.status = TaskStatus.SHELF_DROPPED

        if disconnected:
            severity = Severity.WARN
            source_kind = Source.ROBOT_OFFLINE
            title = "🔌 機器人失聯（巡房中斷）"
            body = (
                f"棚車狀態未知\n"
                f"中斷位置：{location_id}\n"
                f"剩餘 {len(remaining_beds)} 床尚未巡視\n"
                f"請確認機器人電源與網路"
            )
        elif low_battery:
            pct_txt = f"{battery_pct:.0f}%" if isinstance(battery_pct, (int, float)) else "未知"
            severity = Severity.WARN
            source_kind = Source.SHELF_DROP
            title = "🔋 電量不足，任務中止待充電"
            body = (
                f"機器人電量 {pct_txt}，已自行放下貨架返回充電\n"
                f"中止位置：{location_id}\n"
                f"剩餘 {len(remaining_beds)} 床尚未巡視\n"
                f"充電完成後可續巡"
            )
        else:
            severity = Severity.CRITICAL
            source_kind = Source.SHELF_DROP
            title = "⚠️ 貨架掉落，請協助歸位"
            body = (
                f"掉落位置：{location_id}\n"
                f"剩餘 {len(remaining_beds)} 床尚未巡視\n"
                f"機器人將返回充電站"
            )
        try:
            await dispatcher.dispatch(AnomalyEvent(
                severity=severity,
                source=source_kind,
                bed_key=location_id,
                task_id=task.task_id,
                title=title,
                body=body,
                raw={
                    "shelf_id": shelf_id,
                    "remaining_beds": remaining_beds,
                    "low_battery": low_battery,
                    "battery_pct": battery_pct,
                    "disconnect": disconnected,
                },
            ))
        except Exception:
            # Operator-critical path — must keep going even if dispatcher breaks.
            logger.exception("Failed to dispatch shelf-drop anomaly")

        # Record all skipped bio_scan steps to DB — before return_home (up to
        # 240 s): a restart in that window must not lose tonight's N/A rows.
        # A retracted drop ends the run anyway, so the rows stand.
        steps_to_skip = []
        if trigger_step and trigger_step.skip_on_failure:
            for skip_id in trigger_step.skip_on_failure:
                s = next((s for s in task.steps if s.step_id == skip_id), None)
                if s and s.action == StepAction.BIO_SCAN:
                    steps_to_skip.append(s)
        if self._scan_cut_by_release(trigger_step):
            # The scan the signal cut short is unprocessed too (a scan that
            # had already completed, or timed out on its own, keeps its row).
            steps_to_skip.append(trigger_step)
        # With no trigger step the current step has not run yet (loop
        # top): it is unprocessed too.
        first = step_index + 1 if trigger_step else step_index
        for future in task.steps[first:]:
            if future.action == StepAction.BIO_SCAN and future.status == StepStatus.PENDING and future not in steps_to_skip:
                steps_to_skip.append(future)

        if disconnected:
            skip_detail = "機器人失聯，巡房中斷"
        elif low_battery:
            skip_detail = "電量不足，巡房中止待充電"
        else:
            skip_detail = "貨架掉落，巡房中斷"
        for s in steps_to_skip:
            self._record_skipped_scan(s, skip_detail, location_id=s.params.get("location_id", ""))
            s.status = StepStatus.SKIPPED
        # IT-25: concurrently, so a dead broker costs at most one publish
        # timeout before return_home, not one per bed.
        await asyncio.gather(*(self._board_publish(s, "unreachable") for s in steps_to_skip))

        # Robot return home — controller failures come back as {"ok": False},
        # not exceptions, so check the result explicitly. An unreachable robot
        # takes no commands, so sending it home would only burn the
        # controller's 240s timeout inside the drop handler.
        if disconnected:
            logger.info(
                f"[SHELF DROP] Robot {self.robot_id} unreachable — skipping return_home"
            )
            return True
        rh: dict = {}
        try:
            rh = (await self.fleet.return_home(self.robot_id)) or {}
            if rh.get("ok"):
                logger.info(f"[SHELF DROP] Robot {self.robot_id} sent home")
            else:
                logger.error(f"[SHELF DROP] return_home failed: {rh.get('error')}")
        except Exception as rh_err:
            logger.error(f"[SHELF DROP] Failed to send robot home: {rh_err}")
        # Last word from the robot: is the shelf on it after all? Covers the
        # verify reads having been fooled, and the 「握持家具時充電」 setting
        # being ON (return_home then succeeds with the shelf docked). A
        # 11501/11019 refusal 「車上有家具不能充電」 is the same answer in
        # refusal form, whatever the reads said (2026-10-02: reboot, reads
        # empty, shelf still latched).
        if low_battery or (task.metadata or {}).get("mode") == "cleanup":
            return True
        verdict = await self._verify_shelf_still_docked()
        refused_with_shelf = rh.get("error_code") in CHARGE_REFUSED_WITH_SHELF
        still_docked = verdict == "docked" or (refused_with_shelf and verdict != "unreachable")
        if still_docked:
            await self._retract_false_drop(task, shelf_id, location_id, skip_detail)
        return True

    async def _retract_false_drop(self, task: Task, shelf_id: str,
                                  location_id: str, skip_detail: str) -> None:
        """The robot reports the shelf still docked after the drop was
        reported (a 11501/11019 「車上有家具不能充電」 refusal, or a plain read):
        the alert just sent was false. The run ends CANCELLED so run_task's
        wrap-up queues the cleanup that parks the shelf and recharges — the
        robot was left in the corridor carrying the shelf until someone
        walked over at 板橋 2026-10-19 — the drop marker comes off the task so
        續巡 does not offer to resume onto a docked shelf, and the ward is
        told. A stop or 續巡 that landed meanwhile (status no longer
        SHELF_DROPPED) stands, marker off all the same. Not called for a
        cleanup run (nobody queues a cleanup for a cleanup — its CRITICAL
        stands for a person) nor for a low-battery pause (the robot stays
        on the charger).
        """
        if task.metadata:
            task.metadata["shelf_drop"] = False
            task.metadata["remaining_beds"] = []
            task.metadata["false_drop"] = True
            if shelf_id != "unknown":
                # Whoever queues the cleanup (this retraction, or the stop
                # that landed meanwhile): it decides its return_shelf step
                # from the same moving-shelf read that may just have lied.
                task.metadata["cleanup_shelf_id"] = shelf_id
        if task.status != TaskStatus.SHELF_DROPPED:
            return
        logger.warning(
            f"[SHELF DROP] Robot {self.robot_id} reports the shelf still docked — "
            f"drop was a false alarm; ending run {task.task_id} for the cleanup "
            f"to park the shelf"
        )
        task.status = TaskStatus.CANCELLED
        # The N/A rows written for the beds this run will not reach now say
        # 貨架掉落; the record should say what actually happened.
        await asyncio.to_thread(
            self._relabel_skipped_scans, skip_detail, "掉落訊號誤判，巡房提前結束"
        )
        try:
            await dispatcher.dispatch(AnomalyEvent(
                severity=Severity.WARN,
                source=Source.SHELF_DROP,
                bed_key=location_id,
                task_id=task.task_id,
                title="ℹ️ 貨架仍在機器人身上，掉落警報取消",
                body=(
                    f"機器人回報貨架仍在車上\n"
                    f"位置：{location_id}\n"
                    f"本次巡房結束，機器人將把貨架歸位後回充"
                ),
                raw={"shelf_id": shelf_id, "false_drop": True},
            ))
        except Exception:
            logger.exception("Failed to dispatch false-drop retraction")

    def _relabel_skipped_scans(self, old_detail: str, new_detail: str) -> None:
        """Rewrite the details of this run's N/A rows written with
        ``old_detail`` (best effort)."""
        try:
            client = get_bio_sensor_client()
            if client is None:
                return
            conn = connect_db(client.db_path)
            try:
                conn.execute(
                    "UPDATE sensor_scan_data SET details = ?, "
                    "data_json = CASE WHEN json_valid(data_json) "
                    "THEN json_set(data_json, '$.details', ?) ELSE data_json END "
                    "WHERE task_id = ? AND details = ? AND is_valid = 0",
                    (new_detail, new_detail, self.current_task_id, old_detail),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"[SHELF DROP] Could not relabel retracted N/A rows: {e}")

    # ── Task execution ────────────────────────────────────────────────

    async def run_task(self, task: Task) -> Task:
        logger.info(f"===> Starting task: {task.task_id} on robot {task.robot_id}")
        await self._refresh_name_cache()
        task.status = TaskStatus.IN_PROGRESS
        current_tasks[task.robot_id] = task.task_id
        self.current_task_id = task.task_id
        self.task_start_time = get_now().strftime("%Y%m%d%H%M%S")
        slot = self.fleet.get_slot_or_none(self.robot_id) if hasattr(self.fleet, "get_slot_or_none") else None
        slot_evt = slot.shelf_drop_event if slot is not None else None
        self.shelf_drop_event = slot_evt if isinstance(slot_evt, asyncio.Event) else asyncio.Event()
        self.shelf_drop_event.clear()
        self._shelf_release_expected = False
        self._disconnect_suspected = False
        self._signal_shelf_confirmed = None
        self._false_signals = 0
        self._false_signal_step = None
        # The run starts at the dock, standing still; no bed targeted yet.
        self.target_bed = ""
        self._stationary_since = time.monotonic()
        self._low_battery_streak = 0
        self._silent_streak = 0
        self._battery_abort_event = asyncio.Event()
        self._state_watcher_stop = False
        self._state_watcher_task = asyncio.create_task(self._watch_shelf_state())
        # Captured up front: a 續巡 / cleanup path may replace task.metadata later.
        is_demo = (task.metadata or {}).get("mode") == "demo"
        demo_synthetic = (task.metadata or {}).get("demo_synthetic", True)
        self._board_demo = is_demo

        try:
            step_index = 0
            skipped_steps = set()
            skip_reasons = {}
            rerun_steps = set()

            while step_index < len(task.steps):
                step = task.steps[step_index]

                if task.status == TaskStatus.CANCELLED:
                    logger.info(f"[!] Task {task.task_id} on robot {self.robot_id} cancelled mid-execution")
                    break

                # --- SHELF DROP via slot event / state watcher ---
                # Checked only for a step that is about to run: a scan whose
                # move already failed is handled by the skip branch below, not
                # listed as the drop's unprocessed current bed.
                if self.shelf_drop_event.is_set() and step.step_id not in skipped_steps:
                    if await self._handle_shelf_drop(task, step_index):
                        break
                    continue  # false signal: same step, event cleared

                # Check if this step should be skipped
                if step.step_id in skipped_steps:
                    logger.info(f"[SKIP] Robot {self.robot_id}, Step {step.step_id} skipped due to conditional logic")
                    step.status = StepStatus.SKIPPED
                    skip_reason = skip_reasons.get(step.step_id, {})

                    if step.action == StepAction.BIO_SCAN:
                        # IT-23: 走不到 says nothing about the pad — the streak is
                        # neither counted nor reset (a dead pad plus a room that
                        # TIMEOUTs on every other bed must still reach the limit).
                        paused = skip_reason.get("error_code") in ROBOT_PAUSED_CODES
                        self._record_skipped_scan(
                            step, SKIP_DETAIL_PAUSED if paused else SKIP_DETAIL_UNREACHABLE,
                            extra_data={
                                "error_source": skip_reason.get("failed_step_id"),
                                "original_error_code": skip_reason.get("error_code"),
                                "original_error_message": skip_reason.get("error_message"),
                            },
                        )
                        await self._board_publish(step, "unreachable")

                    step.result = StepResult(
                        success=False,
                        error_code=skip_reason.get("error_code", 0),
                        error_message=skip_reason.get("error_message", "Step skipped due to previous step failure"),
                        data={
                            "reason": "conditional_skip",
                            "caused_by_step": skip_reason.get("failed_step_id"),
                            "original_error": skip_reason.get("original_error")
                        },
                        timestamp=get_now().isoformat()
                    )
                    step_index += 1
                    continue

                params_str = self._format_params(step.params)
                logger.info(f"---> Robot {self.robot_id}, Step: {step.step_id} | Action: {step.action}({params_str})")
                step.status = StepStatus.EXECUTING

                try:
                    step_result = await self._execute_step(step)
                    step.result = step_result
                    step.status = StepStatus.SUCCESS if step_result.success else StepStatus.FAIL

                    # Shelf drop detected during step execution
                    if self.shelf_drop_event.is_set():
                        if await self._handle_shelf_drop(task, step_index, trigger_step=step):
                            break
                        # False signal. A scan it cut short is re-run once so
                        # the bed is not silently lost; a second cut is
                        # recorded as skipped. Any other step keeps its result.
                        if (step_result.data or {}).get("interrupted_by") == "shelf_release":
                            if step.step_id not in rerun_steps:
                                rerun_steps.add(step.step_id)
                                logger.info(f"[SHELF] Re-running {step.step_id} after a false release signal")
                                step.status = StepStatus.PENDING
                                continue
                            if step.action == StepAction.BIO_SCAN:
                                self._record_skipped_scan(step, "量測兩度被誤判的掉落訊號中斷")
                                await self._board_publish(step, "unreachable")
                            step.status = StepStatus.SKIPPED

                    if step_result.success:
                        logger.info(f"[✓] Robot {self.robot_id}, Step {step.step_id} completed successfully")
                    else:
                        logger.warning(f"[!] Robot {self.robot_id}, Step {step.step_id} failed: {step_result.error_message} (code: {step_result.error_code})")

                        if step.skip_on_failure:
                            skipped_steps.update(step.skip_on_failure)
                            logger.info(f"[CONDITIONAL] Step {step.step_id} failed, will skip steps: {step.skip_on_failure}")
                            for skip_step_id in step.skip_on_failure:
                                skip_reasons[skip_step_id] = {
                                    "failed_step_id": step.step_id,
                                    "error_code": step_result.error_code,
                                    "error_message": step_result.error_message,
                                    "original_error": step_result.data,
                                }
                        elif step.action in NON_CRITICAL_ACTIONS:
                            logger.warning(f"[NON-CRITICAL] Step {step.step_id} ({step.action}) failed, continuing to next step")
                        else:
                            if task.status != TaskStatus.CANCELLED:
                                task.status = TaskStatus.FAILED
                            break

                except Exception as e:
                    logger.error(f"[X] Robot {self.robot_id}, Exception in step {step.step_id}: {str(e)}", exc_info=True)
                    step.result = StepResult(
                        success=False, error_code=-1,
                        error_message=f"TaskEngine exception: {str(e)}",
                        data={"step_id": step.step_id, "action": step.action},
                        timestamp=get_now().isoformat()
                    )
                    step.status = StepStatus.FAIL

                    if step.skip_on_failure:
                        skipped_steps.update(step.skip_on_failure)
                        logger.info(f"[CONDITIONAL] Step {step.step_id} exception, will skip steps: {step.skip_on_failure}")
                        for skip_step_id in step.skip_on_failure:
                            skip_reasons[skip_step_id] = {
                                "failed_step_id": step.step_id,
                                "error_code": step.result.error_code,
                                "error_message": step.result.error_message,
                                "original_error": step.result.data,
                            }
                    elif step.action in NON_CRITICAL_ACTIONS:
                        logger.warning(f"[NON-CRITICAL] Step {step.step_id} ({step.action}) exception, continuing to next step")
                    else:
                        if task.status != TaskStatus.CANCELLED:
                            task.status = TaskStatus.FAILED
                        break

                step_index += 1

            if task.status == TaskStatus.IN_PROGRESS:
                task.status = TaskStatus.DONE
                logger.info(f"===> Task {task.task_id} completed successfully on robot {self.robot_id}")

            # Collect metrics from kachaka_core controller
            if task.status in (TaskStatus.DONE, TaskStatus.FAILED):
                try:
                    m = await self.fleet.get_metrics(self.robot_id)
                    if task.metadata is None:
                        task.metadata = {}
                    task.metadata["metrics"] = {
                        "poll_count": m["poll_count"],
                        "avg_rtt_ms": round(sum(m["poll_rtt_list"]) / len(m["poll_rtt_list"]), 1) if m["poll_rtt_list"] else 0,
                        "poll_success_rate": round(m["poll_success_count"] / m["poll_count"], 3) if m["poll_count"] else 1.0,
                    }
                    await self.fleet.reset_metrics(self.robot_id)
                except Exception:
                    pass

        finally:
            tag = f"Task {task.task_id}"
            self._state_watcher_stop = True
            if self._state_watcher_task is not None:
                self._state_watcher_task.cancel()
                try:
                    await self._state_watcher_task
                except (asyncio.CancelledError, Exception):
                    pass
                self._state_watcher_task = None
            cancelled = task.status == TaskStatus.CANCELLED

            # Cancelled cleanup — queued as its own task so it is visible in
            # the dashboard and, crucially, decides "is a shelf held" from the
            # robot itself instead of _current_shelf_id (which misses a cancel
            # during the first move_shelf). Guard keeps a cancelled cleanup
            # from spawning another cleanup.
            meta = task.metadata or {}
            # A FAILED run that left the shelf on the robot (final return_shelf,
            # BIZ-019 F-03) is parked the same way.
            if ((cancelled or (task.status == TaskStatus.FAILED
                               and meta.get("return_shelf_failed")))
                    and meta.get("mode") != "cleanup"):
                try:
                    cleanup_kwargs = {}
                    if meta.get("cleanup_shelf_id"):
                        cleanup_kwargs["force_shelf_id"] = meta["cleanup_shelf_id"]
                    await submit_cleanup_task(
                        self.robot_id,
                        metadata_extra={"announce_after_home": True}
                        if meta.get("announce_after_home") else None,
                        **cleanup_kwargs,
                    )
                except Exception as e:
                    logger.error(f"[{tag}] Failed to queue cancel cleanup: {e}")

            # IT-24: a sensor-silent abort tells the ward why only once the
            # robot is back on the charger — not mid-corridor, not on a failed
            # or cancelled cleanup.
            if (task.status == TaskStatus.DONE and meta.get("mode") == "cleanup"
                    and meta.get("announce_after_home")
                    and any(s.step_id == "cleanup_return_home"
                            and s.status == StepStatus.SUCCESS for s in task.steps)):
                try:
                    client = get_bio_sensor_client()
                    sound = (announcer.SOUND_SENSOR_SILENT
                             if client is not None and client.connected
                             else announcer.SOUND_SENSOR_OFFLINE)
                    await announcer.announce(sound, pre_delay_s=1.0)
                except Exception as e:
                    logger.warning(f"[{tag}] After-home announcement failed: {e}")

            try:
                # A demo run's seats are its synthetic demo_scan steps, and
                # their outcomes live in demo_data.db (IT-21). A walk-only
                # demo's seats are its per-bed waits (IT-22).
                if is_demo and not demo_synthetic:
                    scan_action = StepAction.WAIT
                elif is_demo:
                    scan_action = StepAction.DEMO_SCAN
                else:
                    scan_action = StepAction.BIO_SCAN
                walk_demo = scan_action == StepAction.WAIT
                bio_steps = [s for s in task.steps if s.action == scan_action
                             and (not walk_demo or s.params.get("bed_key"))]
                total_beds = len(bio_steps)
                success_beds = sum(1 for s in bio_steps if s.status == StepStatus.SUCCESS)
                if cancelled:
                    title = "🚫 巡房已取消"
                elif task.status == TaskStatus.DONE:
                    title = "✅ 巡房完成"
                elif meta.get("return_shelf_failed"):
                    title = "⚠️ 巡房完成，貨架未歸位"
                else:
                    title = "⚠️ 巡房中斷"
                buckets, readings = None, None
                if not walk_demo:
                    outcome = self._run_outcome_buckets(task.task_id, demo=is_demo)
                    if outcome is not None:
                        buckets, readings = outcome
                if walk_demo:
                    # Nothing is measured — the route and who was reached is
                    # the whole story.
                    route = [str(s.params["bed_key"]) for s in bio_steps]
                    missed = [str(s.params["bed_key"]) for s in bio_steps
                              if s.status == StepStatus.SKIPPED]
                    not_executed = sum(1 for s in bio_steps if s.status == StepStatus.PENDING)
                    body = f"展示路線 {total_beds} 床：{' → '.join(route)}"
                    if missed:
                        body += f"\n機器人無法到位 {len(missed)} 床：{'、'.join(missed)}"
                    if not_executed:
                        body += f"\n未執行 {not_executed} 床"
                    body += "\n展示模式不量測"
                elif buckets is not None:
                    # Same per-bed buckets as the history view: reaching the
                    # bed is the success bar; restless / empty-bed are reports.
                    body = f"本次巡房 {total_beds} 床\n正常量測 {len(buckets['valid'])} 床"
                    if buckets["restless"]:
                        body += f"\n躁動通報 {len(buckets['restless'])} 床：{'、'.join(buckets['restless'])}"
                    if buckets["no_reading"]:
                        body += f"\n無量測值 {len(buckets['no_reading'])} 床：{'、'.join(buckets['no_reading'])}"
                    if buckets["unreachable"]:
                        body += f"\n機器人無法到位 {len(buckets['unreachable'])} 床：{'、'.join(buckets['unreachable'])}"
                    not_executed = total_beds - sum(len(v) for v in buckets.values())
                    if not_executed > 0:
                        body += f"\n未執行 {not_executed} 床"
                else:
                    # DB unavailable — fall back to the step-status view
                    body = (
                        f"本次巡房 {total_beds} 床\n"
                        f"{'已完成' if cancelled else '成功讀取'} {success_beds} 床"
                    )
                    missed = [
                        str(s.params.get("bed_key", "?"))
                        for s in bio_steps
                        if s.status != StepStatus.SUCCESS
                    ]
                    if missed:
                        body += f"\n未量測：{'、'.join(missed)}"
                # A cleanup measures nothing: its 「巡房完成 / 0 床」 contradicted
                # the abort it follows (BIZ-019 F-26). It only speaks up below,
                # when it did not get the robot home.
                if meta.get("mode") != "cleanup":
                    await dispatcher.dispatch(AnomalyEvent(
                        severity=Severity.INFO,
                        source=Source.TASK_SUMMARY,
                        task_id=task.task_id,
                        title=title,
                        body=body,
                        raw={
                            "cancelled": cancelled,
                            "total_beds": total_beds,
                            "success_beds": success_beds,
                        },
                        demo=is_demo,
                        demo_synthetic=demo_synthetic,
                        readings=readings,
                    ))
            except Exception:
                logger.exception("Failed to dispatch task-summary anomaly")
            home_ok = any(s.step_id == "cleanup_return_home"
                          and s.status == StepStatus.SUCCESS for s in task.steps)
            if (meta.get("mode") == "cleanup"
                    and (task.status != TaskStatus.DONE or not home_ok)
                    and task.status != TaskStatus.SHELF_DROPPED
                    and not meta.get("shelf_help_requested")):
                # A drop and the 11501 path already sent their own alert.
                try:
                    await dispatcher.dispatch(AnomalyEvent(
                        severity=Severity.WARN,
                        source=Source.SHELF_DROP,
                        task_id=task.task_id,
                        title="⚠️ 收工未完成，請確認貨架與機器人位置",
                        body="收工（貨架歸位、回充）未完成",
                        raw={"status": task.status.value},
                    ))
                except Exception:
                    logger.exception("Failed to dispatch cleanup-incomplete warning")
            current_tasks.pop(self.robot_id, None)
            logger.info(f"Robot {self.robot_id} is now free.")
        return task

    # ── Step execution ────────────────────────────────────────────────

    def _make_result(self, api_result: dict, action: str, data: dict) -> StepResult:
        """Create StepResult from a robot API result dict."""
        return StepResult(
            success=api_result.get("ok", False),
            error_code=api_result.get("error_code", 0),
            error_message=api_result.get("error", "") if not api_result.get("ok") else "",
            data=data,
            timestamp=get_now().isoformat(),
        )

    async def _execute_step(self, step: TaskStep) -> StepResult:
        action = step.action
        handler = self._action_handlers.get(action)
        if handler is None:
            logger.error(f"Unknown action: {action} for robot {self.robot_id}")
            return StepResult(
                success=False, error_code=-1,
                error_message=f"Unknown action: {action}",
                data={"action": action}, timestamp=get_now().isoformat(),
            )
        in_motion = action in MOTION_ACTIONS
        if in_motion:
            self._stationary_since = None
        try:
            return await handler(step)
        except ValueError as e:
            logger.error(f"[!] Robot {self.robot_id} not found: {str(e)}")
            return StepResult(
                success=False, error_code=-1,
                error_message=f"Robot {self.robot_id} not found: {str(e)}",
                data={"action": action, "params": step.params},
                timestamp=get_now().isoformat(),
            )
        except Exception as e:
            logger.error(f"[X] Unexpected error during action {action} for robot {self.robot_id}: {str(e)}", exc_info=True)
            return StepResult(
                success=False, error_code=-1,
                error_message=f"Unexpected error: {str(e)}",
                data={"action": action, "params": step.params},
                timestamp=get_now().isoformat(),
            )
        finally:
            if in_motion:
                self._stationary_since = time.monotonic()

    # ── Action handlers ───────────────────────────────────────────────

    async def _do_speak(self, step: TaskStep) -> StepResult:
        text = step.params["speak_text"]
        result = await self.fleet.speak(self.robot_id, text)
        return self._make_result(result, step.action, {"speak_text": text})

    async def _do_play_sound(self, step: TaskStep) -> StepResult:
        """Play a bundled clip through the on-robot player (IT-24). Advisory:
        the bed's scan always runs. ``wait`` (demo) holds the step until the
        clip ends, unless a shelf drop or battery abort cuts it short, and
        fails it when nothing played. Patrol mode is fire-and-forget: the step
        only records that the clip was scheduled; a deploy failure is logged
        by the announcer."""
        name = step.params["sound_name"]
        if step.params.get("wait"):
            ok = await self._await_or_drop(announcer.announce(name, wait=True))
        else:
            ok = await announcer.announce(name)
        if not ok:
            logger.warning(f"play_sound '{name}' did not play on robot {self.robot_id}")
        return StepResult(
            success=bool(ok), error_code=0 if ok else -1,
            error_message="" if ok else "announcement not played",
            data={"sound_name": name}, timestamp=get_now().isoformat(),
        )

    async def _do_move_to_pose(self, step: TaskStep) -> StepResult:
        x, y, yaw = float(step.params["x"]), float(step.params["y"]), float(step.params["yaw"])
        result = await self.fleet.move_to_pose(self.robot_id, x, y, yaw)
        return self._make_result(result, step.action, {"x": x, "y": y, "yaw": yaw})

    async def _do_move_to_location(self, step: TaskStep) -> StepResult:
        location_id = step.params["location_id"]
        result = await self.fleet.move_to_location(self.robot_id, location_id)
        return self._make_result(result, step.action, {"location_id": location_id})

    async def _do_dock_shelf(self, step: TaskStep) -> StepResult:
        result = await self.fleet.dock_shelf(self.robot_id)
        return self._make_result(result, step.action, {})

    async def _do_undock_shelf(self, step: TaskStep) -> StepResult:
        result = await self.fleet.undock_shelf(self.robot_id)
        return self._make_result(result, step.action, {})

    async def _do_reset_shelf_pose(self, step: TaskStep) -> StepResult:
        shelf_id = step.params["shelf_id"]
        result = await self.fleet.reset_shelf_pose(self.robot_id, shelf_id)
        # A successful reset proves the robot answers again, so offline-type
        # alerts from earlier runs are stale — sweeping them here lets the
        # first run after an offline weekend clear the backlog by itself.
        # only_disconnect: the reset is a pure pose write with no physical
        # verification, and this step also opens non-patrol tasks (the
        # shelf-to-NS button builds it directly), so it must never eat a real
        # CRITICAL drop — that takes an explicit recover-shelf.
        if result.get("ok"):
            clear_shelf_dropped_tasks(
                only_disconnect=True, reason="reset_shelf_pose step succeeded"
            )
        return self._make_result(result, step.action, {"shelf_id": shelf_id})

    async def _do_move_shelf(self, step: TaskStep) -> StepResult:
        shelf_id = step.params["shelf_id"]
        location_id = step.params["location_id"]
        self.target_bed = location_id
        result = await self.fleet.move_shelf(self.robot_id, shelf_id, location_id)
        if result.get("ok"):
            self._current_shelf_id = shelf_id
            if self.shelf_drop_event is not None:
                self.shelf_drop_event.clear()
                self._signal_shelf_confirmed = None
        return self._make_result(result, step.action, {"shelf_id": shelf_id, "location_id": location_id})

    async def _do_return_shelf(self, step: TaskStep) -> StepResult:
        shelf_id = step.params["shelf_id"]
        # Mute the drop watcher for the placement: the moving-shelf id
        # disappearing during return_shelf is the shelf being set down.
        self._shelf_release_expected = True
        result = await self.fleet.return_shelf(self.robot_id, shelf_id)
        # kachaka_core's controller arms its shelf monitor on move_shelf and
        # never disarms it, so its poll loop ALSO sees the placement as a
        # "drop" and sets the slot event (2026-07-24 noon false alarm, second
        # source). A completed placement — or a failed one with the shelf
        # verified at/on home — means any pending drop signal is stale.
        if result.get("ok"):
            dropped = False
            # A patrol run that carried this shelf around the ward and set it
            # back down at home has both re-verified the shelf and re-scanned
            # the beds an earlier drop left behind, so that alert (and its
            # 續巡 handle) is superseded. Demo and cleanup runs return the
            # shelf too, but scan nothing — they leave the alert standing.
            task = tasks_db.get(getattr(self, "current_task_id", None))
            if task is not None and (task.metadata or {}).get("mode") == "patrol":
                clear_shelf_dropped_tasks(
                    shelf_id=shelf_id,
                    reason=f"shelf {shelf_id} returned home by patrol {task.task_id}",
                )
        else:
            dropped = await self._shelf_dropped_en_route(shelf_id)
            if not dropped:
                await self._flag_stranded_shelf(step, shelf_id)
        if dropped:
            self._shelf_release_expected = False
            if self.shelf_drop_event is not None:
                self.shelf_drop_event.set()
        elif self.shelf_drop_event is not None and self.shelf_drop_event.is_set():
            logger.info("[SHELF] Clearing stale drop signal raised during normal placement")
            self.shelf_drop_event.clear()
            self._signal_shelf_confirmed = None
        return self._make_result(result, step.action, {"shelf_id": shelf_id})

    async def _flag_stranded_shelf(self, step: TaskStep, shelf_id: str) -> None:
        """A patrol/demo run's final return_shelf failed and the shelf did not
        fall: if the robot still carries it, the run must not end 「✅ 巡房完成」
        with the robot stuck in the corridor unable to charge (BIZ-019 F-03).
        FAILED + cleanup_shelf_id makes run_task's wrap-up queue the cleanup
        that parks it; the summary keeps the readings (the beds were measured).
        """
        task = tasks_db.get(getattr(self, "current_task_id", None))
        if (task is None or task.status != TaskStatus.IN_PROGRESS
                or (task.metadata or {}).get("mode") not in ("patrol", "demo")
                or not task.steps or task.steps[-1].step_id != step.step_id):
            return
        # A TIMEOUT leaves the placement running on the robot: let it finish.
        for i in range(RETURN_SHELF_SETTLE_POLLS):
            try:
                cs = await self.fleet.get_command_state(self.robot_id)
            except Exception as e:
                if is_connection_error(e):
                    # Link lost mid-wait: shelf state is unknown, not latched
                    # (2026-08-10 lesson); the offline path owns the alert.
                    self._disconnect_suspected = True
                    return
                break
            if not (cs or {}).get("ok") or not cs.get("is_running"):
                break
            if i < RETURN_SHELF_SETTLE_POLLS - 1:
                await asyncio.sleep(RETURN_SHELF_SETTLE_INTERVAL)
        try:
            res = await self.fleet.get_moving_shelf(self.robot_id)
        except Exception as e:
            if is_connection_error(e):
                self._disconnect_suspected = True
                return
            res = {"ok": False, "error": str(e)}
        if not (res or {}).get("ok") and is_connection_error(
                RuntimeError(str((res or {}).get("error", "")))):
            self._disconnect_suspected = True
            return
        if (res or {}).get("ok") and not res.get("shelf_id"):
            return  # released after all — the step stays a plain failure
        if task.status != TaskStatus.IN_PROGRESS:
            return  # a stop landed during the wait: its cleanup owns the wrap-up
        # Latched, or unreadable: err toward parking it (the robot answered
        # moments ago, and a stranded shelf is the costly miss).
        logger.warning(
            f"[RETURN SHELF] Robot {self.robot_id} still holds shelf {shelf_id} after the "
            f"final return_shelf failed ({res}) — ending run {task.task_id} FAILED for the cleanup"
        )
        self._shelf_release_expected = False
        task.status = TaskStatus.FAILED
        if task.metadata is None:
            task.metadata = {}
        task.metadata["cleanup_shelf_id"] = shelf_id
        task.metadata["return_shelf_failed"] = True
        try:
            await dispatcher.dispatch(AnomalyEvent(
                severity=Severity.WARN,
                source=Source.SHELF_DROP,
                task_id=task.task_id,
                title="⚠️ 貨架歸位失敗，仍在機器人身上",
                body="巡房已完成，但貨架未能歸位\n將再試一次貨架歸位後回充",
                raw={"shelf_id": shelf_id, "moving_shelf": res},
            ))
        except Exception:
            logger.exception("Failed to dispatch stranded-shelf warning")

    def _run_outcome_buckets(self, task_id: str, demo: bool = False) -> Optional[tuple]:
        """Per-bed outcome buckets and readings for one run, from the scan DB.

        Same classification as the frontend history view: one outcome row per
        bed (the valid row if any, else the final attempt), bucketed into
        valid / restless (status 2) / unreachable (skipped, status 'N/A') /
        no-reading (everything else). Returns (buckets, readings) — readings
        carries [bed, bpm, rpm] for the valid and restless beds (IT-22).
        None when the DB can't be read.
        ``demo`` reads the synthetic demo_scan_data instead — a demo run never
        has rows in sensor_scan_data.
        """
        if demo:
            try:
                rows = demo_data.scan_rows(task_id)
            except Exception:
                logger.exception("Failed to load demo scan rows for run summary")
                return None
            return self._bucket_rows(rows)
        client = get_bio_sensor_client()
        if client is None:
            return None
        try:
            conn = connect_db(client.db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT bed_name, status, is_valid, retry_count, bpm, rpm "
                "FROM sensor_scan_data WHERE task_id = ?",
                (task_id,),
            ).fetchall()
            conn.close()
        except Exception:
            logger.exception("Failed to load scan rows for run summary")
            return None
        return self._bucket_rows(rows)

    @staticmethod
    def _bucket_rows(rows) -> tuple:
        best: Dict[str, Any] = {}
        for r in rows:
            bed = r["bed_name"] or "?"
            cur = best.get(bed)
            if (
                cur is None
                or (r["is_valid"] and not cur["is_valid"])
                or (bool(r["is_valid"]) == bool(cur["is_valid"])
                    and (r["retry_count"] or 0) > (cur["retry_count"] or 0))
            ):
                best[bed] = r
        buckets: Dict[str, list] = {"valid": [], "restless": [], "unreachable": [], "no_reading": []}
        # Same rule as the whiteboard (IT-25); the summary folds absent into no_reading.
        bucket_of = {"normal": "valid", "absent": "no_reading"}
        for bed, r in best.items():
            kind = classify_scan(r["status"], r["is_valid"])
            buckets[bucket_of.get(kind, kind)].append(bed)
        for v in buckets.values():
            v.sort()
        readings = {
            k: [[bed, best[bed]["bpm"], best[bed]["rpm"]] for bed in buckets[k]]
            for k in ("valid", "restless")
        }
        return buckets, readings

    async def _shelf_dropped_en_route(self, shelf_id: str) -> bool:
        """After a failed return_shelf: did the shelf actually fall off?

        False when the robot still carries it (plain navigation failure) or
        when it already sits at its home (the robot finished the placement
        after the app-side timeout). Unknown → True: a missed drop leaves a
        shelf loose in a hospital corridor, so err toward alerting — except
        for an unreadable pose, which is not evidence of anything (see below).
        """
        try:
            slot = self.fleet.get_slot_or_none(self.robot_id) if hasattr(self.fleet, "get_slot_or_none") else None
            if slot is not None:
                mid = await asyncio.to_thread(slot.conn.client.get_moving_shelf_id)
                if mid:
                    return False
            shelves_res = await self.fleet.get_shelves(self.robot_id)
            if not shelves_res.get("ok", True):
                # kachaka_core returns a failed read as {"ok": False} instead
                # of raising — route it through the same handler, so a lost
                # link is "state unknown", never a drop.
                raise RuntimeError(shelves_res.get("error") or "list_shelves failed")
            shelf = next(
                (s for s in shelves_res.get("shelves", [])
                 if s.get("id") == shelf_id or s.get("name") == shelf_id),
                None,
            )
            if shelf is None:
                return True
            locs_res = await self.fleet.get_locations(self.robot_id)
            if not locs_res.get("ok", True):
                raise RuntimeError(locs_res.get("error") or "list_locations failed")
            home = next(
                (l for l in locs_res.get("locations", [])
                 if l.get("id") == shelf.get("home_location_id")),
                None,
            )
            if home is None:
                return True
            sp = await self._query_shelf_pose(shelf_id)
            if sp is None:
                # The shelf list carries no pose, so this check used to read
                # (0, 0, 0) and every failed return_shelf became a "drop".
                # Without a real pose there is nothing to verify — skip it.
                logger.warning(
                    f"[SHELF] Shelf {shelf_id} pose unavailable — skipping pose "
                    f"verification, not reporting a drop"
                )
                return False
            hp = home.get("pose", {}) or {}
            dx = sp["x"] - hp.get("x", 0)
            dy = sp["y"] - hp.get("y", 0)
            return (dx * dx + dy * dy) ** 0.5 > 1.5
        except Exception as e:
            logger.warning("[SHELF] Could not verify shelf state after failed return", exc_info=True)
            if is_connection_error(e):
                # The robot is gone, so the verification never ran: the run
                # still stops, but as "state unknown", not a CRITICAL drop
                # (2026-08-10 新營: an offline robot raised a drop alarm for a
                # shelf nobody could confirm had moved).
                self._disconnect_suspected = True
            return True

    async def _do_return_home(self, step: TaskStep) -> StepResult:
        result = await self.fleet.return_home(self.robot_id)
        # 10267 = "It is already charged": the robot is already on the charger,
        # which is exactly what return_home wants — not a failure.
        if isinstance(result, dict) and result.get("error_code") == 10267:
            result = {**result, "ok": True, "success": True}
        if isinstance(result, dict) and result.get("error_code") in CHARGE_REFUSED_WITH_SHELF:
            # 「車上有家具不能充電」: a return_shelf before this step failed
            # with the shelf still latched. A FAILED run queues no cleanup
            # and the robot would sit in the corridor carrying the shelf
            # (板橋 2026-10-19); CANCELLED makes run_task's wrap-up park it.
            task = tasks_db.get(self.current_task_id)
            if task is not None and task.status == TaskStatus.IN_PROGRESS:
                is_cleanup = (task.metadata or {}).get("mode") == "cleanup"
                if is_cleanup:
                    # The cleanup itself failed to park it: nobody queues
                    # another — a person has to come.
                    logger.error(
                        f"[RETURN HOME] Robot {self.robot_id} refused to charge with the "
                        f"shelf docked on cleanup {task.task_id} — needs a person"
                    )
                    body = "機器人無法在載著貨架時回充，自動歸位也失敗\n請協助將貨架歸位"
                    # run_task's wrap-up sends no second 收工未完成 for this.
                    if task.metadata is not None:
                        task.metadata["shelf_help_requested"] = True
                else:
                    logger.warning(
                        f"[RETURN HOME] Robot {self.robot_id} refused to charge with the "
                        f"shelf docked — ending run {task.task_id} for the cleanup to park it"
                    )
                    task.status = TaskStatus.CANCELLED
                    held = next((st.params.get("shelf_id") for st in task.steps
                                 if st.action in (StepAction.RETURN_SHELF, StepAction.MOVE_SHELF)
                                 and st.params.get("shelf_id")), None)
                    if held and task.metadata is not None:
                        # Name the shelf for the cleanup: the moving-shelf
                        # read it would otherwise rely on may say none.
                        task.metadata["cleanup_shelf_id"] = held
                    body = "機器人無法在載著貨架時回充\n本次巡房結束，將再試一次貨架歸位後回充"
                try:
                    await dispatcher.dispatch(AnomalyEvent(
                        severity=Severity.CRITICAL if is_cleanup else Severity.WARN,
                        source=Source.SHELF_DROP,
                        task_id=task.task_id,
                        title="⚠️ 貨架歸位失敗，仍在機器人身上",
                        body=body,
                        raw={"error_code": result.get("error_code")},
                    ))
                except Exception:
                    logger.exception("Failed to dispatch return_home refusal")
        return self._make_result(result, step.action, {})

    async def _await_or_drop(self, coro):
        """Await ``coro``, aborting it as soon as shelf_drop_event fires.

        Returns None when the drop won. A bio_scan waits out its initial
        window plus the retry loop (minutes), and the drop event used to be
        consumed only at the next step boundary — one field drop sat unhandled
        for 3m22s. Racing the two here brings the reaction back to ~instant.
        """
        task = asyncio.ensure_future(coro)
        if self.shelf_drop_event is None:
            return await task
        waiters = {asyncio.ensure_future(self.shelf_drop_event.wait())}
        if self._battery_abort_event is not None:
            waiters.add(asyncio.ensure_future(self._battery_abort_event.wait()))
        try:
            done, _ = await asyncio.wait(
                {task, *waiters}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            # Worker cancelled (shutdown) — take the wrapped call down with us,
            # exactly as a plain `await` would have.
            task.cancel()
            raise
        finally:
            for w in waiters:
                w.cancel()
        if task in done:
            return task.result()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        return None

    async def _do_bio_scan(self, step: TaskStep) -> StepResult:
        client = get_bio_sensor_client()
        if client is None:
            return StepResult(
                success=False, error_code=-1,
                error_message="Bio-sensor MQTT client is not available (mqtt_enabled=false)",
                data={}, timestamp=get_now().isoformat(),
            )
        bed_key = step.params.get("bed_key")
        try:
            outcome = await self._await_or_drop(client.get_valid_scan_data(
                target_bed=self.target_bed, task_id=self.current_task_id, bed_name=bed_key,
            ))
        except Exception:
            # IT-25: a scan that raises (e.g. sqlite "database is locked") is
            # still this bed's final result — don't leave last night's reading
            # on the board. Re-raise keeps the step-failure semantics.
            await self._board_publish(step, "no_reading")
            raise
        dropped = self.shelf_drop_event is not None and self.shelf_drop_event.is_set()
        aborted = (self._battery_abort_event is not None
                   and self._battery_abort_event.is_set())
        if outcome is None and aborted and not dropped:
            logger.warning(f"Bio scan on robot {self.robot_id} cut short by low-battery abort")
            return StepResult(
                success=False, error_code=-1,
                error_message="Bio scan interrupted by low-battery abort",
                data={"bed_key": bed_key}, timestamp=get_now().isoformat(),
            )
        if outcome is None:
            # run_task sees the same event right after this step returns and
            # routes into _handle_shelf_drop.
            logger.warning(f"Bio scan on robot {self.robot_id} aborted by shelf release")
            return StepResult(
                success=False, error_code=-1,
                error_message="Bio scan interrupted by shelf release",
                data={"bed_key": bed_key, "interrupted_by": "shelf_release"},
                timestamp=get_now().isoformat(),
            )
        success = outcome.valid_record is not None
        logger.info(
            f"Bio scan outcome for robot {self.robot_id}: valid={success} "
            f"retry_count={outcome.retry_count}"
        )

        cfg = get_runtime_settings()
        # IT-23: a live pad publishes every ~2.5s even with nobody on it, so a
        # whole window without a single message means the pad lost power. A
        # drop / low-battery abort owns the wrap-up — leave the streak alone.
        counts = not (dropped or aborted)
        if counts:
            self._silent_streak = self._silent_streak + 1 if outcome.messages_seen == 0 else 0

        event = _bio_scan_evaluator.evaluate(outcome)
        if event:
            await dispatcher.dispatch(event)
        # IT-21 FEAT-025: threshold alert is opt-in per site — off, the real
        # patrol emits exactly what it did before.
        if cfg.get("vitals_alert_enabled", False):
            vitals = _vitals_evaluator.evaluate(outcome, cfg)
            if vitals:
                await dispatcher.dispatch(vitals)

        # IT-25: this bed's result is final — push it to the whiteboard.
        raw = outcome.last_record_raw or {}
        reading = outcome.valid_record if success else raw
        await self._board_publish(
            step,
            classify_scan(raw.get("status"), success),
            reading.get("bpm"), reading.get("rpm"),
        )

        limit = cfg.get("sensor_silent_abort_beds", 3) or 0  # None/"" in settings.json = disabled
        if counts and limit > 0 and self._silent_streak >= limit:
            await self._abort_sensor_silent(bed_key)

        return StepResult(
            success=success,
            error_code=0 if success else -1,
            error_message=(
                "Bio scan completed successfully" if success
                else "No valid data obtained after all retries"
            ),
            data=outcome.valid_record or {
                "task_id": outcome.task_id, "details": outcome.last_failure_reason,
            },
            timestamp=get_now().isoformat(),
        )

    async def _do_demo_scan(self, step: TaskStep) -> StepResult:
        """IT-21: a synthetic bio_scan for demo runs.

        Waits out the seat's dwell (interruptible by a shelf drop / low-battery
        abort, like a real scan), then synthesises a reading for the seat's
        scripted scenario. The reading goes through the REAL evaluators and
        dispatcher — events marked demo — but is stored only in demo_data.db,
        never in sensor_scan_data. Vitals are always evaluated here, whatever
        vitals_alert_enabled says: showing the alert is the point of a demo.
        """
        bed_key = step.params.get("bed_key")
        location_id = step.params.get("location_id", "")
        scenario = step.params.get("scenario", "normal")
        seconds = float(step.params.get("seconds", 15))
        await self._await_or_drop(asyncio.sleep(seconds))
        dropped = self.shelf_drop_event is not None and self.shelf_drop_event.is_set()
        aborted = (self._battery_abort_event is not None
                   and self._battery_abort_event.is_set())
        if dropped or aborted:
            reason = "shelf release" if dropped else "low-battery abort"
            logger.warning(f"Demo scan on robot {self.robot_id} interrupted by {reason}")
            return StepResult(
                success=False, error_code=-1,
                error_message=f"Demo scan interrupted by {reason}",
                data={"bed_key": bed_key,
                      **({"interrupted_by": "shelf_release"} if dropped else {})},
                timestamp=get_now().isoformat(),
            )

        cfg = get_runtime_settings()
        record = demo_data.synth_record(scenario, cfg, random.Random())
        data, valid = demo_data.save_scan(
            self.current_task_id, bed_key, location_id, scenario, record, cfg,
        )
        outcome = ScanOutcome(
            task_id=self.current_task_id,
            location_id=location_id,
            bed_name=bed_key,
            valid_record=data if valid else None,
            # A real scan only gives up after exhausting its retries; mirror
            # that so the absent-seat alert reads like the real one.
            retry_count=0 if valid else cfg.get("bio_scan_retry_count", 19),
            last_record_raw=data,
            last_failure_reason=None if valid else data["details"],
        )
        logger.info(
            f"Demo scan on robot {self.robot_id}: bed={bed_key} scenario={scenario} "
            f"status={data['status']} bpm={data['bpm']} rpm={data['rpm']}"
        )
        for event in (_bio_scan_evaluator.evaluate(outcome),
                      _vitals_evaluator.evaluate(outcome, cfg)):
            if event:
                event.demo = True
                await dispatcher.dispatch(event)

        return StepResult(
            success=valid,
            error_code=0 if valid else -1,
            error_message=(
                "Demo scan completed successfully" if valid
                else "Demo scan: no valid reading"
            ),
            data=data,
            timestamp=get_now().isoformat(),
        )

    async def _do_wait(self, step: TaskStep) -> StepResult:
        seconds = float(step.params.get("seconds", "1.0"))
        await asyncio.sleep(seconds)
        return StepResult(
            success=True, error_code=0,
            error_message="Wait completed successfully",
            data={"seconds": seconds}, timestamp=get_now().isoformat(),
        )


async def task_worker(robot_id: str):
    queue = task_queues[robot_id]
    engine = engines[robot_id]
    logger.info(f"Task worker started for robot {robot_id}")
    while True:
        task = await queue.get()
        try:
            logger.info(f"Robot {robot_id} worker: got task {task.task_id} from its queue.")
            if task.status != TaskStatus.CANCELLED:
                updated_task = await engine.run_task(task)
                tasks_db[task.task_id] = updated_task
            else:
                logger.info(f"Robot {robot_id} worker: task {task.task_id} was already cancelled. Not running.")
        except Exception as e:
            # A crash here must not end the worker: the task would stay
            # IN_PROGRESS and every later patrol would be refused as
            # "already running" until a container restart.
            logger.exception(f"Robot {robot_id} worker: task {task.task_id} crashed — marking FAILED")
            # run_task's finally pops current_tasks after sending its own
            # summary; if it never ran (crash before/around the try) nothing
            # has told the ward yet. A task that reached IN_PROGRESS may have
            # left the robot mid-route with the shelf docked.
            started = task.status == TaskStatus.IN_PROGRESS
            reported = started and current_tasks.get(robot_id) != task.task_id
            if task.status in (TaskStatus.QUEUED, TaskStatus.IN_PROGRESS):
                task.status = TaskStatus.FAILED
            task.metadata = {**(task.metadata or {}), "error": f"{type(e).__name__}: {e}"}
            tasks_db[task.task_id] = task
            if current_tasks.get(robot_id) == task.task_id:
                current_tasks.pop(robot_id, None)
            if started and (task.metadata or {}).get("mode") != "cleanup":
                try:
                    await submit_cleanup_task(robot_id)
                except Exception:
                    logger.exception(f"Robot {robot_id} worker: failed to queue crash cleanup")
            # A log line alone is "nothing happened" to the ward (TODO-039).
            try:
                if not reported:
                    await dispatcher.dispatch(AnomalyEvent(
                        severity=Severity.WARN,
                        source=Source.TASK_SUMMARY,
                        task_id=task.task_id,
                        title="⚠️ 巡房程式異常中止",
                        body=f"任務 {task.task_id} 因程式錯誤未能執行：{type(e).__name__}",
                        raw={"error": f"{type(e).__name__}: {e}", "cancelled": False,
                             "total_beds": 0, "success_beds": 0},
                        demo=(task.metadata or {}).get("mode") == "demo",
                    ))
            except Exception:
                logger.exception("Failed to dispatch worker-crash anomaly")
        finally:
            queue.task_done()

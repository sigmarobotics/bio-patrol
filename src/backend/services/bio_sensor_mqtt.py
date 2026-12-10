"""
MQTT client for receiving physiological sensor data.
"""
import json
import ssl
import paho.mqtt.client as mqtt
import logging
import os
import asyncio
import sqlite3
import time
from collections import deque
from common_types import get_now
from utils.sqlite_wal import connect_db

logger = logging.getLogger("BioSensorMQTTClient")

# IT-23 sensor liveness: the pad publishes every ~2.5 s even when unoccupied,
# so message arrival time (not broker connection state) is the liveness signal.
SENSOR_FRESH_WITHIN_S = 60
SENSOR_SILENT_PREFIX = "感測器無回應"
SENSOR_OFFLINE_PREFIX = "MQTT 未連線"


SCAN_DETAILS_VALID = "量測正常"
SCAN_DETAILS_INVALID = "無有效量測數値"
SCAN_DETAILS_STALE = "讀值未更新（沿用前次數值）"


def is_fresh_reading(record: dict) -> bool:
    """False when the Wisleep record carries a-HR = 0.

    a-HR equals bpm whenever the server computed a new value for this frame;
    a-HR = 0 means bpm/rpm are left over from the previous computation — after
    the robot moves the sensor that is the previous bed's reading (one site,
    2026-10-23..12-10: 40% of a-HR=0 hits matched the previous bed, 1% of the
    rest). Records without the key (synthetic demo data, other feeds) are not
    judged here.
    """
    if "a-HR" not in record:
        return True
    try:
        return float(record["a-HR"]) > 0
    except (TypeError, ValueError):
        return False


def _has_vitals(record: dict, valid_status: int) -> bool:
    return (
        record.get("status") == valid_status
        and (record.get("bpm") or 0) > 0
        and (record.get("rpm") or 0) > 0
    )


def is_valid_scan(record: dict, valid_status: int) -> bool:
    """Return True when a sensor record is a usable bio-scan reading.

    A reading is valid only when status matches the configured `valid_status`,
    both bpm/rpm are positive, and the values are fresh (a-HR > 0 when the
    feed sends a-HR; user ruling 2026-12-11). Treats missing fields as invalid.
    """
    return _has_vitals(record, valid_status) and is_fresh_reading(record)


def scan_details(record: dict, valid_status: int) -> str:
    """Operator wording for one record, matching is_valid_scan."""
    if is_valid_scan(record, valid_status):
        return SCAN_DETAILS_VALID
    if _has_vitals(record, valid_status):
        return SCAN_DETAILS_STALE
    return SCAN_DETAILS_INVALID


class BioSensorMQTTClient:
    def __init__(self, broker="localhost", port=8883, topic="/my/default/channel",
                 username=None, password=None, tls_cert=None, tls_key=None, db_path=None):
        self.broker = broker
        self.port = port
        self.topic = topic
        if db_path is None:
            # From src/backend/services/bio_sensor_mqtt.py → up 4 levels to project root
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
            data_dir = os.path.join(project_root, "data")
            os.makedirs(data_dir, exist_ok=True)
            self.db_path = os.path.join(data_dir, "sensor_data.db")
        else:
            self.db_path = db_path

        self.client = mqtt.Client(protocol=mqtt.MQTTv31)
        # paho re-raises callback exceptions by default, which kills the loop
        # thread without on_disconnect (connected stays True). Log and go on.
        self.client.suppress_exceptions = True
        self.client.enable_logger(logger)
        if tls_cert and tls_key:
            self.client.tls_set(certfile=tls_cert, keyfile=tls_key, cert_reqs=ssl.CERT_NONE)
            self.client.tls_insecure_set(True)
        if username:
            self.client.username_pw_set(username, password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        # paho's background loop handles reconnection only when these are set
        # BEFORE loop_start(). Without this, a startup-time broker outage
        # leaves the singleton dead forever — see sensor.log 2026-05-04+.
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.latest_data = None
        self._msg_seq = 0  # bumped once per arrived message (see _ingest)
        self._latest = (0, None)  # (seq, payload) written in one assignment
        # Every recent arrival as (seq, payload), so a scan round can evaluate
        # the frames that landed between its polls, not just the newest one.
        self._frames = deque(maxlen=16)
        self.last_message_at = None  # time.monotonic() of the last arrival
        self.connected = False
        self._init_database()
    
    def _init_database(self):
        conn = connect_db(self.db_path)
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sensor_scan_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                location_id TEXT NOT NULL,
                bed_name TEXT NULL,
                timestamp TEXT NOT NULL,
                retry_count INTEGER NOT NULL,
                status INTEGER,
                bpm INTEGER,
                rpm INTEGER,
                data_json TEXT,
                is_valid BOOLEAN DEFAULT FALSE,
                details TEXT NULL
            )
        ''')
        # Migration: add bed_name column if missing (existing DB)
        try:
            cursor.execute("ALTER TABLE sensor_scan_data ADD COLUMN bed_name TEXT NULL")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already exists
        # Migration: rename bed_id → location_id (existing DB)
        try:
            cursor.execute("ALTER TABLE sensor_scan_data RENAME COLUMN bed_id TO location_id")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # column already renamed or doesn't exist
        # idx_scan_loc_ts kept for /scan-history?location_id=... filter.
        # idx_scan_bed_ts supports the dashboard's per-bed latest lookup
        # (PARTITION BY bed_name ORDER BY timestamp DESC) — multiple beds may
        # share a location_id, so bed_name is the canonical per-card key.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_loc_ts ON sensor_scan_data(location_id, timestamp DESC)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_bed_ts ON sensor_scan_data(bed_name, timestamp DESC)"
        )
        # idx_scan_loc_id covers the drawer's id-cursor pagination and the
        # /bed-stats per-location ORDER BY id DESC scan.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_loc_id ON sensor_scan_data(location_id, id DESC)"
        )
        conn.commit()
        conn.close()
    
    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.connected = True
            result, mid = client.subscribe(self.topic)
            logger.info(f"Connected to MQTT broker, subscribed to {self.topic}, result={result}, mid={mid}")
        else:
            self.connected = False
            logger.error(f"MQTT connection failed with code {rc}")

    def _on_disconnect(self, client, userdata, rc):
        self.connected = False
        if rc != 0:
            logger.warning(f"MQTT broker disconnected unexpectedly (rc={rc})")
    
    def _on_message(self, client, userdata, msg):
        # logger.info(f"Received message: {msg.topic} {msg.payload.decode()}")
        try:
            data = json.loads(msg.payload.decode())
        except (UnicodeDecodeError, ValueError) as e:
            logger.warning(f"Dropping unparseable MQTT message on {msg.topic} "
                           f"({len(msg.payload)} bytes): {type(e).__name__}")
            return
        if not isinstance(data, dict):
            logger.warning(f"Dropping non-object MQTT message on {msg.topic}: {type(data).__name__}")
            return
        try:
            self._ingest(data)
        except Exception as e:
            # paho's own handler would log one bare line per message (every
            # ~2.5 s) with no traceback; keep one full traceback per minute.
            now = time.monotonic()
            if now - getattr(self, "_ingest_error_logged_at", 0.0) >= 60:
                self._ingest_error_logged_at = now
                logger.exception(f"Failed to ingest MQTT message on {msg.topic}")
            else:
                logger.warning(f"Failed to ingest MQTT message on {msg.topic}: {type(e).__name__}: {e}")

    def _ingest(self, payload: dict):
        # Readers snapshot (seq, payload) from one tuple so a message landing
        # between two separate reads cannot be processed twice.
        # Append before publishing _latest: any seq a reader snapshots from
        # _latest is then already in _frames (unless a window start cleared it).
        self.latest_data = payload
        self._msg_seq += 1
        self._frames.append((self._msg_seq, payload))
        self._latest = (self._msg_seq, payload)
        self.last_message_at = time.monotonic()

    async def wait_for_message(self, fresh_within_s, timeout_s) -> bool:
        """True if a message arrived within the last `fresh_within_s` seconds,
        or one arrives within `timeout_s`. Polls with asyncio.sleep only and
        counts steps instead of reading the clock."""
        if (self.last_message_at is not None
                and time.monotonic() - self.last_message_at <= fresh_within_s):
            return True
        if not self.connected:
            # Same nudge as the scan path: don't sit out paho's 30 s backoff
            # inside a 30 s gate.
            logger.warning("MQTT broker not connected at sensor gate; forcing reconnect")
            try:
                self.client.reconnect()
            except Exception as e:
                logger.warning(f"reconnect() raised (paho loop will keep retrying): {e}")
        seen = self._msg_seq
        waited = 0.0
        while waited < timeout_s:
            await asyncio.sleep(0.5)
            waited += 0.5
            if self._msg_seq != seen:
                return True
        return False
    
    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()
    
    def start(self):
        # connect_async + loop_start lets paho's background thread own
        # retries — a broker that's down at boot will keep retrying with the
        # configured reconnect_delay_set backoff instead of leaving a dead
        # singleton that never recovers.
        try:
            self.client.connect_async(self.broker, self.port, 60)
        except Exception as e:
            # connect_async only validates the host string; a raise here is a
            # config bug, not a network outage. Loop_start still runs so a
            # later config-fix-and-reload can pick up.
            logger.error(f"MQTT connect_async rejected {self.broker}:{self.port}: {e}")
        self.client.loop_start()

    def _save_scan_data(self, task_id, data, retry_count, is_valid=False):
        conn = connect_db(self.db_path)
        cursor = conn.cursor()
        timestamp = get_now().isoformat()
        # A carried-over frame's bpm/rpm belong to an earlier computation (often
        # the previous bed): keep them in data_json only, so no view shows them
        # as this bed's numbers.
        stale = data.get('details') == SCAN_DETAILS_STALE
        cursor.execute('''
            INSERT INTO sensor_scan_data
            (task_id, location_id, bed_name, timestamp, retry_count, status, bpm, rpm, data_json, is_valid, details)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            task_id,
            data.get('location_id'),
            data.get('bed_name'),
            timestamp,
            retry_count,
            data.get('status'),
            None if stale else data.get('bpm'),
            None if stale else data.get('rpm'),
            json.dumps(data),
            is_valid,
            data.get('details'),
        ))
        conn.commit()
        conn.close()

    async def get_valid_scan_data(self, task_id=None, target_bed=None, bed_name=None):
        """Run the bio-scan window and return a ScanOutcome.

        Replaces the legacy ``{"task_id", "data"}`` return. Callers read
        ``outcome.valid_record`` (None when retries exhausted).
        """
        from services.notifications.evaluator import ScanOutcome

        if task_id is None:
            # "manual-" prefix keeps ad-hoc runs out of the patrol namespace:
            # a bare 14-digit stamp collides with a patrol task started in the
            # same second (both /scan-history's `task_id LIKE '<ts>%'` filter
            # and the frontend run dropdown would then mix the two).
            task_id = f"manual-{get_now().strftime('%Y%m%d%H%M%S')}"
        if target_bed is None:
            # location_id is NOT NULL in sensor_scan_data, so the fallback for
            # task-less (ad-hoc) scans lives here where the DB write happens —
            # not at call sites. bed_name intentionally stays None so ad-hoc
            # rows never surface in the per-bed latest view.
            target_bed = "manual"

        if not self.connected:
            # paho's loop is already retrying in the background; nudge it once
            # so a long-idle singleton doesn't have to wait out the full
            # reconnect_delay backoff window before this scan starts.
            logger.warning("MQTT broker not connected at scan start; forcing reconnect")
            try:
                self.client.reconnect()
            except Exception as e:
                logger.warning(f"reconnect() raised (paho loop will keep retrying): {e}")

        try:
            from settings.config import get_runtime_settings
            cfg = get_runtime_settings()
        except Exception:
            cfg = {}

        WAIT_TIME = cfg.get("bio_scan_wait_time", 10)
        RETRY_COUNT = cfg.get("bio_scan_retry_count", 19)
        INT_WAIT_TIME = cfg.get("bio_scan_initial_wait", 120)
        VALID_STATUS = cfg.get("bio_scan_valid_status", 4)

        valid_data: dict | None = None
        has_any_data = False
        last_record_processed: dict | None = None
        retry_count = 0  # loop variable; pre-init covers the RETRY_COUNT == 0 edge

        # Window start: drop whatever the paho thread left behind. latest_data
        # is never cleared elsewhere, so a sensor that goes silent would leave
        # the previous bed's reading in place and this window would pick it up
        # and file it under this bed. The only race left is the paho thread
        # writing right after the clear — that is data from inside this window,
        # which is exactly what we want.
        # Snapshot the seq BEFORE the clear so a message landing in between
        # still counts as new for this window. _frames is cleared for the same
        # reason: a previous bed's frames must never be filed under this bed.
        start_seq = seen_seq = self._msg_seq
        self.latest_data = None
        # One round is WAIT_TIME long at a ~2.5 s pad cadence: keep every
        # frame of a round plus margin, whatever the site's wait time.
        self._frames = deque(maxlen=max(16, int(WAIT_TIME) // 2 + 8))
        await asyncio.sleep(INT_WAIT_TIME)
        # The initial wait is blind (pole sway + the pad's 60 s moving
        # average): the first round sees only the newest frame, never the
        # frames that landed during the wait. max() keeps a pre-window seq out
        # when nothing arrived during the wait.
        seen_seq = max(start_seq, self._msg_seq - 1)
        for retry_count in range(RETRY_COUNT):
            # Evaluate every frame since the last round, in order. _latest is
            # the floor: a concurrent scan's window start may have cleared
            # _frames, and then this round still sees the newest frame.
            seq, latest = self._latest
            frames = [f for f in tuple(self._frames) if seen_seq < f[0] <= seq]
            if seq > seen_seq and (not frames or frames[-1][0] != seq):
                frames.append((seq, latest))
            frames = [p for _, p in frames if p and 'records' in p]
            for i, payload in enumerate(frames):
                has_any_data = True
                # Rows are saved for the hit frame or the round's last frame
                # only (the hit ends the round), so the DB does not grow with
                # the frame rate.
                labelled = []
                for data in payload['records']:
                    logger.debug("scan_data: %s", data)
                    is_valid = is_valid_scan(data, VALID_STATUS)
                    # The paho thread and concurrent scans (patrol + ad-hoc)
                    # share these record dicts — label a copy, never the original.
                    data = dict(data)
                    data['details'] = scan_details(data, VALID_STATUS)
                    data['location_id'] = target_bed
                    data['bed_name'] = bed_name
                    labelled.append((data, is_valid))
                    last_record_processed = data
                    if is_valid and valid_data is None:
                        valid_data = data
                if valid_data is not None or i == len(frames) - 1:
                    for data, is_valid in labelled:
                        self._save_scan_data(task_id, data, retry_count, is_valid)
                if valid_data is not None:
                    return ScanOutcome(
                        task_id=task_id,
                        location_id=target_bed,
                        bed_name=bed_name,
                        valid_record=valid_data,
                        retry_count=retry_count,
                        last_record_raw=last_record_processed,
                        last_failure_reason=None,
                        messages_seen=seq - start_seq,
                    )
            seen_seq = seq

            if retry_count + 1 < RETRY_COUNT:
                await asyncio.sleep(WAIT_TIME)

        # All retries exhausted without a valid record. messages_seen reads the
        # live seq: with RETRY_COUNT == 0 the loop never ran, yet messages from
        # the initial wait still prove the pad is alive.
        if not has_any_data:
            no_data = {
                "location_id": target_bed,
                "bed_name": bed_name,
                "status": None,
                "bpm": None,
                "rpm": None,
                "details": "未收到感測器資料（MQTT無連線或無數據）",
            }
            self._save_scan_data(task_id, no_data, RETRY_COUNT, is_valid=False)
            return ScanOutcome(
                task_id=task_id,
                location_id=target_bed,
                bed_name=bed_name,
                valid_record=None,
                retry_count=retry_count,
                last_record_raw=None,
                last_failure_reason="未收到感測器資料（MQTT無連線或無數據）",
                messages_seen=self._msg_seq - start_seq,
            )

        # has_any_data but no valid hit — use the last processed record's details.
        return ScanOutcome(
            task_id=task_id,
            location_id=target_bed,
            bed_name=bed_name,
            valid_record=None,
            retry_count=retry_count,
            last_record_raw=last_record_processed,
            last_failure_reason=last_record_processed.get('details') if last_record_processed else "無有效量測數値",
            messages_seen=self._msg_seq - start_seq,
        )



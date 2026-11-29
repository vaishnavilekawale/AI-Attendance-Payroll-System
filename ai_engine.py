import os
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'  # Suppress TensorFlow warnings

import pickle
import time
import logging
import threading
from datetime import datetime
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import cv2
except ImportError:
    cv2 = None

import numpy as np

# mediapipe is optional and NOT installed on the free-cloud setup (it needs
# TensorFlow-sized RAM). The lite OpenCV detector is used instead.
try:
    import mediapipe as mp
except ImportError:
    mp = None

# Face backend.
#   FACE_BACKEND=lite     (default) OpenCV YuNet + SFace, ~150 MB RAM, no TensorFlow
#   FACE_BACKEND=deepface original DeepFace + TensorFlow (needs >1 GB RAM)
FACE_BACKEND = os.environ.get('FACE_BACKEND', 'lite').strip().lower()
if FACE_BACKEND == 'deepface':
    try:
        from deepface import DeepFace
    except ImportError:
        DeepFace = None
else:
    try:
        from lite_face import DeepFace
    except Exception as _lite_exc:  # pragma: no cover - missing cv2 etc.
        logging.getLogger(__name__).warning("lite_face unavailable: %s", _lite_exc)
        DeepFace = None

from config import Config
import crypto_utils

logger = logging.getLogger(__name__)

# Global cache for employee face embeddings to avoid repeated disk I/O.
# Each value is a dict: {'embedding': [...], 'mtime': float, 'employee_id': str}
_employee_embeddings_cache = {}

# Guards _employee_embeddings_cache since preload_employee_embeddings() and
# train_employee() can write to it concurrently from multiple threads.
_embeddings_cache_lock = threading.Lock()

# DeepFace's OpenCV detector and recognition model are shared across calls.
_deepface_inference_lock = threading.Lock()

# Consistent parameters across all methods
_FAST_DETECTOR = "opencv" if FACE_BACKEND == 'deepface' else "yunet"
if FACE_BACKEND == 'deepface':
    DETECTOR_BACKEND = 'retinaface'
    MODEL_NAME = 'Facenet512'
else:
    DETECTOR_BACKEND = 'yunet'
    MODEL_NAME = 'SFace'

# ---------------------------------------------------------------------------
# STRICT MATCHING CONFIGURATION
# ---------------------------------------------------------------------------
# These constants enforce a "zero false positives" policy for unattended,
# automatic (no-emp_id) recognition. They are intentionally tighter than the
# generic 0.6 default that used to be the sole fallback.
#
# - Facenet512 + cosine distance: published/typical verified-match threshold
#   is ~0.30. We use that as a hard ceiling that the admin-configurable
#   Settings.face_recognition_tolerance can only tighten, never loosen.
# - MIN_MATCH_MARGIN guards against ambiguous matches (e.g. look-alikes):
#   the best-matching employee must beat the second-best candidate by at
#   least this much cosine distance, otherwise the face is reported Unknown
#   instead of guessing.
# SFace cosine distances are larger than Facenet512's for the same person
# (typically 0.15-0.40 for a match, > 0.6 for a different person), so its
# ceiling is looser. Override with FACE_STRICT_MAX_TOLERANCE if needed; the
# admin Settings value can still only tighten it.
_DEFAULT_CEILING = 0.30 if FACE_BACKEND == 'deepface' else 0.45
STRICT_MAX_TOLERANCE = float(os.environ.get('FACE_STRICT_MAX_TOLERANCE', _DEFAULT_CEILING))
MIN_MATCH_MARGIN = 0.05

# Kept only for backwards compatibility (tests / callers import it). It no
# longer short-circuits matching: stopping at the first employee under this
# distance made the result depend on list order and skipped the ambiguity
# margin, which let a second employee be marked for someone else's face.
EARLY_EXIT_DISTANCE = 0.18


# Where the computed embeddings are persisted between server restarts.
# The file name includes the model: embeddings of different models (512-d
# Facenet512 vs 128-d SFace) must never be mixed.
EMBEDDINGS_CACHE_FILE = os.path.join(
    Config.TRAINED_MODEL_FOLDER,
    'embeddings_cache.pkl' if FACE_BACKEND == 'deepface'
    else f'embeddings_cache_{MODEL_NAME.lower()}.pkl'
)


def clear_embeddings_cache():
    """Clear the employee embeddings cache - call when employees are added/removed"""
    global _employee_embeddings_cache
    with _embeddings_cache_lock:
        _employee_embeddings_cache.clear()
    logger.info("Employee embeddings cache cleared")


def _load_persistent_embeddings_cache():
    """
    Load previously computed embeddings from disk into memory so the
    server does NOT need to re-encode every employee photo after every
    restart - only new/changed images get (re)encoded.
    """
    global _employee_embeddings_cache
    if not os.path.exists(EMBEDDINGS_CACHE_FILE):
        return
    try:
        with open(EMBEDDINGS_CACHE_FILE, 'rb') as f:
            data = pickle.load(f)
        with _embeddings_cache_lock:
            _employee_embeddings_cache.update(data)
        logger.info(f"Loaded {len(data)} cached face embeddings from disk")
    except Exception as e:
        logger.warning(f"Could not load embeddings cache ({e}); starting fresh")


def _save_persistent_embeddings_cache():
    """Persist the in-memory embeddings cache to disk (atomic write)."""
    try:
        os.makedirs(Config.TRAINED_MODEL_FOLDER, exist_ok=True)
        with _embeddings_cache_lock:
            snapshot = dict(_employee_embeddings_cache)
        tmp_path = EMBEDDINGS_CACHE_FILE + '.tmp'
        with open(tmp_path, 'wb') as f:
            pickle.dump(snapshot, f)
        os.replace(tmp_path, EMBEDDINGS_CACHE_FILE)  # atomic on POSIX & Windows
        logger.info(f"Saved {len(snapshot)} embeddings to disk cache")
    except Exception as e:
        logger.error(f"Could not save embeddings cache: {e}")
        # Don't crash the server if cache save fails - training still succeeded

def load_face_image_array(img_path):
    """
    Load a dataset face image from disk into a BGR numpy array (the format
    cv2/DeepFace expect), transparently decrypting it if it was saved
    encrypted by FaceCapture.capture_frame().

    Backward compatible with datasets captured before encryption-at-rest
    was added: if the file's bytes aren't a valid encrypted token, it is
    read as a plain image instead of raising an error. This lets an
    existing install keep working immediately after upgrading, with old
    photos migrating to encrypted-on-disk the next time they're
    re-captured/re-saved, rather than requiring a one-shot migration
    script before the app can start.
    """
    with open(img_path, 'rb') as f:
        raw = f.read()

    if crypto_utils.is_encrypted(raw):
        raw = crypto_utils.decrypt_bytes(raw)

    file_bytes = np.frombuffer(raw, dtype=np.uint8)
    image = cv2.imdecode(file_bytes, cv2.IMREAD_COLOR)
    return image


def get_employee_embedding_cached(employee_id, img_path):
    """
    Return the Facenet512 embedding for a single employee image.

    Two-level cache:
      1. In-memory dict  - instant, used for the life of the process.
      2. On-disk pickle  - populated by preload_employee_embeddings() at
         startup, so a fresh embedding only has to be computed the first
         time an image is ever seen (or after it changes on disk).

    A file's mtime is stored alongside its embedding, so replacing an
    employee's photo automatically invalidates the stale cached entry
    instead of silently reusing an out-of-date embedding.
    """
    global _employee_embeddings_cache
    cache_key = f"{employee_id}_{os.path.basename(img_path)}"

    try:
        current_mtime = os.path.getmtime(img_path)
    except OSError:
        current_mtime = None

    with _embeddings_cache_lock:
        cached = _employee_embeddings_cache.get(cache_key)
        if cached is not None and cached.get('mtime') == current_mtime:
            return cached['embedding']

    try:
        image_array = load_face_image_array(img_path)
        if image_array is None:
            logger.error(f"Could not decode image for embedding: {img_path}")
            return None

        # Validate image array before passing to DeepFace
        if image_array.size == 0:
            logger.error(f"Empty image array for {img_path}")
            return None

        with _deepface_inference_lock:
            embedding_obj = DeepFace.represent(
                img_path=image_array,
                model_name=MODEL_NAME,
                detector_backend=_FAST_DETECTOR,
                enforce_detection=False
            )
        if embedding_obj:
            embedding = embedding_obj[0]["embedding"]
            with _embeddings_cache_lock:
                _employee_embeddings_cache[cache_key] = {
                    'embedding': embedding,
                    'mtime': current_mtime,
                    'employee_id': str(employee_id),
                }
            return embedding
    except cv2.error as e:
        logger.error(f"OpenCV error for {img_path}: {e}")
        return None
    except Exception as e:
        logger.error(f"Embedding error for {img_path}: {e}")
        return None

    return None


def preload_employee_embeddings(max_workers=8):
    """
    Warm the embeddings cache for every employee image under
    Config.DATASET_FOLDER, encoding images CONCURRENTLY with a
    ThreadPoolExecutor, and persist the result to disk.

    Call this once at Flask startup (see app.py). On the very first run
    every image has to be encoded, so it takes as long as the model needs
    to process every photo - but in parallel instead of one-by-one. On
    every run after that, images that haven't changed are served straight
    from the on-disk cache (near-instant); only brand-new or modified
    photos are actually re-encoded.
    """
    if DeepFace is None:
        logger.warning("DeepFace not installed. Skipping embeddings preload.")
        return {'total': 0, 'already_cached': 0, 'encoded': 0, 'errors': 0, 'seconds': 0.0}

    start = time.time()

    # 1) Load whatever was cached on disk from previous runs.
    _load_persistent_embeddings_cache()

    # 2) Discover every (employee_id, image_path) pair on disk.
    jobs = []
    employee_image_counts = {}
    if os.path.exists(Config.DATASET_FOLDER):
        for employee_folder in sorted(os.listdir(Config.DATASET_FOLDER)):
            employee_path = os.path.join(Config.DATASET_FOLDER, employee_folder)
            if not os.path.isdir(employee_path):
                continue
            image_count = 0
            for fname in sorted(os.listdir(employee_path)):
                if fname.lower().endswith(('.jpg', '.jpeg', '.png')):
                    jobs.append((employee_folder, os.path.join(employee_path, fname)))
                    image_count += 1
            employee_image_counts[employee_folder] = image_count
            logger.debug(f"Found {image_count} images for employee {employee_folder}")

    total = len(jobs)
    if total == 0:
        logger.info("No employee images found to preload.")
        return {'total': 0, 'already_cached': 0, 'encoded': 0, 'errors': 0, 'seconds': 0.0}

    logger.info(f"Preloading embeddings for {len(employee_image_counts)} employees with {total} total images")

    # 3) Figure out how many are already fresh, purely for reporting.
    already_cached = 0
    for employee_id, img_path in jobs:
        cache_key = f"{employee_id}_{os.path.basename(img_path)}"
        try:
            mtime = os.path.getmtime(img_path)
        except OSError:
            mtime = None
        with _embeddings_cache_lock:
            cached = _employee_embeddings_cache.get(cache_key)
        if cached is not None and cached.get('mtime') == mtime:
            already_cached += 1

    encoded = 0
    errors = 0
    employee_errors = {}

    # 4) Use a thread pool for image loading, but serialize DeepFace inference
    #    because its shared OpenCV detector/model are not safe for concurrent
    #    calls on this Windows runtime.
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_job = {
                executor.submit(get_employee_embedding_cached, emp_id, img_path): (emp_id, img_path)
                for emp_id, img_path in jobs
            }
            for future in as_completed(future_to_job):
                emp_id, img_path = future_to_job[future]
                try:
                    result = future.result(timeout=30)
                    if result is not None:
                        encoded += 1
                    else:
                        errors += 1
                        logger.warning(f"No embedding produced for {img_path}")
                        employee_errors[emp_id] = employee_errors.get(emp_id, 0) + 1
                except Exception as e:
                    errors += 1
                    logger.error(f"Failed to preload embedding for {img_path}: {e}")
                    employee_errors[emp_id] = employee_errors.get(emp_id, 0) + 1
    except Exception as e:
        logger.error(f"ThreadPoolExecutor error during preload: {e}")
        errors += len(jobs) - encoded

    # 5) Persist everything to disk so the NEXT restart is instant too.
    _save_persistent_embeddings_cache()

    elapsed = time.time() - start

    # Log per-employee error summary if any errors occurred
    if employee_errors:
        logger.warning(f"Embedding preload errors by employee: {employee_errors}")

    logger.info(
        f"Embeddings preload complete: {total} images "
        f"({already_cached} already cached, {encoded} newly encoded, "
        f"{errors} errors) in {elapsed:.2f}s using {max_workers} workers"
    )
    return {
        'total': total,
        'already_cached': already_cached,
        'encoded': encoded,
        'errors': errors,
        'seconds': round(elapsed, 2),
    }


def get_recognition_tolerance():
    """
    Load recognition tolerance from Settings, fallback to 0.6.

    The admin-configured value is always hard-capped at STRICT_MAX_TOLERANCE
    so that a looser Settings value can never re-introduce false positives
    into the automatic, no-emp_id recognition flow. Admins can only make
    matching stricter (a smaller number), never looser than the ceiling.
    """
    configured = 0.6
    try:
        from models import Settings
        settings = Settings.get_settings()
        if settings and hasattr(settings, 'face_recognition_tolerance'):
            configured = settings.face_recognition_tolerance
    except Exception as e:
        logger.warning(f"Error loading recognition tolerance from settings: {e}")
    return min(configured, STRICT_MAX_TOLERANCE)


class AttendancePresenceTracker:
    """
    Server-side state machine that tracks which employees are currently
    visible in the camera frame, so that a continuous presence results in
    EXACTLY ONE attendance log - no matter how many recognition frames are
    processed while the person stands in front of the camera.

    State per employee_id:
        AWAY    -> face detected -> log attendance, become PRESENT
        PRESENT -> face detected again -> stays PRESENT, NOT logged again
        PRESENT -> not detected for PRESENCE_TIMEOUT_SECONDS -> becomes AWAY

    This lives on the server (rather than only in browser JS) so the rule
    holds even across multiple browser tabs/kiosks or if the page reloads,
    and can't be bypassed by manipulating client-side state.
    """

    # How long an employee may be briefly out of frame (e.g. turned their
    # head, walked half a step) before we consider them to have actually
    # left. Must be comfortably longer than the scan interval used by the
    # frontend (a few seconds) but short enough that a genuine re-entry is
    # still treated as a new presence.
    PRESENCE_TIMEOUT_SECONDS = 8

    def __init__(self):
        self._lock = threading.Lock()
        self._last_seen = {}   # employee_id -> monotonic timestamp
        self._present = set()  # employee_ids currently considered "in frame"
        self._empty_streak = 0  # consecutive scans with NO face at all

    def register_detection(self, employee_id):
        """
        Call once per scan for every employee_id recognized in the current
        frame. Returns True the first time this call represents a NEW
        presence (i.e. attendance should be logged now), and False if the
        employee is already known to be present (attendance already logged
        for this presence - do not log again).
        """
        employee_id = str(employee_id)
        now = time.monotonic()
        with self._lock:
            last_seen = self._last_seen.get(employee_id)
            has_left_and_returned = (
                last_seen is not None
                and (now - last_seen) > self.PRESENCE_TIMEOUT_SECONDS
            )
            is_new_presence = (
                employee_id not in self._present or has_left_and_returned
            )

            self._last_seen[employee_id] = now
            self._present.add(employee_id)

            return is_new_presence

    # Consecutive scans with zero faces needed to decide the camera is
    # truly empty (one blank frame may just be a blink / motion blur).
    EMPTY_FRAMES_TO_LEAVE = 2

    def register_frame(self, face_count):
        """
        Call once per processed frame with the number of faces detected.
        When the frame has been completely empty for
        EMPTY_FRAMES_TO_LEAVE scans in a row, everyone has fully left the
        camera, so presence is cleared at once: whoever steps in next is a
        NEW presence and is marked immediately (no waiting for the long
        timeout). While any face is still visible, nothing is cleared.
        """
        with self._lock:
            if face_count > 0:
                self._empty_streak = 0
                return
            self._empty_streak += 1
            if self._empty_streak >= self.EMPTY_FRAMES_TO_LEAVE:
                self._last_seen.clear()
                self._present.clear()

    def sweep(self):
        """Drop employees who have not been seen for a while so state
        doesn't grow unbounded, and so their next detection is correctly
        treated as a fresh presence."""
        now = time.monotonic()
        with self._lock:
            stale = [
                emp for emp, last in self._last_seen.items()
                if (now - last) > self.PRESENCE_TIMEOUT_SECONDS
            ]
            for emp in stale:
                self._last_seen.pop(emp, None)
                self._present.discard(emp)

    def reset(self, employee_id=None):
        """Manually clear presence state (e.g. for tests or admin override).
        With no argument, clears everyone."""
        with self._lock:
            if employee_id is None:
                self._last_seen.clear()
                self._present.clear()
            else:
                employee_id = str(employee_id)
                self._last_seen.pop(employee_id, None)
                self._present.discard(employee_id)


# Single shared instance used by the real-time auto-scan endpoint.
presence_tracker = AttendancePresenceTracker()


class FaceDetectionEngine:
    def __init__(self):
        self.use_deepface = DeepFace is not None
        if mp is None and not self.use_deepface:
            logger.warning("MediaPipe and DeepFace not installed. Face detection will not work.")
            self.face_detection = None
            return

        if mp is not None:
            self.mp_face_detection = mp.solutions.face_detection
            self.mp_drawing = mp.solutions.drawing_utils
            self.face_detection = self.mp_face_detection.FaceDetection(
                model_selection=0, min_detection_confidence=0.5
            )
        else:
            self.face_detection = None

    def detect_face(self, frame):
        """Detect faces in frame using DeepFace or MediaPipe"""
        if cv2 is None:
            logger.warning("OpenCV not installed. Face detection will not work.")
            return []

        # Prefer DeepFace if available
        if self.use_deepface:
            return self._detect_with_deepface(frame)

        # Fallback to MediaPipe
        if self.face_detection is None:
            logger.warning("Face detection not available.")
            return []
        return self._detect_with_mediapipe(frame)

    def _detect_with_deepface(self, frame):
        """Detect faces with the active backend (lite YuNet or DeepFace)."""
        try:
            # The frame is passed as an array in its own coordinates, so the
            # returned boxes can be used directly on the original frame.
            faces = DeepFace.extract_faces(
                img_path=frame,
                detector_backend=DETECTOR_BACKEND,
                enforce_detection=False
            )

            result = []
            for face in faces:
                facial_area = face['facial_area']
                result.append({
                    'bbox': (facial_area['x'], facial_area['y'],
                             facial_area['w'], facial_area['h']),
                    'confidence': face.get('confidence', 0.0)
                })

            return result
        except Exception as e:
            logger.error(f"Face detection error: {e}")
            if self.face_detection is not None:
                return self._detect_with_mediapipe(frame)
            return []

    def _detect_with_mediapipe(self, frame):
        """Detect faces using MediaPipe"""
        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        results = self.face_detection.process(rgb_frame)

        faces = []
        if results.detections:
            h, w, _ = frame.shape
            for detection in results.detections:
                bbox = detection.location_data.relative_bounding_box
                x = int(bbox.xmin * w)
                y = int(bbox.ymin * h)
                width = int(bbox.width * w)
                height = int(bbox.height * h)

                faces.append({
                    'bbox': (x, y, width, height),
                    'confidence': float(detection.score[0])
                })

        return faces

    def draw_faces(self, frame, faces):
        """Draw bounding boxes around detected faces"""
        if cv2 is None:
            return frame
        for face in faces:
            x, y, w, h = face['bbox']
            cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
            cv2.putText(frame, f"Conf: {face['confidence']:.2f}",
                        (x, max(10, y - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)
        return frame

    def __del__(self):
        if hasattr(self, 'face_detection') and self.face_detection:
            self.face_detection.close()


class FaceRecognitionEngine:
    # How often (in seconds) the "No trained employees available" warning
    # is allowed to be logged. Prevents the auto-scan poller (every ~2s)
    # from flooding the console while waiting for employee registration.
    NO_EMPLOYEES_WARNING_THROTTLE_SECONDS = 60

    # Minimum time (in seconds) between automatic reload attempts. This is
    # intentionally shorter than the warning throttle so the engine recovers
    # reasonably quickly after employees are trained elsewhere, without
    # hammering disk I/O / DB queries on every single 2-second poll.
    AUTO_RELOAD_COOLDOWN_SECONDS = 20

    def __init__(self):
        self.known_face_ids = []
        self.known_face_names = []
        self.model_path = os.path.join(Config.TRAINED_MODEL_FOLDER, 'face_data.pkl')

        # --- state for throttled "no employees" logging ---
        self._warning_lock = threading.Lock()
        self._last_no_employees_warning_time = 0.0

        # --- state for background auto-reload of empty engine state ---
        self._reload_lock = threading.Lock()
        self._reload_in_progress = False
        self._last_reload_attempt_time = 0.0

        self.load_model()

    def _log_no_employees_warning_throttled(self):
        """
        Log "No trained employees available" at most once every
        NO_EMPLOYEES_WARNING_THROTTLE_SECONDS, instead of on every call
        (the auto-scan endpoint polls every ~2 seconds, which would
        otherwise flood the console with the same warning every couple
        of seconds).
        """
        now = time.time()
        with self._warning_lock:
            if (now - self._last_no_employees_warning_time) >= self.NO_EMPLOYEES_WARNING_THROTTLE_SECONDS:
                self._last_no_employees_warning_time = now
                should_log = True
            else:
                should_log = False
        if should_log:
            logger.warning("No trained employees available.")

    def _attempt_auto_reload(self):
        """
        Lazy/auto-reload for when this engine instance has zero trained
        employees loaded in memory.

        This can legitimately happen when:
          - The engine starts before any employee has ever been trained.
          - Employees were trained/registered through a different
            FaceRecognitionEngine instance (e.g. a bulk "train all"
            operation) which wrote an updated model file to disk, but
            this long-lived instance (used by the auto-scan endpoint)
            never re-read it.

        Rather than staying empty forever until a manual server restart,
        we kick off a background attempt to (1) reload the persisted
        model file from disk, and (2) if that still leaves us empty,
        rescan the dataset directory for any employees that have enough
        images on disk but were never registered. This is throttled and
        guarded by a lock so at most one reload attempt runs at a time
        and we don't re-attempt on every single 2-second poll.
        """
        now = time.time()
        with self._reload_lock:
            if self._reload_in_progress:
                return
            if (now - self._last_reload_attempt_time) < self.AUTO_RELOAD_COOLDOWN_SECONDS:
                return
            self._last_reload_attempt_time = now
            self._reload_in_progress = True

        def _do_reload():
            try:
                logger.info(
                    "AI engine has 0 trained employees loaded - attempting "
                    "automatic reload/rescan in the background..."
                )
                # 1) Cheap path: re-read the persisted model file, in case
                #    another engine instance/process trained employees and
                #    saved an updated face_data.pkl since we last loaded.
                self.load_model()

                # 2) If still empty, fall back to rescanning the dataset
                #    directory for employees with enough images on disk
                #    that were never registered in this model file at all.
                if len(self.known_face_ids) == 0:
                    self.rescan_and_train_untrained_employees()

                if len(self.known_face_ids) > 0:
                    logger.info(
                        f"Auto-reload succeeded: {len(self.known_face_ids)} "
                        f"trained employee(s) now loaded."
                    )
                else:
                    # Dataset is genuinely empty (or nothing usable yet) -
                    # handle this gracefully, no exception, just try again
                    # after the next cooldown window.
                    logger.info(
                        "Auto-reload found no trained employees. Dataset "
                        "appears empty; will retry automatically later."
                    )
            except Exception as e:
                logger.error(f"Auto-reload attempt failed: {e}")
            finally:
                with self._reload_lock:
                    self._reload_in_progress = False

        threading.Thread(target=_do_reload, daemon=True, name="ai-engine-auto-reload").start()

    def rescan_and_train_untrained_employees(self):
        """
        Scan Config.DATASET_FOLDER for employee photo folders and train any
        employee who has enough images on disk but is not yet present in
        this engine instance's known_face_ids.

        This is the "rescan the dataset directory" half of the auto-reload
        flow: it lets a long-lived engine instance recover on its own after
        new employees are added/trained, without needing a manual restart.
        Safe to call with an empty/missing dataset folder (no-op, no crash).
        """
        trained_count = 0
        skipped_count = 0
        failed_count = 0

        if DeepFace is None or cv2 is None:
            logger.warning("DeepFace or OpenCV not available - skipping employee rescan")
            return trained_count

        if not os.path.exists(Config.DATASET_FOLDER):
            logger.warning(f"Dataset folder does not exist: {Config.DATASET_FOLDER}")
            return trained_count

        min_images = getattr(Config, 'MIN_FACE_IMAGES_REQUIRED', 1)

        try:
            employee_folders = sorted(os.listdir(Config.DATASET_FOLDER))
            logger.info(f"Rescan found {len(employee_folders)} folders in dataset")
        except OSError as e:
            logger.warning(f"Could not list dataset folder during rescan: {e}")
            return trained_count

        for employee_folder in employee_folders:
            employee_path = os.path.join(Config.DATASET_FOLDER, employee_folder)
            if not os.path.isdir(employee_path):
                logger.debug(f"Skipping non-directory: {employee_folder}")
                continue

            employee_id = employee_folder
            if employee_id in self.known_face_ids:
                logger.debug(f"Employee {employee_id} already trained - skipping")
                skipped_count += 1
                continue  # already trained/known - nothing to do

            try:
                image_paths = [
                    os.path.join(employee_path, f) for f in os.listdir(employee_path)
                    if f.lower().endswith(('.jpg', '.jpeg', '.png'))
                ]
            except OSError as e:
                logger.warning(f"Could not list images for employee {employee_id}: {e}")
                failed_count += 1
                continue

            if len(image_paths) < min_images:
                logger.info(f"Employee {employee_id} has only {len(image_paths)} images (min: {min_images}) - skipping")
                skipped_count += 1
                continue

            employee_name = employee_id
            try:
                from models import Employee
                employee = Employee.query.filter_by(id=int(employee_id)).first()
                if employee:
                    employee_name = employee.name
                    logger.debug(f"Found employee {employee_id} in DB: {employee_name}")
                else:
                    logger.warning(f"Employee {employee_id} not found in database - using folder name")
            except Exception as e:
                # No app/DB context available from this background thread,
                # or employee record not found - fall back to using the
                # folder name as the display name rather than failing.
                logger.debug(f"Could not fetch employee name from DB for {employee_id}: {e}")
                pass

            try:
                logger.info(f"Training employee {employee_id} ({employee_name}) with {len(image_paths)} images...")
                valid = self.train_employee(employee_id, employee_name, image_paths)
                if valid > 0:
                    trained_count += 1
                    logger.info(f"Successfully trained employee {employee_id}")
                else:
                    logger.warning(f"Failed to train employee {employee_id} - no valid images")
                    failed_count += 1
            except Exception as e:
                logger.error(f"Auto-reload: failed to train employee {employee_id}: {e}")
                failed_count += 1

        logger.info(
            f"Rescan complete: {trained_count} trained, {skipped_count} skipped, "
            f"{failed_count} failed out of {len(employee_folders)} folders"
        )
        return trained_count

    def load_model(self):
        """Load trained face recognition data"""
        if os.path.exists(self.model_path):
            try:
                with open(self.model_path, 'rb') as f:
                    data = pickle.load(f)
                    self.known_face_ids = data.get('ids', [])
                    self.known_face_names = data.get('names', [])

                # Validate data integrity
                if len(self.known_face_ids) != len(self.known_face_names):
                    logger.warning(
                        f"Model data integrity check failed: {len(self.known_face_ids)} IDs "
                        f"vs {len(self.known_face_names)} names - resetting"
                    )
                    self.known_face_ids = []
                    self.known_face_names = []
                else:
                    logger.info(
                        f"Loaded face recognition data with {len(self.known_face_ids)} employees: "
                        f"{self.known_face_ids}"
                    )
            except Exception as e:
                logger.error(f"Error loading model: {e}")
                logger.info("Deleting corrupted model file and starting fresh")
                try:
                    os.remove(self.model_path)
                except:
                    pass
                self.known_face_ids = []
                self.known_face_names = []
        else:
            logger.info(f"No trained model file found at {self.model_path} - starting fresh")
            self.known_face_ids = []
            self.known_face_names = []

    def save_model(self):
        """Save trained face recognition data"""
        os.makedirs(Config.TRAINED_MODEL_FOLDER, exist_ok=True)
        data = {
            'ids': self.known_face_ids,
            'names': self.known_face_names
        }
        with open(self.model_path, 'wb') as f:
            pickle.dump(data, f)

        logger.info(f"Model saved with {len(self.known_face_ids)} employees")

    def train_employee(self, employee_id, employee_name, image_paths):
        """Register employee face images and clear cache for this employee"""
        if DeepFace is None:
            logger.warning("DeepFace not installed. Training will not work.")
            return 0

        valid_images = 0
        failed_images = 0
        error_details = []

        for img_path in image_paths:
            try:
                # Check image exists
                if not os.path.exists(img_path):
                    logger.warning(f"Image not found: {img_path}")
                    failed_images += 1
                    continue

                # Read image (transparently decrypting if it was saved
                # encrypted by FaceCapture.capture_frame())
                image = load_face_image_array(img_path)

                if image is None:
                    logger.warning(f"Could not read image: {img_path}")
                    failed_images += 1
                    continue

                # Detect face - pass the decoded array rather than img_path
                # so DeepFace never reads the (possibly encrypted) file
                # directly off disk itself.
                faces = DeepFace.extract_faces(
                    img_path=image,
                    detector_backend=_FAST_DETECTOR,
                    enforce_detection=False
                )

                if faces and len(faces) > 0:
                    valid_images += 1
                    logger.debug(f"Valid face detected in {img_path}")
                else:
                    logger.warning(f"No face detected in {img_path}")
                    failed_images += 1

            except Exception as e:
                # WARNING, not DEBUG: a decrypt/decode failure here (most
                # commonly crypto_utils.decrypt_bytes raising InvalidToken
                # because FACE_DATA_ENCRYPTION_KEY in .env doesn't match
                # the key this specific photo was encrypted with) used to
                # be swallowed at DEBUG level - invisible at the app's
                # normal INFO log level. That made "employee registered
                # with 0 valid images, recognition always says Unknown"
                # silently unexplainable. Log it loudly instead.
                logger.warning(f"Error processing {img_path}: {e}")
                failed_images += 1
                error_details.append(f"{os.path.basename(img_path)}: {str(e)}")

        # Log summary for this employee training attempt
        logger.info(
            f"Employee {employee_id} ({employee_name}) training summary: "
            f"{valid_images} valid, {failed_images} failed out of {len(image_paths)} total images"
        )

        if error_details:
            logger.warning(f"Employee {employee_id} had {len(error_details)} image errors: {error_details[:3]}")

        if valid_images > 0:
            if employee_id not in self.known_face_ids:
                self.known_face_ids.append(employee_id)
                self.known_face_names.append(employee_name)

            self.save_model()

            # Drop any stale cached embeddings for this employee (in case
            # a photo was replaced) and warm the cache for their current
            # images in parallel, then persist to disk.
            global _employee_embeddings_cache
            prefix = f"{employee_id}_"
            with _embeddings_cache_lock:
                stale_keys = [k for k in _employee_embeddings_cache if k.startswith(prefix)]
                for k in stale_keys:
                    del _employee_embeddings_cache[k]

            try:
                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [executor.submit(get_employee_embedding_cached, employee_id, p) for p in image_paths]
                    for future in futures:
                        try:
                            future.result(timeout=30)
                        except Exception as e:
                            logger.warning(f"Error warming cache for image: {e}")
                _save_persistent_embeddings_cache()
            except Exception as e:
                logger.error(f"Error warming embeddings cache: {e}")

            logger.info(f"Registered employee {employee_name} with {valid_images} valid images")
            return valid_images

        logger.warning(f"No valid images found for employee {employee_id} ({employee_name}). "
                      f"Check image quality, encryption key, or face detection settings.")
        return 0


    @staticmethod
    def _suppress_overlapping_faces(face_objs, overlap_threshold=0.5):
        """
        Drop duplicate detections of the same face: when two boxes overlap by
        more than `overlap_threshold` of the SMALLER box, keep the larger one.
        """
        def box(obj):
            fa = obj.get("facial_area", {}) or {}
            return (fa.get("x", 0), fa.get("y", 0), fa.get("w", 0), fa.get("h", 0))

        ordered = sorted(face_objs, key=lambda o: box(o)[2] * box(o)[3], reverse=True)
        kept = []
        for obj in ordered:
            x, y, w, h = box(obj)
            area = w * h
            duplicate = False
            if area > 0:
                for other in kept:
                    ox, oy, ow, oh = box(other)
                    if ow * oh <= 0:
                        continue
                    ix = max(0, min(x + w, ox + ow) - max(x, ox))
                    iy = max(0, min(y + h, oy + oh) - max(y, oy))
                    if (ix * iy) / float(min(area, ow * oh)) > overlap_threshold:
                        duplicate = True
                        break
            if not duplicate:
                kept.append(obj)
        return kept

    def _load_gallery(self, employee_ids):
        """
        Build {employee_id: matrix of L2-normalised embeddings (one row per
        stored photo)} for the given employees. Employees without usable
        photos are left out.
        """
        gallery = {}
        for emp_id in employee_ids:
            emp_folder = os.path.join(Config.DATASET_FOLDER, str(emp_id))
            if not os.path.exists(emp_folder):
                continue
            rows = []
            for f in sorted(os.listdir(emp_folder)):
                if not f.lower().endswith(('.jpg', '.jpeg', '.png')):
                    continue
                emb = get_employee_embedding_cached(emp_id, os.path.join(emp_folder, f))
                if emb is None:
                    continue
                vec = np.array(emb, dtype=float)
                norm = np.linalg.norm(vec)
                if norm == 0:
                    continue
                rows.append(vec / norm)
            if rows:
                gallery[emp_id] = np.stack(rows)
        return gallery

    def recognize_face(self, frame, tolerance=None, target_employee_id=None):
        """
        Recognize every face present in the frame (multi-person aware).

        Returns a list with ONE result per detected face:
            {"name", "employee_id", "confidence", "bbox"}
        Unrecognized / low-confidence / ambiguous faces are returned as
        {"name": "Unknown", "employee_id": None, ...} rather than being
        dropped, so callers can still see "a face is there, just not
        matched" and multi-person frames are handled cleanly.

        Strict-matching rules (zero false positives):
          - distance must be below the (hard-capped) tolerance
          - the best match must beat the runner-up candidate by at least
            MIN_MATCH_MARGIN, otherwise it's ambiguous -> Unknown
        """
        start_time = time.time()

        if tolerance is None:
            tolerance = get_recognition_tolerance()
        else:
            # Even an explicitly-passed tolerance can never exceed the
            # strict ceiling - callers cannot loosen matching below the
            # zero-false-positive floor.
            tolerance = min(tolerance, STRICT_MAX_TOLERANCE)

        if DeepFace is None:
            logger.warning("DeepFace not installed.")
            return []

        if len(self.known_face_ids) == 0:
            # Throttled warning instead of logging on every ~2s poll, plus
            # a background attempt to auto-reload/rescan so the engine can
            # recover on its own once employees are trained, instead of
            # staying empty until a manual server restart.
            self._log_no_employees_warning_throttled()
            self._attempt_auto_reload()
            return []

        try:
            # Keep the camera's real aspect ratio. The old fixed 640x480 resize
            # squashed portrait phone frames, which pushed the face distance up.
            _h0, _w0 = frame.shape[:2]
            _scale = min(1.0, 800.0 / float(max(_h0, _w0)))
            resized_frame = frame if _scale == 1.0 else cv2.resize(
                frame, (max(1, int(round(_w0 * _scale))), max(1, int(round(_h0 * _scale)))))

            # DeepFace.represent() detects and embeds EVERY face found in
            # the frame - not just the first one - which is what lets us
            # analyze multi-person frames.
            target_objs = DeepFace.represent(
                img_path=resized_frame,
                model_name=MODEL_NAME,
                detector_backend=_FAST_DETECTOR,
                enforce_detection=False
            )
        except Exception as e:
            logger.debug(f"Target feature extraction error: {e}")
            return []

        if not target_objs:
            return []

        if target_employee_id and target_employee_id not in self.known_face_ids:
            logger.warning(f"Employee not found in list: {target_employee_id}")
            return []

        # IMPORTANT (wrong-person fix): the live face is ALWAYS compared with
        # EVERY enrolled employee - also when target_employee_id is given.
        # Previously a targeted (employee-login) check looked only at the
        # logged-in employee's photos, so ANY face closer than the tolerance
        # to those photos was accepted, even if it was obviously someone
        # else's face; and the untargeted scan stopped at the FIRST employee
        # (in list order) that came in under EARLY_EXIT_DISTANCE, so a
        # second, even closer employee was never looked at and the
        # ambiguity margin was never applied.
        employees_to_check = list(self.known_face_ids)
        gallery = self._load_gallery(employees_to_check)

        # One real face must never become two detections (e.g. a Haar false
        # positive on the same head) - that is how one person got two
        # different employees marked in the same frame.
        target_objs = self._suppress_overlapping_faces(target_objs)

        # Never smaller than the classic 640x480 reference: the "box covers the
        # whole frame" sanity check was always measured against that size.
        frame_area = max(resized_frame.shape[0] * resized_frame.shape[1], 640 * 480)
        results = []
        match_distances = []  # parallel to results; distance of a matched face, else None

        for face_obj in target_objs:
            facial_area = face_obj.get("facial_area", {})
            bbox = (
                facial_area.get("x", 0), facial_area.get("y", 0),
                facial_area.get("w", 0), facial_area.get("h", 0)
            )

            bbox_area = bbox[2] * bbox[3]
            if bbox_area <= 0 or bbox_area > 0.8 * frame_area:
                # Degenerate detection (covers the whole frame, or zero
                # area) - not a real face, skip this candidate silently.
                continue

            target_embedding = np.array(face_obj["embedding"], dtype=float)
            target_norm = np.linalg.norm(target_embedding)
            if target_norm == 0:
                continue
            target_embedding = target_embedding / target_norm

            # Best (smallest) cosine distance per employee, over ALL photos.
            per_employee = {}
            for emp_id, matrix in gallery.items():
                per_employee[emp_id] = float(1.0 - np.max(matrix @ target_embedding))
            ranked = sorted(per_employee.items(), key=lambda item: item[1])

            best_match_id, min_distance = ranked[0] if ranked else (None, float("inf"))
            second_min_distance = ranked[1][1] if len(ranked) > 1 else float("inf")

            name = "Unknown"
            matched_employee_id = None
            confidence = 0.0

            has_clear_margin = (
                second_min_distance == float("inf")
                or (second_min_distance - min_distance) >= MIN_MATCH_MARGIN
            )
            # Employee-login check: the person in front of the camera must be
            # the logged-in employee AND nobody else may look as similar.
            is_requested_employee = (
                not target_employee_id or best_match_id == target_employee_id
            )

            if (best_match_id is not None and min_distance < tolerance
                    and has_clear_margin and is_requested_employee):
                idx = self.known_face_ids.index(best_match_id)
                name = self.known_face_names[idx]
                matched_employee_id = best_match_id
                confidence = max(0.0, min(1.0, 1.0 - min_distance))
                logger.info(
                    f"Face recognized: {name} (ID: {matched_employee_id}), "
                    f"confidence: {confidence:.2f}, distance: {min_distance:.3f}, "
                    f"runner-up distance: {second_min_distance:.3f}"
                )
            else:
                logger.info(
                    f"Face recognition: no confident/unambiguous match "
                    f"(best distance: {min_distance:.3f}, margin ok: {has_clear_margin}, "
                    f"requested employee is best: {is_requested_employee})"
                )

            results.append({
                "name": name,
                "employee_id": matched_employee_id,
                "confidence": round(confidence, 2),
                "bbox": bbox
            })
            match_distances.append(min_distance if matched_employee_id is not None else None)

        # One person can only be in one place: if two faces in the same frame
        # resolve to the SAME employee, keep the closer one, drop the other.
        best_for_employee = {}
        for i, result in enumerate(results):
            emp = result["employee_id"]
            if emp is not None and (emp not in best_for_employee
                                    or match_distances[i] < match_distances[best_for_employee[emp]]):
                best_for_employee[emp] = i
        for i, result in enumerate(results):
            emp = result["employee_id"]
            if emp is not None and best_for_employee[emp] != i:
                result.update({"name": "Unknown", "employee_id": None, "confidence": 0.0})

        logger.debug(
            f"recognize_face processed {len(results)} face(s) in "
            f"{time.time() - start_time:.2f}s"
        )
        return results

  
    #     return results
    def remove_employee(self, employee_id):
        """Remove employee from face recognition model and clear cache"""
        if employee_id in self.known_face_ids:
            index = self.known_face_ids.index(employee_id)
            del self.known_face_ids[index]
            del self.known_face_names[index]

            employee_folder = os.path.join(Config.DATASET_FOLDER, str(employee_id))
            if os.path.exists(employee_folder):
                import shutil
                shutil.rmtree(employee_folder)

            # Clear all cached embeddings for this employee (keys are
            # "{employee_id}_{filename}", not the bare employee_id).
            global _employee_embeddings_cache
            prefix = f"{employee_id}_"
            with _embeddings_cache_lock:
                stale_keys = [k for k in _employee_embeddings_cache if k.startswith(prefix)]
                for k in stale_keys:
                    del _employee_embeddings_cache[k]
            _save_persistent_embeddings_cache()

            self.save_model()
            return 1
        return 0


class FaceCapture:
    def __init__(self, employee_id, num_images=20):
        self.employee_id = employee_id
        self.num_images = num_images
        self.captured_count = 0
        self.cap = None
        self.detector = FaceDetectionEngine()
        self.save_dir = os.path.join(Config.DATASET_FOLDER, str(employee_id))
        os.makedirs(self.save_dir, exist_ok=True)

    def start_capture(self):
        """Start webcam capture with 640x480 resolution for faster processing"""
        if cv2 is None:
            raise Exception("OpenCV not installed. Cannot capture from webcam.")
        self.cap = cv2.VideoCapture(0)
        if not self.cap.isOpened():
            raise Exception("Could not open webcam")
        
        # Set camera resolution to 640x480 for faster processing (as requested)
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        
        return self.cap

    def capture_frame(self):
        """Capture frame and save cropped face for better accuracy"""
        if cv2 is None:
            return None, False
        ret, frame = self.cap.read()
        if not ret:
            return None, False

        faces = self.detector.detect_face(frame)
        drawn_frame = self.detector.draw_faces(frame.copy(), faces)

        # ✅ Fix 7: Save Cropped Face instead of full frame
        if len(faces) > 0 and self.captured_count < self.num_images:
            x, y, w, h = faces[0]['bbox']
            
            # Boundary check
            h_img, w_img, _ = frame.shape
            x, y = max(0, x), max(0, y)
            w, h = min(w_img - x, w), min(h_img - y, h)

            if w > 0 and h > 0:
                face_crop = frame[y:y+h, x:x+w]
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                img_path = os.path.join(self.save_dir, f"{timestamp}.jpg")

                # Encrypt at rest: encode to JPEG in memory, encrypt the
                # bytes, then write the ciphertext under the same .jpg
                # filename/extension (so every other part of the app that
                # discovers dataset images by extension - the admin
                # thumbnail grid, rescan_and_train_untrained_employees(),
                # etc. - keeps working unchanged; only the byte-level
                # read/write path is aware of encryption).
                success, encoded = cv2.imencode('.jpg', face_crop)
                if not success:
                    logger.warning(f"Could not encode captured face image for {img_path}")
                    return drawn_frame, False

                encrypted_bytes = crypto_utils.encrypt_bytes(encoded.tobytes())
                with open(img_path, 'wb') as f:
                    f.write(encrypted_bytes)

                self.captured_count += 1
                return drawn_frame, True

        return drawn_frame, False

    def stop_capture(self):
        """Stop webcam capture"""
        if self.cap:
            self.cap.release()
        if cv2 is not None:
            cv2.destroyAllWindows()

    def get_captured_images(self):
        """Get list of captured images"""
        if os.path.exists(self.save_dir):
            return [os.path.join(self.save_dir, f) for f in os.listdir(self.save_dir)
                    if f.endswith(('.jpg', '.jpeg', '.png'))]
        return []


def train_all_employees():
    """Train face recognition for all employees with face images"""
    if cv2 is None:
        logger.warning("OpenCV not installed. Training will not work.")
        return
    recognizer = FaceRecognitionEngine()

    if not os.path.exists(Config.DATASET_FOLDER):
        logger.warning("Dataset folder does not exist")
        return

    trained_count = 0
    failed_count = 0
    skipped_count = 0
    min_images = getattr(Config, 'MIN_FACE_IMAGES_REQUIRED', 1)

    employee_folders = sorted(os.listdir(Config.DATASET_FOLDER))
    logger.info(f"train_all_employees: Found {len(employee_folders)} folders in dataset")

    for employee_folder in employee_folders:
        employee_path = os.path.join(Config.DATASET_FOLDER, employee_folder)
        if not os.path.isdir(employee_path):
            continue

        employee_id = employee_folder
        image_paths = [os.path.join(employee_path, f) for f in os.listdir(employee_path)
                       if f.endswith(('.jpg', '.jpeg', '.png'))]

        if len(image_paths) < min_images:
            logger.info(f"Employee {employee_id} has only {len(image_paths)} images (min: {min_images}) - skipping")
            skipped_count += 1
            continue

        employee_name = employee_id
        try:
            from models import Employee
            employee = Employee.query.filter_by(id=int(employee_id)).first()
            if employee:
                employee_name = employee.name
                logger.debug(f"Found employee {employee_id} in DB: {employee_name}")
            else:
                logger.warning(f"Employee {employee_id} not found in database - using folder name")
        except Exception as e:
            logger.warning(f"Could not fetch employee name from DB for {employee_id}: {e}")

        try:
            valid_images = recognizer.train_employee(employee_id, employee_name, image_paths)
            if valid_images > 0:
                trained_count += 1
                logger.info(f"Trained employee {employee_name} ({employee_id}) with {valid_images} valid images")
            else:
                failed_count += 1
                logger.warning(f"Failed to train employee {employee_name} ({employee_id}) - no valid images")
        except Exception as e:
            failed_count += 1
            logger.error(f"Error training employee {employee_id}: {e}")

    logger.info(
        f"train_all_employees complete: {trained_count} trained, "
        f"{skipped_count} skipped, {failed_count} failed out of {len(employee_folders)} folders"
    )
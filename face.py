"""Face recognition: camera, detection, recognition, email alerts and known faces."""

import csv
import re
import smtplib
import threading
import time
import uuid
from datetime import datetime
from email.message import EmailMessage

import cv2
import numpy as np

RELOAD_EVERY_S = 5
MAX_PHOTOS = 500
BOX_LIFETIME_S = 1.0


# ======================================================================
# Camera
# ======================================================================

FAILURE_LIMIT = 10
RETRY_DELAY_S = 5


class Camera:
    def __init__(self, setting="auto"):
        self._indices = self._parse(setting)
        self._cond = threading.Condition()
        self._frame = None
        self._seq = 0
        self.connected = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @staticmethod
    def _parse(setting):
        if setting != "auto":
            try:
                return [int(v) for v in setting.split(",")]
            except ValueError:
                print(f"[CAMERA] Invalid CAMERA_INDEX '{setting}', using auto.")
        return [0, 1]

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)

    def wait_frame(self, last_seq, timeout=1.0):
        """Return (seq, frame) newer than last_seq, or (last_seq, None)."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._seq != last_seq, timeout):
                return last_seq, None
            return self._seq, self._frame.copy()

    def _open(self):
        for index in self._indices:
            device = cv2.VideoCapture(index, cv2.CAP_V4L2)
            if device.isOpened():
                device.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                device.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                ok, _ = device.read()
                if ok:
                    print(f"[CAMERA] Camera {index} connected.")
                    return device
            device.release()
        return None

    def status(self):
        if self.connected:
            return "ok", "Streaming"
        return "offline", "Not detected"

    def _run(self):
        device, failures, warned = None, 0, False
        while not self._stop.is_set():
            if device is None:
                device = self._open()
                if device is None:
                    if not warned:
                        print("[CAMERA] Not found. Will keep trying.")
                        warned = True
                    self._stop.wait(RETRY_DELAY_S)
                    continue
            warned = False
            ok, frame = device.read()
            if not ok or frame is None:
                failures += 1
                if failures >= FAILURE_LIMIT:
                    print("[CAMERA] Lost. Reconnecting.")
                    device.release()
                    device, failures, warned = None, 0, False
                    self.connected = False
                time.sleep(0.1)
                continue
            failures = 0
            self.connected = True
            with self._cond:
                self._frame = frame
                self._seq += 1
                self._cond.notify_all()
        if device is not None:
            device.release()


# ======================================================================
# Detection and recognition
# ======================================================================

FACE_SIZE = (200, 200)
DETECTION_SCALE = 0.5
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".bmp"}


def person_name(stem):
    """john_1 -> John, mary_jane_2 -> Mary Jane, mary_jane -> Mary Jane."""
    return re.sub(r"_\d+$", "", stem).replace("_", " ").strip().title()


def _prepare(face):
    return cv2.equalizeHist(cv2.resize(face, FACE_SIZE))


class FaceRecognizer:
    def __init__(self, cascade_path, known_dir, threshold):
        if not cascade_path.is_file():
            raise RuntimeError(f"Haar cascade file is missing: {cascade_path}")
        self.detector = cv2.CascadeClassifier(str(cascade_path))
        self._lock = threading.Lock()   # the detector is not thread safe
        if self.detector.empty():
            raise RuntimeError(f"Cannot load Haar cascade: {cascade_path}")
        if not hasattr(cv2, "face"):
            raise RuntimeError("cv2.face missing: OpenCV needs the contrib modules.")
        self.known_dir = known_dir
        self.threshold = threshold
        self._model = None
        self._names = []
        self._signature = None

    def detect(self, gray, scale_factor=1.1):
        """Face boxes. Used by both the camera thread and web uploads."""
        with self._lock:
            return self.detector.detectMultiScale(
                gray, scaleFactor=scale_factor, minNeighbors=5, minSize=(30, 30))

    def has_face(self, gray):
        return len(self.detect(gray)) > 0

    def _images(self):
        return sorted(p for p in self.known_dir.iterdir()
                      if p.is_file() and p.suffix.lower() in IMAGE_TYPES)

    def reload_if_changed(self):
        """Retrain when photos are added, replaced or removed."""
        files = self._images()
        signature = [(p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files]
        if signature != self._signature:
            self._signature = signature
            self._train(files)

    def _train(self, files):
        faces, labels, names = [], [], []
        for path in files:
            gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            found = () if gray is None else self.detect(gray)
            name = person_name(path.stem)
            if len(found) == 0 or not name:
                print(f"[TRAINING] Skipped {path.name}: no usable face.")
                continue
            x, y, w, h = max(found, key=lambda f: f[2] * f[3])
            if name not in names:
                names.append(name)
            faces.append(_prepare(gray[y:y + h, x:x + w]))
            labels.append(names.index(name))

        self._names = names
        if faces:
            self._model = cv2.face.LBPHFaceRecognizer_create(1, 8, 8, 8)
            self._model.train(faces, np.array(labels, dtype=np.int32))
            print(f"[TRAINING] {len(faces)} photos, people: {', '.join(names)}")
        else:
            self._model = None
            print("[TRAINING] No known faces. Everyone is treated as unknown.")

    def analyse(self, frame):
        """Return a list of (name or None, distance or None, face image, box)."""
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, None, fx=DETECTION_SCALE, fy=DETECTION_SCALE)
        results = []
        for box in self.detect(small, 1.2):
            x, y, w, h = (int(v / DETECTION_SCALE) for v in box)
            face = gray[y:y + h, x:x + w]
            name, distance = None, None
            if self._model is not None:
                label, distance = self._model.predict(_prepare(face))
                # LBPH returns a distance: lower means a closer match
                if distance <= self.threshold:
                    name = self._names[label]
            results.append((name, distance, face.copy(), (x, y, w, h)))
        return results


# ======================================================================
# Email alerts
# ======================================================================

class EmailNotifier:
    def __init__(self, settings, cooldown_s):
        self.settings = settings
        self.cooldown_s = cooldown_s
        self.state, self.detail = "idle", "Idle"
        self._last = None
        self._thread = None

    def _account(self):
        sender, password, receiver = (self.settings.get(k) for k in
                                      ("sender_email", "email_password", "receiver_email"))
        if "@" in sender and "@" in receiver and password:
            return sender, password, receiver
        return None

    def status(self):
        if self._account() is None:
            return "off", "Not configured"
        return self.state, self.detail

    def alert(self, event_id, photo):
        """Start sending an alert. Return False if it was skipped."""
        account = self._account()
        if account is None:
            return False
        now = time.monotonic()
        if self._last is not None and now - self._last < self.cooldown_s:
            print("[EMAIL] Skipped: cooldown.")
            return False
        if self._thread is not None and self._thread.is_alive():
            print("[EMAIL] Skipped: previous email still sending.")
            return False
        self._last = now
        self.state, self.detail = "busy", "Sending"
        self._thread = threading.Thread(
            target=self._send, args=(account, event_id, photo), daemon=True)
        self._thread.start()
        return True

    def wait(self, timeout=5):
        if self._thread is not None:
            self._thread.join(timeout)

    def _send(self, account, event_id, photo):
        sender, password, receiver = account
        try:
            msg = EmailMessage()
            msg["Subject"] = "Unknown Person Detected"
            msg["From"] = sender
            msg["To"] = receiver
            msg.set_content(f"An unknown person was detected.\n\nEvent ID: {event_id}\n")
            msg.add_attachment(photo.read_bytes(), maintype="image",
                               subtype="jpeg", filename=photo.name)
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as smtp:
                smtp.starttls()
                smtp.login(sender, password)
                smtp.send_message(msg)
            self.state, self.detail = "ok", "Sent"
            print(f"[EMAIL] Sent {event_id}.")
        except Exception as error:  # an email problem must not stop the robot
            self.state, self.detail = "error", "Failed (see log)"
            print(f"[EMAIL] Failed for {event_id}: {error}")


# ======================================================================
# Recognition loop
# ======================================================================

class VisitTracker:
    """Turn many frames of one stranger into a single event."""

    def __init__(self, frames_required, clear_required):
        self.frames_required = frames_required
        self.clear_required = clear_required
        self.reset()

    def reset(self):
        self._seen = self._clear = 0
        self.active = False

    def update(self, unknown_present):
        """Return True once, when a new visit starts."""
        if unknown_present:
            self._seen += 1
            self._clear = 0
            if not self.active and self._seen >= self.frames_required:
                self.active = True
                return True
        else:
            self._seen = 0
            if self.active:
                self._clear += 1
                if self._clear >= self.clear_required:
                    self.reset()
        return False


class Vision:
    def __init__(self, cfg, camera, notifier):
        self.cfg, self.camera, self.notifier = cfg, camera, notifier
        self.tracker = VisitTracker(cfg.unknown_frames, cfg.clear_frames)
        self.recognizer = None
        self.error = "Starting"
        self._boxes, self._boxes_at = [], 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)

    def status(self):
        if self.error:
            return "error", self.error
        return "ok", "Ready"

    def person_status(self):
        if self.error or not self.camera.connected:
            return "off", "Not monitoring"
        if self.tracker.active:
            return "error", "Detected"
        return "ok", "Monitoring"

    def jpeg(self, frame):
        """Encode a frame for the live stream, with the latest face boxes."""
        if time.monotonic() - self._boxes_at < BOX_LIFETIME_S:
            for name, (x, y, w, h) in self._boxes:
                color = (0, 255, 0) if name else (0, 0, 255)
                cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
                cv2.putText(frame, name or "Unknown", (x, max(20, y - 8)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
        ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        return data.tobytes() if ok else None

    def _run(self):
        seq, next_reload = 0, 0.0
        while not self._stop.is_set():
            try:
                if self.recognizer is None:
                    self.recognizer = FaceRecognizer(
                        self.cfg.cascade_path, self.cfg.known_faces_dir,
                        self.cfg.face_threshold)
                if time.monotonic() >= next_reload:
                    self.recognizer.reload_if_changed()
                    next_reload = time.monotonic() + RELOAD_EVERY_S
                self.error = ""
                seq, frame = self.camera.wait_frame(seq)
                if frame is None:
                    self.tracker.reset()
                    continue
                self.process(frame)
            except Exception as error:  # keep the robot drivable whatever happens here
                if str(error) != self.error:
                    print(f"[VISION] {error}")
                self.error = str(error)
                self._stop.wait(RELOAD_EVERY_S)

    def process(self, frame):
        results = self.recognizer.analyse(frame)
        self._boxes = [(name, box) for name, _, _, box in results]
        self._boxes_at = time.monotonic()
        unknown = [(distance, face) for name, distance, face, _ in results if not name]
        if self.tracker.update(bool(unknown)):
            distance, face = min(
                unknown, key=lambda u: float("inf") if u[0] is None else u[0])
            self._record(face, distance)

    def _record(self, face, distance):
        now = datetime.now()
        event_id = f"UNKNOWN-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8].upper()}"
        photo = self.cfg.unknown_faces_dir / f"{event_id}.jpg"
        if not cv2.imwrite(str(photo), face):
            print("[EVENT] Could not save the photograph.")
            return
        log = self.cfg.log_dir / "unknown_events.csv"
        new = not log.exists()
        with open(log, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(["Event ID", "Date", "Time", "Photograph", "Distance"])
            writer.writerow([event_id, f"{now:%Y-%m-%d}", f"{now:%H:%M:%S}", photo.name,
                             "n/a" if distance is None else f"{distance:.2f}"])
        print(f"[EVENT] {event_id} recorded.")
        for old in sorted(self.cfg.unknown_faces_dir.glob("UNKNOWN-*.jpg"))[:-MAX_PHOTOS]:
            old.unlink(missing_ok=True)
        self.notifier.alert(event_id, photo)


# ======================================================================
# Photos of known people
# ======================================================================

def list_faces(folder):
    return [{"file": p.name, "name": person_name(p.stem)}
            for p in sorted(folder.iterdir()) if p.suffix.lower() in IMAGE_TYPES]


def add_face(folder, recognizer, name, data):
    name = " ".join(name.split())
    if not re.fullmatch(r"[A-Za-z][A-Za-z ]{0,39}", name):
        raise ValueError("Name: letters and spaces only, up to 40 characters.")
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    if image is None:
        raise ValueError("The file is not a readable JPG, PNG or BMP image.")
    # shrink large phone photos so that training stays fast
    scale = 800 / max(image.shape[:2])
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale)
    if recognizer and not recognizer.has_face(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)):
        raise ValueError("No face found in this photo.")
    stem = name.lower().replace(" ", "_")
    number = 1
    while (folder / f"{stem}_{number}.jpg").exists():
        number += 1
    path = folder / f"{stem}_{number}.jpg"
    if not cv2.imwrite(str(path), image):
        raise ValueError("Could not save the photo.")
    return path.name


def delete_face(folder, filename):
    for p in folder.iterdir():      # only names that really are in the folder
        if p.name == filename and p.suffix.lower() in IMAGE_TYPES:
            p.unlink()
            return
    raise ValueError("No such photo.")

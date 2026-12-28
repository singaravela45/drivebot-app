#!/usr/bin/env python3
"""Survbot web application. Start it with: python3 web.py"""

import hashlib
import hmac
import json
import os
import secrets
import signal
import threading
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from face import Camera, EmailNotifier, Vision, add_face, delete_face, list_faces
from hardware import Motors, Robot, Servo, Sonar


# ======================================================================
# Fixed configuration (override with environment variables)
# ======================================================================

APP_DIR = Path(__file__).resolve().parent   # /opt/survbot on the robot


@dataclass(frozen=True)
class Config:
    data_dir: Path
    model_dir: Path
    web_port: int
    camera_index: str
    face_threshold: float
    unknown_frames: int
    clear_frames: int
    cooldown_s: int
    gpio_chip: str
    pwm_root: Path
    motor_pins: tuple
    speed_pwm_channel: int
    servo_pwm_channel: int
    servo_angles: dict
    trig_pin: int
    echo_pin: int

    @property
    def known_faces_dir(self):
        return self.data_dir / "known_faces"

    @property
    def unknown_faces_dir(self):
        return self.data_dir / "unknown_faces"

    @property
    def log_dir(self):
        return self.data_dir / "logs"

    @property
    def settings_path(self):
        return self.data_dir / "settings.json"

    @property
    def cascade_path(self):
        return self.model_dir / "haarcascade_frontalface_default.xml"


def load(env=None):
    env = os.environ if env is None else env

    def get(key, default):
        return env.get(key, "").strip() or str(default)

    return Config(
        data_dir=Path(get("SURVBOT_DATA_DIR", "/var/lib/survbot")),
        model_dir=Path(get("SURVBOT_MODEL_DIR", APP_DIR / "models")),
        web_port=int(get("WEB_PORT", 8080)),
        camera_index=get("CAMERA_INDEX", "auto").lower(),
        face_threshold=float(get("FACE_CONFIDENCE_THRESHOLD", 70)),
        unknown_frames=int(get("UNKNOWN_FRAMES_REQUIRED", 5)),
        clear_frames=int(get("UNKNOWN_CLEAR_FRAMES_REQUIRED", 15)),
        cooldown_s=int(get("ALERT_COOLDOWN_SECONDS", 30)),
        gpio_chip=get("GPIO_CHIP", "/dev/gpiochip0"),
        pwm_root=Path(get("PWM_ROOT", "/sys/class/pwm")),
        motor_pins=tuple(int(get(f"PIN_IN{n}", d))
                         for n, d in ((1, 17), (2, 27), (3, 22), (4, 23))),
        speed_pwm_channel=int(get("SPEED_PWM_CHANNEL", 0)),   # GPIO18
        servo_pwm_channel=int(get("SERVO_PWM_CHANNEL", 1)),   # GPIO19
        servo_angles={name: int(get(f"SERVO_{name.upper()}", d))
                      for name, d in (("left", 150), ("center", 90), ("right", 30))},
        trig_pin=int(get("PIN_TRIG", 24)),
        echo_pin=int(get("PIN_ECHO", 25)),
    )


# ======================================================================
# Settings saved from the web page
# ======================================================================

DEFAULTS = {
    "username": "admin",
    "password_salt": "",
    "password_hash": "",
    "sender_email": "",
    "email_password": "",
    "receiver_email": "",
    "require_sensor": True,
    "stop_distance_cm": 25,
}


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000).hex()


class Settings:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        try:
            self._data.update(json.loads(path.read_text()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as error:
            print(f"[SETTINGS] Cannot read {path}, using defaults: {error}")
        if not self._data["password_hash"]:
            self._set_password("admin")

    def get(self, key):
        with self._lock:
            return self._data[key]

    def update(self, **values):
        with self._lock:
            self._data.update(values)
            self._save()

    def _set_password(self, password):
        self._data["password_salt"] = secrets.token_hex(16)
        self._data["password_hash"] = _hash(password, self._data["password_salt"])

    def change_login(self, username, password):
        with self._lock:
            self._data["username"] = username
            self._set_password(password)
            self._save()

    def check_login(self, username, password):
        with self._lock:
            user_ok = hmac.compare_digest(username.encode(), self._data["username"].encode())
            hash_ok = hmac.compare_digest(
                _hash(password, self._data["password_salt"]), self._data["password_hash"])
        return user_ok and hash_ok

    def is_default_login(self):
        return self.check_login("admin", "admin")

    def _save(self):
        temp = self.path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self._data, f, indent=2)
        os.replace(temp, self.path)


# ======================================================================
# Web server
# ======================================================================

PAGE = APP_DIR / "index.html"
SESSION_S = 12 * 3600
MAX_JSON = 10_000
MAX_PHOTO = 5_000_000


class Sessions:
    def __init__(self):
        self._items = {}
        self._lock = threading.Lock()

    def create(self):
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._items[token] = time.monotonic() + SESSION_S
        return token

    def valid(self, token):
        with self._lock:
            return self._items.get(token, 0) > time.monotonic()

    def remove(self, token):
        with self._lock:
            self._items.pop(token, None)

    def clear(self):
        with self._lock:
            self._items.clear()


def status(app):
    def item(label, pair):
        return {"label": label, "state": pair[0], "text": pair[1]}

    return {
        "hardware": [
            item("Camera", app.camera.status()),
            item("Face recognition", app.vision.status()),
            item("Motor driver", app.motors.status()),
            item("Speed control (PWM)", app.motors.speed_status()),
            item("Camera servo", app.servo.status()),
            item("Obstacle sensor", app.sonar.status()),
        ],
        "alerts": [
            item("Obstacle sensor", app.robot.obstacle()),
            item("Unknown person", app.vision.person_status()),
            item("Email alert", app.notifier.status()),
        ],
        "command": app.robot.command,
        "speed": app.robot.speed,
        "emergency": app.robot.emergency,
        "servo": app.servo.position,
        "default_login": app.default_login,
    }


def test_motors(app):
    """Run each movement briefly. The same safety rules as driving apply."""
    for command in ("left", "right", "forward", "backward"):
        if app.robot.emergency or app.stop.is_set():
            break
        app.robot.move(command)
        time.sleep(0.4)
        app.robot.move("stop")
        time.sleep(0.2)


def test_servo(app):
    for position in ("left", "right", "center"):
        app.servo.move(position)
        time.sleep(0.6)


def make_server(app, host, port):
    sessions = Sessions()
    app.default_login = app.settings.is_default_login()

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj, headers=()):
            self._send(code, json.dumps(obj).encode(), headers=headers)

        def _token(self):
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            return cookie["session"].value if "session" in cookie else ""

        def _body(self, limit):
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= limit:
                raise ValueError("Request is too large.")
            return self.rfile.read(length)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":                 # the page holds no private data
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if not sessions.valid(self._token()):
                return self._json(401, {"error": "login required"})
            if path == "/api/status":
                return self._json(200, status(app))
            if path == "/api/settings":
                keys = ("username", "sender_email", "receiver_email",
                        "require_sensor", "stop_distance_cm")
                data = {k: app.settings.get(k) for k in keys}
                data["email_password_set"] = bool(app.settings.get("email_password"))
                return self._json(200, data)
            if path == "/api/faces":
                return self._json(200, list_faces(app.cfg.known_faces_dir))
            if path == "/stream":
                return self._stream()
            self._json(404, {"error": "not found"})

        def _stream(self):
            if not app.camera.connected:
                return self._json(503, {"error": "camera not detected"})
            token = self._token()
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seq = 0
            try:
                while not app.stop.is_set() and sessions.valid(token):
                    seq, frame = app.camera.wait_frame(seq)
                    if frame is None:
                        break
                    data = app.vision.jpeg(frame)
                    if data is None:
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                     + f"Content-Length: {len(data)}\r\n\r\n".encode()
                                     + data + b"\r\n")
                    time.sleep(0.1)                      # about 10 frames a second
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        def do_POST(self):
            url = urlsplit(self.path)
            # A custom header stops other web sites from sending commands
            if self.headers.get("X-Survbot") != "1":
                return self._json(403, {"error": "forbidden"})
            try:
                if url.path == "/api/login":
                    return self._login(json.loads(self._body(MAX_JSON)))
                if not sessions.valid(self._token()):
                    return self._json(401, {"error": "login required"})
                if url.path == "/api/faces":
                    name = parse_qs(url.query).get("name", [""])[0]
                    saved = add_face(app.cfg.known_faces_dir, app.vision.recognizer,
                                           name, self._body(MAX_PHOTO))
                    return self._json(200, {"file": saved})
                data = json.loads(self._body(MAX_JSON) or b"{}")
                handler = ACTIONS.get(url.path)
                if handler is None:
                    return self._json(404, {"error": "not found"})
                handler(self, data)
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                self._json(400, {"error": str(error)})
            except Exception as error:      # answer the browser instead of dropping it
                print(f"[WEB] {url.path}: {error}")
                self._json(500, {"error": str(error)})

        def _login(self, data):
            if not app.settings.check_login(str(data["username"]), str(data["password"])):
                time.sleep(1)                            # slow down guessing
                return self._json(401, {"error": "Wrong username or password."})
            cookie = f"session={sessions.create()}; HttpOnly; SameSite=Strict; Path=/"
            self._json(200, {}, [("Set-Cookie", cookie)])

        def _logout(self, data):
            sessions.remove(self._token())
            self._json(200, {})

        def _move(self, data):
            self._json(200, {"command": app.robot.move(data["command"])})

        def _speed(self, data):
            app.robot.set_speed(data["speed"])
            self._json(200, {"speed": app.robot.speed})

        def _emergency(self, data):
            app.robot.set_emergency(data["active"])
            self._json(200, {"emergency": app.robot.emergency})

        def _servo(self, data):
            app.servo.move(data["position"])
            self._json(200, {"position": app.servo.position})

        def _test(self, data):
            target = {"motors": test_motors, "servo": test_servo}[data["device"]]
            target(app)
            self._json(200, {})

        def _account(self, data):
            username = str(data["username"]).strip()
            new = str(data["new_password"])
            if not app.settings.check_login(app.settings.get("username"),
                                            str(data["current_password"])):
                raise ValueError("Current password is wrong.")
            if not username or len(new) < 5:
                raise ValueError("Enter a username and a password of 5 or more characters.")
            app.settings.change_login(username, new)
            app.default_login = app.settings.is_default_login()
            sessions.clear()                             # everyone logs in again
            self._json(200, {})

        def _settings(self, data):
            distance = int(data["stop_distance_cm"])
            if not 5 <= distance <= 200:
                raise ValueError("Stop distance must be 5 to 200 cm.")
            values = {
                "sender_email": str(data["sender_email"]).strip(),
                "receiver_email": str(data["receiver_email"]).strip(),
                "require_sensor": data["require_sensor"] is True,
                "stop_distance_cm": distance,
            }
            password = str(data.get("email_password", "")).replace(" ", "")
            if password:                                 # empty means: keep the old one
                values["email_password"] = password
            app.settings.update(**values)
            app.robot.check()
            self._json(200, {})

        def _delete_face(self, data):
            delete_face(app.cfg.known_faces_dir, data["file"])
            self._json(200, {})

    ACTIONS = {
        "/api/logout": Handler._logout,
        "/api/move": Handler._move,
        "/api/speed": Handler._speed,
        "/api/emergency": Handler._emergency,
        "/api/servo": Handler._servo,
        "/api/test": Handler._test,
        "/api/account": Handler._account,
        "/api/settings": Handler._settings,
        "/api/faces/delete": Handler._delete_face,
    }

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


# ======================================================================
# Start-up
# ======================================================================

class App:
    def __init__(self, cfg):
        for folder in (cfg.known_faces_dir, cfg.unknown_faces_dir, cfg.log_dir):
            folder.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg
        self.settings = Settings(cfg.settings_path)
        self.camera = Camera(cfg.camera_index)
        self.notifier = EmailNotifier(self.settings, cfg.cooldown_s)
        self.vision = Vision(cfg, self.camera, self.notifier)
        self.motors = Motors(cfg)
        self.servo = Servo(cfg)
        self.sonar = Sonar(cfg)
        self.robot = Robot(self.motors, self.sonar, self.settings)
        self.sonar.on_reading = self.robot.check
        self.stop = threading.Event()

    def start(self):
        self.camera.start()
        self.vision.start()
        self.sonar.start()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _watchdog(self):
        while not self.stop.wait(0.1):
            self.robot.check()

    def close(self):
        self.stop.set()
        self.robot.move("stop")
        self.sonar.stop()
        self.vision.stop()
        self.camera.stop()
        self.notifier.wait()
        self.motors.close()


def main():
    app = App(load())
    server = make_server(app, "0.0.0.0", app.cfg.web_port)

    def shutdown(signum, frame):
        app.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    app.start()
    print(f"[WEB] Dashboard on port {app.cfg.web_port}")
    try:
        server.serve_forever()
    finally:
        app.close()
        server.server_close()


if __name__ == "__main__":
    main()

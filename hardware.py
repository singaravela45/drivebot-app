"""All robot hardware: PWM, camera servo, motors, obstacle sensor and driving rules.

Nothing here crashes when a part is missing; status() reports it instead.
"""

import threading
import time
from datetime import timedelta


# ======================================================================
# Hardware PWM (used by the motors and the servo)
# ======================================================================

class Pwm:
    def __init__(self, root, channel, period_ns):
        self.period_ns = period_ns
        self.path = None
        self.error = ""
        try:
            chips = sorted(c for c in root.glob("pwmchip*")
                           if int((c / "npwm").read_text()) > channel)
            if not chips:
                raise OSError("no PWM controller (is the pwm-2chan overlay loaded?)")
            path = chips[0] / f"pwm{channel}"
            if not path.exists():
                (chips[0] / "export").write_text(str(channel))
                for _ in range(20):          # the files appear shortly after export
                    if (path / "period").exists():
                        break
                    time.sleep(0.05)
            (path / "period").write_text(str(period_ns))
            self.path = path
            self.set(0)
            (path / "enable").write_text("1")
        except (OSError, ValueError) as error:
            self.path, self.error = None, str(error)
            print(f"[PWM] Channel {channel}: {error}")

    @property
    def available(self):
        return self.path is not None

    def set(self, duty_ns):
        if self.path is None:
            return
        try:
            (self.path / "duty_cycle").write_text(str(min(int(duty_ns), self.period_ns)))
        except OSError as error:
            self.path, self.error = None, str(error)
            print(f"[PWM] {error}")


# ======================================================================
# Camera servo (SG90)
# ======================================================================

PERIOD_NS = 20_000_000                    # 50 Hz
MIN_PULSE_NS, MAX_PULSE_NS = 500_000, 2_400_000


def pulse_ns(angle):
    angle = max(0, min(180, angle))
    return MIN_PULSE_NS + (MAX_PULSE_NS - MIN_PULSE_NS) * angle // 180


class Servo:
    def __init__(self, cfg):
        self.angles = cfg.servo_angles
        self.position = "center"
        self.pwm = Pwm(cfg.pwm_root, cfg.servo_pwm_channel, PERIOD_NS)
        self._lock = threading.Lock()
        self.move("center")

    def move(self, position):
        if position not in self.angles:
            raise ValueError(f"unknown position: {position}")
        with self._lock:
            self.position = position
            self.pwm.set(pulse_ns(self.angles[position]))

    def status(self):
        if not self.pwm.available:
            return "error", "PWM unavailable (see log)"
        return "unverified", "PWM ready. Use Test and watch the servo"


# ======================================================================
# DC motors (L298N)
# ======================================================================

# command -> (left motor, right motor); 1 forward, -1 backward, 0 stop
MOVES = {
    "forward": (1, 1),
    "backward": (-1, -1),
    "left": (-1, 1),
    "right": (1, -1),
    "stop": (0, 0),
}
SPEED_PERIOD_NS = 1_000_000   # 1 kHz


class Motors:
    def __init__(self, cfg):
        self.pins = cfg.motor_pins
        self.error = ""
        self._req = None
        try:
            import gpiod
            from gpiod.line import Direction, Value
            self._on, self._off = Value.ACTIVE, Value.INACTIVE
            self._req = gpiod.request_lines(
                cfg.gpio_chip, consumer="survbot-motors",
                config={self.pins: gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.INACTIVE)})
        except Exception as error:
            self.error = str(error)
            print(f"[MOTORS] Unavailable: {error}")
        self.speed_pwm = Pwm(cfg.pwm_root, cfg.speed_pwm_channel, SPEED_PERIOD_NS)

    def drive(self, command, speed):
        self.speed_pwm.set(SPEED_PERIOD_NS * speed // 100)
        if self._req is None:
            return
        left, right = MOVES[command]
        values = (left > 0, left < 0, right > 0, right < 0)
        try:
            self._req.set_values(
                {pin: self._on if v else self._off for pin, v in zip(self.pins, values)})
        except Exception as error:
            self.error, self._req = str(error), None
            print(f"[MOTORS] {error}")

    def status(self):
        if self._req is None:
            return "error", "GPIO not available (see log)"
        # The L298N sends nothing back, so software cannot see whether it is wired
        return "unverified", "GPIO ready. Use Test and watch the wheels"

    def speed_status(self):
        if not self.speed_pwm.available:
            return "error", "PWM unavailable: speed is fixed"
        return "unverified", "PWM ready on GPIO18"

    def close(self):
        self.drive("stop", 0)
        if self._req is not None:
            self._req.release()
            self._req = None


# ======================================================================
# Obstacle sensor (HC-SR04)
# ======================================================================

SPEED_OF_SOUND_CM_PER_NS = 34300 / 1e9
MISSES_BEFORE_OFFLINE = 3


def distance_cm(rise_ns, fall_ns):
    return (fall_ns - rise_ns) * SPEED_OF_SOUND_CM_PER_NS / 2


class Sonar:
    """Measures about 10 times a second. distance is None while there is no echo."""

    def __init__(self, cfg, on_reading=lambda: None):
        self.cfg = cfg
        self.on_reading = on_reading
        self.distance = None
        self.error = "No echo: not connected?"
        self._misses = 0
        self._req = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def _open(self):
        import gpiod
        from gpiod.line import Bias, Direction, Edge, Value
        self._high, self._low = Value.ACTIVE, Value.INACTIVE
        self._rising = gpiod.EdgeEvent.Type.RISING_EDGE
        return gpiod.request_lines(
            self.cfg.gpio_chip, consumer="survbot-sonar",
            config={
                self.cfg.trig_pin: gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.INACTIVE),
                self.cfg.echo_pin: gpiod.LineSettings(
                    edge_detection=Edge.BOTH, bias=Bias.PULL_DOWN),
            })

    def measure(self):
        """One reading in cm, or None if the sensor did not answer."""
        while self._req.wait_edge_events(timedelta(0)):
            self._req.read_edge_events()                  # drop stale edges
        self._req.set_value(self.cfg.trig_pin, self._high)
        time.sleep(0.00001)
        self._req.set_value(self.cfg.trig_pin, self._low)
        rise, deadline = None, time.monotonic() + 0.06
        while (left := deadline - time.monotonic()) > 0:
            if not self._req.wait_edge_events(timedelta(seconds=left)):
                break
            for event in self._req.read_edge_events():
                if event.event_type == self._rising:
                    rise = event.timestamp_ns
                elif rise is not None:
                    return distance_cm(rise, event.timestamp_ns)
        return None

    def update(self, reading):
        if reading is None:
            self._misses += 1
            if self._misses >= MISSES_BEFORE_OFFLINE:
                self.distance, self.error = None, "No echo: not connected?"
        else:
            self._misses = 0
            self.distance, self.error = reading, ""
        self.on_reading()

    def _run(self):
        while not self._stop.is_set():
            try:
                if self._req is None:
                    self._req = self._open()
                self.update(self.measure())
                self._stop.wait(0.1)
            except Exception as error:
                if str(error) != self.error:
                    print(f"[SONAR] {error}")
                self.distance, self.error = None, str(error)
                if self._req is not None:
                    self._req.release()
                    self._req = None
                self.on_reading()
                self._stop.wait(5)

    def status(self):
        if self.distance is None:
            return "offline", self.error if self.error.startswith("No echo") else "GPIO not available (see log)"
        return "ok", f"{self.distance:.0f} cm"


# ======================================================================
# Driving and safety rules
# ======================================================================

WATCHDOG_TIMEOUT_S = 3.0


class Robot:
    def __init__(self, motors, sonar, settings):
        self.motors, self.sonar, self.settings = motors, sonar, settings
        self.command = "stop"
        self.speed = 100
        self.emergency = False
        self._last = time.monotonic()
        self._lock = threading.RLock()

    def obstacle(self):
        """(state, text). Any state except ok and unguarded blocks forward."""
        distance = self.sonar.distance
        if distance is None:
            if self.settings.get("require_sensor"):
                return "offline", "Sensor offline: forward blocked"
            return "unguarded", "Sensor offline: not protected"
        if distance <= self.settings.get("stop_distance_cm"):
            return "blocked", f"Blocked at {distance:.0f} cm"
        return "ok", "Clear"

    def forward_blocked(self):
        return self.obstacle()[0] in ("blocked", "offline")

    def move(self, command):
        if command not in MOVES:
            raise ValueError(f"unknown command: {command}")
        with self._lock:
            self._last = time.monotonic()
            if self.emergency:
                command = "stop"
            elif command == "forward" and self.forward_blocked():
                command = "stop"
            self._apply(command)
            return self.command

    def set_speed(self, speed):
        with self._lock:
            self.speed = max(0, min(100, int(speed)))
            self._apply(self.command)

    def set_emergency(self, active):
        with self._lock:
            self.emergency = bool(active)
            self._apply("stop")

    def check(self):
        """Called often: stop if an obstacle appeared or the browser went away."""
        with self._lock:
            if self.command == "stop":
                return
            if self.command == "forward" and self.forward_blocked():
                self._apply("stop")
            elif time.monotonic() - self._last > WATCHDOG_TIMEOUT_S:
                print("[ROBOT] No command received, stopping.")
                self._apply("stop")

    def _apply(self, command):
        self.command = command
        self.motors.drive(command, 0 if command == "stop" else self.speed)

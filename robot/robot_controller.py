#!/usr/bin/env python3
"""
Robot controller - runs on the Raspberry Pi 4.

Receives movement commands over HTTP and drives two DC motors through an L298N:

    POST /move   {"command": "forward|backward|left|right|stop", "speed": 0-100}

Motors stop automatically if no command arrives for 3 seconds.
Needs: python3, libgpiod 2.x Python bindings, hardware PWM overlay, root.
"""

import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gpiod
from gpiod.line import Direction, Value

# ----------------------------------------------------------------------------
# CONFIGURATION
# ----------------------------------------------------------------------------
HOST = os.environ.get("ROBOT_HOST", "0.0.0.0")
PORT = int(os.environ.get("ROBOT_PORT", "5000"))
WATCHDOG_TIMEOUT_S = 3.0

# BCM GPIO numbers wired to the L298N direction inputs
GPIO_CHIP = "/dev/gpiochip0"
PIN_IN1 = 17   # left motor  A
PIN_IN2 = 27   # left motor  B
PIN_IN3 = 22   # right motor A
PIN_IN4 = 23   # right motor B

# Hardware PWM for ENA / ENB
# Requires: dtoverlay=pwm-2chan,pin=18,func=2,pin2=19,func2=2
PWM_CHIP = "/sys/class/pwm/pwmchip0"
PWM_CH_LEFT = 0    # GPIO18 -> ENA
PWM_CH_RIGHT = 1   # GPIO19 -> ENB
PWM_PERIOD_NS = 1_000_000  # 1 kHz

# If a motor spins the wrong way, flip its flag instead of rewiring
INVERT_LEFT = False
INVERT_RIGHT = False

# ----------------------------------------------------------------------------
# MOTORS
# ----------------------------------------------------------------------------


def _write(path, value):
    with open(path, "w") as f:
        f.write(str(value))


class Motors:
    """L298N: libgpiod for IN1..IN4, sysfs hardware PWM for ENA/ENB."""

    def __init__(self):
        self._pins = [PIN_IN1, PIN_IN2, PIN_IN3, PIN_IN4]
        self._state = {p: Value.INACTIVE for p in self._pins}
        self._req = gpiod.request_lines(
            GPIO_CHIP,
            consumer="robot",
            config={
                tuple(self._pins): gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.INACTIVE
                )
            },
        )
        for ch in (PWM_CH_LEFT, PWM_CH_RIGHT):
            self._pwm_setup(ch)

    def _pwm_file(self, ch, name):
        return f"{PWM_CHIP}/pwm{ch}/{name}"

    def _pwm_setup(self, ch):
        if not os.path.isdir(f"{PWM_CHIP}/pwm{ch}"):
            _write(f"{PWM_CHIP}/export", ch)
            for _ in range(100):  # wait for the sysfs files to appear
                if os.access(self._pwm_file(ch, "enable"), os.W_OK):
                    break
                time.sleep(0.02)
        _write(self._pwm_file(ch, "duty_cycle"), 0)
        _write(self._pwm_file(ch, "period"), PWM_PERIOD_NS)
        _write(self._pwm_file(ch, "enable"), 1)

    def _set_duty(self, ch, percent):
        duty = int(PWM_PERIOD_NS * max(0, min(100, percent)) / 100)
        _write(self._pwm_file(ch, "duty_cycle"), duty)

    def set_motor(self, side, direction, speed):
        if side == "left":
            a, b, ch = PIN_IN1, PIN_IN2, PWM_CH_LEFT
        else:
            a, b, ch = PIN_IN3, PIN_IN4, PWM_CH_RIGHT

        on, off = Value.ACTIVE, Value.INACTIVE
        if direction == "forward":
            self._state[a], self._state[b] = on, off
        elif direction == "backward":
            self._state[a], self._state[b] = off, on
        else:
            self._state[a], self._state[b] = off, off
            speed = 0
        self._req.set_values(self._state)
        self._set_duty(ch, speed)

    def close(self):
        for ch in (PWM_CH_LEFT, PWM_CH_RIGHT):
            try:
                self._set_duty(ch, 0)
                _write(self._pwm_file(ch, "enable"), 0)
            except OSError:
                pass
        self._req.set_values({p: Value.INACTIVE for p in self._pins})
        self._req.release()


# ----------------------------------------------------------------------------
# MOVEMENT LOGIC + WATCHDOG
# ----------------------------------------------------------------------------

# command -> (left motor, right motor); left/right are pivot turns
MOVES = {
    "forward": ("forward", "forward"),
    "backward": ("backward", "backward"),
    "left": ("backward", "forward"),
    "right": ("forward", "backward"),
    "stop": ("stop", "stop"),
}


def _invert(direction, invert):
    if invert and direction in ("forward", "backward"):
        return "backward" if direction == "forward" else "forward"
    return direction


class Robot:
    def __init__(self, motors):
        self.motors = motors
        self.lock = threading.Lock()
        self.command = "stop"
        self.speed = 60
        self.last_cmd_time = time.monotonic()
        self._running = True
        self._drive()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _drive(self):
        left, right = MOVES[self.command]
        self.motors.set_motor("left", _invert(left, INVERT_LEFT), self.speed)
        self.motors.set_motor("right", _invert(right, INVERT_RIGHT), self.speed)

    def handle(self, command, speed=None):
        if command not in MOVES:
            raise ValueError(f"unknown command: {command}")
        with self.lock:
            changed = command != self.command
            if speed is not None:
                speed = max(0, min(100, int(speed)))
                changed = changed or speed != self.speed
                self.speed = speed
            self.command = command
            self.last_cmd_time = time.monotonic()
            if changed:  # repeated identical commands only refresh the watchdog
                self._drive()
            return {"command": self.command, "speed": self.speed}

    def _watchdog(self):
        while self._running:
            time.sleep(0.1)
            with self.lock:
                idle = time.monotonic() - self.last_cmd_time
                if self.command != "stop" and idle > WATCHDOG_TIMEOUT_S:
                    print("watchdog: no command for 3 s, stopping", flush=True)
                    self.command = "stop"
                    self._drive()

    def shutdown(self):
        self._running = False
        with self.lock:
            self.command = "stop"
            self._drive()
        self.motors.close()


# ----------------------------------------------------------------------------
# HTTP API
# ----------------------------------------------------------------------------


def make_handler(robot):
    class Handler(BaseHTTPRequestHandler):
        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path != "/move":
                return self._json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length) or b"{}")
                self._json(200, robot.handle(data.get("command", "stop"), data.get("speed")))
            except (ValueError, TypeError, AttributeError) as e:
                self._json(400, {"error": str(e)})

        def log_message(self, fmt, *args):
            pass  # keep the journal quiet

    return Handler


def main():
    robot = Robot(Motors())
    server = ThreadingHTTPServer((HOST, PORT), make_handler(robot))

    def stop_server(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop_server)
    signal.signal(signal.SIGINT, stop_server)

    print(f"robot controller listening on {HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    finally:
        robot.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
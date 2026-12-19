# drivebot-app

Two independent Python programs for a Raspberry Pi 4 robot (L298N + 2 DC motors).

| Directory | Program | Port | Role |
|-----------|---------|------|------|
| `robot/`  | `robot_controller.py` | 5000 | GPIO motor control, HTTP API, 3 s watchdog |
| `web/`    | `app.py` + `static/index.html` | 8080 | Control page, forwards to the robot server |

Open `http://<pi-ip>:8080` from any device on the same network.

## Wiring (BCM)
IN1=17, IN2=27, IN3=22, IN4=23. Leave the ENA and ENB jumpers on the L298N (full speed; PWM speed control is a planned next step).

## Run on the Pi
    python3 robot/robot_controller.py     # needs libgpiod 2.x python bindings and access to /dev/gpiochip0
    python3 web/app.py                # defaults to robot at 127.0.0.1:5000


## Yocto
Packaged by the separate `meta-robot` layer (recipes `robot-controller` and `robot-web`).

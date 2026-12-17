# drivebot-app

Two independent Python programs for a Raspberry Pi 4 robot (L298N + 2 DC motors).

| Directory | Program | Port | Role |
|-----------|---------|------|------|
| `robot/`  | `robot_server.py` | 5000 | GPIO/PWM motor control, HTTP API, 3 s watchdog |
| `web/`    | `app.py` + `static/index.html` | 8080 | Control page, forwards to the robot server |

Open `http://<pi-ip>:8080` from any device on the same network.

## Wiring (BCM)
IN1=17, IN2=27, IN3=22, IN4=23, ENA=GPIO18 (PWM0), ENB=GPIO19 (PWM1).

## Run on the Pi
    python3 robot/robot_server.py     # needs libgpiod python bindings, root, PWM overlay
    python3 web/app.py                # defaults to robot at 127.0.0.1:5000

PWM needs `dtoverlay=pwm-2chan,pin=18,func=2,pin2=19,func2=2` in config.txt.

## Yocto
Packaged by the separate `meta-robot` layer (recipes `robot-controller` and `robot-web`).

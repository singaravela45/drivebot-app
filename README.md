# drivebot-app

Control software for a four-wheel Raspberry Pi 4 robot with one L298N motor driver. Drive it from a phone or laptop browser on the same Wi-Fi network.

## What it does

- Forward, backward, pivot left and pivot right (hold a button to move)
- Arrow keys or WASD on a keyboard, space to stop
- Motors stop if no command arrives for 3 seconds
- Motors run at full speed (PWM speed control is a planned next step)

## Layout

```
robot/robot_controller.py   motor controller, port 5000
web/app.py                  web server, port 8080
web/static/index.html       control page
```

The two programs are independent. The browser talks to the web app, and the web app sends commands to the controller. Only the controller touches the GPIO pins.

## Wiring

| L298N | Pi GPIO (BCM) | Header pin |
|-------|---------------|------------|
| IN1 | 17 | 11 |
| IN2 | 27 | 13 |
| IN3 | 22 | 15 |
| IN4 | 23 | 16 |
| GND | GND | 6 |

- Left motors on OUT1/OUT2, right motors on OUT3/OUT4.
- Leave the ENA and ENB jumpers on.
- Power the motors from a separate battery and share its ground with the Pi.

## Run

On the Pi, in two terminals (or as two services):

```
python3 robot/robot_controller.py
python3 web/app.py
```

Then open `http://<pi-ip>:8080`.

Requirements: Python 3 and the libgpiod 2.x Python bindings. The controller needs access to `/dev/gpiochip0` (run as root).

## Options

| Setting | Default | Where |
|---------|---------|-------|
| `ROBOT_HOST`, `ROBOT_PORT` | `0.0.0.0`, `5000` | environment, controller |
| `--robot`, `--robot-port` | `127.0.0.1`, `5000` | `app.py` |
| `--host`, `--port` | `0.0.0.0`, `8080` | `app.py` |
| `INVERT_LEFT`, `INVERT_RIGHT` | `False` | top of `robot_controller.py` |

If a side spins the wrong way, set its `INVERT_` flag to `True`.

## API

`POST /api/move` on the web app (or `POST /move` on the controller):

```
{"command": "forward"}
```

Commands: `forward`, `backward`, `left`, `right`, `stop`.

## Security

There is no login. Anyone on the same network can drive the robot, so use a trusted network.

## Yocto

The image is built by the separate `meta-robot` layer, which installs both programs as systemd services.

## License

MIT

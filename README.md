# survbot-app

Application for the Survbot surveillance robot (Raspberry Pi 4). The Yocto layer
that builds the image is `meta-survbot`.

| File | Contents |
|------|----------|
| `face.py` | camera, face recognition, email alerts, known faces |
| `hardware.py` | camera servo, motors and PWM, obstacle sensor, driving rules |
| `web.py` | settings, login, API, live stream; **start here** |
| `index.html` | login page and dashboard |
| `models/` | Haar cascade file |

Run: `python3 web.py`, then open `http://<PI_IP>:8080` (login `admin` / `admin`).
Missing hardware does not stop the program; the dashboard reports it.

Needs Python 3, OpenCV with the contrib face module, and libgpiod 2.x bindings.

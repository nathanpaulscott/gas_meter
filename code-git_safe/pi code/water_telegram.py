#!/usr/bin/env python3

import json
import os
import subprocess
import threading
import uuid
import urllib.parse
import urllib.request

PLOT_LOCK = threading.Lock()


def token(c):
    with open(c["telegram"]["token_file"], encoding="utf-8") as f:
        value = f.read().strip()
    if not value:
        raise RuntimeError("Telegram token is empty")
    return value


def send(c, text):
    chat_id = c["telegram"]["chat_id"].strip()
    if not chat_id:
        raise RuntimeError("Telegram chat_id is empty")

    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_notification": "false",
    }).encode()

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token(c)}/sendMessage",
        data=data,
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        reply = json.loads(r.read().decode())

    if not reply.get("ok"):
        raise RuntimeError(f"Telegram error: {reply}")


def send_photo(c, path, caption=""):
    chat_id = c["telegram"]["chat_id"].strip()
    if not chat_id:
        raise RuntimeError("Telegram chat_id is empty")
    if not os.path.isfile(path):
        raise RuntimeError(f"Plot file not found: {path}")

    boundary = uuid.uuid4().hex
    filename = os.path.basename(path)
    with open(path, "rb") as f:
        image = f.read()

    parts = []

    def field(name, value):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )

    field("chat_id", chat_id)
    if caption:
        field("caption", caption)

    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
        f"Content-Type: image/png\r\n\r\n".encode() + image + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token(c)}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        reply = json.loads(r.read().decode())

    if not reply.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto error: {reply}")


def get_commands(c, runtime):
    """
    Fetch new text commands from the configured Telegram chat.

    Returns (commands, runtime_changed).  The caller owns persistence of runtime.
    On first invocation, old pending Telegram updates are consumed and discarded.
    """
    offset = int(runtime.get("telegram_offset", 0))
    initialized = bool(runtime.get("telegram_initialized", False))

    query = urllib.parse.urlencode({"offset": offset, "timeout": 0})
    url = f"https://api.telegram.org/bot{token(c)}/getUpdates?{query}"

    with urllib.request.urlopen(url, timeout=15) as r:
        reply = json.loads(r.read().decode())

    if not reply.get("ok"):
        raise RuntimeError(f"Telegram getUpdates error: {reply}")

    updates = reply.get("result", [])
    changed = False

    if updates:
        runtime["telegram_offset"] = max(int(u["update_id"]) for u in updates) + 1
        changed = True

    if not initialized:
        runtime["telegram_initialized"] = True
        changed = True
        return [], changed

    commands = []
    allowed_chat = c["telegram"]["chat_id"].strip()

    for u in updates:
        msg = u.get("message")
        if not isinstance(msg, dict):
            continue
        if str(msg.get("chat", {}).get("id", "")) != allowed_chat:
            continue

        text = str(msg.get("text", "")).strip()
        if text:
            commands.append(text)

    return commands, changed


def normalise_command(text):
    cmd = text.strip().lower()
    if cmd.startswith("/"):
        cmd = cmd.split()[0].split("@", 1)[0]
    return cmd


def plot_command_spec(cmd):
    specs = {
        "/plot48": ("last48", ("gas", "water")),
        "/plot30": ("last30", ("gas", "water")),
        "/water48": ("last48", ("water",)),
        "/water30": ("last30", ("water",)),
        "/gas48": ("last48", ("gas",)),
        "/gas30": ("last30", ("gas",)),
    }
    key = cmd if cmd.startswith("/") else "/" + cmd
    return specs.get(key)


def run_plot_command(c, cmd, log=print):
    spec = plot_command_spec(cmd)
    if spec is None:
        return

    if not PLOT_LOCK.acquire(blocking=False):
        send(c, "A plot is already being generated. Try again shortly.")
        return

    try:
        mode, meters = spec
        label = "48-hour" if mode == "last48" else "30-day"
        python_bin = c["plots"].get("python_bin", "/usr/bin/python3")
        timeout_s = c.getint("plots", "timeout_seconds", fallback=240)

        for meter in meters:
            script = c["plots"][f"{meter}_script"]
            png = c["plots"][f"{meter}_png"]
            send(c, f"Generating {label} {meter} plot...")

            try:
                result = subprocess.run(
                    [python_bin, script, mode],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                send(c, f"{meter.capitalize()} plot timed out after {timeout_s} seconds.")
                continue

            if result.returncode != 0:
                tail = "\n".join(result.stdout.strip().splitlines()[-6:])
                send(c, f"{meter.capitalize()} plot failed.\n\n{tail or 'No output.'}")
                continue

            if not os.path.isfile(png):
                send(c, f"{meter.capitalize()} plot finished but PNG was not found:\n{png}")
                continue

            send_photo(c, png, f"{label} {meter} plot")
            log(f"Sent {label} {meter} plot to Telegram")

    except Exception as e:
        log(f"PLOT ERROR: {e}")
        try:
            send(c, f"Plot command failed: {e}")
        except Exception:
            pass
    finally:
        PLOT_LOCK.release()


def start_plot_command(c, cmd, log=print):
    threading.Thread(
        target=run_plot_command,
        args=(c, cmd, log),
        daemon=True,
    ).start()

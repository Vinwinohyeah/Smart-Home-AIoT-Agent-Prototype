"""Speak authoritative post-command state, never the model's claimed outcome."""
import subprocess
import re
import threading


def is_interrupt(text):
    if not isinstance(text, str):
        return False
    clean = re.sub(r"[\s，,。.!！?？:：、]", "", text)
    clean = re.sub(r"^小[方芳]", "", clean)
    return bool(re.fullmatch(r"(?:好了){2,3}(?:停止|停|别说了|不用说了)?|好了(?:停止|停|别说了|不用说了)|(?:请|先)?(?:不用说了|不要说了|别说了|停止播报|停止说话|停止|停一下|停下|安静一下|先别说了)", clean)
                or re.search(r"(?:好了好了(?:停止|停)?|不用说了|不要说了|别说了|停止播报|停止说话|停一下)$", clean))


class SpeechPlayer:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.current = None
        self.cancelled = set()

    def stop(self, key):
        with self.lock:
            self.cancelled.add(key)
            if self.current == key and self.proc and self.proc.poll() is None:
                self.proc.terminate()

    def play(self, text, key):
        with self.lock:
            if key in self.cancelled:
                return False
            proc = subprocess.Popen(["/usr/bin/say", "-v", "Tingting", "-r", "230"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.proc, self.current = proc, key
        try:
            proc.communicate(text, timeout=180)
            with self.lock:
                stopped = key in self.cancelled
            if proc.returncode and not stopped:
                raise subprocess.CalledProcessError(proc.returncode, "say")
            return not stopped
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        finally:
            with self.lock:
                self.proc, self.current = None, None


def room_report(room, desk=False):
    text = f"{room['name']}当前温度{room['temperature']:.1f}度，相对湿度百分之{room['humidity']:.0f}。"
    text += (f"空调设为{room['target_temperature']:g}度。" if room['ac_on'] else "空调关闭。")
    active = []
    if room['dehumidifier_on']:
        active.append(f"除湿目标百分之{room['target_humidity']:g}")
    else:
        active.append("除湿关闭")
    if room['humidifier_on']:
        active.append(f"加湿目标百分之{room['target_humidity']:g}")
    else:
        active.append("加湿关闭")
    if room['ventilation_on']:
        active.append(f"新风{room['ventilation_level']}档")
    else:
        active.append("新风关闭")
    if room['fan_on']:
        active.append("风扇开启")
    else:
        active.append("风扇关闭")
    text += "，".join(active) + ("。" if active else "")
    def light(prefix, label):
        if not room.get(prefix + "light_on"):
            return label + "关闭。"
        kelvin = room[prefix + "color_temperature"]
        tone = "暖光" if kelvin <= 3200 else "自然光" if kelvin <= 4500 else "冷白光"
        return f"{label}亮度百分之{room[prefix + 'brightness']:g}，{kelvin:g}开尔文{tone}。"
    text += light("", "主灯")
    if desk:
        text += light("desk_", "书桌灯")
    return text


def build_report(job, snapshot):
    receipts, changed = [], {}
    follow_ups, summaries = [], []
    for result in job.get("results", []):
        data = result.get("result")
        if result.get("tool") == "set_climate" and not result.get("is_error") and isinstance(data, dict):
            receipts.append(data)
        if result.get("tool") == "manage_automation" and not result.get("is_error") and isinstance(data, dict):
            if isinstance(data.get("receipt"), dict):
                receipts.append(data["receipt"])
            if data.get("follow_up"):
                follow_ups.append(data["follow_up"])
            if data.get("summary"):
                summaries.append(data["summary"])
    # Preserve acknowledged writes even if a later model call failed.
    for item in job.get("trace", []):
        data = item.get("result")
        if isinstance(data, dict) and data.get("status") == "confirmed_simulated":
            receipts.append(data)
        elif isinstance(data, dict) and isinstance(data.get("receipt"), dict):
            receipts.append(data["receipt"])
    for receipt in receipts:
        if receipt.get("status") == "confirmed_simulated" and str(receipt.get("command_id", "")).startswith(job["id"] + "-"):
            changed.update(receipt.get("rooms", {}))
    if not changed:
        failed = job.get("status") == "error" or any(x.get("tool") == "set_climate" and x.get("is_error") for x in job.get("results", []))
        return {"text": "本轮设备调节未确认成功，请查看页面的失败原因。", "rooms": [], "snapshot": {}} if failed else {"text": "".join(summaries[-1:] + follow_ups[-1:]), "rooms": [], "snapshot": {}}
    states = {key: snapshot["rooms"][key] for key in changed if key in snapshot["rooms"]}
    failed = job.get("status") == "error" or any(x.get("is_error") for x in job.get("results", []))
    text = "本轮未全部完成，以下是已确认房间的当前模拟状态。" if failed else "调节指令已确认，以下是当前模拟状态。"
    text += "".join(room_report(r, key == "study") for key, r in states.items())
    if any(r["ac_on"] or r["dehumidifier_on"] or r["humidifier_on"] for r in states.values()):
        text += "设备设定已生效，环境读数仍在变化，请稍后观察体感。"
    text += "".join(follow_ups[-1:])
    return {"text": text, "rooms": list(states), "snapshot": states, "simulated": True, "minute": snapshot["minutes"]}


def speak(text):
    # Fixed local system voice; no shell, model, network API or browser autoplay.
    subprocess.run(["/usr/bin/say", "-v", "Tingting", "-r", "230"], input=text,
                   text=True, capture_output=True, check=True, timeout=180)

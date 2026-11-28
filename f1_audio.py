"""Apply the verified bottom-mic route on the beryllium Mobian host."""
import json
from pathlib import Path
import re
import subprocess
import sys


SNAPSHOT = Path(__file__).resolve().parent / "state/microphone-route.json"
ROUTE = {
    "AIF1_CAP Mixer SLIM TX7": "off",
    "CDC_IF TX0 MUX": "DEC0",
    "ADC MUX0": "AMIC",
    "AMIC MUX0": "ADC3",
    "DEC0 Volume": "80",
    "ADC3 Volume": "16",
    "AIF1_CAP Mixer SLIM TX0": "on",
}


def mixer(command, name, *value):
    return subprocess.check_output(["amixer", "-c", "F1", command, f"name='{name}'", *value], text=True)


def main():
    if sys.argv[1:] == ["restore"]:
        if SNAPSHOT.exists():
            for name, value in reversed(json.loads(SNAPSHOT.read_text()).items()):
                mixer("cset", name, value)
            SNAPSHOT.unlink()
        return
    compat = Path("/proc/device-tree/compatible")
    if not compat.exists() or b"xiaomi,beryllium" not in compat.read_bytes():
        return
    subprocess.run(["pactl", "set-card-profile", "alsa_card.platform-sound",
                    "Voice Call (Headphones, Mic, Speaker)"], check=True)
    if not SNAPSHOT.exists():
        previous = {}
        for name in ROUTE:
            previous[name] = re.search(r": values=([^\n]+)", mixer("cget", name)).group(1)
        temp = SNAPSHOT.with_suffix(".tmp")
        temp.write_text(json.dumps(previous))
        temp.replace(SNAPSHOT)
    for name, value in ROUTE.items():
        mixer("cset", name, value)
    # PipeWire can retain the old ALSA stream after a mixer change.
    source = "alsa_input.platform-sound.Voice_Call__Mic__source"
    for suspend in ("1", "0"):
        subprocess.run(["pactl", "suspend-source", source, suspend], check=True)


if __name__ == "__main__":
    main()

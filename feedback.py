"""Two short local earcons. Phosh manages display wake via notifications."""
from array import array
import math
import os
from pathlib import Path
import subprocess
import wave


SPEAKER = os.environ.get("POCO_SPEAKER", "alsa_output.platform-sound.Voice_Call__Speaker__sink")


class Feedback:
    def __init__(self):
        self.root = Path(os.environ["XDG_RUNTIME_DIR"]) / "poco-earcons"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.player = None
        for name, start, end in (("listen", 520, 830), ("done", 720, 430)):
            rate, duration = 48000, 0.30
            samples = array("h", [0]) * (rate // 5)
            for i in range(round(rate * duration)):
                t = i / rate
                phase = 2 * math.pi * (start * t + (end-start) * t*t/(2*duration))
                samples.append(round(10500 * math.sin(phase) * math.sin(math.pi*t/duration)**2))
            with wave.open(str(self.root / (name + ".wav")), "wb") as f:
                f.setparams((1, 2, rate, 0, "NONE", ""))
                f.writeframes(samples.tobytes())

    def play(self, name):
        if self.player:
            self.player.poll()
        self.player = subprocess.Popen(["paplay", "--device", SPEAKER, "--latency-msec=120", str(self.root / (name + ".wav"))])

"""BirdNET soak test for the Raspberry Pi Zero 2 W.

Records audio continuously in fixed-length chunks, the way a real
deployment does, analyzes each chunk with birdnetlib, and logs whether
the Pi keeps up.

Run for 24-72 hours in the real enclosure, then check the CSV:

* rtf (analysis time / audio time) should stay well under 1.0
  (aim for under 0.5).
* backlog (chunks waiting) should stay at 0-1 and never trend upward.
* throttled should stay 0x0 (no undervoltage or heat throttling).
* mem_avail_mb should stay stable (a steady drop means a memory leak).

Usage::

    python3 birdnet_soak_test.py --device plughw:1,0 --lat 33.0 --lon -117.0

Find your microphone's device name with ``arecord -l``.

Testing the whole system (for example MQTT clip uploads):
    Pass ``--clips-dir`` pointing at the folder your uploader watches.
    Chunks with detections are saved there, so your real uploader script
    has real work. Run the uploader at the same time as this test; if it
    competes too hard for CPU, memory or the SD card, it shows up here as
    higher rtf, backlog and load.

This script was written with Claude Opus 5.5.
"""

import argparse
import csv
import glob
import os
import shutil
import subprocess
import time
import wave
from datetime import datetime

import numpy as np
from birdnetlib import RecordingBuffer
from birdnetlib.analyzer import Analyzer

CSV_HEADER = [
    "time", "file", "audio_s", "analysis_s", "rtf", "backlog",
    "detections", "clip_saved", "load_1min", "temp_c", "cpu_mhz",
    "throttled", "mem_avail_mb", "swap_used_mb",
]
RTF_WARN = 0.7
BACKLOG_WARN = 1
BIRDNET_RATE = 48000  # birdnetlib does not resample buffers


def read_file(path):
    """Read a small text file, returning an empty string on failure.

    Args:
        path (str): Path of the file to read.

    Returns:
        str: The file contents, or "" if the file could not be read.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def cpu_temp_c():
    """Read the CPU temperature.

    Returns:
        float or None: Temperature in degrees Celsius, or None if
        unavailable.
    """
    raw = read_file("/sys/class/thermal/thermal_zone0/temp").strip()
    return round(int(raw) / 1000, 1) if raw else None


def cpu_freq_mhz():
    """Read the current clock speed of CPU core 0.

    Returns:
        int or None: Clock speed in MHz, or None if unavailable.
    """
    path = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"
    raw = read_file(path).strip()
    return int(raw) // 1000 if raw else None


def throttled_flags():
    """Read the Raspberry Pi throttling flags from vcgencmd.

    A value of 0x0 means no problems. Bits 0x1 (undervoltage now),
    0x2 (frequency capped), 0x4 (throttled) and 0x8 (soft temperature
    limit) describe the current state; bits from 0x10000 upward mean
    the same events have happened since boot.

    Returns:
        str: The flags as a hex string, or "n/a" if vcgencmd is missing.
    """
    try:
        result = subprocess.run(
            ["vcgencmd", "get_throttled"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "n/a"
    return result.stdout.strip().split("=")[-1] or "n/a"


def mem_stats_mb():
    """Read available memory and swap usage.

    Returns:
        tuple(int, int): Available memory in MB and used swap in MB.
    """
    info = {}
    for line in read_file("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        info[key] = int(fields[0]) if fields else 0
    avail = info.get("MemAvailable", 0) // 1024
    swap_used = (info.get("SwapTotal", 0) - info.get("SwapFree", 0)) // 1024
    return avail, swap_used


def load_avg_1min():
    """Read the 1-minute system load average.

    The Zero 2 W has 4 cores, so a value near 4 means fully busy.

    Returns:
        float or None: The load average, or None if unavailable.
    """
    fields = read_file("/proc/loadavg").split()
    return float(fields[0]) if fields else None


def read_wav(path):
    """Load a WAV file as mono float32 samples, without librosa.

    Reading with the standard wave module avoids librosa's file loader,
    which needs Python's lzma module (missing from some Python builds).

    Args:
        path (str): Path of a 16-bit or 32-bit PCM WAV file.

    Returns:
        tuple(numpy.ndarray, int): Samples scaled to -1.0..1.0 (first
        channel only) and the sample rate in Hz.

    Raises:
        ValueError: If the sample width is not 16 or 32 bits.
    """
    with wave.open(path, "rb") as wav:
        rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        raw = wav.readframes(wav.getnframes())
    if width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
        samples /= 32768.0
    elif width == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32)
        samples /= 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {width} bytes")
    if channels > 1:
        samples = samples[::channels]
    return samples, rate


def parse_args():
    """Parse command-line arguments.

    Returns:
        argparse.Namespace: The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--device", default="plughw:1,0",
                        help="ALSA capture device (see: arecord -l)")
    parser.add_argument("--chunk", type=int, default=15,
                        help="seconds per audio chunk")
    parser.add_argument("--rate", type=int, default=48000,
                        help="sample rate in Hz (BirdNET uses 48 kHz)")
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--lon", type=float, required=True)
    parser.add_argument("--min-conf", type=float, default=0.25)
    parser.add_argument("--workdir", default="/tmp/birdnet_soak")
    parser.add_argument("--log", default="birdnet_soak_log.csv")
    parser.add_argument("--clips-dir", default=None,
                        help="save chunks with detections here "
                             "(the folder your uploader watches)")
    return parser.parse_args()


def prepare_dirs(args):
    """Create working folders and remove leftover chunks.

    Args:
        args (argparse.Namespace): The parsed arguments.
    """
    os.makedirs(args.workdir, exist_ok=True)
    for old in glob.glob(os.path.join(args.workdir, "*.wav")):
        os.remove(old)
    if args.clips_dir:
        os.makedirs(args.clips_dir, exist_ok=True)


def recorder_command(args):
    """Build the arecord command that writes fixed-length chunks.

    arecord names the files chunk-01.wav, chunk-02.wav and so on.

    Args:
        args (argparse.Namespace): The parsed arguments.

    Returns:
        list(str): The command and its arguments.
    """
    return [
        "arecord", "-q", "-D", args.device, "-f", "S16_LE", "-c", "1",
        "-r", str(args.rate), "-t", "wav",
        "--max-file-time", str(args.chunk),
        os.path.join(args.workdir, "chunk.wav"),
    ]


def next_finished_chunk(workdir):
    """Find the oldest chunk that arecord has finished writing.

    Args:
        workdir (str): Folder arecord writes chunks into.

    Returns:
        tuple(str or None, int): Path of the oldest finished chunk (None
        if there is none yet) and the number of finished chunks still
        waiting after it.
    """
    files = sorted(glob.glob(os.path.join(workdir, "chunk*.wav")),
                   key=os.path.getmtime)
    finished = files[:-1]  # the newest file is still being written
    if not finished:
        return None, 0
    return finished[0], len(finished) - 1


def save_clip(path, clips_dir):
    """Copy a chunk into the clips folder for the uploader.

    The copy is written under a temporary name and then renamed, so the
    uploader never sees a half-written file.

    Args:
        path (str): Path of the chunk to copy.
        clips_dir (str): Folder the uploader watches.
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(clips_dir, f"detection_{stamp}.wav")
    temp = dest + ".part"
    shutil.copyfile(path, temp)
    os.replace(temp, dest)


class RunStats:
    """Running totals and worst-case values for the test."""

    def __init__(self):
        """Start with no chunks analyzed."""
        self.chunks = 0
        self.worst_rtf = 0.0
        self.worst_backlog = 0

    def update(self, rtf, backlog):
        """Record the results of one chunk.

        Args:
            rtf (float): Real-time factor of the chunk.
            backlog (int): Chunks waiting after this one.
        """
        self.chunks += 1
        self.worst_rtf = max(self.worst_rtf, rtf)
        self.worst_backlog = max(self.worst_backlog, backlog)

    def summary(self):
        """Describe the run so far.

        Returns:
            str: One-line summary of chunks and worst-case values.
        """
        return (f"Chunks analyzed: {self.chunks}, "
                f"worst rtf: {self.worst_rtf:.2f}, "
                f"worst backlog: {self.worst_backlog}")


def process_chunk(analyzer, args, path, backlog):
    """Analyze one chunk, optionally save it, then delete it.

    Args:
        analyzer (birdnetlib.analyzer.Analyzer): The loaded model.
        args (argparse.Namespace): The parsed arguments.
        path (str): Path of the finished chunk.
        backlog (int): Finished chunks waiting after this one.

    Returns:
        dict: One row of results, keyed by the names in CSV_HEADER.

    Raises:
        ValueError: If the chunk is not at BirdNET's sample rate.
    """
    samples, rate = read_wav(path)
    if rate != BIRDNET_RATE:
        raise ValueError(f"{path} is {rate} Hz; BirdNET needs "
                         f"{BIRDNET_RATE} Hz (use --rate {BIRDNET_RATE})")
    audio_s = len(samples) / rate
    start = time.monotonic()
    recording = RecordingBuffer(analyzer, samples, rate, lat=args.lat,
                                lon=args.lon, date=datetime.now(),
                                min_conf=args.min_conf)
    recording.analyze()
    analysis_s = time.monotonic() - start

    clip_saved = bool(args.clips_dir and recording.detections)
    if clip_saved:
        save_clip(path, args.clips_dir)
    os.remove(path)

    avail, swap = mem_stats_mb()
    return {
        "time": datetime.now().isoformat(timespec="seconds"),
        "file": os.path.basename(path),
        "audio_s": round(audio_s, 1),
        "analysis_s": round(analysis_s, 2),
        "rtf": round(analysis_s / audio_s, 2) if audio_s else 0.0,
        "backlog": backlog,
        "detections": len(recording.detections),
        "clip_saved": clip_saved,
        "load_1min": load_avg_1min(),
        "temp_c": cpu_temp_c(),
        "cpu_mhz": cpu_freq_mhz(),
        "throttled": throttled_flags(),
        "mem_avail_mb": avail,
        "swap_used_mb": swap,
    }


def print_status(row, stats):
    """Print a one-line status for a processed chunk.

    Args:
        row (dict): Results of the chunk, keyed by CSV_HEADER names.
        stats (RunStats): Running totals for the test.
    """
    ok = row["rtf"] < RTF_WARN and row["backlog"] <= BACKLOG_WARN
    clip = "saved" if row["clip_saved"] else "-"
    print(f"[{stats.chunks}] rtf={row['rtf']:.2f} "
          f"backlog={row['backlog']} load={row['load_1min']} "
          f"clip={clip} temp={row['temp_c']}C "
          f"mem={row['mem_avail_mb']}MB swap={row['swap_used_mb']}MB "
          f"worst_rtf={stats.worst_rtf:.2f} "
          f"worst_backlog={stats.worst_backlog} -> "
          f"{'OK' if ok else 'FALLING BEHIND'}")


def run_loop(analyzer, args, recorder, writer):
    """Analyze chunks as arecord finishes them, until interrupted.

    Args:
        analyzer (birdnetlib.analyzer.Analyzer): The loaded model.
        args (argparse.Namespace): The parsed arguments.
        recorder (subprocess.Popen): The running arecord process.
        writer (csv.DictWriter): Writer for the results log.

    Returns:
        RunStats: Totals for the run.

    Raises:
        RuntimeError: If arecord stops unexpectedly.
    """
    stats = RunStats()
    try:
        while True:
            if recorder.poll() is not None:
                raise RuntimeError(
                    "arecord stopped - check the microphone/device name")
            path, backlog = next_finished_chunk(args.workdir)
            if path is None:
                time.sleep(1)
                continue
            row = process_chunk(analyzer, args, path, backlog)
            writer.writerow(row)
            stats.update(row["rtf"], backlog)
            print_status(row, stats)
    except KeyboardInterrupt:
        print("\nStopping.")
    return stats


def main():
    """Run the soak test until interrupted with Ctrl+C."""
    args = parse_args()
    prepare_dirs(args)

    print("Loading BirdNET model once "
          "(reusing it is important on a Zero 2 W)...")
    analyzer = Analyzer()

    new_log = not os.path.exists(args.log)
    # buffering=1 writes each row to disk right away, so a power cut
    # loses at most the current row.
    with open(args.log, "a", newline="", encoding="utf-8",
              buffering=1) as log_file, \
            subprocess.Popen(recorder_command(args)) as recorder:
        writer = csv.DictWriter(log_file, fieldnames=CSV_HEADER)
        if new_log:
            writer.writeheader()
        try:
            stats = run_loop(analyzer, args, recorder, writer)
        finally:
            recorder.terminate()
    print(f"{stats.summary()}. Log: {args.log}")


if __name__ == "__main__":
    main()

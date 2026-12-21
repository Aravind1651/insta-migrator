"""
Find and remove a burned-in channel name / logo.

Detection idea: a channel name stays in the same place while the video around it
changes. So we sample frames and look for sharp edges (text, logo outlines) that
are present at the same spot in almost every frame.

Boxes are passed around normalized to 0..1: {"x", "y", "w", "h"}.
"""

import subprocess
from collections import deque
from pathlib import Path

import imageio_ffmpeg
import numpy as np
from instagrapi.utils.video import read_video_metadata

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
SMALL_W = 360  # analysis width (fast, still enough detail for text)
CELL = 12  # analysis grid cell size in pixels at SMALL_W


def _even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def video_size(path: Path) -> tuple[int, int, float]:
    m = read_video_metadata(Path(path))
    return m.width, m.height, m.duration


def _sample_frames(path: Path, w: int, h: int, duration: float, n: int = 24) -> np.ndarray:
    sw, sh = SMALL_W, _even(SMALL_W * h / w)
    fps = max(n / max(duration, 0.5), 0.1)
    out = subprocess.run(
        [FFMPEG, "-loglevel", "error", "-i", str(path),
         "-vf", f"fps={fps:.4f},scale={sw}:{sh},format=gray",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True, timeout=180,
    ).stdout
    count = len(out) // (sw * sh)
    return np.frombuffer(out[: count * sw * sh], np.uint8).reshape(count, sh, sw).astype(np.float32)


def detect_overlay(path: Path) -> dict:
    """Return {"found": bool, "box": {...} | None, "message": str}."""
    w, h, dur = video_size(path)
    frames = _sample_frames(path, w, h, dur)
    if len(frames) < 4:
        return {"found": False, "box": None, "message": "Video too short to analyse - draw the box yourself."}

    if float(frames.std(axis=0).mean()) < 4:
        return {"found": False, "box": None,
                "message": "The video barely changes, so a fixed name can't be told apart - draw the box yourself."}

    # Edges present in (almost) every frame at the same pixel.
    g = np.zeros_like(frames)
    g[:, :, 1:] += np.abs(np.diff(frames, axis=2))
    g[:, 1:, :] += np.abs(np.diff(frames, axis=1))
    persist = (g > 40).mean(axis=0)
    mask = persist > 0.8

    sh, sw = mask.shape
    gh, gw = sh // CELL, sw // CELL
    cells = mask[: gh * CELL, : gw * CELL].reshape(gh, CELL, gw, CELL).mean(axis=(1, 3))
    cand = cells > 0.06

    # Join letters/words that are a cell apart, then find connected groups.
    grown = cand.copy()
    grown[1:, :] |= cand[:-1, :]
    grown[:-1, :] |= cand[1:, :]
    grown[:, 1:] |= cand[:, :-1]
    grown[:, :-1] |= cand[:, 1:]

    seen = np.zeros_like(grown)
    best, best_score = None, 0.0
    for r0 in range(gh):
        for c0 in range(gw):
            if not grown[r0, c0] or seen[r0, c0]:
                continue
            q, comp = deque([(r0, c0)]), []
            seen[r0, c0] = True
            while q:
                r, c = q.popleft()
                comp.append((r, c))
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        rr, cc = r + dr, c + dc
                        if 0 <= rr < gh and 0 <= cc < gw and grown[rr, cc] and not seen[rr, cc]:
                            seen[rr, cc] = True
                            q.append((rr, cc))
            core = [(r, c) for r, c in comp if cand[r, c]]
            if len(core) < 2:
                continue
            rs, cs = [r for r, _ in core], [c for _, c in core]
            r1, r2, c1, c2 = min(rs), max(rs) + 1, min(cs), max(cs) + 1
            area = (r2 - r1) * (c2 - c1) / (gh * gw)
            if area > 0.35:  # huge static area = still background, not a name
                continue
            if (c2 - c1) >= gw * 0.95 and (r2 - r1) <= 1:  # a border line, e.g. letterbox edge
                continue
            score = float(sum(cells[r, c] for r, c in core))
            if score > best_score:
                best, best_score = (r1, r2, c1, c2), score

    if not best:
        return {"found": False, "box": None,
                "message": "No fixed channel name or logo found. If there is one, draw the box yourself."}

    r1, r2, c1, c2 = best
    pad = 1  # one cell of margin around the text
    r1, c1 = max(0, r1 - pad), max(0, c1 - pad)
    r2, c2 = min(gh, r2 + pad), min(gw, c2 + pad)
    box = {"x": c1 / gw, "y": r1 / gh, "w": (c2 - c1) / gw, "h": (r2 - r1) / gh}
    return {"found": True, "box": box,
            "message": "Found something that stays in one place (likely the channel name). Check the box below."}


def crop_from_box(box: dict | None) -> dict:
    """Default crop (area to KEEP) that cuts away the edge strip holding the box."""
    full = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    if not box:
        return full
    x, y, w, h = box["x"], box["y"], box["w"], box["h"]
    # How much of the picture each choice would cut away; pick the smallest.
    cost = {"top": y + h, "bottom": 1 - y, "left": x + w, "right": 1 - x}
    side = min(cost, key=cost.get)
    if cost[side] > 0.3:
        return full  # name sits near the middle: cropping would cut too much
    if side == "top":
        return {"x": 0.0, "y": y + h, "w": 1.0, "h": 1 - (y + h)}
    if side == "bottom":
        return {"x": 0.0, "y": 0.0, "w": 1.0, "h": y}
    if side == "left":
        return {"x": x + w, "y": 0.0, "w": 1 - (x + w), "h": 1.0}
    return {"x": 0.0, "y": 0.0, "w": x, "h": 1.0}


def make_preview(path: Path, out: Path) -> Path:
    _, _, dur = video_size(path)
    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-ss", f"{dur / 2:.2f}", "-i", str(path),
         "-frames:v", "1", "-vf", "scale=540:-2", "-q:v", "3", str(out)],
        check=True, timeout=60,
    )
    return out


def _px(box: dict, w: int, h: int) -> tuple[int, int, int, int]:
    x = min(max(0, int(box["x"] * w) // 2 * 2), w - 4)
    y = min(max(0, int(box["y"] * h) // 2 * 2), h - 4)
    bw = min(_even(box["w"] * w), (w - x) // 2 * 2)
    bh = min(_even(box["h"] * h), (h - y) // 2 * 2)
    return x, y, max(bw, 4), max(bh, 4)


def process_video(src: Path, dst: Path, blur: dict | None = None, crop: dict | None = None) -> Path:
    """Blur a box and/or crop to a box (area to keep). Re-encodes video, copies audio."""
    w, h, _ = video_size(src)
    chain, label = [], "0:v"
    if blur:
        x, y, bw, bh = _px(blur, w, h)
        luma = max(1, min(20, min(bw, bh) // 2 - 1))
        chroma = max(1, min(10, min(bw, bh) // 4 - 1))
        chain.append(f"[{label}]split[m][b];[b]crop={bw}:{bh}:{x}:{y},"
                     f"boxblur={luma}:3:{chroma}:3[bl];[m][bl]overlay={x}:{y}[vb]")
        label = "vb"
    if crop:
        x, y, cw, ch = _px(crop, w, h)
        chain.append(f"[{label}]crop={cw}:{ch}:{x}:{y}[vc]")
        label = "vc"
    if not chain:
        return src

    subprocess.run(
        [FFMPEG, "-y", "-loglevel", "error", "-i", str(src), "-filter_complex", ";".join(chain),
         "-map", f"[{label}]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(dst)],
        check=True, timeout=1800,
    )
    return dst

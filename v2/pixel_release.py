"""Same-frame ball-to-hand distance evidence adapted from the frozen MaskRelease."""

from collections import deque
from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class _Ball:
    center: np.ndarray
    x: int
    y: int
    area: int
    support: np.ndarray


def _ball_core(gray, center, radius, minimum_area=12.0):
    if not np.isfinite(center).all() or not (0 <= center[0] < gray.shape[1] and 0 <= center[1] < gray.shape[0]):
        return None
    x, y = max(0, int(center[0]) - 28), max(0, int(center[1]) - 28)
    patch = gray[y:y+56, x:x+56]
    height, width = patch.shape
    if min(height, width) < 16:
        return None
    flat = patch.ravel()
    background = int(np.partition(flat, flat.size // 2)[flat.size // 2])
    _, binary = cv2.threshold(patch, background + 8, 255, cv2.THRESH_BINARY)
    count, labels, stats, centers = cv2.connectedComponentsWithStats(binary, connectivity=8)
    winner, best = None, math.inf
    for index in range(1, count):
        xx, yy, w, h, area = stats[index]
        point = centers[index] + (x, y)
        distance = float(np.linalg.norm(point - center))
        if (area < minimum_area or area > math.pi * (radius * 1.9)**2 or max(w, h) > max(14, radius*4)
                or distance > radius * 1.7 + 4 or xx == 0 or yy == 0 or xx+w == width or yy+h == height):
            continue
        support = labels == index
        signal = float(patch[support].mean()) - background
        score = distance/(radius*3) + 0.5*abs(math.log(area/(math.pi*radius**2))) - signal/10
        if score < best:
            best = score
            winner = _Ball(point, x, y, int(area), support)
    return winner


def _center(box):
    return (np.asarray(box[:2]) + box[2:]) * 0.5


def _radius(boxes, pixel):
    if not boxes:
        return 8.0
    box = min(boxes, key=lambda b: np.linalg.norm(_center(b) - pixel))
    return float(np.clip(min(box[2]-box[0], box[3]-box[1])/2, 3, 20))


def _hand_gap(gray, mask, ball, boxes, radius):
    if mask is None or not boxes:
        return None
    box = min(boxes, key=lambda b: np.linalg.norm(_center(b) - ball.center))
    if np.linalg.norm(_center(box) - ball.center) > radius*8:
        return None
    x, y = max(0, int(box[0])-8), max(0, int(box[1])-8)
    end_x = min(gray.shape[1], math.ceil(box[2])+8)
    end_y = min(gray.shape[0], math.ceil(box[3])+8)
    if not (0 < end_x-x <= 256 and 0 < end_y-y <= 256):
        return None
    threshold, binary = cv2.threshold(gray[y:end_y, x:end_x], 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
    moving = mask[np.arange(y, end_y)[:, None]//2, np.arange(x, end_x)//2] != 0
    overlap = np.bincount(labels[moving], minlength=count)
    supported = np.flatnonzero((stats[:, cv2.CC_STAT_AREA] >= 30) & (overlap >= 3))
    supported = supported[supported != 0]
    if not supported.size:
        return None
    component = int(supported[np.argmax(stats[supported, cv2.CC_STAT_AREA])])
    x0, y0 = min(x, ball.x), min(y, ball.y)
    height, width = ball.support.shape
    hand = np.full((max(end_y, ball.y+height)-y0, max(end_x, ball.x+width)-x0), 255, np.uint8)
    hand[y-y0:end_y-y0, x-x0:end_x-x0][labels == component] = 0
    distance = cv2.distanceTransform(hand, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    gap = float(distance[ball.y-y0:ball.y-y0+height, ball.x-x0:ball.x-x0+width][ball.support].min())
    return {"ball_center_px": ball.center.tolist(), "ball_core_area_px": ball.area,
            "nominal_radius_px": radius, "ball_hand_gap_px": gap, "hand_threshold": threshold,
            "hand_motion_overlap_px": int(overlap[component]), "hand_roi": [x, y, end_x-x, end_y-y]}


def _change_point(samples):
    """Frozen MaskRelease plateau-to-rise fit and sampling/acceptance gates."""
    if len(samples) < 5:
        return None
    stamps = np.array([sample["timestamp_ns"] for sample in samples], dtype=np.int64)
    times = (stamps - stamps[0]) * 1e-9
    gaps = np.array([sample["normalized_gap"] for sample in samples])
    grid = np.linspace(times[1], times[-3], 65)
    hinges = np.maximum(0., times - grid[:, None])
    centered = hinges - hinges.mean(axis=1)[:, None]
    denom = np.einsum("ij,ij->i", centered, centered)
    rates = np.divide(centered @ gaps, denom, out=np.zeros_like(denom), where=denom*len(times) >= 1e-12)
    base = gaps.mean() - rates * hinges.mean(axis=1)
    errors = np.mean((base[:, None] + rates[:, None]*hinges - gaps)**2, axis=1)
    errors[(rates <= 0) | (base < 0)] = np.inf
    index = int(errors.argmin())
    rms = float(np.sqrt(errors[index]))
    straight = np.polyval(np.polyfit(times, gaps, 1), times)
    reduction = float(1. - errors[index]/max(1e-12, float(np.mean((gaps-straight)**2))))
    if rms > .4 or reduction < .25 or rates[index]*(times[-1]-grid[index]) < 1.:
        return None
    stamp = int(stamps[0]) + round(float(grid[index])*1e9)
    right = int(np.searchsorted(stamps, stamp, side="left"))
    if not 0 < right < len(stamps) or stamps[right]-stamps[right-1] > 50_000_000:
        return None
    return {"begin_ns": int(stamps[right-1]), "end_ns": int(stamps[right]),
            "changepoint_estimate_ns": stamp, "distance_fit_rms_radii": rms,
            "straight_line_error_reduction": reduction}


@dataclass(frozen=True)
class _Frame:
    pair_id: int
    timestamp_ns: int
    eyes: tuple
    masks: tuple
    detections: tuple
    pixels: tuple | None


class PixelRelease:
    """Keep the frozen eight source pairs and refine a semantic release bracket."""

    def __init__(self):
        self.frames = deque(maxlen=8)
        self.clear()

    def clear(self):
        self.frames.clear()
        self.interval = None
        self.evidence = None

    def restart(self, first_timestamp_ns):
        frames = [frame for frame in self.frames if frame.timestamp_ns >= first_timestamp_ns]
        self.clear()
        self.frames.extend(frames)

    def observe(self, pair_id, timestamp_ns, eyes, masks, detections, pixels):
        self.frames.append(_Frame(pair_id, timestamp_ns, eyes, masks, detections, pixels))

    def estimate(self, coarse):
        if self.interval == coarse:
            return self.evidence
        self.interval = coarse
        self.evidence = self._estimate(coarse)
        return self.evidence

    def _estimate(self, coarse):
        start, end = coarse
        by_time = {frame.timestamp_ns: frame for frame in self.frames}
        first, last = by_time.get(start), by_time.get(end)
        evidence = {"accepted": False, "reason": "release_seeds_unavailable"}
        if first is None or last is None or first.pixels is None or last.pixels is None or start >= end:
            return evidence

        radii, seeds = [], []
        for eye in range(2):
            radius = _radius([d["xyxy"] for d in first.detections[eye] if d["label"] == "ball"], first.pixels[eye])
            a = _ball_core(first.eyes[eye], first.pixels[eye], radius)
            b = _ball_core(last.eyes[eye], last.pixels[eye], radius)
            if a is None or b is None:
                evidence.update(reason="seed_ball_core_missing", eye=("left", "right")[eye],
                                seed_pair_ids=[first.pair_id, last.pair_id],
                                missing_core_pair_ids=[frame.pair_id for frame, core in ((first, a), (last, b)) if core is None])
                return evidence
            radii.append(radius)
            seeds.append((a, b))

        samples = []
        for frame in self.frames:
            if not start - 120_000_000 <= frame.timestamp_ns <= end:
                continue
            t = (frame.timestamp_ns - start)/(end - start)
            distances = []
            for eye, ((a, b), radius) in enumerate(zip(seeds, radii)):
                hint = a.center+(b.center-a.center)*t
                ball = _ball_core(frame.eyes[eye], hint, radius, max(12., .3*min(a.area, b.area)))
                if ball is None:
                    break
                hands = [d["xyxy"] for d in frame.detections[eye] if d["label"] == "hand"]
                gap = _hand_gap(frame.eyes[eye], frame.masks[eye], ball, hands, radius)
                if gap is None:
                    break
                distances.append(gap)
            if len(distances) == 2:
                samples.append({"pair_id": frame.pair_id, "timestamp_ns": frame.timestamp_ns, "eyes": distances,
                                "normalized_gap": min(d["ball_hand_gap_px"]/d["nominal_radius_px"] for d in distances)})
        evidence["samples"] = samples
        if len(samples) < 5:
            evidence["reason"] = "insufficient_binocular_distance_samples"
            return evidence
        fit = _change_point(samples)
        if fit is None:
            evidence["reason"] = "distance_change_not_supported"
            return evidence
        return {"accepted": True, "method": "mask_gray_distance_changepoint_v1", **fit, "samples": samples,
                "seed_pair_ids": [first.pair_id, last.pair_id], "confirmed_at_pair_id": self.frames[-1].pair_id}

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

try:
    import onnxruntime as ort
except ImportError:  # pragma: no cover - fallback bila dijalankan di env tanpa onnxruntime
    ort = None  # type: ignore[assignment]

# COCO class IDs yang relevan untuk Jaga Rumah
COCO_PERSON_ID = 0
COCO_VEHICLE_CLASSES: dict[int, str] = {
    1: "bicycle",
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
}
TRACKED_CLASS_IDS = {COCO_PERSON_ID, *COCO_VEHICLE_CLASSES.keys()}

VEHICLE_MODEL_PATH = os.environ.get("VEHICLE_MODEL_PATH", "/app/models/yolo11s-seg.onnx")
ONNX_INTRA_THREADS = int(os.environ.get("ONNX_INTRA_THREADS", "1"))
VEHICLE_CONF_THRESHOLD = float(os.environ.get("VEHICLE_CONF_THRESHOLD", "0.25"))
VEHICLE_RECHECK_CONF_THRESHOLD = float(os.environ.get("VEHICLE_RECHECK_CONF_THRESHOLD", "0.18"))
PERSON_CONF_THRESHOLD = float(os.environ.get("PERSON_CONF_THRESHOLD", "0.50"))
VEHICLE_NMS_IOU = float(os.environ.get("VEHICLE_NMS_IOU", "0.45"))
PTZ_GRACE_SECONDS = float(os.environ.get("PTZ_GRACE_SECONDS", "12.0"))
# Ambang kemiripan visual (ZNCC + Edge) di dalam kotak baseline untuk mencegah false alarm saat YOLO flicker
VEHICLE_PATCH_STILL_PRESENT = float(os.environ.get("VEHICLE_PATCH_STILL_PRESENT", "0.70"))
VEHICLE_PATCH_NO_MOVE = float(os.environ.get("VEHICLE_PATCH_NO_MOVE", "0.78"))
PATCH_SIZE = 32


@dataclass(frozen=True)
class Detection:
    class_id: int
    class_name: str
    confidence: float
    # Koordinat ternormalisasi [0.0 .. 1.0] terhadap ukuran frame asli
    x1: float
    y1: float
    x2: float
    y2: float
    mask: np.ndarray | None = field(default=None, repr=False, compare=False)

    @property
    def cx(self) -> float:
        return (self.x1 + self.x2) * 0.5

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) * 0.5

    @property
    def area(self) -> float:
        return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)


@dataclass
class BaselineEntry:
    box: Detection
    patch: np.ndarray | None = None


@dataclass
class VehicleEvaluation:
    should_alert: bool
    sub_type: str  # "moved" | "missing" | "entered" | "detected"
    vehicle_class: str
    confidence: float
    count_before: int
    count_after: int
    person_nearby: bool
    highlighted_indices: list[int]
    vehicles_in_zone: list[Detection]
    persons: list[Detection]
    baseline_snapshot: list[Detection]
    min_visual_similarity: float | None = None


def compute_iou(a: Detection, b: Detection) -> float:
    ix1 = max(a.x1, b.x1)
    iy1 = max(a.y1, b.y1)
    ix2 = min(a.x2, b.x2)
    iy2 = min(a.y2, b.y2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = a.area + b.area - inter
    return inter / union if union > 0.0 else 0.0


def box_in_zone(det: Detection, zone: dict[str, float] | None) -> bool:
    if not zone:
        return True
    zx1 = float(zone.get("x1", 0.0))
    zy1 = float(zone.get("y1", 0.0))
    zx2 = float(zone.get("x2", 1.0))
    zy2 = float(zone.get("y2", 1.0))

    # Cek apakah titik tumpu bawah-tengah (roda) berada di dalam zona
    if zx1 <= det.cx <= zx2 and zy1 <= det.y2 <= zy2:
        return True

    # Atau cek apakah minimal 25% luas objek beririsan dengan zona parkir
    ix1 = max(det.x1, zx1)
    iy1 = max(det.y1, zy1)
    ix2 = min(det.x2, zx2)
    iy2 = min(det.y2, zy2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    return det.area > 0.0 and (inter / det.area) >= 0.25


def extract_box_patch(image_path: Path | None, box: Detection) -> np.ndarray | None:
    """
    Mengekstrak potongan grayscale 32x32 dari area kotak kendaraan untuk verifikasi visual
    berbasis struktur (tahan terhadap perubahan kecerahan/cahaya matahari).
    """
    if image_path is None or not image_path.exists():
        return None
    try:
        with Image.open(image_path) as img:
            gray = img.convert("L")
            w, h = gray.size
            x1 = max(0, min(w - 1, int(round(box.x1 * w))))
            y1 = max(0, min(h - 1, int(round(box.y1 * h))))
            x2 = max(x1 + 1, min(w, int(round(box.x2 * w))))
            y2 = max(y1 + 1, min(h, int(round(box.y2 * h))))
            crop = gray.crop((x1, y1, x2, y2)).resize((PATCH_SIZE, PATCH_SIZE), Image.Resampling.BILINEAR)
            return np.asarray(crop, dtype=np.float32) / 255.0
    except Exception:
        return None


def compute_patch_similarity(patch_a: np.ndarray | None, patch_b: np.ndarray | None) -> float:
    """
    Menghitung kemiripan visual tahan-pencahayaan (0.0 .. 1.0) antara dua patch 32x32:
    - 55% ZNCC (Zero-Mean Normalized Cross-Correlation): tahan perubahan terang/gelap.
    - 45% Edge-Gradient Cosine Similarity: mencocokkan bentuk kontur motor (jok, roda, plat).
    """
    if patch_a is None or patch_b is None or patch_a.shape != patch_b.shape:
        return 0.0

    # 1. ZNCC
    a_zero = patch_a - float(np.mean(patch_a))
    b_zero = patch_b - float(np.mean(patch_b))
    denom = float(np.linalg.norm(a_zero) * np.linalg.norm(b_zero))
    zncc = float(np.sum(a_zero * b_zero) / denom) if denom > 1e-6 else 0.0
    zncc_clamped = max(0.0, min(1.0, zncc))

    # 2. Edge-Gradient Cosine Similarity
    gx_a = np.diff(patch_a, axis=1)[:-1, :]
    gy_a = np.diff(patch_a, axis=0)[:, :-1]
    mag_a = np.hypot(gx_a, gy_a)

    gx_b = np.diff(patch_b, axis=1)[:-1, :]
    gy_b = np.diff(patch_b, axis=0)[:, :-1]
    mag_b = np.hypot(gx_b, gy_b)

    edge_denom = float(np.linalg.norm(mag_a) * np.linalg.norm(mag_b))
    edge_cos = float(np.sum(mag_a * mag_b) / edge_denom) if edge_denom > 1e-6 else 0.0
    edge_clamped = max(0.0, min(1.0, edge_cos))

    return 0.55 * zncc_clamped + 0.45 * edge_clamped


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float) -> list[int]:
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []

    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        union = areas[i] + areas[order[1:]] - inter
        iou = np.where(union > 0.0, inter / union, 0.0)
        inds = np.where(iou <= iou_thresh)[0]
        order = order[inds + 1]
    return keep


def is_vehicle_detection(det: Detection) -> bool:
    return det.class_id in COCO_VEHICLE_CLASSES


class YoloOnnxDetector:
    """
    Detektor tunggal YOLO11s-seg (atau YOLO11s) berbasis ONNX Runtime CPU.
    Dikonfigurasi khusus agar hemat CPU & RAM pada VPS tanpa GPU.
    """

    def __init__(self, model_path: str = VEHICLE_MODEL_PATH) -> None:
        self.model_path = Path(model_path)
        self.session: Any = None
        self.input_name: str = ""
        self.input_height: int = 480
        self.input_width: int = 640
        self._load()

    @property
    def available(self) -> bool:
        return self.session is not None

    def _load(self) -> None:
        if ort is None:
            print("[vehicle-ai] onnxruntime belum terinstal, deteksi kendaraan AI dinonaktifkan.", flush=True)
            return
        if not self.model_path.exists():
            print(f"[vehicle-ai] model tidak ditemukan di {self.model_path}, deteksi kendaraan AI dinonaktifkan.", flush=True)
            return
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, ONNX_INTRA_THREADS)
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self.session = ort.InferenceSession(
                str(self.model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            inp = self.session.get_inputs()[0]
            self.input_name = inp.name
            if len(inp.shape) == 4:
                if isinstance(inp.shape[2], int):
                    self.input_height = int(inp.shape[2])
                if isinstance(inp.shape[3], int):
                    self.input_width = int(inp.shape[3])
            print(
                f"[vehicle-ai] model {self.model_path.name} dimuat (input={self.input_width}x{self.input_height}, threads={ONNX_INTRA_THREADS})",
                flush=True,
            )
        except Exception as exc:
            print(f"[vehicle-ai] gagal memuat model ONNX ({self.model_path}): {exc}", flush=True)
            self.session = None

    @staticmethod
    def _preprocess(rgb: Image.Image, in_w: int, in_h: int) -> tuple[np.ndarray, float, int, int, int, int]:
        orig_w, orig_h = rgb.size
        scale = min(in_w / orig_w, in_h / orig_h)
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))
        pad_x = (in_w - new_w) // 2
        pad_y = (in_h - new_h) // 2

        resized = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (in_w, in_h), (114, 114, 114))
        canvas.paste(resized, (pad_x, pad_y))

        arr = np.asarray(canvas, dtype=np.float32) / 255.0
        tensor = np.transpose(arr, (2, 0, 1))[None, ...]
        return tensor, scale, pad_x, pad_y, new_w, new_h

    def detect(self, image_path: Path, vehicle_conf_threshold: float | None = None) -> list[Detection]:
        if not self.available or not image_path.exists():
            return []

        with Image.open(image_path) as img:
            rgb = img.convert("RGB")
            orig_w, orig_h = rgb.size
            if orig_w <= 0 or orig_h <= 0:
                return []

            in_w, in_h = self.input_width, self.input_height
            tensor, scale, pad_x, pad_y, new_w, new_h = self._preprocess(rgb, in_w, in_h)

        outputs = self.session.run(None, {self.input_name: tensor})
        pred = outputs[0]
        if pred.ndim == 3:
            pred = pred[0]
        # Format standar YOLOv11 adalah (4+80[+32], N) -> transpose ke (N, 4+80[+32])
        if pred.shape[0] < pred.shape[1]:
            pred = pred.T
        if pred.shape[1] < 84:
            return []

        is_seg = len(outputs) > 1 and pred.shape[1] > 84
        boxes_xywh = pred[:, :4]
        class_scores = pred[:, 4:84]
        mask_coeffs = pred[:, 84:] if is_seg else None

        class_ids = np.argmax(class_scores, axis=1)
        confidences = class_scores[np.arange(len(class_ids)), class_ids]

        eff_vehicle_thresh = float(vehicle_conf_threshold) if vehicle_conf_threshold is not None else VEHICLE_CONF_THRESHOLD
        min_vehicle_conf = min(eff_vehicle_thresh, VEHICLE_RECHECK_CONF_THRESHOLD)
        mask = np.isin(class_ids, list(COCO_VEHICLE_CLASSES.keys())) & (confidences >= min_vehicle_conf)
        if not np.any(mask):
            return []

        boxes_xywh = boxes_xywh[mask]
        class_ids = class_ids[mask]
        confidences = confidences[mask]
        if mask_coeffs is not None:
            mask_coeffs = mask_coeffs[mask]

        cx = boxes_xywh[:, 0]
        cy = boxes_xywh[:, 1]
        bw = boxes_xywh[:, 2]
        bh = boxes_xywh[:, 3]
        x1 = np.clip((cx - bw * 0.5 - pad_x) / scale, 0.0, float(orig_w)) / orig_w
        y1 = np.clip((cy - bh * 0.5 - pad_y) / scale, 0.0, float(orig_h)) / orig_h
        x2 = np.clip((cx + bw * 0.5 - pad_x) / scale, 0.0, float(orig_w)) / orig_w
        y2 = np.clip((cy + bh * 0.5 - pad_y) / scale, 0.0, float(orig_h)) / orig_h

        xyxy = np.stack([x1, y1, x2, y2], axis=1)

        protos_flat = None
        mh = mw = 0
        if is_seg:
            protos = outputs[1][0]
            if protos.ndim == 3:
                c_dim, mh, mw = protos.shape
                protos_flat = protos.reshape(c_dim, -1)

        detections: list[Detection] = []
        for cid in np.unique(class_ids):
            cid_int = int(cid)
            idx = np.where(class_ids == cid)[0]
            kept = _nms(xyxy[idx], confidences[idx], VEHICLE_NMS_IOU)
            name = COCO_VEHICLE_CLASSES.get(cid_int, "vehicle")
            for k in kept:
                j = idx[k]
                b = xyxy[j]
                seg_mask: np.ndarray | None = None
                if protos_flat is not None and mask_coeffs is not None:
                    raw = mask_coeffs[j] @ protos_flat
                    raw = 1.0 / (1.0 + np.exp(-np.clip(raw, -50.0, 50.0)))
                    raw_2d = raw.reshape(mh, mw)
                    m_img = Image.fromarray((raw_2d * 255.0).astype(np.uint8), mode="L").resize(
                        (in_w, in_h), Image.Resampling.BILINEAR
                    )
                    m_crop = m_img.crop((pad_x, pad_y, pad_x + new_w, pad_y + new_h)).resize(
                        (orig_w, orig_h), Image.Resampling.BILINEAR
                    )
                    m_bool = np.asarray(m_crop) > 127
                    bx1 = max(0, min(orig_w, int(round(float(b[0]) * orig_w))))
                    by1 = max(0, min(orig_h, int(round(float(b[1]) * orig_h))))
                    bx2 = max(bx1, min(orig_w, int(round(float(b[2]) * orig_w))))
                    by2 = max(by1, min(orig_h, int(round(float(b[3]) * orig_h))))
                    box_clip = np.zeros((orig_h, orig_w), dtype=bool)
                    box_clip[by1:by2, bx1:bx2] = True
                    seg_mask = m_bool & box_clip

                detections.append(
                    Detection(
                        class_id=cid_int,
                        class_name=name,
                        confidence=float(confidences[j]),
                        x1=float(b[0]),
                        y1=float(b[1]),
                        x2=float(b[2]),
                        y2=float(b[3]),
                        mask=seg_mask,
                    )
                )
        return detections


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


class ParkedVehicleTracker:
    """
    Melacak posisi baseline kendaraan yang sedang parkir per kamera dengan pendekatan Hybrid:
    1. Pencocokan Bounding Box AI (IoU & centroid) dengan toleransi re-check untuk motor gelap.
    2. Verifikasi Visual Patch (ZNCC + Edge Similarity) di dalam kotak baseline agar YOLO confidence drop
       (misal karena perubahan cahaya atau ada benda baru di dekat motor) TIDAK memicu alarm palsu 'missing/moved'.
    """

    def __init__(self) -> None:
        self.baseline: list[BaselineEntry] = []
        self.initialized: bool = False
        self.last_seen_ptz_at: str | None = None
        self.ptz_grace_until: float = 0.0

    def _handle_ptz_grace(self, last_ptz_at: str | None) -> bool:
        now = time.time()
        if last_ptz_at and last_ptz_at != self.last_seen_ptz_at:
            self.last_seen_ptz_at = last_ptz_at
            ptz_ts = _parse_iso_ts(last_ptz_at)
            if ptz_ts is not None and (now - ptz_ts) < 60.0:
                self.ptz_grace_until = max(self.ptz_grace_until, ptz_ts + PTZ_GRACE_SECONDS)
                self.initialized = False
                self.baseline = []
        if now < self.ptz_grace_until:
            return True
        return False

    def _build_entries(self, boxes: list[Detection], image_path: Path | None) -> list[BaselineEntry]:
        return [BaselineEntry(box=b, patch=extract_box_patch(image_path, b)) for b in boxes]

    def refresh_baseline(
        self,
        detections: list[Detection],
        image_path: Path | None,
        parking_zone: dict[str, float] | None,
        last_ptz_at: str | None,
        conf_threshold: float = VEHICLE_CONF_THRESHOLD,
    ) -> None:
        if self._handle_ptz_grace(last_ptz_at):
            return
        vehicles = [
            d for d in detections
            if is_vehicle_detection(d)
            and d.confidence >= conf_threshold
            and box_in_zone(d, parking_zone)
        ]
        self.baseline = self._build_entries(vehicles, image_path)
        self.initialized = True

    def evaluate(
        self,
        detections: list[Detection],
        image_path: Path | None,
        parking_zone: dict[str, float] | None,
        guard_mode: bool,
        last_ptz_at: str | None,
        conf_threshold: float = VEHICLE_CONF_THRESHOLD,
        alert_on_enter: bool = True,
    ) -> VehicleEvaluation | None:
        if self._handle_ptz_grace(last_ptz_at):
            return None

        # Semua kandidat kendaraan (termasuk skor re-check 0.18 untuk menjaga baseline tetap stabil)
        all_vehicles = [
            d for d in detections
            if is_vehicle_detection(d) and box_in_zone(d, parking_zone)
        ]
        strong_vehicles = [d for d in all_vehicles if d.confidence >= conf_threshold]
        persons = [
            d for d in detections
            if d.class_id == COCO_PERSON_ID and d.confidence >= PERSON_CONF_THRESHOLD
        ]

        if not self.initialized:
            self.baseline = self._build_entries(strong_vehicles, image_path)
            self.initialized = True
            return None

        count_before = len(self.baseline)

        # 1. Greedy IoU matching antara baseline dan semua kandidat kendaraan sekarang
        matched_cur: set[int] = set()
        matched_base: set[int] = set()
        moved_cur_indices: list[int] = []
        sim_scores: list[float] = []

        for b_idx, base_entry in enumerate(self.baseline):
            base_box = base_entry.box
            best_iou = 0.0
            best_c_idx = -1
            for c_idx, cur_box in enumerate(all_vehicles):
                if c_idx in matched_cur:
                    continue
                iou = compute_iou(base_box, cur_box)
                if iou > best_iou:
                    best_iou = iou
                    best_c_idx = c_idx

            if best_c_idx >= 0 and best_iou >= 0.20:
                matched_base.add(b_idx)
                matched_cur.add(best_c_idx)
                cur_box = all_vehicles[best_c_idx]
                shift = math.hypot(cur_box.cx - base_box.cx, cur_box.cy - base_box.cy)
                if best_iou < 0.50 or shift > 0.08:
                    # Verifikasi visual di posisi kotak baseline: jika isi kotak lama masih sangat mirip,
                    # berarti motornya belum pindah (hanya tepi kotak YOLO yang bergeser/jitter).
                    cur_patch_at_base = extract_box_patch(image_path, base_box)
                    sim = compute_patch_similarity(base_entry.patch, cur_patch_at_base)
                    sim_scores.append(sim)
                    if sim < VEHICLE_PATCH_NO_MOVE:
                        moved_cur_indices.append(best_c_idx)

        # 2. Verifikasi visual untuk setiap kotak baseline yang tidak terdeteksi YOLO di frame ini
        truly_missing_base: list[int] = []
        visually_present_boxes: list[Detection] = []
        for b_idx, base_entry in enumerate(self.baseline):
            if b_idx in matched_base:
                continue
            cur_patch = extract_box_patch(image_path, base_entry.box)
            sim = compute_patch_similarity(base_entry.patch, cur_patch)
            sim_scores.append(sim)
            if base_entry.patch is not None and sim >= VEHICLE_PATCH_STILL_PRESENT:
                # Motor secara visual MASIH ADA di dalam kotak baseline (hanya YOLO flicker) -> bukan hilang!
                visually_present_boxes.append(base_entry.box)
            else:
                truly_missing_base.append(b_idx)

        # Kendaraan baru hanya dihitung bila confidence >= conf_threshold
        new_cur_indices = [
            i for i in range(len(all_vehicles))
            if i not in matched_cur and all_vehicles[i].confidence >= conf_threshold
        ]

        # Gabungkan daftar kendaraan efektif di zona (yang terdeteksi YOLO + yang masih terverifikasi visual)
        effective_vehicles: list[Detection] = []
        highlighted: list[int] = []
        cur_to_eff: dict[int, int] = {}

        for i, v in enumerate(all_vehicles):
            if i in matched_cur or i in new_cur_indices:
                cur_to_eff[i] = len(effective_vehicles)
                effective_vehicles.append(v)
        for v in visually_present_boxes:
            effective_vehicles.append(v)

        count_after = len(effective_vehicles)

        # Cek apakah ada orang yang beririsan/dekat dengan kendaraan
        person_nearby = False
        base_boxes = [e.box for e in self.baseline]
        for p in persons:
            for v in effective_vehicles + base_boxes:
                if compute_iou(p, v) > 0.02 or math.hypot(p.cx - v.cx, p.cy - v.cy) < 0.22:
                    person_nearby = True
                    break

        sub_type: str | None = None
        if moved_cur_indices:
            sub_type = "moved"
            highlighted = [cur_to_eff[i] for i in moved_cur_indices if i in cur_to_eff]
        elif truly_missing_base and new_cur_indices:
            sub_type = "moved"
            highlighted = [cur_to_eff[i] for i in new_cur_indices if i in cur_to_eff]
        elif truly_missing_base and count_after < count_before:
            sub_type = "missing"
            highlighted = []
        elif new_cur_indices and count_after > count_before:
            sub_type = "entered"
            highlighted = [cur_to_eff[i] for i in new_cur_indices if i in cur_to_eff]
        elif not guard_mode and count_after > 0 and count_before == 0:
            sub_type = "detected"
            highlighted = list(range(count_after))

        if not sub_type:
            return None

        # Pada Mode Jaga Parkir stand-alone (alert_on_enter=False), abaikan notifikasi masuk/terdeteksi baru
        # namun tetap perbarui baseline agar kendaraan yang baru parkir langsung ikut dijaga.
        if sub_type in ("entered", "detected") and not alert_on_enter:
            self.baseline = self._build_entries(effective_vehicles, image_path)
            return None

        primary = (
            effective_vehicles[highlighted[0]]
            if highlighted
            else (self.baseline[truly_missing_base[0]].box if truly_missing_base else effective_vehicles[0])
        )
        return VehicleEvaluation(
            should_alert=True,
            sub_type=sub_type,
            vehicle_class=primary.class_name,
            confidence=round(primary.confidence, 3),
            count_before=count_before,
            count_after=count_after,
            person_nearby=person_nearby,
            highlighted_indices=highlighted,
            vehicles_in_zone=effective_vehicles,
            persons=persons,
            baseline_snapshot=base_boxes,
            min_visual_similarity=round(min(sim_scores), 3) if sim_scores else None,
        )

    def commit_baseline(self, vehicles: list[Detection], image_path: Path | None) -> None:
        self.baseline = self._build_entries(vehicles, image_path)
        self.initialized = True


def annotate_vehicle_snapshot(
    image_path: Path,
    evaluation: VehicleEvaluation,
    parking_zone: dict[str, float] | None,
) -> None:
    """
    Menggambar overlay bounding box langsung ke snapshot bukti (.jpg):
    - Cyan: Zona Parkir (jika diatur)
    - Hijau: Posisi awal / kendaraan diam
    - Merah: Kendaraan bergerak / baru masuk
    - Kuning: Orang di sekitar kendaraan
    """
    if not image_path.exists():
        return
    try:
        with Image.open(image_path) as img:
            base = img.convert("RGBA")
            w, h = base.size
            overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
            mask_arr = np.zeros((h, w, 4), dtype=np.uint8)
            has_mask = False

            for idx, v in enumerate(evaluation.vehicles_in_zone):
                if v.mask is not None and v.mask.shape == (h, w):
                    has_mask = True
                    is_alert = idx in evaluation.highlighted_indices
                    mask_arr[v.mask] = [239, 68, 68, 135] if is_alert else [249, 115, 22, 130]

            if has_mask:
                overlay = Image.alpha_composite(overlay, Image.fromarray(mask_arr, mode="RGBA"))

            draw = ImageDraw.Draw(overlay)

            if parking_zone:
                zx1 = int(float(parking_zone["x1"]) * w)
                zy1 = int(float(parking_zone["y1"]) * h)
                zx2 = int(float(parking_zone["x2"]) * w)
                zy2 = int(float(parking_zone["y2"]) * h)
                draw.rectangle([zx1, zy1, zx2, zy2], outline=(34, 211, 238, 255), width=3)
                draw.text((zx1 + 6, max(4, zy1 + 4)), "ZONA PARKIR", fill=(34, 211, 238, 255))

            # Gambar posisi baseline (hijau) bila motor bergeser/hilang
            if evaluation.sub_type in ("moved", "missing"):
                for b in evaluation.baseline_snapshot:
                    draw.rectangle(
                        [int(b.x1 * w), int(b.y1 * h), int(b.x2 * w), int(b.y2 * h)],
                        outline=(34, 197, 94, 235),
                        width=2,
                    )

            for idx, v in enumerate(evaluation.vehicles_in_zone):
                is_alert = idx in evaluation.highlighted_indices
                color_rgb = (239, 68, 68) if is_alert else (249, 115, 22)
                color_rgba = (*color_rgb, 240)
                vx1, vy1, vx2, vy2 = int(v.x1 * w), int(v.y1 * h), int(v.x2 * w), int(v.y2 * h)

                # Bila model tidak menghasilkan mask, gambar kotak standar
                if v.mask is None or v.mask.shape != (h, w):
                    draw.rectangle([vx1, vy1, vx2, vy2], outline=color_rgba, width=4 if is_alert else 2)

                tag = v.class_name.upper()
                if is_alert and evaluation.sub_type == "moved":
                    tag = f"{tag} BERGERAK"
                elif is_alert and evaluation.sub_type == "entered":
                    tag = f"{tag} MASUK"
                label = f"{tag} {int(v.confidence * 100)}%"
                tb = draw.textbbox((0, 0), label)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                ly1 = max(0, vy1 - th - 8)
                ly2 = ly1 + th + 8
                lx2 = min(w, vx1 + tw + 12)
                draw.rectangle([vx1, ly1, lx2, ly2], fill=color_rgba)
                draw.text((vx1 + 6, ly1 + 4), label, fill=(255, 255, 255, 255))

            rgb = Image.alpha_composite(base, overlay).convert("RGB")
            rgb.save(image_path, format="JPEG", quality=88)
    except Exception as exc:
        print(f"[vehicle-ai] gagal menggambar anotasi snapshot: {exc}", flush=True)

from __future__ import annotations

from dataclasses import dataclass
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

VEHICLE_MODEL_PATH = os.environ.get("VEHICLE_MODEL_PATH", "/app/models/yolo11s.onnx")
CUSTOM_VEHICLE_MODEL_PATH = os.environ.get("CUSTOM_VEHICLE_MODEL_PATH", "/app/models/vehicles_yolo11s.onnx")
CUSTOM_VEHICLE_CLASSES: dict[int, str] = {
    0: "ambulance",
    1: "bus",
    2: "car",
    3: "motorcycle",
    4: "truck",
}
CUSTOM_CLASS_ID_OFFSET = 1000
ENABLE_COCO_PERSON_YOLO = os.environ.get("ENABLE_COCO_PERSON_YOLO", "false").strip().lower() in {"1", "true", "yes"}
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
    return det.class_id in COCO_VEHICLE_CLASSES or det.class_id >= CUSTOM_CLASS_ID_OFFSET


class YoloOnnxDetector:
    """
    Detektor YOLO11s berbasis ONNX Runtime CPU.
    Dikonfigurasi khusus agar hemat CPU & RAM pada VPS 2 vCPU (~100-150 MB RAM).
    Mendukung mode hybrid: model COCO terpasang untuk deteksi 'person' dan model
    kustom (jika tersedia) untuk deteksi kendaraan.
    """

    def __init__(
        self,
        model_path: str = VEHICLE_MODEL_PATH,
        custom_vehicle_model_path: str = CUSTOM_VEHICLE_MODEL_PATH,
    ) -> None:
        self.model_path = Path(model_path)
        self.custom_vehicle_model_path = Path(custom_vehicle_model_path)
        self.session: Any = None
        self.input_name: str = ""
        self.input_height: int = 640
        self.input_width: int = 640
        self.vehicle_session: Any = None
        self.vehicle_input_name: str = ""
        self.vehicle_input_height: int = 416
        self.vehicle_input_width: int = 416
        self._load()

    @property
    def available(self) -> bool:
        return self.session is not None or self.vehicle_session is not None

    def _create_session(self, path: Path, label: str, default_size: int) -> tuple[Any, str, int, int]:
        if ort is None or not path.exists():
            return None, "", default_size, default_size
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = max(1, ONNX_INTRA_THREADS)
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(
                str(path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            inp = session.get_inputs()[0]
            in_name = inp.name
            in_h, in_w = default_size, default_size
            if len(inp.shape) == 4:
                if isinstance(inp.shape[2], int):
                    in_h = int(inp.shape[2])
                if isinstance(inp.shape[3], int):
                    in_w = int(inp.shape[3])
            print(
                f"[vehicle-ai] model {label} {path.name} dimuat (input={in_w}x{in_h}, threads={ONNX_INTRA_THREADS})",
                flush=True,
            )
            return session, in_name, in_h, in_w
        except Exception as exc:
            print(f"[vehicle-ai] gagal memuat model ONNX {label} ({path}): {exc}", flush=True)
            return None, "", default_size, default_size

    def _load(self) -> None:
        if ort is None:
            print("[vehicle-ai] onnxruntime belum terinstal, deteksi kendaraan AI dinonaktifkan.", flush=True)
            return
        if self.custom_vehicle_model_path.exists():
            (
                self.vehicle_session,
                self.vehicle_input_name,
                self.vehicle_input_height,
                self.vehicle_input_width,
            ) = self._create_session(self.custom_vehicle_model_path, "kendaraan-kustom", 416)

        if not ENABLE_COCO_PERSON_YOLO and self.vehicle_session is not None:
            print("[vehicle-ai] mode ringan: hanya memakai model kendaraan kustom (YOLO person COCO dinonaktifkan).", flush=True)
            return

        if not self.model_path.exists():
            print(f"[vehicle-ai] model tidak ditemukan di {self.model_path}, deteksi person/COCO dinonaktifkan.", flush=True)
        else:
            self.session, self.input_name, self.input_height, self.input_width = self._create_session(
                self.model_path, "COCO", 640
            )

    @staticmethod
    def _preprocess(rgb: Image.Image, in_w: int, in_h: int) -> tuple[np.ndarray, float, int, int]:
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
        return tensor, scale, pad_x, pad_y

    @staticmethod
    def _run_yolo(
        session: Any,
        input_name: str,
        in_w: int,
        in_h: int,
        rgb: Image.Image,
        min_cols: int,
        allowed_class_names: dict[int, str],
        thresholds: dict[int, float],
        class_id_offset: int = 0,
    ) -> list[Detection]:
        orig_w, orig_h = rgb.size
        tensor, scale, pad_x, pad_y = YoloOnnxDetector._preprocess(rgb, in_w, in_h)
        outputs = session.run(None, {input_name: tensor})
        pred = outputs[0]
        if pred.ndim == 3:
            pred = pred[0]
        # Format standar YOLOv8/YOLO11 adalah (4+nc, N) -> transpose ke (N, 4+nc)
        if pred.shape[0] < pred.shape[1]:
            pred = pred.T
        if pred.shape[1] < min_cols:
            return []

        boxes_xywh = pred[:, :4]
        class_scores = pred[:, 4:]
        class_ids = np.argmax(class_scores, axis=1)
        confidences = class_scores[np.arange(len(class_ids)), class_ids]

        mask = np.zeros(len(class_ids), dtype=bool)
        for cid, thresh in thresholds.items():
            mask |= (class_ids == cid) & (confidences >= thresh)
        if not np.any(mask):
            return []

        boxes_xywh = boxes_xywh[mask]
        class_ids = class_ids[mask]
        confidences = confidences[mask]

        cx = boxes_xywh[:, 0]
        cy = boxes_xywh[:, 1]
        bw = boxes_xywh[:, 2]
        bh = boxes_xywh[:, 3]
        x1 = np.clip((cx - bw * 0.5 - pad_x) / scale, 0.0, float(orig_w)) / orig_w
        y1 = np.clip((cy - bh * 0.5 - pad_y) / scale, 0.0, float(orig_h)) / orig_h
        x2 = np.clip((cx + bw * 0.5 - pad_x) / scale, 0.0, float(orig_w)) / orig_w
        y2 = np.clip((cy + bh * 0.5 - pad_y) / scale, 0.0, float(orig_h)) / orig_h

        xyxy = np.stack([x1, y1, x2, y2], axis=1)
        detections: list[Detection] = []
        for cid in np.unique(class_ids):
            cid_int = int(cid)
            idx = np.where(class_ids == cid)[0]
            kept = _nms(xyxy[idx], confidences[idx], VEHICLE_NMS_IOU)
            name = allowed_class_names.get(cid_int, "vehicle")
            for k in kept:
                b = xyxy[idx[k]]
                detections.append(
                    Detection(
                        class_id=class_id_offset + cid_int,
                        class_name=name,
                        confidence=float(confidences[idx[k]]),
                        x1=float(b[0]),
                        y1=float(b[1]),
                        x2=float(b[2]),
                        y2=float(b[3]),
                    )
                )
        return detections

    def detect(self, image_path: Path, vehicle_conf_threshold: float | None = None) -> list[Detection]:
        if not self.available or not image_path.exists():
            return []

        with Image.open(image_path) as img:
            rgb = img.convert("RGB")
            orig_w, orig_h = rgb.size
            if orig_w <= 0 or orig_h <= 0:
                return []

            eff_vehicle_thresh = float(vehicle_conf_threshold) if vehicle_conf_threshold is not None else VEHICLE_CONF_THRESHOLD
            min_vehicle_conf = min(eff_vehicle_thresh, VEHICLE_RECHECK_CONF_THRESHOLD)
            detections: list[Detection] = []

            if self.session is not None:
                coco_thresholds: dict[int, float] = {COCO_PERSON_ID: PERSON_CONF_THRESHOLD}
                coco_names: dict[int, str] = {COCO_PERSON_ID: "person"}
                # Jika model kendaraan kustom belum ada, fallback ke deteksi kendaraan COCO bawaan
                if self.vehicle_session is None:
                    for cid, cname in COCO_VEHICLE_CLASSES.items():
                        coco_thresholds[cid] = min_vehicle_conf
                        coco_names[cid] = cname
                detections.extend(
                    self._run_yolo(
                        self.session,
                        self.input_name,
                        self.input_width,
                        self.input_height,
                        rgb,
                        84,
                        coco_names,
                        coco_thresholds,
                    )
                )

            if self.vehicle_session is not None:
                custom_thresholds = {cid: min_vehicle_conf for cid in CUSTOM_VEHICLE_CLASSES}
                detections.extend(
                    self._run_yolo(
                        self.vehicle_session,
                        self.vehicle_input_name,
                        self.vehicle_input_width,
                        self.vehicle_input_height,
                        rgb,
                        4 + len(CUSTOM_VEHICLE_CLASSES),
                        CUSTOM_VEHICLE_CLASSES,
                        custom_thresholds,
                        class_id_offset=CUSTOM_CLASS_ID_OFFSET,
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
            rgb = img.convert("RGB")
            w, h = rgb.size
            draw = ImageDraw.Draw(rgb)

            if parking_zone:
                zx1 = int(float(parking_zone["x1"]) * w)
                zy1 = int(float(parking_zone["y1"]) * h)
                zx2 = int(float(parking_zone["x2"]) * w)
                zy2 = int(float(parking_zone["y2"]) * h)
                draw.rectangle([zx1, zy1, zx2, zy2], outline=(34, 211, 238), width=3)
                draw.text((zx1 + 6, max(4, zy1 + 4)), "ZONA PARKIR", fill=(34, 211, 238))

            # Gambar posisi baseline (hijau) bila motor bergeser/hilang
            if evaluation.sub_type in ("moved", "missing"):
                for b in evaluation.baseline_snapshot:
                    draw.rectangle(
                        [int(b.x1 * w), int(b.y1 * h), int(b.x2 * w), int(b.y2 * h)],
                        outline=(34, 197, 94),
                        width=2,
                    )

            for p in evaluation.persons:
                px1, py1, px2, py2 = int(p.x1 * w), int(p.y1 * h), int(p.x2 * w), int(p.y2 * h)
                draw.rectangle([px1, py1, px2, py2], outline=(250, 204, 21), width=2)
                draw.text((px1 + 4, max(4, py1 - 14)), f"ORANG {int(p.confidence * 100)}%", fill=(250, 204, 21))

            for idx, v in enumerate(evaluation.vehicles_in_zone):
                is_alert = idx in evaluation.highlighted_indices
                color = (239, 68, 68) if is_alert else (34, 197, 94)
                width = 4 if is_alert else 2
                vx1, vy1, vx2, vy2 = int(v.x1 * w), int(v.y1 * h), int(v.x2 * w), int(v.y2 * h)
                draw.rectangle([vx1, vy1, vx2, vy2], outline=color, width=width)
                tag = v.class_name.upper()
                if is_alert and evaluation.sub_type == "moved":
                    tag = f"{tag} BERGERAK"
                elif is_alert and evaluation.sub_type == "entered":
                    tag = f"{tag} MASUK"
                draw.text((vx1 + 4, max(4, vy1 - 14)), f"{tag} {int(v.confidence * 100)}%", fill=color)

            rgb.save(image_path, format="JPEG", quality=88)
    except Exception as exc:
        print(f"[vehicle-ai] gagal menggambar anotasi snapshot: {exc}", flush=True)

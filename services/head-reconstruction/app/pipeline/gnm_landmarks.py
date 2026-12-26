"""Google GLR: GNM 정점에 1:1 대응하는 729개 얼굴 landmark 검출.

이미지 전체에서 시작해 검출된 얼굴로 ROI를 좁혀 가며 반복한다(공식
IterativeDetector와 같은 방식). MediaPipe와 달리 90° 측면도 검출한다.
"""

import threading
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

import numpy as np
from PIL import Image

from app.jobs import PipelineError
from app.pipeline.gnm_assets import ensure_landmark_model

ROI_SIZE = 448
ROI_EXPANSION = 0.2
MAX_PASSES = 4
CONVERGED_IOU = 0.95
# 얼굴 크기 대비 landmark 표준편차의 중앙값. 이보다 크면 얼굴이 아니라고 본다.
MAX_MEDIAN_SIGMA = 0.06

_inference_lock = threading.Lock()


@dataclass
class GnmLandmarks:
    points: np.ndarray  # (729, 2) 원본 이미지 px
    sigmas: np.ndarray  # (729,) px
    face_size: float  # landmark bbox의 긴 변 px


def detect_gnm_landmarks(image: Image.Image) -> Optional[GnmLandmarks]:
    """얼굴을 못 찾으면 None."""
    rgb = image.convert("RGB")
    center = np.array([rgb.width, rgb.height], dtype=np.float64) / 2
    side = float(max(rgb.width, rgb.height))
    previous: Optional[np.ndarray] = None

    for _ in range(MAX_PASSES):
        points, sigmas = _predict(rgb, center, side)
        low, high = points.min(axis=0), points.max(axis=0)
        face_size = float((high - low).max())

        if not np.isfinite(points).all() or face_size < 16:
            return None

        box = np.concatenate([low, high])
        converged = previous is not None and _iou(previous, box) >= CONVERGED_IOU
        previous = box
        center = (low + high) / 2
        side = face_size * (1 + ROI_EXPANSION)
        if converged:
            break

    if np.median(sigmas) / face_size > MAX_MEDIAN_SIGMA:
        return None
    if (center < 0).any() or center[0] > rgb.width or center[1] > rgb.height:
        return None

    return GnmLandmarks(points=points, sigmas=sigmas, face_size=face_size)


def _predict(
    image: Image.Image, center: np.ndarray, side: float
) -> tuple[np.ndarray, np.ndarray]:
    origin = center - side / 2
    box = tuple(int(round(v)) for v in (*origin, *(origin + side)))
    # crop은 이미지 밖을 검은색으로 채운다 (모델의 constant padding과 동일)
    crop = image.crop(box)
    scale = np.array([crop.width, crop.height]) / ROI_SIZE
    crop = crop.resize((ROI_SIZE, ROI_SIZE), Image.BILINEAR)

    runner = _load_runner()
    with _inference_lock:
        output = runner(image=np.asarray(crop, dtype=np.uint8)[None])
        points = np.array(output["landmarks_pixel"][0], dtype=np.float64)
        variances = np.array(output["landmarks_variances"][0, :, 0], dtype=np.float64)

    # 픽셀 중심 기준 좌표 변환
    points = (points + 0.5) * scale - 0.5 + np.array(box[:2])
    return points, np.sqrt(np.maximum(variances, 1e-12)) * float(scale.mean())


@lru_cache(maxsize=1)
def _load_runner():
    try:
        from ai_edge_litert.interpreter import Interpreter
    except ImportError as error:
        raise PipelineError(
            "DEPENDENCY_MISSING",
            "ai-edge-litert가 설치되지 않았습니다. requirements.txt를 설치해주세요.",
        ) from error

    interpreter = Interpreter(model_path=str(ensure_landmark_model()), num_threads=8)
    runner = interpreter.get_signature_runner("serving_default")
    # runner가 interpreter를 약하게만 참조하므로 함께 살려 둔다
    runner.keep_alive = interpreter
    return runner


def _iou(a: np.ndarray, b: np.ndarray) -> float:
    size = np.minimum(a[2:], b[2:]) - np.maximum(a[:2], b[:2])
    intersection = float(np.prod(np.maximum(size, 0)))
    union = float(np.prod(a[2:] - a[:2]) + np.prod(b[2:] - b[:2])) - intersection
    return intersection / max(union, 1e-9)

"""Google GNM v4 자산 확보 (모두 Apache-2.0, Hugging Face 공개 배포).

없으면 최초 1회 내려받아 `HEAD_RECON_GNM_DIR`에 캐시한다. 리비전과 SHA-256을
고정해 원격이 바뀌어도 같은 모델로 동작하게 한다.

배포 이미지에 미리 넣으려면: python scripts/download_gnm.py
"""

import hashlib
import json
import threading
from pathlib import Path

import requests

from app.config import config
from app.jobs import PipelineError

_SHAPE_BASE = (
    "https://huggingface.co/google/gnm-v4/resolve/"
    "8d61589a34a9d2edbaf29a36bf280421f3aab632/v4_0"
)
_LANDMARK_BASE = (
    "https://huggingface.co/google/glr-v4/resolve/"
    "e7139c988ea7c1c6f0fc481fc0a5d7198f0f217a/v4_0/tflite"
)

# 파일명 → (URL, SHA-256)
ASSETS: dict[str, tuple[str, str]] = {
    "gnm_head.npz": (
        f"{_SHAPE_BASE}/gnm_head.npz",
        "89bfb586614cf9baf7afbbe552877d6e96ea9d1877117fb8d01ebca0b0a2fc44",
    ),
    # small/large의 metadata.json은 내용이 같다
    "glr_metadata.json": (
        f"{_LANDMARK_BASE}/glr_head_small/metadata.json",
        "6e3426d4e9d84eeef0fc6fd29b00ed01ce7ea57d7da85e729a00c16bf41102b2",
    ),
    "glr_small.tflite": (
        f"{_LANDMARK_BASE}/glr_head_small/model.tflite",
        "3bc19356b095dd4973e9781c771eb0838787f7dc5c3e1544b56c7670d01cb174",
    ),
    "glr_large.tflite": (
        f"{_LANDMARK_BASE}/glr_head_large/model.tflite",
        "78a9d416fa61f290d0c1a22be8a60626e0b6ce4befab048b8f8ba0e5039459cc",
    ),
}

_download_lock = threading.Lock()


def ensure_gnm_model() -> Path:
    return _ensure("gnm_head.npz")


def ensure_landmark_model() -> Path:
    return _ensure(f"glr_{config.gnm_landmark_model}.tflite")


def load_landmark_vertex_indices() -> list[int]:
    metadata = json.loads(_ensure("glr_metadata.json").read_text())
    return metadata["signatures"][0]["tasks"][0]["landmarks"]["landmark_indices"]


def _ensure(name: str) -> Path:
    if name not in ASSETS:
        raise PipelineError(
            "GNM_CONFIG_INVALID", f"알 수 없는 GNM 자산입니다: {name}"
        )

    path = config.gnm_dir / name
    if path.exists():
        return path

    with _download_lock:
        if not path.exists():
            _download(name, path)
    return path


def _download(name: str, path: Path) -> None:
    url, expected_sha256 = ASSETS[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    # 부분 다운로드가 캐시로 남지 않도록 임시 파일 검증 후 원자적으로 교체한다.
    temp_path = path.with_name(path.name + ".tmp")
    digest = hashlib.sha256()

    try:
        with requests.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with temp_path.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    digest.update(chunk)
                    file.write(chunk)
    except requests.RequestException as error:
        temp_path.unlink(missing_ok=True)
        raise PipelineError(
            "GNM_MODEL_DOWNLOAD_FAILED",
            "GNM 모델을 내려받지 못했습니다. 네트워크를 확인해주세요.",
        ) from error

    if digest.hexdigest() != expected_sha256:
        temp_path.unlink(missing_ok=True)
        raise PipelineError(
            "GNM_MODEL_CORRUPTED", "내려받은 GNM 모델의 체크섬이 일치하지 않습니다."
        )

    temp_path.replace(path)

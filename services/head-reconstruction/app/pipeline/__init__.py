"""생성 파이프라인 오케스트레이터.

두상 엔진은 HEAD_RECON_ENGINE으로 고른다.
- gnm (기본): Google GNM Head fitting (gnm_fitting.py)
- flame: FLAME 2023 Open fitting (flame_fitting.py)
GNM을 준비하지 못하면(자산 다운로드·의존성 실패) FLAME으로, FLAME 자산도 없으면
Milestone 0 relief 메쉬로 폴백한다. 실제로 쓴 엔진은 로그에 남긴다.

docs/hybrid-head-reconstruction.md의 파이프라인 설계를 따르며,
각 단계 사이에 취소 여부를 확인한다.
"""

import logging
from pathlib import Path
from typing import Callable

import trimesh

from app.config import config
from app.jobs import JobCanceled, PipelineError
from app.pipeline.face_mesh import build_face_relief_mesh
from app.pipeline.glb_export import export_glb
from app.pipeline.inputs import ImageInput, download_images

logger = logging.getLogger("uvicorn.error")

# 사용자 사진과 무관한 환경 문제. 이때만 다른 엔진으로 폴백한다.
GNM_UNAVAILABLE_CODES = {
    "DEPENDENCY_MISSING",
    "GNM_CONFIG_INVALID",
    "GNM_MODEL_DOWNLOAD_FAILED",
    "GNM_MODEL_CORRUPTED",
}


def build_head_mesh(
    view_paths: dict[str, Path],
    is_canceled: Callable[[], bool] = lambda: False,
    engine: str = config.engine,
) -> tuple[trimesh.Scene | trimesh.Trimesh, str]:
    """설정된 엔진으로 두상을 만들고 (메쉬, 실제로 쓴 엔진)을 반환한다."""
    # torch import 비용이 있어 엔진 모듈은 지연 로드한다.
    if engine == "gnm":
        try:
            from app.pipeline.gnm_fitting import build_gnm_head_mesh

            return build_gnm_head_mesh(view_paths, is_canceled=is_canceled), "gnm"
        except PipelineError as error:
            if error.code not in GNM_UNAVAILABLE_CODES:
                raise
            logger.warning("GNM 사용 불가(%s) — FLAME으로 폴백합니다.", error.code)

    from app.pipeline.flame_fitting import build_flame_head_mesh, flame_assets_available

    if flame_assets_available():
        return build_flame_head_mesh(view_paths, is_canceled=is_canceled), "flame"

    logger.warning("FLAME 자산이 없어 relief 메쉬로 폴백합니다.")
    return build_face_relief_mesh(view_paths["front"]), "relief"


def run_pipeline(
    images: list[ImageInput],
    work_dir: Path,
    is_canceled: Callable[[], bool],
) -> Path:
    """입력 이미지들로 GLB를 생성하고 파일 경로를 반환한다."""

    def check_canceled() -> None:
        if is_canceled():
            raise JobCanceled()

    check_canceled()
    downloaded = download_images(images, work_dir)

    check_canceled()
    mesh, engine = build_head_mesh(downloaded, is_canceled)
    logger.info("두상 생성 완료 (engine=%s)", engine)

    check_canceled()
    output_path = work_dir / "mesh.glb"
    export_glb(mesh, output_path)

    # 썸네일은 best-effort — 실패해도 GLB 생성은 성공으로 처리한다
    try:
        from app.pipeline.thumbnail import render_thumbnail

        render_thumbnail(mesh, work_dir / "thumbnail.jpg")
    except Exception:  # noqa: BLE001
        pass

    return output_path

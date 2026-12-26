"""Google GNM Head 기반 다중 사진 두상 복원.

- 729개 landmark 중 외부 피부 점만 써서 identity는 사진 간 공유, 표정·회전·
  카메라는 사진별로 최적화한다. 90° 측면 사진도 그대로 fitting에 들어간다.
- 카메라는 원근 강도 k(= 1/촬영거리, 1/m)를 함께 추정한다. 망원 인물 사진
  (k≈0)과 가까이서 찍은 셀카(k≈2)는 같은 얼굴도 코·귀 비율이 다르게 찍히며,
  초점거리를 하나로 가정하면 그 차이가 얼굴 형상 왜곡으로 들어간다.
- 텍스처 베이크와 헤어 프리셋은 FLAME 경로의 모듈을 재사용한다.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import torch
import trimesh
from PIL import Image, ImageOps
from scipy import ndimage, sparse
from scipy.sparse.linalg import splu

from app.config import config
from app.jobs import JobCanceled, PipelineError
from app.pipeline.gnm_assets import load_landmark_vertex_indices
from app.pipeline.gnm_landmarks import GnmLandmarks, detect_gnm_landmarks
from app.pipeline.gnm_model import GnmModel, load_gnm_model
from app.pipeline.hair_preset import build_hair_preset, classify_hair_style
from app.pipeline.segmentation import (
    CATEGORY_BODY_SKIN,
    CATEGORY_FACE_SKIN,
    CATEGORY_HAIR,
    clean_mask,
    segment_masks,
)
from app.pipeline.texture_bake import (
    ZBUFFER_EPS,
    UVAtlas,
    bake_multiview_texture,
    generate_uv_atlas,
)

RIGID_ITERS = 250
FULL_ITERS = 900
CANCEL_CHECK_EVERY = 50

# 모델이 보고하는 sigma에 더하는 바닥값 (얼굴 크기 대비). 점들의 오차가 서로
# 상관돼 있어 sigma를 그대로 믿으면 landmark에 과적합한다.
SIGMA_FLOOR = 0.004
W_IDENTITY = 4e-3
W_EXPRESSION = 1e-2

# 원근 강도 k의 사전 분포 (log 공간). 중앙값 1/k = 1.25m.
PERSPECTIVE_INIT = 0.8
PERSPECTIVE_LOG_STD = 0.7
PERSPECTIVE_MAX = 4.0  # 25cm보다 가까운 촬영은 없다고 본다
W_PERSPECTIVE = 2e-3

TEXTURE_SIZE = 2048
DIFFUSION_BASE_PULL = 2e-3  # 클수록 관측 색이 짧은 거리만 퍼진다
MIN_NECK_RATIO = 0.005  # 목 피부가 이보다 적게 보이면 얼굴 피부색을 대신 쓴다
MASK_FEATHER_RATIO = 0.012  # 이미지 긴 변 대비 마스크 경계 페더 폭

# 사진에 안 보이는 입안의 색 (얼굴 피부 평균 밝기에 곱하는 RGB). 순서대로 우선한다.
MOUTH_COLORS = {
    "teeth": np.array([1.15, 1.08, 0.98]),
    "gums": np.array([0.85, 0.45, 0.45]),
    "tongue": np.array([0.80, 0.45, 0.45]),
    "mouth_sock": np.array([0.35, 0.16, 0.15]),
}

YAW_CANDIDATES = (0.0, np.pi / 4, -np.pi / 4, np.pi / 2, -np.pi / 2)


@dataclass
class GnmView:
    role: str
    image: Image.Image
    landmarks: GnmLandmarks


@dataclass
class GnmFit:
    identity: torch.Tensor
    expressions: torch.Tensor  # (views, E)
    rotvecs: torch.Tensor  # (views, 3)
    translations: torch.Tensor  # (views, 2) px
    log_scales: torch.Tensor  # (views,) log(px/m)
    log_perspectives: torch.Tensor  # (views,) log(1/m)
    residual: float  # 얼굴 크기 대비 평균 landmark 오차

    def project(
        self, vertices: torch.Tensor, view: int, center: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """(px (V,2), 회전된 3D (V,3))."""
        posed = (vertices - center) @ _rotation(self.rotvecs[view]).T
        return (
            _project(
                posed,
                self.translations[view],
                self.log_scales[view],
                self.log_perspectives[view],
            ),
            posed,
        )


def collect_views(view_paths: dict[str, Path]) -> list[GnmView]:
    views: list[GnmView] = []

    for role in ("front", "angle45", "side"):
        path = view_paths.get(role)
        if path is None:
            continue

        try:
            # 휴대폰 사진은 회전 정보가 EXIF에만 있는 경우가 많다
            image = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        except OSError as error:
            if role == "front":
                raise PipelineError(
                    "INPUT_DECODE_FAILED", "정면 이미지를 디코딩할 수 없습니다."
                ) from error
            continue

        landmarks = detect_gnm_landmarks(image)
        if landmarks is None:
            if role == "front":
                raise PipelineError(
                    "FACE_NOT_DETECTED",
                    "얼굴이 인식되지 않았습니다. 얼굴이 잘 보이는 정면 사진을 업로드해주세요.",
                )
            continue

        views.append(GnmView(role=role, image=image, landmarks=landmarks))

    if not views or views[0].role != "front":
        raise PipelineError("FRONT_IMAGE_REQUIRED", "정면 이미지가 필요합니다.")
    return views


def fit_views(
    model: GnmModel,
    views: list[GnmView],
    is_canceled: Callable[[], bool] = lambda: False,
) -> GnmFit:
    vertex_ids, landmark_ids = _surface_landmarks()
    count = len(views)
    center = torch.tensor(model.head_center, dtype=torch.float32)
    template = model.template[vertex_ids] - center
    identity_basis = model.identity_basis[:, vertex_ids].flatten(1)
    expression_basis = model.expression_basis[:, vertex_ids].flatten(1)

    sizes = torch.tensor([v.landmarks.face_size for v in views], dtype=torch.float32)
    targets = torch.stack(
        [
            torch.tensor(v.landmarks.points[landmark_ids], dtype=torch.float32)
            for v in views
        ]
    )
    sigmas = torch.stack(
        [
            torch.tensor(v.landmarks.sigmas[landmark_ids], dtype=torch.float32)
            for v in views
        ]
    )
    relative_sigmas = sigmas / sizes[:, None] + SIGMA_FLOOR
    weights = (SIGMA_FLOOR / relative_sigmas) ** 2

    def check_cancel(step: int) -> None:
        if step % CANCEL_CHECK_EVERY == 0 and is_canceled():
            raise JobCanceled()

    def shape_points(identity: torch.Tensor, expressions: torch.Tensor) -> torch.Tensor:
        offsets = identity @ identity_basis + expressions @ expression_basis
        return template + offsets.view(count, -1, 3)

    def residuals(points: torch.Tensor, camera: list[torch.Tensor]) -> torch.Tensor:
        rotvecs, shifts, log_scales, log_perspectives = camera
        projected = torch.stack(
            [
                _project(
                    points[i] @ _rotation(rotvecs[i]).T,
                    shifts[i] * sizes[i],
                    log_scales[i],
                    log_perspectives[i],
                )
                for i in range(count)
            ]
        )
        return (projected - targets) / sizes[:, None, None]

    def data_loss(points: torch.Tensor, camera: list[torch.Tensor]) -> torch.Tensor:
        squared = residuals(points, camera).square().sum(dim=2) / SIGMA_FLOOR**2
        return (squared * weights).mean(dim=1)  # (views,)

    # --- 1단계: 평균 얼굴로 자세·카메라 정렬 (비정면은 yaw 다중 시작) ---
    neutral = template.expand(count, -1, -1)
    best_loss = torch.full((count,), float("inf"))
    best: Optional[list[torch.Tensor]] = None

    for yaw in YAW_CANDIDATES:
        camera = [
            torch.tensor([[0.0, yaw, 0.0]] * count),
            targets.mean(dim=1) / sizes[:, None],
            torch.log(sizes / float((template[:, 1].max() - template[:, 1].min()))),
            torch.full((count,), float(np.log(PERSPECTIVE_INIT))),
        ]
        for tensor in camera[:3]:
            tensor.requires_grad_(True)
        optimizer = torch.optim.Adam(camera[:3], lr=0.03)

        for step in range(RIGID_ITERS):
            check_cancel(step)
            optimizer.zero_grad()
            data_loss(neutral, camera).sum().backward()
            optimizer.step()

        with torch.no_grad():
            final = data_loss(neutral, camera)
            if best is None:
                best = [tensor.detach().clone() for tensor in camera]
                best_loss = final
            else:
                better = final < best_loss
                for kept, tensor in zip(best, camera):
                    kept[better] = tensor.detach()[better]
                best_loss = torch.minimum(best_loss, final)

    assert best is not None

    # --- 2단계: 공유 identity + 사진별 표정·자세·원근 동시 최적화 ---
    camera = [tensor.requires_grad_(True) for tensor in best]
    identity = torch.zeros(identity_basis.shape[0], requires_grad=True)
    expressions = torch.zeros(count, expression_basis.shape[0], requires_grad=True)
    optimizer = torch.optim.Adam(
        [
            {"params": camera[:3], "lr": 0.01},
            {"params": [camera[3]], "lr": 0.02},
            {"params": [identity, expressions], "lr": 0.03},
        ]
    )
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimizer, FULL_ITERS, eta_min=1e-4
    )
    log_init = float(np.log(PERSPECTIVE_INIT))

    for step in range(FULL_ITERS):
        check_cancel(step)
        optimizer.zero_grad()
        perspective_prior = ((camera[3] - log_init) / PERSPECTIVE_LOG_STD).square()
        loss = (
            data_loss(shape_points(identity, expressions), camera).sum()
            + W_IDENTITY * identity.square().sum()
            + W_EXPRESSION * expressions.square().sum()
            + W_PERSPECTIVE * perspective_prior.sum()
        )
        loss.backward()
        optimizer.step()
        schedule.step()
        with torch.no_grad():
            camera[3].clamp_(max=float(np.log(PERSPECTIVE_MAX)))

    with torch.no_grad():
        error = residuals(shape_points(identity, expressions), camera).norm(dim=2).mean()

    rotvecs, shifts, log_scales, log_perspectives = [t.detach() for t in camera]
    return GnmFit(
        identity=identity.detach(),
        expressions=expressions.detach(),
        rotvecs=rotvecs,
        translations=shifts * sizes[:, None],
        log_scales=log_scales,
        log_perspectives=log_perspectives,
        residual=float(error),
    )


@lru_cache(maxsize=1)
def _surface_landmarks() -> tuple[np.ndarray, np.ndarray]:
    """(모델 정점 id, landmark 배열 id). 혀·치아·안구 점은 제외한다."""
    model = load_gnm_model()
    vertex_ids = np.asarray(load_landmark_vertex_indices(), dtype=np.int64)
    usable = model.groups["skin_exterior"][vertex_ids]
    return vertex_ids[usable], np.nonzero(usable)[0]


def _project(
    posed: torch.Tensor,
    translation: torch.Tensor,
    log_scale: torch.Tensor,
    log_perspective: torch.Tensor,
) -> torch.Tensor:
    """머리 중심 깊이를 기준으로 한 원근 투영. k→0이면 직교 투영이 된다."""
    depth = 1.0 - torch.exp(log_perspective) * posed[:, 2]
    xy = torch.stack([posed[:, 0], -posed[:, 1]], dim=1)
    return torch.exp(log_scale) * xy / depth[:, None] + translation


def _rotation(rotvec: torch.Tensor) -> torch.Tensor:
    zero = torch.zeros((), dtype=rotvec.dtype)
    x, y, z = rotvec
    skew = torch.stack(
        [
            torch.stack([zero, -z, y]),
            torch.stack([z, zero, -x]),
            torch.stack([-y, x, zero]),
        ]
    )
    return torch.linalg.matrix_exp(skew)


# ---------------------------------------------------------------- 메쉬 구성


def build_gnm_head_mesh(
    view_paths: dict[str, Path],
    is_canceled: Callable[[], bool] = lambda: False,
) -> trimesh.Scene:
    """사진들로 head(+hair) 씬을 만든다. FLAME 경로와 같은 출력 계약을 따른다."""
    views = collect_views(view_paths)
    model = load_gnm_model()
    fit = fit_views(model, views, is_canceled)

    if is_canceled():
        raise JobCanceled()

    with torch.no_grad():
        neutral = model.vertices(fit.identity, fit.expressions[0]).numpy()

    masks = [_segment(view.image) for view in views]
    hair_mask = masks[0].hair if masks[0] is not None else None
    hair_color = None
    if hair_mask is not None and hair_mask.any():
        hair_color = np.asarray(views[0].image, dtype=np.float64)[hair_mask].mean(axis=0)

    head = _build_head(model, fit, views, masks, neutral, hair_color)

    if is_canceled():
        raise JobCanceled()

    hair, hair_style = None, None
    if hair_color is not None and config.hair_mode != "none":
        style, bangs = classify_hair_style(hair_mask, masks[0].face)
        hair = build_hair_preset(
            head_verts=neutral,
            flame_masks=_hair_anchor_masks(),
            style=style,
            bangs=bangs,
            hair_color=hair_color,
        )
        hair_style = style if hair is not None else None

    scene = trimesh.Scene()
    scene.add_geometry(head, geom_name="head")
    if hair is not None:
        scene.add_geometry(hair, geom_name="hair")

    scene.metadata["engine"] = "gnm"
    scene.metadata["views_used"] = [view.role for view in views]
    scene.metadata["landmark_residual"] = fit.residual
    scene.metadata["shape_norm"] = float(fit.identity.norm())
    scene.metadata["expression_norm"] = float(fit.expressions[0].norm())
    scene.metadata["perspective"] = fit.log_perspectives.exp().tolist()
    scene.metadata["hair_shell"] = hair is not None
    scene.metadata["hair_mode"] = config.hair_mode
    scene.metadata["hair_style"] = hair_style
    return scene


@dataclass
class _ViewMasks:
    hair: np.ndarray
    face: np.ndarray
    confidence: np.ndarray  # (H, W) 0~1. 머리카락∪피부 안쪽일수록 1
    skin_confidence: np.ndarray  # (H, W) 0~1. 피부만
    neck_color: Optional[np.ndarray]  # (3,) 몸 피부 중앙값


def _segment(image: Image.Image) -> Optional[_ViewMasks]:
    """segmentation 실패는 치명적이지 않다 — 마스크 없이 진행한다."""
    try:
        masks = segment_masks(
            image, (CATEGORY_HAIR, CATEGORY_BODY_SKIN, CATEGORY_FACE_SKIN)
        )
    except PipelineError:
        return None

    hair, body, face = (
        masks[c] for c in (CATEGORY_HAIR, CATEGORY_BODY_SKIN, CATEGORY_FACE_SKIN)
    )
    feather = max(image.width, image.height) * MASK_FEATHER_RATIO

    def soften(mask: np.ndarray) -> np.ndarray:
        # 경계 픽셀에는 옷·배경색이 섞여 있어 가장 바깥은 0으로 둔다
        distance = ndimage.distance_transform_edt(mask)
        return np.clip((distance - 2.0) / feather, 0.0, 1.0)

    neck = body if body.mean() > MIN_NECK_RATIO else face
    neck_color = None
    if neck.any():
        neck_color = np.median(np.asarray(image, dtype=np.float64)[neck], axis=0)

    return _ViewMasks(
        hair=clean_mask(hair),
        face=face,
        confidence=soften(hair | body | face),
        skin_confidence=soften(body | face),
        neck_color=neck_color,
    )


def _build_head(
    model: GnmModel,
    fit: GnmFit,
    views: list[GnmView],
    masks: list[Optional[_ViewMasks]],
    neutral: np.ndarray,
    hair_color: Optional[np.ndarray],
) -> trimesh.Trimesh:
    atlas = _uv_atlas()
    center = torch.tensor(model.head_center, dtype=torch.float32)
    skin_reference: Optional[np.ndarray] = None
    bake_views = []

    for index, view in enumerate(views):
        with torch.no_grad():
            vertices = model.vertices(fit.identity, fit.expressions[index])
            projected, posed = fit.project(vertices, index, center)

        pixels = np.asarray(view.image, dtype=np.float32)
        mask = masks[index]
        gain = None
        if mask is not None and mask.face.any():
            skin = np.median(pixels[mask.face], axis=0)
            if skin_reference is None:
                skin_reference = skin
            else:
                gain = np.clip(skin_reference / np.maximum(skin, 1.0), 0.7, 1.4)

        bake_views.append(
            {
                "role": view.role,
                "image": pixels,
                "width": view.image.width,
                "height": view.image.height,
                "posed_verts": posed.numpy(),
                "projected_px": projected.numpy(),
                "confidence": mask.confidence if mask is not None else None,
                "skin_confidence": mask.skin_confidence if mask is not None else None,
                "fill_only": index > 0,
                "color_gain": gain,
            }
        )

    regions = _hair_anchor_masks()
    neck_faces = np.isin(model.faces, regions["below_jaw"]).all(axis=1)
    scalp_faces = np.isin(model.faces, regions["scalp"]).all(axis=1) & ~neck_faces
    # 0 피부, 1 두피, 2~ 입안 부위. 서로 다른 부위 사이로는 색을 퍼뜨리지 않는다
    parts = scalp_faces.astype(np.int64)
    mouth_parts: dict[str, np.ndarray] = {}
    for label, name in enumerate(MOUTH_COLORS, start=2):
        mouth_parts[name] = model.groups[name][model.faces].any(axis=1) & (parts < 2)
        parts[mouth_parts[name]] = label
    mouth_faces = parts >= 2
    front = masks[0]
    fill = None
    skin_brightness = float(skin_reference.mean()) if skin_reference is not None else 150.0
    if front is not None and front.neck_color is not None:
        base = np.tile(front.neck_color, (len(model.faces), 1))
        if hair_color is not None:
            base[scalp_faces] = hair_color
        for name, faces in mouth_parts.items():
            base[faces] = skin_brightness * MOUTH_COLORS[name]

        def fill(colors: np.ndarray, weights: np.ndarray) -> np.ndarray:
            return _diffuse_face_colors(model.faces, parts, colors, weights, base)

    texture = bake_multiview_texture(
        atlas,
        model.faces,
        bake_views,
        tex_size=TEXTURE_SIZE,
        override_face_mask=~model.groups["eyes"][model.faces].any(axis=1),
        override_color=fill,
        # 목·두피는 옷깃·머리카락 경계가 섞이기 쉬워 확실히 본 텍셀만 그대로 쓴다
        override_weight=np.where(neck_faces | scalp_faces | mouth_faces, 0.3, 0.05),
        skin_only_faces=neck_faces,
        depth_eps=np.where(mouth_faces, 0.001, ZBUFFER_EPS),
    )

    vertices = neutral[atlas.vmapping]
    material = trimesh.visual.material.PBRMaterial(
        baseColorTexture=texture, metallicFactor=0.0, roughnessFactor=0.85
    )
    return trimesh.Trimesh(
        vertices=vertices,
        faces=atlas.faces,
        visual=trimesh.visual.texture.TextureVisuals(uv=atlas.uvs, material=material),
        process=False,
    )


def _diffuse_face_colors(
    faces: np.ndarray,
    parts: np.ndarray,
    colors: np.ndarray,
    weights: np.ndarray,
    base: np.ndarray,
) -> np.ndarray:
    """관측된 색을 메쉬 표면을 따라 퍼뜨려 안 보이는 곳의 색을 정한다.

    관측에서 멀어질수록 base(목 피부색·머리색 등)로 수렴한다. parts 값이 다른
    삼각형 사이로는 퍼뜨리지 않는다.
    """
    adjacency = trimesh.graph.face_adjacency(faces)
    adjacency = adjacency[parts[adjacency[:, 0]] == parts[adjacency[:, 1]]]
    count = len(faces)
    rows = np.concatenate([adjacency[:, 0], adjacency[:, 1]])
    cols = np.concatenate([adjacency[:, 1], adjacency[:, 0]])
    links = sparse.csr_matrix((np.ones(rows.size), (rows, cols)), shape=(count, count))
    degree = np.asarray(links.sum(axis=1)).ravel()
    system = sparse.diags(degree + weights + DIFFUSION_BASE_PULL) - links
    target = colors * weights[:, None] + base * DIFFUSION_BASE_PULL
    return np.clip(splu(system.tocsc()).solve(target), 0.0, 255.0)


@lru_cache(maxsize=1)
def _uv_atlas() -> UVAtlas:
    """토폴로지가 고정이라 평균 얼굴로 한 번만 펼쳐 재사용한다."""
    model = load_gnm_model()
    return generate_uv_atlas(model.template.numpy(), model.faces)


@lru_cache(maxsize=1)
def _hair_anchor_masks() -> dict[str, np.ndarray]:
    """헤어 프리셋이 요구하는 FLAME식 영역(정점 id)을 GNM 평균 얼굴에서 정의한다.

    좌표는 눈 높이를 0, 정수리를 1로 정규화한 값이다. z는 두 모델의 코끝이
    같은 위치에 오도록 맞춘 뒤 FLAME 마스크의 범위를 옮겨 적었다.
    """
    model = load_gnm_model()
    template = model.template.numpy()
    eye_y = float(template[model.groups["irises"], 1].mean())
    unit = float(template[:, 1].max()) - eye_y
    x = template[:, 0] / unit
    y = (template[:, 1] - eye_y) / unit
    z = (template[:, 2] - template[:, 2].max()) / unit + 0.69

    skin = model.groups["skin_exterior"]
    face = model.groups["hockey_mask"] & skin
    ears = model.groups["ears"]
    # 옆머리 헤어라인: 이마 끝(y=0.6)에서 귀 앞(y=0)까지 비스듬히 뒤로 간다
    hairline_z = -0.32 + np.clip(y / 0.6, 0.0, 1.0) * 0.62
    scalp = (y > 0.6) | ((y > 0) & (z < hairline_z)) | ((y > -1.1) & (z < -0.66))

    regions = {
        "scalp": skin & scalp & ~face & ~ears,
        "forehead": skin & (y > 0.08) & (y < 0.61) & (np.abs(x) < 0.6) & (z > 0.1),
        "face": face,
        "left_ear": ears & (x > 0),
        "right_ear": ears & (x < 0),
        # 턱 아래 전부 (목·어깨). 목덜미 위쪽은 두피로 남긴다
        "below_jaw": skin & ~face & (y < np.where(z < -0.5, -1.1, -0.95)),
        "neck": skin & (y > -1.74) & (y < -0.74) & ~face,
    }
    return {name: np.nonzero(mask)[0] for name, mask in regions.items()}

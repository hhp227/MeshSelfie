"""Google GNM Head v4 형상 모델의 최소 PyTorch 구현 (Apache-2.0 자산).

공식 google-gnm 패키지는 TensorFlow·JAX·Jupyter를 필수로 요구해 worker 이미지가
수 GB 커진다. 형상 모델 자체는 선형 기저라 여기서 직접 계산한다:

    V = T + Σ β_i·I_i + Σ ψ_j·E_j

목·머리·안구 관절은 회전시키지 않는다. 머리 자세는 뷰별 카메라 회전이 흡수하고
출력은 항상 정면을 보는 중립 자세이므로 skinning과 pose corrective가 필요 없다.
"""

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import torch

from app.pipeline.gnm_assets import ensure_gnm_model

# 화면에 보이지 않는 내부 지오메트리. GLB와 텍스처 베이크에서 제외한다.
INTERNAL_GROUPS = ("mouth_sock", "teeth", "gums", "tongue")


@dataclass
class GnmModel:
    """외부 표면 정점만 남긴 모델. 모든 인덱스는 남긴 정점 기준이다."""

    template: torch.Tensor  # (V, 3)
    identity_basis: torch.Tensor  # (I, V, 3)
    expression_basis: torch.Tensor  # (E, V, 3)
    faces: np.ndarray  # (F, 3)
    head_center: np.ndarray  # (3,) 뷰 회전 중심
    groups: dict[str, np.ndarray]  # 이름 → (V,) bool
    compact_index: np.ndarray  # (원본 V,) 원본 정점 → 남긴 정점, 제거됐으면 -1

    def vertices(
        self,
        identity: torch.Tensor,
        expression: torch.Tensor,
    ) -> torch.Tensor:
        return (
            self.template
            + torch.tensordot(identity, self.identity_basis, dims=1)
            + torch.tensordot(expression, self.expression_basis, dims=1)
        )


@lru_cache(maxsize=1)
def load_gnm_model() -> GnmModel:
    with np.load(ensure_gnm_model(), allow_pickle=False) as data:
        names = [str(name) for name in data["vertex_group_names"]]
        weights = data["vertex_groups"]
        internal = np.zeros(weights.shape[1], dtype=bool)
        for name in INTERNAL_GROUPS:
            internal |= weights[names.index(name)] > 0.5

        triangles = data["triangles"].astype(np.int64)
        triangles = triangles[~internal[triangles].any(axis=1)]
        kept = np.unique(triangles)
        compact_index = np.full(weights.shape[1], -1, dtype=np.int64)
        compact_index[kept] = np.arange(kept.size)

        head_joint = [str(name) for name in data["joint_names"]].index("head")

        # 치아 형상은 닫힌 입 사진에서 관측되지 않으므로 기저에서 뺀다.
        identity_names = [str(name) for name in data["identity_names"]]
        shape_ids = [i for i, name in enumerate(identity_names) if "teeth" not in name.lower()]

        return GnmModel(
            template=torch.from_numpy(data["template_vertex_positions"][kept]),
            identity_basis=torch.from_numpy(data["vertex_identity_basis"][shape_ids][:, kept]),
            expression_basis=torch.from_numpy(data["expression_basis"][:, kept]),
            faces=compact_index[triangles],
            head_center=data["template_joint_positions"][head_joint].astype(np.float64),
            groups={name: weights[i, kept] > 0.5 for i, name in enumerate(names)},
            compact_index=compact_index,
        )

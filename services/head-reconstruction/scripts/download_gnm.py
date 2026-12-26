"""GNM 자산을 models/gnm/에 미리 내려받는다 (배포 이미지에 포함시키는 용도).

사용 예:
    python scripts/download_gnm.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.pipeline.gnm_assets import (  # noqa: E402
    ensure_gnm_model,
    ensure_landmark_model,
    load_landmark_vertex_indices,
)


def main() -> None:
    for path in (ensure_gnm_model(), ensure_landmark_model()):
        print(f"{path} ({path.stat().st_size:,} bytes)")
    print(f"landmark {len(load_landmark_vertex_indices())}개")


if __name__ == "__main__":
    main()

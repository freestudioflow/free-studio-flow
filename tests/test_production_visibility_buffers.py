import json

import pytest
from PIL import Image

from fsf.production.contracts import ProductionError
from fsf.production.visibility_buffers import verify_visibility_controls

np = pytest.importorskip("numpy")


def test_visibility_preflight_rejects_gaps_and_invalid_depth(tmp_path):
    def export(start, distance):
        path = tmp_path / str(start)
        path.mkdir()
        manifest = {"range": [start, start + 1], "fps": 24, "size": [2, 2],
                    "ids": {"pilot": 1}, "equipment_id": 2, "depth_unit": "m_ray_distance"}
        (path / "manifest.json").write_text(json.dumps(manifest))
        np.savez(path / f"{start:06d}.npz", ids=np.ones((2, 2), dtype=np.uint8),
                 depth=np.full((2, 2), distance, dtype=np.float32))
        Image.new("RGB", (4, 4)).save(path / f"{start:06d}.png")
        return path

    head = export(0, 2)
    tail = export(1, 3)
    invalid = export(2, np.inf)
    assert verify_visibility_controls([head, tail], frame_count=2)["frames"] == 2
    with pytest.raises(ProductionError, match="VISIBILITY_CONTROL_RANGE"):
        verify_visibility_controls([head, invalid], frame_count=3)
    with pytest.raises(ProductionError, match="VISIBILITY_BUFFER_INVALID"):
        verify_visibility_controls([head, tail, invalid], frame_count=3)

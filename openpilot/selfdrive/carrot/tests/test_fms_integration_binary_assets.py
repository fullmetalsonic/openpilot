"""Bundled PNG bytes survive first reconstruction and repeated helper runs."""
import hashlib
import json
from pathlib import Path
import runpy

import pytest


ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("image_name", ["sorento_park_p.png", "sorento_reverse_r_top.png"])
def test_binary_image_reconstruction_is_lossless_and_idempotent(tmp_path, image_name):
  helper = runpy.run_path(str(ROOT / ".github/scripts/apply_carrot_user_patches.py"))
  relative = f"openpilot/selfdrive/carrot/cluster/assets/images/{image_name}"
  image = (ROOT / relative).read_bytes()
  digest = hashlib.sha256(image).hexdigest()
  (tmp_path / "image.blob").write_bytes(image)
  manifest = tmp_path / "manifest.json"
  manifest.write_text(json.dumps({
    "format": 1, "upstream": json.loads((ROOT / ".github/scripts/fms_integration_manifest.json").read_bytes())["upstream"],
    "operations": [{
      "path": relative, "before_sha256": None, "after_sha256": digest,
      "kind": "blob", "asset": "image.blob", "asset_sha256": digest, "binary": True,
    }],
  }), encoding="utf-8")
  target = tmp_path / "checkout"
  target.mkdir()
  assert helper["apply_integration"](target, manifest) == {"changed": 1, "verified": 1}
  assert (target / relative).read_bytes() == image
  assert helper["apply_integration"](target, manifest) == {"changed": 0, "verified": 1}
  assert (target / relative).read_bytes() == image

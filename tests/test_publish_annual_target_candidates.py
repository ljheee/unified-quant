"""Annual target publication preserves the frozen top-20 policy and lineage."""

from __future__ import annotations

import hashlib
import json

import pandas as pd
from scripts.publish_annual_target_candidates import _read_report


def test_candidate_reader_uses_report_identity(tmp_path):
    report = {
        "kind": "annual_builder_target_candidate_diagnostic",
        "target_artifact": {
            "path": "targets.parquet",
            "rows": 9760,
            "sha256": "0" * 64,
        },
    }
    frame = pd.DataFrame({
        "model": ["qlib_linear"] * 9760,
        "date": ["2023-01-03"] * 9760,
        "instrument": [f"{index:06d}.XSHE" for index in range(9760)],
        "target_weight": [0.0] * 9760,
    })
    frame.to_parquet(tmp_path / "targets.parquet", index=False)
    (tmp_path / "candidates.json").write_text(json.dumps(report), encoding="utf-8")
    try:
        _read_report(tmp_path / "candidates.json")
    except Exception as exc:
        assert "checksum" in str(exc)
    else:
        raise AssertionError("unpinned candidate report was accepted")

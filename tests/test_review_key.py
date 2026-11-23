from __future__ import annotations

import json
import subprocess
import sys


def test_test_reviewer_keys_have_process_local_paths():
    script = (
        "import json, stat; "
        "from tests.review_key import REVIEWER_PRIVATE_KEY, REVIEWER_V3_PRIVATE_KEY; "
        "print(json.dumps({"
        "'paths': [str(REVIEWER_PRIVATE_KEY), str(REVIEWER_V3_PRIVATE_KEY)], "
        "'modes': [stat.S_IMODE(path.stat().st_mode) "
        "for path in (REVIEWER_PRIVATE_KEY, REVIEWER_V3_PRIVATE_KEY)]}))"
    )
    runs = [
        json.loads(subprocess.run(
            [sys.executable, "-c", script], check=True, capture_output=True, text=True,
        ).stdout)
        for _ in range(2)
    ]
    assert set(runs[0]["paths"]).isdisjoint(runs[1]["paths"])
    assert runs[0]["modes"] == runs[1]["modes"] == [0o600, 0o600]

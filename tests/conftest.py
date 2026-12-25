# SPDX-License-Identifier: Apache-2.0
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ARCA_SPEC = Path(os.environ.get("ARCA_SPEC", ROOT.parent / "arca-spec"))
sys.path[:0] = [str(ROOT / "src"), str(ARCA_SPEC / "tools")]


@pytest.fixture(scope="session")
def arca_spec() -> Path:
    if not (ARCA_SPEC / "schemas" / "0.1" / "manifest.schema.json").is_file():
        pytest.skip("set ARCA_SPEC to a checkout of arca-spec")
    return ARCA_SPEC

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["TITAN_LLM"] = "rules"          # deterministic: never call the API from tests
os.environ.pop("ANTHROPIC_API_KEY", None)

from titan import config as config_mod, db  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture
def cfg():
    c = config_mod.load(ROOT / "config.yaml", env_path=FIXTURES / "nonexistent.env", force=True)
    c["outreach"]["sending_paused"] = False     # the pause switch has its own tests; everything else tests the engine running
    c["outreach"]["second_read"]["enabled"] = False   # the second reader has its own tests (tests/test_second_read.py)
    c["commercial"]["review"]["forward_to_rodrigo"] = True   # off since 2026-11-18; the forward has its own tests, and one for "off"
    c["distress"]["gate_outreach"] = False    # the distress gate has its own tests (tests/test_distress.py)
    c["condition"]["gate_outreach"] = False   # the photo gate has its own tests (tests/test_condition.py)
    c["comps"]["tuning_file"] = str(FIXTURES / "nonexistent_tuning.json")   # the Mac's live data/comps_tuning.json must not change test results
    return c


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.init_db(c)
    yield c
    c.close()


@pytest.fixture
def loaded(conn, cfg):
    """DB with the fixture listings ingested, scored, valued, ranked."""
    from titan.ingest.pipeline import ingest
    from titan.scoring import run_scoring
    from titan.valuation import run_valuation
    import json
    ingest(conn, cfg, fixture=FIXTURES / "listings_sample.json")
    run_scoring(conn, cfg, llm=None)
    comps = json.loads((FIXTURES / "sold_comps_sample.json").read_text())
    run_valuation(conn, cfg, comps_fn=lambda p: comps)
    return conn

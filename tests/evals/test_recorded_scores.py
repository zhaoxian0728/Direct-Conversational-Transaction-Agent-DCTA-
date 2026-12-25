"""The published live scores come out of the recordings, with no API call.

A recording is found by the whole request: prompt file, answer form (its docstrings too), settings and messages. If this test fails after a
change that was only meant to tidy up, something the models are sent has changed, and the recorded answers no longer fit.
"""
import pytest

from backend.shared import config
from evals import agents, run
from evals.budget import no_calls


@pytest.mark.parametrize("suite,passed,scored", [("shield", 56, 60), ("blind", 32, 36), ("names", 15, 16), ("robustness", 14, 17), ("semantic", 23, 25)])
def test_published_scores_come_from_the_recordings(suite, passed, scored):
    with run._settings("replay", config.PARSER_MODEL):
        got = agents.run_suite(suite, run.agent_flow.Clients(no_calls(), no_calls(), no_calls()))
    status = [c.status for c in got.cases]
    assert (status.count("passed"), status.count("passed") + status.count("failed")) == (passed, scored)

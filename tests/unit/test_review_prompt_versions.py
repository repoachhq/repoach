"""Pin the prompt versions used by the reviewer roles."""

from repoach.review.refuter import _PERSONA
from repoach.review.reviewer import Architect, Sentinel


def test_reviewers_load_bumped_prompt_versions() -> None:
    assert Architect.persona_filename == "architect_0.5.2.md"
    assert Sentinel.persona_filename == "sentinel_0.4.4.md"
    assert _PERSONA == "refuter_0.3.1.md"

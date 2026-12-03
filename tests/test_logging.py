"""The outcome log: what it keeps, how it is stored, and the .env permission check."""

import json
import logging
import stat
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

import config
from config import env_file_warning
from graph import create_outcome_log_handler, record_outcome


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_the_log_rotates_and_every_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "erp_agent.log"
    path.write_text("an older log, created readable by everyone\n")
    path.chmod(0o644)
    handler = create_outcome_log_handler(path, max_bytes=200, backups=2)
    log = logging.getLogger("test-rotation")
    log.addHandler(handler)
    try:
        for i in range(30):
            log.warning("line %s %s", i, "x" * 40)
    finally:
        log.removeHandler(handler)
        handler.close()

    files = sorted(tmp_path.iterdir())
    assert [f.name for f in files] == ["erp_agent.log", "erp_agent.log.1", "erp_agent.log.2"]
    assert all(f.stat().st_size <= 200 for f in files)
    assert [_mode(f) for f in files] == [0o600] * 3


def test_outcome_lines_keep_what_reproduces_a_problem_and_drop_customer_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="erp_agent")

    record_outcome(
        {
            "messages": [HumanMessage(content="Cancel order 7.")],
            "request_type": "action",
            "generated_sql": None,
            "approval_status": "approved",
            "answer": "Atlas Retail's order of 3,345.80 is cancelled.",
            "action_results": [
                {"id": 7, "status": "cancelled", "cancellation_reason": "Moving to Rabat"}
            ],
            "error": None,
        }
    )

    line = caplog.messages[-1]
    assert json.loads(line)["action_results"] == [{"id": 7}]
    assert "answer" not in json.loads(line)
    for private in ("Atlas Retail", "3,345.80", "Moving to Rabat"):
        assert private not in line


@pytest.mark.parametrize("mode, warns", [(0o644, True), (0o640, True), (0o604, True), (0o600, False), (0o400, False)])
def test_a_readable_env_file_is_reported(tmp_path: Path, mode: int, warns: bool) -> None:
    env = tmp_path / ".env"
    env.write_text("GROQ_API_KEY=x\n")
    env.chmod(mode)

    message = env_file_warning(env)

    assert (message is not None) is warns
    if warns:
        assert "chmod 600" in message


def test_a_missing_env_file_is_not_reported(tmp_path: Path) -> None:
    assert env_file_warning(tmp_path / ".env") is None


def test_tests_never_write_to_the_real_outcome_log() -> None:
    assert config.OUTCOME_LOG_FILE != config.BASE_DIR / "erp_agent.log"

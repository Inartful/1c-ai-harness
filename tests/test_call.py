"""Tests for `harness call` (COMConnector module calls) without a real platform."""

import base64
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from harness.errors import ConfigError
from harness.services.call import run_call
from harness.system.runner import CommandResult


class _Runner:
    def __init__(self, stdout: str = "", stderr: str = "", code: int = 0) -> None:
        self.stdout, self.stderr, self.code = stdout, stderr, code
        self.argv: list[str] = []
        self.stdin = ""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        cwd: Path | None = None,
        check: bool = True,
        input_text: str | None = None,
    ) -> CommandResult:
        self.argv = list(argv)
        self.stdin = input_text or ""
        return CommandResult(
            argv=tuple(argv),
            returncode=self.code,
            stdout=self.stdout,
            stderr=self.stderr,
            duration_s=0.5,
        )


def _config(runner: _Runner) -> dict[str, object]:
    first = runner.stdin.split("\n", 1)[0]
    return json.loads(base64.b64decode(first).decode("utf-8"))  # type: ignore[no-any-return]


def test_call_sends_target_args_and_saves_spreadsheets(tmp_path: Path) -> None:
    doc = base64.b64encode(b"report text").decode()
    out = {"result": {"Таблица": {"$file": doc, "ext": "txt"}, "Сообщения": ["a"], "Н": 5}}
    runner = _Runner(stdout="noise " + json.dumps(out, ensure_ascii=False))
    res = run_call(
        "Модуль.Сформировать",
        [{"Начало": "2026-01-01"}, True],
        out_dir=tmp_path,
        fmt="txt",
        file_path=tmp_path / "ib",
        usr="u",
        pwd="p",
        runner=runner,
    )
    cfg = _config(runner)
    assert cfg["path"] == ["Модуль"]
    assert cfg["function"] == "Сформировать"
    assert cfg["args"] == [{"Начало": "2026-01-01"}, True]
    assert cfg["format"] == "TXT"
    assert cfg["file"] == str((tmp_path / "ib").resolve())
    assert runner.argv[0] == "powershell"  # local base: no SSH even if ONEC_SSH is set
    saved = tmp_path / "Таблица.txt"
    assert saved.read_bytes() == b"report text"
    assert res.files == [saved]
    assert isinstance(res.result, dict)
    assert res.result["Таблица"] == str(saved)
    assert res.result["Н"] == 5
    # The long script travels in stdin, the command line only carries a short loader.
    assert len(" ".join(runner.argv)) < 4000


def test_call_cluster_goes_over_ssh(tmp_path: Path) -> None:
    runner = _Runner(stdout='{"result": null}')
    run_call("М.Ф", [], out_dir=tmp_path, server="s", ref="r", ssh="me@host", runner=runner)
    assert runner.argv[:1] == ["ssh"]
    assert "me@host" in runner.argv


def test_call_reports_1c_error(tmp_path: Path) -> None:
    runner = _Runner(stderr="1C_CALL_ERROR: Поле объекта не обнаружено\n", code=3)
    with pytest.raises(ConfigError, match="Поле объекта не обнаружено"):
        run_call("М.Ф", [], out_dir=tmp_path, file_path=tmp_path, runner=runner)


@pytest.mark.parametrize(
    ("target", "fmt", "message"),
    [("Функция", "xlsx", "Module.Function"), ("М.Ф", "doc", "unknown format")],
)
def test_call_validates_input(tmp_path: Path, target: str, fmt: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        run_call(target, [], out_dir=tmp_path, fmt=fmt, file_path=tmp_path, runner=_Runner())

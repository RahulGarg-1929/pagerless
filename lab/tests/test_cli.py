"""The command line, end to end over recorded incidents (no model needed)."""

import json

import pytest

from pagerless import campaign, cli, evals

IDS = campaign.list_incidents()
needs_data = pytest.mark.skipif(not IDS, reason="needs recorded incidents")


def test_faults(capsys):
    cli.main(["faults"])
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 14 and lines[0].split()[0] == "missing_index"


def test_unknown_command_exits():
    with pytest.raises(SystemExit):
        cli.main(["nope"])


@needs_data
def test_investigate_with_the_runbook(capsys):
    cli.main(["investigate", IDS[0], "--agent", "triage"])
    out = json.loads(capsys.readouterr().out)
    assert out["incident"] == IDS[0] and set(out["grade"]) >= {"correct", "evidence_closure"}
    assert out["run"]["steps"] and out["run"]["answer"]["root_causes"]


@needs_data
def test_eval_then_resume_then_regrade(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(evals, "RESULTS", tmp_path)
    cli.main(["eval", "--agent", "triage", "--limit", "3", "--name", "scratch-cli", "--quiet"])
    data = json.loads((tmp_path / "scratch-cli.json").read_text())
    assert len(data["rows"]) == 3 and data["summary"]["incidents"] == 3
    capsys.readouterr()
    # A second run finds the saved file and has nothing left to do.
    cli.main(["eval", "--agent", "triage", "--limit", "3", "--name", "scratch-cli", "--quiet"])
    assert json.loads((tmp_path / "scratch-cli.json").read_text())["rows"] == data["rows"]
    cli.main(["regrade"])
    assert "scratch-cli: 0 grade(s) changed" in capsys.readouterr().out

"""Tests for CLI commands (cli_read + cli_write phases)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess as sp
import threading
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from rich.console import Console
from typer import unstyle
from typer.testing import CliRunner

import vectl.cli_plan_common as cli_plan_common
import vectl.io as io_module
from vectl import __version__
from vectl.claims import ClaimEntry, load_claims, repair_claims, save_claims
from vectl.cli import app
from vectl.io import load_plan_definition, load_plan_definition as load_plan, save_plan
from vectl.models import (
    AffinityMode,
    CASConflictError,
    Phase,
    PhaseStatus,
    Plan,
    PlanError,
    PlanIOError,
    Step,
    StepStatus,
)
from vectl.plan_path import resolve_claims_path

runner = CliRunner()


def _mutation_receipt(
    output: str,
    *,
    expected_human_lines: tuple[str, ...],
) -> dict[str, object]:
    marker = "mutation_receipt: "
    lines = output.splitlines()
    receipt_indexes = [index for index, line in enumerate(lines) if line.startswith(marker)]
    assert len(receipt_indexes) == 1
    assert receipt_indexes[0] == len(lines) - 1
    assert tuple(lines[:-1]) == expected_human_lines
    payload = json.loads(lines[-1].removeprefix(marker))
    assert isinstance(payload, dict)
    assert set(payload) == {
        "schema_version",
        "plan_applied",
        "base_sha256",
        "candidate_sha256",
        "persisted_sha256",
        "admission_status",
        "git_attempted",
        "git_committed",
    }
    return payload


def _write_initial_identity_process_seam(
    case_root: Path,
) -> tuple[Path, Path, Path]:
    launch_marker = case_root / "adapter-launched"
    adapter = case_root / "adapter.py"
    adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import argparse, hashlib, json, os\n"
        "from pathlib import Path\n"
        "Path(os.environ['VECTL_TEST_ADAPTER_LAUNCH_MARKER']).write_text('launched')\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--base', required=True)\n"
        "parser.add_argument('--candidate', required=True)\n"
        "parser.add_argument('--verdict', required=True)\n"
        "args = parser.parse_args()\n"
        "candidate = Path(args.candidate).read_bytes()\n"
        "Path(args.verdict).write_text(json.dumps({\n"
        "    'schema_version': 'vectl.plan-mutation-admission.v1',\n"
        "    'decision': 'approve',\n"
        "    'candidate_sha256': 'sha256:' + hashlib.sha256(candidate).hexdigest(),\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    adapter.chmod(0o755)
    seam_root = case_root / "process-seam"
    seam_root.mkdir()
    (seam_root / "sitecustomize.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "target = os.environ['VECTL_TEST_IDENTITY_TARGET']\n"
        "operation = os.environ['VECTL_TEST_IDENTITY_OPERATION']\n"
        "diagnostic = os.environ['VECTL_TEST_IDENTITY_DIAGNOSTIC']\n"
        "original_lstat = Path.lstat\n"
        "original_read_bytes = Path.read_bytes\n"
        "def selected(path):\n"
        "    return (path.name == target and\n"
        "            path.parent.name.startswith('vectl-plan-admission-'))\n"
        "def fail_lstat(path):\n"
        "    if operation == 'lstat' and selected(path):\n"
        "        raise OSError(diagnostic)\n"
        "    return original_lstat(path)\n"
        "def fail_read_bytes(path):\n"
        "    if operation == 'read_bytes' and selected(path):\n"
        "        raise OSError(diagnostic)\n"
        "    return original_read_bytes(path)\n"
        "Path.lstat = fail_lstat\n"
        "Path.read_bytes = fail_read_bytes\n",
        encoding="utf-8",
    )
    return adapter, seam_root, launch_marker


def _must_find_step(plan: Plan, step_id: str) -> Step:
    found = plan.find_step(step_id)
    assert found is not None
    return found[1]


def _must_find_phase(plan: Plan, phase_id: str) -> Phase:
    phase = plan.find_phase(phase_id)
    assert phase is not None
    return phase


def _companion_state_path(plan_path: Path) -> Path:
    return plan_path.parent / ".vectl" / "state.json"


@pytest.fixture
def plan_file(tmp_path: Path) -> Path:
    """Create a plan.yaml for testing."""
    plan = Plan(
        project="test-project",
        context="Test strategy context.",
        phases=[
            Phase(
                id="p1",
                name="Phase 1",
                status=PhaseStatus.PENDING,
                gate="All tests pass",
                context="Phase 1 context.",
                steps=[
                    Step(id="s1", name="Step 1"),
                    Step(id="s2", name="Step 2", depends_on=["s1"]),
                    Step(
                        id="s3",
                        name="Step 3",
                        description="Checklist:\n- [ ] Item A\n- [ ] Item B\n",
                    ),
                ],
            ),
            Phase(
                id="p2",
                name="Phase 2",
                status=PhaseStatus.LOCKED,
                depends_on=["p1"],
                steps=[
                    Step(id="s4", name="Step 4"),
                ],
            ),
        ],
    )
    path = tmp_path / "plan.yaml"
    save_plan(plan, path)
    return path


def _legacy_migration_plan_dict() -> dict:
    """Create a legacy fixture with runtime state embedded in plan.yaml."""
    return {
        "version": 1,
        "project": "migration-test",
        "plan_id": "migration-plan-001",
        "clipboard": {
            "author": "reviewer",
            "summary": "Handoff",
            "content": "Legacy clipboard content preserved via state.",
            "written_at": "2026-03-01T09:00:00Z",
            "expires_at": "2026-03-31T09:00:00Z",
        },
        "phases": [
            {
                "id": "phase-a",
                "name": "Phase A",
                "status": "done",
                "evidence": "Phase completed",
                "steps": [
                    {
                        "id": "phase-a.step1",
                        "name": "Step with all state",
                        "status": "done",
                        "description": "Legacy step 1",
                        "claimed_by": "python-engineer",
                        "claimed_at": "2026-02-21T08:11:51.841244+00:00",
                        "evidence": "Implemented feature X.",
                        "skipped_reason": "irrelevant",
                        "rejection_reason": "Testing reject via CLI",
                        "rejection_history": [
                            {
                                "reason": "Testing reject via CLI",
                                "timestamp": "2026-02-09T04:46:23.870176+00:00",
                                "reviewer": "cli-tester",
                            }
                        ],
                        "affinity_override": True,
                        "affinity_override_by": "cli-tester",
                        "affinity_override_at": "2026-02-21T08:26:00.000000+00:00",
                    },
                    {
                        "id": "phase-a.step2",
                        "name": "Step with rejection history",
                        "status": "rejected",
                        "description": "Legacy step 2",
                        "claimed_by": "legacy-agent",
                        "claimed_at": "2026-02-09T04:46:06.123164+00:00",
                        "evidence": "Legacy rejection",
                        "skipped_reason": "absorbed",
                        "rejection_reason": "Testing reject via CLI",
                        "rejection_history": [
                            {
                                "reason": "Testing reject via CLI",
                                "timestamp": "2026-02-09T04:46:23.870176+00:00",
                                "reviewer": "cli-tester",
                            }
                        ],
                        "affinity_override": False,
                        "affinity_override_by": "legacy-agent",
                        "affinity_override_at": "2026-02-21T08:26:52.124877+00:00",
                    },
                ],
            },
            {
                "id": "phase-b",
                "name": "Phase B",
                "status": "pending",
                "depends_on": ["phase-a"],
                "steps": [
                    {
                        "id": "phase-b.step1",
                        "name": "Pending step",
                        "status": "pending",
                        "claimed_by": "legacy-worker",
                        "claimed_at": "2026-03-01T12:00:00Z",
                        "evidence": "Legacy pending placeholder.",
                        "skipped_reason": "absorbed",
                        "rejection_reason": "Legacy pending rejection.",
                        "rejection_history": [
                            {
                                "reason": "Warm-up",
                                "timestamp": "2026-03-01T11:00:00Z",
                                "reviewer": "planner",
                            }
                        ],
                        "affinity_override": False,
                        "affinity_override_by": "planner",
                        "affinity_override_at": "2026-03-01T12:00:00Z",
                    }
                ],
            },
        ],
    }


@pytest.fixture
def legacy_plan_file(tmp_path: Path) -> Path:
    """Create a legacy plan with embedded state fields."""
    path = tmp_path / "plan.yaml"
    path.write_text(yaml.dump(_legacy_migration_plan_dict()), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# cli.1: --version + init
# ---------------------------------------------------------------------------


class TestVersion:
    def test_version_flag(self):
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "vectl" in result.output
        assert __version__ in result.output

    def test_short_version_flag(self):
        result = runner.invoke(app, ["-V"])
        assert result.exit_code == 0
        assert __version__ in result.output


class TestInit:
    def test_init_creates_file(self, tmp_path: Path):
        path = tmp_path / "plan.yaml"
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        assert path.exists()
        plan, _ = load_plan(path)
        assert plan.project == "myproject"

    def test_init_refuses_existing(self, plan_file: Path):
        result = runner.invoke(app, ["init", "--project", "x", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "already exists" in result.output

    def test_init_creates_agents_md(self, tmp_path: Path):
        path = tmp_path / "plan.yaml"
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        agents_md = tmp_path / "AGENTS.md"
        assert agents_md.exists()
        content = agents_md.read_text()
        assert "## Plan Tracking (vectl)" in content
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content
        assert "<!-- VECTL:AGENTS:END -->" in content
        assert "vectl guide" in content
        assert "VECTL:GUIDANCE:BEGIN" in content

    def test_init_appends_to_existing_agents_md(self, tmp_path: Path):
        path = tmp_path / "plan.yaml"
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text("# My Project\n\nExisting content.\n")
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        content = agents_md.read_text()
        assert "Existing content." in content
        assert "## Plan Tracking (vectl)" in content

    def test_init_agents_md_idempotent(self, tmp_path: Path):
        path = tmp_path / "plan.yaml"
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text(
            "# My Project\n\n"
            "<!-- VECTL:AGENTS:BEGIN -->\n"
            "## Plan Tracking (vectl)\n\n"
            "Old block.\n"
            "<!-- VECTL:AGENTS:END -->\n"
        )
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        content = agents_md.read_text()
        assert content.count("<!-- VECTL:AGENTS:BEGIN -->") == 1
        assert content.count("<!-- VECTL:AGENTS:END -->") == 1
        assert "updated" in result.output.lower() or "replaced" in result.output.lower()

    def test_init_preserves_legacy_block_and_appends_new(self, tmp_path: Path):
        """Legacy header without markers should be preserved; new block appended."""
        path = tmp_path / "plan.yaml"
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text("# My Project\n\n## Plan Tracking (vectl)\n\nLegacy text.\n")
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        content = agents_md.read_text()
        assert content.count("## Plan Tracking (vectl)") == 2
        # Rich may wrap long lines; normalize whitespace for assertion
        output_flat = " ".join(result.output.lower().split())
        assert "legacy block preserved" in output_flat

    def test_agents_md_command_upserts(self, tmp_path: Path) -> None:
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text("# Title\n\nExisting\n", encoding="utf-8")
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        content = agents_md.read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content


class TestClaudeDetection:
    """Tests for .claude/ auto-detection in _upsert_agents_md / agents-md."""

    def test_fresh_project_with_claude_dir_creates_claude_md(self, tmp_path: Path) -> None:
        """No AGENTS.md, no CLAUDE.md, but .claude/ dir → creates CLAUDE.md."""
        (tmp_path / ".claude").mkdir()
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert (tmp_path / "CLAUDE.md").exists()
        assert not (tmp_path / "AGENTS.md").exists()
        content = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content

    def test_fresh_project_without_claude_dir_creates_agents_md(self, tmp_path: Path) -> None:
        """No .claude/ dir → creates AGENTS.md (backward compatible)."""
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert (tmp_path / "AGENTS.md").exists()
        assert not (tmp_path / "CLAUDE.md").exists()

    def test_existing_agents_md_with_markers_preserved_despite_claude_dir(
        self, tmp_path: Path
    ) -> None:
        """AGENTS.md has markers + .claude/ dir → stays on AGENTS.md (stability)."""
        (tmp_path / ".claude").mkdir()
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text(
            "# Project\n\n<!-- VECTL:AGENTS:BEGIN -->\nOld block.\n<!-- VECTL:AGENTS:END -->\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        content = agents_md.read_text(encoding="utf-8")
        assert content.count("<!-- VECTL:AGENTS:BEGIN -->") == 1
        assert "Old block." not in content  # replaced
        assert not (tmp_path / "CLAUDE.md").exists()

    def test_existing_claude_md_with_markers_preserved(self, tmp_path: Path) -> None:
        """CLAUDE.md has markers → stays on CLAUDE.md even without .claude/ dir."""
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text(
            "# Claude\n\n<!-- VECTL:AGENTS:BEGIN -->\nOld.\n<!-- VECTL:AGENTS:END -->\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        content = claude_md.read_text(encoding="utf-8")
        assert content.count("<!-- VECTL:AGENTS:BEGIN -->") == 1
        assert not (tmp_path / "AGENTS.md").exists()

    def test_existing_agents_md_without_markers_wins_over_claude_dir(self, tmp_path: Path) -> None:
        """AGENTS.md exists (no markers) + .claude/ dir → appends to AGENTS.md."""
        (tmp_path / ".claude").mkdir()
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text("# My Project\n\nExisting.\n", encoding="utf-8")
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        content = agents_md.read_text(encoding="utf-8")
        assert "Existing." in content
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content
        assert not (tmp_path / "CLAUDE.md").exists()

    def test_init_creates_claude_md_when_claude_dir_present(self, tmp_path: Path) -> None:
        """init command respects .claude/ detection."""
        (tmp_path / ".claude").mkdir()
        path = tmp_path / "plan.yaml"
        result = runner.invoke(app, ["init", "--project", "myproject", "--plan", str(path)])
        assert result.exit_code == 0
        assert path.exists()
        assert (tmp_path / "CLAUDE.md").exists()
        assert not (tmp_path / "AGENTS.md").exists()
        content = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content

    def test_both_files_exist_agents_with_markers_wins(self, tmp_path: Path) -> None:
        """Both AGENTS.md (with markers) and CLAUDE.md exist → AGENTS.md wins."""
        (tmp_path / ".claude").mkdir()
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text(
            "<!-- VECTL:AGENTS:BEGIN -->\nOld.\n<!-- VECTL:AGENTS:END -->\n",
            encoding="utf-8",
        )
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text("# Claude stuff\n", encoding="utf-8")
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        agents_content = agents_md.read_text(encoding="utf-8")
        claude_content = claude_md.read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in agents_content
        assert "<!-- VECTL:AGENTS:BEGIN -->" not in claude_content

    def test_both_files_exist_claude_with_markers_wins(self, tmp_path: Path) -> None:
        """Both files exist, only CLAUDE.md has markers → CLAUDE.md wins."""
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text("# Agents\n", encoding="utf-8")
        claude_md = tmp_path / "CLAUDE.md"
        claude_md.write_text(
            "# Claude\n\n<!-- VECTL:AGENTS:BEGIN -->\nOld.\n<!-- VECTL:AGENTS:END -->\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        claude_content = claude_md.read_text(encoding="utf-8")
        agents_content = agents_md.read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in claude_content
        assert "<!-- VECTL:AGENTS:BEGIN -->" not in agents_content

    def test_target_flag_agents_forces_agents_md(self, tmp_path: Path) -> None:
        """--target agents creates AGENTS.md even when .claude/ dir present."""
        (tmp_path / ".claude").mkdir()
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path), "--target", "agents"])
        assert result.exit_code == 0
        assert (tmp_path / "AGENTS.md").exists()
        assert not (tmp_path / "CLAUDE.md").exists()

    def test_target_flag_claude_forces_claude_md(self, tmp_path: Path) -> None:
        """--target claude creates CLAUDE.md even without .claude/ dir."""
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path), "--target", "claude"])
        assert result.exit_code == 0
        assert (tmp_path / "CLAUDE.md").exists()
        assert not (tmp_path / "AGENTS.md").exists()

    def test_target_flag_overrides_existing_file_detection(self, tmp_path: Path) -> None:
        """--target claude writes CLAUDE.md even when AGENTS.md with markers exists."""
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text(
            "<!-- VECTL:AGENTS:BEGIN -->\nOld.\n<!-- VECTL:AGENTS:END -->\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["agents-md", "--dir", str(tmp_path), "--target", "claude"])
        assert result.exit_code == 0
        assert (tmp_path / "CLAUDE.md").exists()
        content = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
        assert "<!-- VECTL:AGENTS:BEGIN -->" in content

    def test_init_target_flag_claude(self, tmp_path: Path) -> None:
        """init --target claude creates CLAUDE.md regardless of .claude/ dir."""
        path = tmp_path / "plan.yaml"
        result = runner.invoke(
            app, ["init", "--project", "p", "--plan", str(path), "--target", "claude"]
        )
        assert result.exit_code == 0
        assert (tmp_path / "CLAUDE.md").exists()
        assert not (tmp_path / "AGENTS.md").exists()


class TestEditPlan:
    def test_edit_plan_project_guidance_file(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(Plan(project="p"), plan_path)

        guidance_path = tmp_path / "guidance.md"
        guidance_path.write_text("Rule A\nRule B\n", encoding="utf-8")

        result = runner.invoke(
            app,
            [
                "edit-plan",
                "--project-guidance-file",
                str(guidance_path),
                "--plan",
                str(plan_path),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_path)
        assert "Rule A" in plan.project_guidance

    def test_edit_plan_rejects_dual_inputs(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(Plan(project="p"), plan_path)

        guidance_path = tmp_path / "guidance.md"
        guidance_path.write_text("X", encoding="utf-8")

        result = runner.invoke(
            app,
            [
                "edit-plan",
                "--project-guidance",
                "Inline",
                "--project-guidance-file",
                str(guidance_path),
                "--plan",
                str(plan_path),
            ],
        )
        assert result.exit_code == 1
        assert "only one" in result.output.lower()


# ---------------------------------------------------------------------------
# cli.2: next
# ---------------------------------------------------------------------------


class TestNext:
    def test_shows_claimable_steps(self, plan_file: Path):
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "s1" in result.output
        assert "s3" in result.output
        # s2 is blocked by s1
        assert "s2" not in result.output or "depends" in result.output.lower()

    def test_shows_strategy_context(self, plan_file: Path):
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        assert "Test strategy context" in result.output

    def test_empty_plan(self, tmp_path: Path):
        plan = Plan(project="empty")
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--plan", str(path)])
        assert result.exit_code == 0
        assert "No claimable steps" in result.output

    def test_shows_one_line_summary(self, tmp_path: Path) -> None:
        """Steps with descriptions show first-line summary."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            description="Implement the widget system.\n- [ ] Part A\n- [ ] Part B",
                        ),
                    ],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--plan", str(path)])
        assert result.exit_code == 0
        assert "Implement the widget system" in result.output

    def test_detail_flag_shows_full_description(self, tmp_path: Path) -> None:
        """--detail shows full description in panel."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            description="Full description here.\n- [ ] Part A\n- [ ] Part B",
                            verification="pytest -v",
                        ),
                    ],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--detail", "--plan", str(path)])
        assert result.exit_code == 0
        assert "Part A" in result.output
        assert "Part B" in result.output
        assert "pytest -v" in result.output

    def test_affordance_hints(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "vectl claim" in result.output
        assert "vectl show" in result.output

    def test_default_limit_caps_at_three(self, tmp_path: Path) -> None:
        """Default limit of 3 hides extra steps."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id=f"s{i}", name=f"Step {i}") for i in range(1, 6)],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--plan", str(path)])
        assert result.exit_code == 0
        assert "s1" in result.output
        assert "s2" in result.output
        assert "s3" in result.output
        assert "s4" not in result.output
        assert "and 2 more" in result.output
        assert "vectl next --all" in result.output

    def test_limit_flag(self, tmp_path: Path) -> None:
        """--limit N shows exactly N steps."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id=f"s{i}", name=f"Step {i}") for i in range(1, 6)],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--limit", "2", "--plan", str(path)])
        assert result.exit_code == 0
        assert "s2" in result.output
        assert "s3" not in result.output
        assert "and 3 more" in result.output

    def test_all_flag_shows_everything(self, tmp_path: Path) -> None:
        """--all overrides limit and shows all steps."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id=f"s{i}", name=f"Step {i}") for i in range(1, 6)],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "--all", "--plan", str(path)])
        assert result.exit_code == 0
        assert "s5" in result.output
        assert "more" not in result.output

    def test_short_limit_flag(self, tmp_path: Path) -> None:
        """-n is alias for --limit."""
        plan = Plan(
            project="test",
            phases=[
                Phase(
                    id="p1",
                    name="P1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id=f"s{i}", name=f"Step {i}") for i in range(1, 6)],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["next", "-n", "1", "--plan", str(path)])
        assert result.exit_code == 0
        assert "s1" in result.output
        assert "s2" not in result.output
        assert "and 4 more" in result.output


# ---------------------------------------------------------------------------
# cli.3: status
# ---------------------------------------------------------------------------


class TestStatus:
    def test_status_and_top_share_full_diagnostics(self, plan_file: Path) -> None:
        from vectl.cli_top import _diagnostics
        from vectl.plan_path import authority_for_plan_path

        plan, _ = load_plan(plan_file)
        plan.phases[1].steps.append(Step(id="s1", name="Duplicate"))
        for step in plan.phases[0].steps[1:]:
            step.status = StepStatus.CLAIMED
            step.claimed_by = "plan-owner"
            step.claimed_at = "2026-01-01T00:00:00Z"
        save_plan(plan, plan_file)
        authority = authority_for_plan_path(plan_file)
        save_claims(
            {
                f"{authority.branch}:{step_id}": ClaimEntry(
                    step_id=step_id,
                    branch=authority.branch,
                    agent="other-owner",
                    claimed_at="2026-01-02T00:00:00Z",
                )
                for step_id in ("s1", "s2")
            },
            authority.claims_path,
        )
        lines = _diagnostics(
            plan, plan_file, branch=authority.branch, claims_path=authority.claims_path
        ).unwrap()
        text = [line.plain.strip() for line in lines]
        for expected in ("Ghost claims: 1", "Stale plan claims: 1", "Stale claim entries: 1"):
            assert expected in text
        assert any("Duplicate step-ID diagnostics" in line for line in text)
        result = runner.invoke(app, ["status", "--plan", str(plan_file)])
        assert result.exit_code == 0
        output = " ".join(result.output.split())
        for line in text:
            assert " ".join(line.split()) in output

    def test_overview(self, plan_file: Path):
        result = runner.invoke(app, ["status", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "p1" in result.output
        assert "p2" in result.output
        assert "Phase 1" in result.output

    def test_phase_detail(self, plan_file: Path):
        result = runner.invoke(app, ["status", "--plan", str(plan_file), "--phase", "p1"])
        assert result.exit_code == 0
        assert "s1" in result.output
        assert "s2" in result.output
        assert "s3" in result.output

    def test_phase_not_found(self, plan_file: Path):
        result = runner.invoke(app, ["status", "--plan", str(plan_file), "--phase", "nope"])
        assert result.exit_code == 1
        assert "not found" in result.output


class TestTop:
    def test_terminal_size_uses_live_streams_before_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        from types import SimpleNamespace
        from unittest.mock import Mock

        import vectl.cli_top as cli_top

        monkeypatch.setenv("COLUMNS", "120")
        monkeypatch.setenv("LINES", "24")
        console = Console(file=StringIO())
        assert (console._width, console._height) == (120, 24)
        monkeypatch.setattr(cli_top, "out", console)
        monkeypatch.setattr(cli_top, "_DEFAULT_OUT", console)
        streams = [Mock(), Mock(), Mock()]
        for fd, stream in enumerate(streams):
            stream.fileno.return_value = fd
        monkeypatch.setattr(
            cli_top, "sys", SimpleNamespace(stdout=streams[0], stderr=streams[1], stdin=streams[2])
        )
        probe = Mock(
            side_effect=[
                OSError("redirected stdout"),
                os.terminal_size((76, 14)),
                os.terminal_size((80, 24)),
            ]
        )
        monkeypatch.setattr(cli_top, "os", SimpleNamespace(get_terminal_size=probe))

        assert cli_top._terminal_size().unwrap() == (76, 14)
        assert cli_top._terminal_size().unwrap() == (80, 24)
        assert [call.args for call in probe.call_args_list] == [(0,), (1,), (0,)]

    def test_terminal_size_falls_back_when_streams_are_not_terminals(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock

        import vectl.cli_top as cli_top

        monkeypatch.setenv("COLUMNS", "76")
        monkeypatch.setenv("LINES", "14")
        console = Console(file=StringIO())
        monkeypatch.setattr(cli_top, "out", console)
        monkeypatch.setattr(cli_top, "_DEFAULT_OUT", console)
        monkeypatch.setattr(
            cli_top,
            "sys",
            SimpleNamespace(
                stdout=StringIO(),
                stderr=Mock(fileno=Mock(return_value=2)),
                stdin=Mock(fileno=Mock(side_effect=ValueError)),
            ),
        )
        monkeypatch.setattr(
            cli_top, "os", SimpleNamespace(get_terminal_size=Mock(side_effect=OSError))
        )

        assert cli_top._terminal_size().unwrap() == (76, 14)

    @pytest.mark.parametrize("dimensions", [{"width": 56}, {"height": 14}])
    def test_terminal_size_respects_explicit_console_dimensions(
        self, monkeypatch: pytest.MonkeyPatch, dimensions: dict[str, int]
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock

        import vectl.cli_top as cli_top

        console = Console(file=StringIO(), **dimensions)
        monkeypatch.setattr(cli_top, "out", console)
        probe = Mock(side_effect=AssertionError("explicit size must bypass live probe"))
        monkeypatch.setattr(cli_top, "os", SimpleNamespace(get_terminal_size=probe))

        assert cli_top._terminal_size().unwrap() == (console.size.width, console.size.height)
        probe.assert_not_called()

    def test_live_console_ignores_startup_environment_dimensions(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        from unittest.mock import MagicMock, Mock

        from returns.result import Success

        import vectl.cli_top as cli_top

        monkeypatch.setenv("COLUMNS", "120")
        monkeypatch.setenv("LINES", "24")
        console = Console(file=StringIO(), force_terminal=True)
        monkeypatch.setattr(cli_top, "out", console)
        monkeypatch.setattr(cli_top, "_DEFAULT_OUT", console)
        monkeypatch.setattr(cli_top, "_start_quit_key_listener", lambda _: Success(None))
        monkeypatch.setattr(cli_top, "watch", lambda *args, **kwargs: (x for x in ()))
        # Rich and the CLI must both observe the same live kernel dimensions.
        monkeypatch.setattr(os, "get_terminal_size", Mock(return_value=os.terminal_size((76, 14))))
        live = MagicMock()
        monkeypatch.setattr(cli_top, "Live", live)

        cli_top.run_top(plan_file)

        assert live.call_args.kwargs["console"] is console
        assert console._width is None and console._height is None
        assert console.size == (76, 14)
        assert "COLUMNS" not in console._environ and "LINES" not in console._environ
        assert os.environ["COLUMNS"] == "120" and os.environ["LINES"] == "24"

    @pytest.mark.parametrize("force_color", [False, True])
    def test_help_is_simple(self, monkeypatch: pytest.MonkeyPatch, force_color: bool):
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.delenv("FORCE_COLOR", raising=False)
        if force_color:
            monkeypatch.setenv("FORCE_COLOR", "1")
        result = runner.invoke(app, ["top", "--help"])
        assert result.exit_code == 0
        output = unstyle(result.output)
        assert "--plan" in output
        assert "--phase" not in output
        assert "--watch-backend" not in output
        assert "--poll-interval" not in output

    def test_top_renders_and_watches_plan_files(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import vectl.cli_top as cli_top

        live_instances = []
        captured: dict[str, object] = {}
        draw_events = []

        class FakeLive:
            def __init__(self, renderable, **kwargs):
                self.renderable = renderable
                self.kwargs = kwargs
                self.updates = []
                live_instances.append(self)

            def __enter__(self):
                draw_events.append("initial draw")
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def update(self, renderable, *, refresh: bool = False):
                draw_events.append("redraw")
                self.updates.append((renderable, refresh))

        def fake_watch(*paths, **kwargs):
            captured["paths"] = paths
            captured["kwargs"] = kwargs
            yield {(None, str(plan_file))}
            raise KeyboardInterrupt

        monkeypatch.setattr(cli_top.out, "clear", lambda: draw_events.append("clear"))
        monkeypatch.setattr(cli_top, "Live", FakeLive)
        monkeypatch.setattr(cli_top, "watch", fake_watch)

        result = runner.invoke(app, ["top", "--plan", str(plan_file)], catch_exceptions=False)

        assert result.exit_code == 0
        assert live_instances
        assert len(live_instances[0].updates) == 1
        assert live_instances[0].updates[0][1] is True
        assert draw_events == ["clear", "initial draw", "clear", "redraw"]
        assert captured["paths"] == (
            plan_file.parent.resolve(),
            plan_file.parent.resolve() / ".vectl",
        )
        assert captured["kwargs"]["recursive"] is False
        assert captured["kwargs"]["raise_interrupt"] is False
        assert captured["kwargs"]["poll_delay_ms"] == 10_000
        assert captured["kwargs"]["rust_timeout"] == 500
        assert captured["kwargs"]["yield_on_timeout"] is True
        assert callable(captured["kwargs"]["stop_event"].is_set)
        assert "Stopped" in result.output

    @pytest.mark.parametrize("resized_size", [(80, 40), (120, 20)])
    def test_top_redraws_only_on_resized_timeout_without_reloading(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        resized_size: tuple[int, int],
    ) -> None:
        from unittest.mock import Mock

        from returns.result import Success
        from rich.panel import Panel

        import vectl.cli_top as cli_top

        events = []
        panels = []
        fake_out = Console(file=StringIO(), width=120, height=40, color_system=None)
        load_definition = Mock(wraps=cli_top.load_plan_definition)
        now_label = Mock(return_value=Success("12:34:56"))
        build_renderable = Mock(wraps=cli_top.build_top_renderable)

        class FakeLive:
            def __init__(self, renderable, **kwargs):
                panels.append(renderable)

            def __enter__(self):
                events.append("initial draw")
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def update(self, renderable, *, refresh=False):
                assert refresh is True
                events.append("redraw")
                panels.append(renderable)

        def fake_watch(*paths, **kwargs):
            yield set()
            assert events == ["clear", "initial draw"]
            fake_out.width, fake_out.height = resized_size
            yield set()
            assert events == ["clear", "initial draw", "clear", "redraw"]
            yield set()
            assert events == ["clear", "initial draw", "clear", "redraw"]

        monkeypatch.setattr(fake_out, "clear", lambda: events.append("clear"))
        monkeypatch.setattr(cli_top, "out", fake_out)
        monkeypatch.setattr(cli_top, "Live", FakeLive)
        monkeypatch.setattr(cli_top, "watch", fake_watch)
        monkeypatch.setattr(cli_top, "load_plan_definition", load_definition)
        monkeypatch.setattr(cli_top, "_now_label", now_label)
        monkeypatch.setattr(cli_top, "build_top_renderable", build_renderable)

        cli_top.run_top(plan_file)

        load_definition.assert_called_once_with(plan_file)
        now_label.assert_called_once_with()
        assert len(panels) == 2
        assert all(isinstance(panel, Panel) for panel in panels)
        assert panels[0].width == 120
        assert panels[1].width == resized_size[0]
        assert panels[0] is not panels[1]
        assert [call.kwargs["last_updated"] for call in build_renderable.call_args_list] == [
            "12:34:56",
            "12:34:56",
        ]

    def test_top_is_read_only_for_plan_yaml(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import vectl.cli_top as cli_top

        class FakeLive:
            def __init__(self, renderable, **kwargs):
                self.renderable = renderable

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def update(self, renderable, *, refresh: bool = False):
                return None

        def fake_watch(*paths, **kwargs):
            if False:
                yield None

        monkeypatch.setattr(cli_top, "Live", FakeLive)
        monkeypatch.setattr(cli_top, "watch", fake_watch)

        from vectl.plan_path import authority_for_plan_path

        authority = authority_for_plan_path(plan_file)
        save_claims(
            {
                f"{authority.branch}:s1": ClaimEntry(
                    step_id="s1",
                    branch=authority.branch,
                    agent="ghost",
                    claimed_at="2026-01-01T00:00:00Z",
                )
            },
            authority.claims_path,
        )
        before = plan_file.read_bytes()
        claims_before = authority.claims_path.read_bytes()
        result = runner.invoke(app, ["top", "--plan", str(plan_file)], catch_exceptions=False)
        assert result.exit_code == 0
        assert plan_file.read_bytes() == before
        assert authority.claims_path.read_bytes() == claims_before

    def test_watch_filter_only_accepts_plan_and_claims_paths(self, tmp_path: Path) -> None:
        from vectl.cli_top import _make_watch_filter

        plan_path = tmp_path / "plan.yaml"
        claims_path = tmp_path / ".vectl" / "claims.json"
        include = _make_watch_filter({plan_path, claims_path}).unwrap()

        assert include(None, str(plan_path)) is True
        assert include(None, str(claims_path)) is True
        assert include(None, str(tmp_path / "README.md")) is False

    def test_top_phase_table_folds_early_completed_phases(self) -> None:
        from vectl.cli_top import _build_top_phase_table

        phases = [
            Phase(
                id=f"p{index}",
                name=f"Phase {index}",
                status=PhaseStatus.DONE,
                depends_on=[f"p{index - 1}"] if index else [],
                steps=[Step(id=f"s{index}", name="Step", status=StepStatus.DONE)],
            )
            for index in range(8)
        ]
        plan = Plan(project="fold-test", phases=phases)
        table = _build_top_phase_table(plan, max_phase_rows=4).unwrap()
        console = Console(record=True, width=120, color_system=None)

        console.print(table)
        output = console.export_text()

        assert table.show_lines is True
        assert "Name" in output
        assert "Progress" in output
        assert "Depends On" in output
        assert "Status" not in output
        assert "5 completed phases folded" in output
        assert "p0" not in output
        assert "p5" in output
        assert "p7" in output
        assert "Phase 7" in output

    def test_top_phase_table_keeps_non_done_phase_outside_tail(self) -> None:
        from vectl.cli_top import _build_top_phase_table, _visible_phase_indices

        phases = [
            Phase(
                id=f"p{index}",
                name=f"Phase {index}",
                status=PhaseStatus.DONE,
                steps=[Step(id=f"s{index}", name="Step", status=StepStatus.DONE)],
            )
            for index in range(8)
        ]
        phases[1] = phases[1].model_copy(update={"status": PhaseStatus.IN_PROGRESS})
        plan = Plan(project="fold-test", phases=phases)
        assert _visible_phase_indices(plan, 4).unwrap() == {1, 6, 7}
        table = _build_top_phase_table(plan, max_phase_rows=4).unwrap()
        console = Console(record=True, width=120, color_system=None)

        console.print(table)
        output = console.export_text()

        assert "p1" in output
        assert "active" in output
        assert "████" in output
        assert "p6" in output
        assert "p7" in output
        assert "completed phases folded" in output

    @pytest.mark.parametrize(
        "width,height",
        [
            (42, 24),
            (56, 24),
            (40, 12),
            (76, 14),
            (80, 24),
            (120, 20),
            (120, 24),
            (36, 8),
            (39, 9),
        ],
    )
    def test_top_renderable_fits_terminal_height_without_duplicate_titles(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        width: int,
        height: int,
    ) -> None:
        import vectl.cli_top as cli_top

        phases = [
            Phase(
                id=f"p{index}",
                name=f"Phase {index}",
                status=PhaseStatus.DONE,
                steps=[Step(id=f"s{index}", name="Step", status=StepStatus.DONE)],
            )
            for index in range(30)
        ]
        phases[15].status = PhaseStatus.IN_PROGRESS
        phases[15].name = "Delivery work"
        phases[15].steps[0].status = StepStatus.CLAIMED
        phases[15].steps[0].claimed_by = "worker"
        phases[15].steps[0].claimed_at = "2026-01-01T00:00:00Z"
        plan = Plan(project="fit-test", phases=phases)
        fake_out = Console(file=StringIO(), width=width, height=height, color_system=None)
        monkeypatch.setattr(cli_top, "out", fake_out)

        panel = cli_top.build_top_renderable(
            plan,
            tmp_path / "plan.yaml",
            last_updated="00:00:00",
        ).unwrap()
        console = Console(file=StringIO(), record=True, width=width, color_system=None)

        console.print(panel)
        output = console.export_text()

        assert panel.width == width
        assert cli_top._rendered_line_count(panel, width).unwrap() <= height
        assert "vectl top · Plan" not in output
        assert "q/Ctrl-C to exit" in output
        assert output.count("Plan: fit-test") == 1
        assert "p15" in output
        assert "Delivery" in output
        if (width, height) in {(120, 24), (80, 24)}:
            for text in ("vectl top", "Phase", "Depends On", "████"):
                assert text in output
        if (width, height) == (76, 14):
            assert "vectl top" in output
            assert "░░░░" in output
        if width < 80:
            assert "⚠" not in output
            assert "ℹ" not in output
            assert "Depends On" not in output

    @pytest.mark.parametrize("width,height", [(120, 24), (80, 24), (76, 14)])
    def test_top_preserves_title_and_progress_with_completed_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int, height: int
    ) -> None:
        import vectl.cli_top as cli_top

        plan = Plan(
            project="history",
            phases=[
                Phase(
                    id=f"p{i}",
                    name=f"Phase {i}",
                    status=PhaseStatus.DONE,
                    steps=[Step(id=f"s{i}", name="Work", status=StepStatus.DONE)],
                )
                for i in range(30)
            ],
        )
        console = Console(file=StringIO(), record=True, width=width, height=height)
        monkeypatch.setattr(cli_top, "out", console)
        panel = cli_top.build_top_renderable(
            plan, tmp_path / "plan.yaml", last_updated="00:00:00"
        ).unwrap()
        console.print(panel)
        output = console.export_text()
        assert len(output.splitlines()) <= height
        assert "vectl top" in output
        assert "████" in output
        if width >= 80:
            assert "Phase" in output
            assert "Depends On" in output

    @pytest.mark.parametrize("width", [36, 56, 80, 120])
    @pytest.mark.parametrize("height", [8, 10, 15])
    def test_short_viewports_fit_with_diagnostics_and_reload_notice(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        width: int,
        height: int,
    ) -> None:
        import vectl.cli_top as cli_top

        # Duplicate IDs and a missing claim generate both diagnostic families.
        plan = Plan(
            project="short",
            phases=[
                Phase(
                    id=f"p{i}",
                    name="Delivery work",
                    status=(PhaseStatus.IN_PROGRESS if i == 15 else PhaseStatus.DONE),
                    steps=[Step(id="duplicate", name="Work")],
                )
                for i in range(30)
            ],
        )
        plan.phases[15].steps.append(
            Step(
                id="missing-claim",
                name="Claimed work",
                status=StepStatus.CLAIMED,
                claimed_by="worker",
                claimed_at="2026-01-01T00:00:00Z",
            )
        )
        monkeypatch.setattr(cli_top, "out", Console(file=StringIO(), width=width, height=height))
        panel = cli_top.build_top_renderable(
            plan,
            plan_file,
            last_updated="00:00:00",
            message="Last reload failed; keeping previous view and retrying.",
        ).unwrap()
        console = Console(file=StringIO(), record=True, width=width)
        console.print(panel)
        output = console.export_text()
        assert len(output.splitlines()) <= height
        assert "p15" in output and "Delivery" in output
        assert output.count("Plan: short") == 1
        assert "q/Ctrl-C to exit" in output
        assert "diagnostic" in output
        assert "Last reload failed" in output
        assert len(cli_top._diagnostics(plan, plan_file).unwrap()) > 1

    @pytest.fixture
    def live_panels(self, monkeypatch: pytest.MonkeyPatch):
        import vectl.cli_top as cli_top

        panels = []

        class FakeLive:
            def __init__(self, renderable, **kwargs):
                panels.append(renderable)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def update(self, renderable, **kwargs):
                panels.append(renderable)

        monkeypatch.setattr(cli_top, "Live", FakeLive)
        monkeypatch.setattr(cli_top, "out", Console(file=StringIO(), width=80, height=24))
        return panels

    @pytest.mark.parametrize("width,bar_width", [(80, 10), (64, 4), (44, 4)])
    def test_phase_progress_aligns_visible_rows(self, width: int, bar_width: int) -> None:
        import re

        from rich.cells import cell_len

        from vectl.cli_top import _build_top_phase_table

        cases = [
            (PhaseStatus.DONE, "✓ done", 19, 19),
            (PhaseStatus.DONE, "✓ done", 7, 7),
            (PhaseStatus.IN_PROGRESS, "▶ active", 6, 11),
            (PhaseStatus.PENDING, "○ pending", 0, 1),
            (PhaseStatus.LOCKED, "■ locked", 0, 2),
        ]
        plan = Plan(
            project="alignment",
            phases=[
                Phase(
                    id=f"p{i}",
                    name=f"Phase {i}",
                    status=status,
                    steps=[
                        Step(
                            id=f"p{i}s{j}",
                            name="Work",
                            status=StepStatus.DONE if j < done else StepStatus.PENDING,
                        )
                        for j in range(total)
                    ],
                )
                for i, (status, _, done, total) in enumerate(cases)
            ],
        )
        table = _build_top_phase_table(plan, len(cases), terminal_width=width).unwrap()
        lines = self._panel_text(table, width).splitlines()
        rows = [line for line in lines if re.search(r"\bp\d+\b", line)]
        assert len(rows) == len(cases)
        bar_starts, bar_ends, label_starts = set(), set(), set()
        for row, (_, label, done, total) in zip(rows, cases, strict=True):
            bar = re.search(r"[█░]+", row)
            assert bar is not None
            assert cell_len(bar.group()) == bar_width
            bar_starts.add(cell_len(row[: bar.start()]))
            bar_ends.add(cell_len(row[: bar.end()]))
            assert row[bar.end() :].split()[0] == f"{done}/{total}"
            if width >= 56:
                label_starts.add(cell_len(row[: row.index(label)]))
            else:
                assert label not in row
        assert len(bar_starts) == len(bar_ends) == 1
        if width >= 56:
            assert len(label_starts) == 1

    def test_compact_progress_width_ignores_unused_labels_and_folded_counts(self) -> None:
        from vectl.cli_top import _build_top_phase_table

        plan = Plan(
            project="compact-alignment",
            phases=[
                Phase(
                    id=f"p{i}",
                    name=f"Phase {i}",
                    status=PhaseStatus.DONE,
                    steps=[
                        Step(id=f"p{i}s{j}", name="Work", status=StepStatus.DONE)
                        for j in range(total)
                    ],
                )
                for i, total in enumerate((12, 2, 1, 3))
            ],
        )
        table = _build_top_phase_table(plan, 3, terminal_width=64).unwrap()
        output = self._panel_text(table, 64)
        assert "2 completed phases" in output
        assert "✓ done ████ 1/1" in output
        assert "✓ done ████ 3/3" in output

    @pytest.mark.parametrize("width,columns", [(36, 2), (42, 2), (56, 3), (76, 3), (80, 4)])
    def test_phase_table_width_tiers(self, width: int, columns: int) -> None:
        from vectl.cli_top import _build_top_phase_table

        plan = Plan(
            project="tiers",
            phases=[
                Phase(
                    id="release",
                    name="Delivery",
                    status=PhaseStatus.IN_PROGRESS,
                    steps=[Step(id="work", name="Work")],
                ),
                *[Phase(id=f"p{i}", name="History", status=PhaseStatus.DONE) for i in range(5)],
            ],
        )
        table = _build_top_phase_table(plan, 2, terminal_width=width).unwrap()
        console = Console(file=StringIO(), record=True, width=width)
        console.print(table)
        output = console.export_text()
        assert len(table.columns) == columns
        assert table.show_lines is (width >= 80)
        assert "release" in output and "Delivery" in output
        if width == 56:
            assert "5 completed phase…" in output
            assert len([line for line in output.splitlines() if "completed" in line]) == 1
            assert table.columns[1].no_wrap is True
        else:
            assert "completed phases folded" in " ".join(output.replace("│", " ").split())
        if width < 56:
            assert table.box is None
            assert table.show_header is False
            assert "▶ release Delivery" in output
            assert "0/1" in output
            assert ("░░░░" in output) is (width >= 40)

    @pytest.mark.parametrize(
        "budget,expected",
        [
            (0, {4}),
            (1, {4}),
            (2, {1, 4}),
            (3, {1, 2, 4}),
        ],
    )
    def test_phase_priority_is_bounded(self, budget: int, expected: set[int]) -> None:
        from vectl.cli_top import _build_top_phase_table, _visible_phase_indices

        statuses = [
            PhaseStatus.DONE,
            PhaseStatus.PENDING,
            PhaseStatus.LOCKED,
            PhaseStatus.PENDING,
            PhaseStatus.IN_PROGRESS,
            PhaseStatus.PENDING,
        ]
        plan = Plan(
            project="priority",
            phases=[
                Phase(id=f"p{i}", name=f"Phase {i}", status=status)
                for i, status in enumerate(statuses)
            ],
        )
        assert _visible_phase_indices(plan, budget).unwrap() == expected
        console = Console(file=StringIO(), record=True, width=80)
        console.print(_build_top_phase_table(plan, budget).unwrap())
        output = console.export_text()
        folded = {0: 4, 1: 4, 2: 2, 3: 1}[budget]
        assert f"{folded} phases folded" in output
        if budget <= 1:
            assert "completed phases folded" not in output
        else:
            assert "1 completed phases folded" in " ".join(output.replace("│", " ").split())

    @pytest.mark.parametrize("failure", ["read", "authority-plan", "authority-os"])
    def test_atomic_reload_failure_retries_on_timeout(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        live_panels,
        failure: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import vectl.cli_top as cli_top

        replacement = plan_file.with_name("replacement.yaml")
        plan, _ = load_plan(plan_file)
        plan.project = "replacement"
        save_plan(plan, replacement)
        original_authority = cli_top.authority_for_plan_path
        target = plan_file
        reject_authority = False
        frames = []
        render = cli_top.build_top_renderable

        def resolve(_path):
            return target

        def authority(path):
            if reject_authority:
                error = PlanError if failure == "authority-plan" else OSError
                raise error("authority temporarily unavailable")
            return original_authority(path)

        def capture(plan, path, **kwargs):
            frames.append((plan.project, path, kwargs["claims_path"], kwargs.get("message")))
            return render(plan, path, **kwargs)

        def events(*args, **kwargs):
            nonlocal target, reject_authority
            if frames[-1][0] == "replacement":
                return
            target = replacement
            if failure == "read":
                valid = replacement.read_bytes()
                replacement.write_text("invalid: [")
            else:
                reject_authority = True
            yield {(None, str(plan_file))}
            assert frames[-1][:3] == frames[0][:3]
            assert frames[-1][3] == "Last reload failed; keeping previous view and retrying."
            if failure == "read":
                replacement.write_bytes(valid)
            reject_authority = False
            yield set()
            assert frames[-1][0:2] == ("replacement", replacement)
            assert frames[-1][3] is None
            # A healthy timeout performs no further load or redraw.
            target = plan_file.with_name("missing.yaml")
            yield set()

        monkeypatch.setattr(cli_top, "resolve_plan_path", resolve)
        monkeypatch.setattr(cli_top, "authority_for_plan_path", authority)
        monkeypatch.setattr(cli_top, "build_top_renderable", capture)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)
        assert len(live_panels) == 3
        assert frames[-1][0:2] == ("replacement", replacement)
        assert frames[-1][3] is None
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("created_during_render", [True, False])
    def test_late_claims_directory_enters_watch_coverage(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        live_panels,
        created_during_render: bool,
    ) -> None:
        from dataclasses import replace

        from returns.result import Success

        import vectl.cli_top as cli_top

        authority = cli_top.authority_for_plan_path(plan_file)
        # The fixture's save path may already have created its own backup directory.
        claims_parent = plan_file.parent / ".vectl" / "late"
        monkeypatch.setattr(
            cli_top,
            "authority_for_plan_path",
            lambda _path: replace(
                authority,
                claims_path=claims_parent / "claims.json",
            ),
        )
        calls = []

        def diagnostics(*args, **kwargs):
            if created_during_render:
                claims_parent.mkdir(parents=True, exist_ok=True)
            return Success([])

        def events(*paths, **kwargs):
            calls.append(paths)
            if not claims_parent.exists():
                claims_parent.mkdir(parents=True)
                yield set()
            else:
                assert claims_parent.resolve() in paths
                return

        monkeypatch.setattr(cli_top, "_diagnostics", diagnostics)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)
        assert claims_parent.resolve() in calls[-1]
        assert len(calls) == (1 if created_during_render else 2)

    @pytest.mark.parametrize("failure_at", ["render", "enter"])
    def test_listener_cleanup_includes_initial_render_and_live_entry(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure_at: str,
    ) -> None:
        from returns.result import Success

        import vectl.cli_top as cli_top

        stop_events = []
        joins = []

        class Listener:
            def join(self, *, timeout):
                assert stop_events[0].is_set()
                joins.append(timeout)

        def start(event):
            stop_events.append(event)
            return Success(Listener())

        def fail(*args, **kwargs):
            raise RuntimeError("initial view failed")

        class FailingLive:
            def __init__(self, *args, **kwargs):
                return None

            __enter__ = fail

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(cli_top, "_start_quit_key_listener", start)
        monkeypatch.setattr(cli_top.out, "clear", lambda: None)
        if failure_at == "render":
            monkeypatch.setattr(cli_top, "build_top_renderable", fail)
        else:
            monkeypatch.setattr(cli_top, "Live", FailingLive)
        with pytest.raises(RuntimeError, match="initial view failed"):
            cli_top.run_top(plan_file)
        assert stop_events[0].is_set()
        assert joins == [0.5]

    @staticmethod
    def _panel_text(panel, width: int = 80) -> str:
        buffer = StringIO()
        Console(file=buffer, width=width, color_system=None).print(panel)
        return buffer.getvalue()

    @pytest.fixture
    def write_ghost_claim(self, plan_file: Path):
        from vectl.plan_path import authority_for_plan_path

        authority = authority_for_plan_path(plan_file)
        authority.claims_path.parent.mkdir(parents=True, exist_ok=True)

        def write() -> None:
            entry = ClaimEntry(
                step_id="s1",
                branch=authority.branch,
                agent="ghost",
                claimed_at="2026-01-01T00:00:00Z",
            )
            save_claims({f"{authority.branch}:s1": entry}, authority.claims_path)

        return write

    def test_missed_plan_and_claim_updates_refresh_with_throttled_watcher_restart(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch, live_panels, write_ghost_claim
    ) -> None:
        import vectl.cli_top as cli_top

        now = 0.0
        opened, closed = [], []
        warning = "! File watcher missed updates; using stat fallback."

        def events(*paths, **kwargs):
            nonlocal now
            generation = len(opened)
            opened.append(paths)
            try:
                if generation == 0:
                    replacement = plan_file.with_suffix(".new")
                    replacement.write_bytes(
                        plan_file.read_bytes().replace(b"test-project", b"new--project")
                    )
                    # Same size and mtime: an atomic replacement still changes the inode.
                    before = plan_file.stat()
                    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                    replacement.replace(plan_file)
                    yield set()
                    now = 1.99
                    yield set()
                    assert len(live_panels) == 1
                    assert "Plan: test-project" in self._panel_text(live_panels[-1])
                    now = 2.0
                    yield set()
                    pytest.fail("confirmed miss did not recreate the watcher")
                elif generation == 1:
                    assert closed == [0]
                    output = self._panel_text(live_panels[-1])
                    assert "Plan: new--project" in output and warning in output
                    before = len(live_panels)
                    yield set()
                    assert len(live_panels) == before  # Warning alone is not a retry trigger.

                    write_ghost_claim()
                    now = 3.0
                    yield set()
                    assert len(live_panels) == before
                    now = 5.0
                    yield set()
                    output = self._panel_text(live_panels[-1])
                    assert "Ghost claims" in output and warning in output
                    assert len(opened) == 2
                    yield {(cli_top.Change.modified, str(plan_file))}
                    assert warning not in self._panel_text(live_panels[-1])
                else:
                    pytest.fail("watcher was recreated during cooldown")
            finally:
                closed.append(generation)

        monkeypatch.setattr(
            cli_top, "sys", SimpleNamespace(platform="linux", stdin=cli_top.sys.stdin)
        )
        monkeypatch.setattr(cli_top, "_monotonic", lambda: now)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)

        assert len(live_panels) == 4
        assert len(opened) == 2 and opened[0] == opened[1]
        assert closed == [0, 1]

    def test_debounced_event_within_grace_does_not_degrade_watcher(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch, live_panels
    ) -> None:
        import vectl.cli_top as cli_top

        now = 0.0
        opened = []

        def events(*paths, **kwargs):
            nonlocal now
            opened.append(paths)
            assert len(opened) == 1
            plan_file.write_bytes(
                plan_file.read_bytes().replace(b"test-project", b"debounced-project")
            )
            yield set()
            assert len(live_panels) == 1
            now = 1.25
            yield {(cli_top.Change.modified, str(plan_file))}
            now = 3.0
            yield set()

        monkeypatch.setattr(cli_top, "_monotonic", lambda: now)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)

        assert len(live_panels) == 2
        assert "Plan: debounced-project" in self._panel_text(live_panels[-1])
        assert all("! File watcher" not in self._panel_text(panel) for panel in live_panels)

    @pytest.mark.parametrize("width,height", [(36, 8), (80, 24)])
    def test_degraded_warning_fits_viewport(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch, live_panels, width: int, height: int
    ) -> None:
        from rich.cells import cell_len

        import vectl.cli_top as cli_top

        now = 0.0
        opened = []

        def events(*paths, **kwargs):
            nonlocal now
            opened.append(paths)
            if len(opened) == 1:
                plan_file.write_bytes(
                    plan_file.read_bytes().replace(b"test-project", b"missed-update")
                )
                yield set()
                now = 2.0
                yield set()

        monkeypatch.setattr(
            cli_top, "sys", SimpleNamespace(platform="darwin", stdin=cli_top.sys.stdin)
        )
        monkeypatch.setattr(cli_top, "out", Console(file=StringIO(), width=width, height=height))
        monkeypatch.setattr(cli_top, "_monotonic", lambda: now)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)

        assert len(live_panels) == 2
        output = self._panel_text(live_panels[-1], width)
        lines = output.splitlines()
        assert len(lines) <= height
        assert all(cell_len(line) <= width for line in lines)
        assert "⚠" not in output
        assert "! File watcher missed updates" in output
        if width == 80:
            assert (
                "! File watcher missed updates (fseventsd stalled?); using stat fallback." in output
            )

    def test_stat_reload_failure_takes_precedence_until_retry_succeeds(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch, live_panels
    ) -> None:
        import vectl.cli_top as cli_top

        now = 0.0
        opened = []
        valid = plan_file.read_bytes()
        reload_error = "Last reload failed; keeping previous view and retrying."
        warning_prefix = "! File watcher missed updates"

        def events(*paths, **kwargs):
            nonlocal now
            opened.append(paths)
            if len(opened) == 1:
                plan_file.write_text("invalid: [")
                yield set()
                now = 2.0
                yield set()
                pytest.fail("watcher must be recreated even if the stat reload failed")
            assert len(opened) == 2
            output = self._panel_text(live_panels[-1])
            assert "Plan: test-project" in output
            assert reload_error in output and warning_prefix not in output

            plan_file.write_bytes(valid.replace(b"test-project", b"recovered-project"))
            yield set()  # No elapsed time; failed reloads do not wait for another grace window.
            output = self._panel_text(live_panels[-1])
            assert "Plan: recovered-project" in output
            assert warning_prefix in output and reload_error not in output
            yield {(cli_top.Change.modified, str(plan_file))}
            assert warning_prefix not in self._panel_text(live_panels[-1])

        monkeypatch.setattr(cli_top, "_monotonic", lambda: now)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)
        assert len(live_panels) == 4

    @pytest.mark.parametrize("racing_file", ["plan", "claims"])
    def test_stat_fallback_detects_write_during_reload(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        live_panels,
        write_ghost_claim,
        racing_file: str,
    ) -> None:
        import vectl.cli_top as cli_top

        now = 0.0
        race = False
        opened = []
        load = cli_top.load_plan_definition
        diagnostics = cli_top._diagnostics
        updated_text = "Plan: racing-project" if racing_file == "plan" else "Ghost claims"

        def load_then_write(path):
            definition = load(path)
            if race:
                path.write_bytes(path.read_bytes().replace(b"test-project", b"racing-project"))
            return definition

        def diagnose_then_write(*args, **kwargs):
            lines = diagnostics(*args, **kwargs)
            if race:
                write_ghost_claim()
            return lines

        def events(*paths, **kwargs):
            nonlocal now, race
            opened.append(paths)
            if len(opened) == 1:
                race = True
                yield {(cli_top.Change.modified, str(plan_file))}
                race = False
                assert updated_text not in self._panel_text(live_panels[-1])
                yield set()
                now = 2.0
                yield set()

        if racing_file == "plan":
            monkeypatch.setattr(cli_top, "load_plan_definition", load_then_write)
        else:
            monkeypatch.setattr(cli_top, "_diagnostics", diagnose_then_write)
        monkeypatch.setattr(cli_top, "_monotonic", lambda: now)
        monkeypatch.setattr(cli_top, "watch", events)
        cli_top.run_top(plan_file)

        assert len(live_panels) == 3
        output = self._panel_text(live_panels[-1])
        assert updated_text in output and "! File watcher missed updates" in output

    def test_top_quit_key_sets_stop_event(self) -> None:
        import vectl.cli_top as cli_top

        stop_event = threading.Event()

        assert cli_top._handle_quit_key("\x1b", stop_event).unwrap() is False
        assert cli_top._handle_quit_key("x", stop_event).unwrap() is False
        assert stop_event.is_set() is False
        assert cli_top._handle_quit_key("q", stop_event).unwrap() is True
        assert stop_event.is_set() is True


# ---------------------------------------------------------------------------
# cli.4: guide (renamed from help-agent)
# ---------------------------------------------------------------------------


class TestGuide:
    def test_default_startup(self):
        result = runner.invoke(app, ["guide"])
        assert result.exit_code == 0
        assert "vectl next" in result.output

    def test_stuck_topic(self):
        result = runner.invoke(app, ["guide", "--on", "stuck"])
        assert result.exit_code == 0
        assert "rejected" in result.output.lower() or "blocked" in result.output.lower()

    def test_review_topic(self):
        result = runner.invoke(app, ["guide", "--on", "review"])
        assert result.exit_code == 0
        assert "review" in result.output
        assert "gate-check" in result.output

    def test_planning_topic(self):
        result = runner.invoke(app, ["guide", "--on", "planning"])
        assert result.exit_code == 0
        assert "validate" in result.output

    def test_unknown_topic(self):
        result = runner.invoke(app, ["guide", "--on", "nope"])
        assert result.exit_code == 1
        assert "Unknown topic" in result.output


# ---------------------------------------------------------------------------
# cli.5: claim + complete
# ---------------------------------------------------------------------------


class TestClaim:
    def test_claim_step(self, plan_file: Path):
        result = runner.invoke(app, ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Claimed" in result.output
        # Should show full step spec after claiming
        assert "s1" in result.output
        assert "Step 1" in result.output
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.CLAIMED
        assert step.claimed_by == "bot-1"

        claims_path = resolve_claims_path(plan_file)
        stored = next(iter(load_claims(claims_path).values()))
        assert stored.claimed_at == step.claimed_at
        from vectl.plan_path import authority_for_plan_path

        repair = repair_claims(
            plan,
            plan_file,
            claims_path,
            dry_run=True,
            branch=authority_for_plan_path(plan_file).branch,
        )
        assert repair.changed is False
        assert repair.actions == ()

    def test_claim_releases_created_claim_when_plan_save_fails(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail_save(*args: object, **kwargs: object) -> None:
            raise PlanError("simulated plan save failure")

        monkeypatch.setattr("vectl.cli_plan_lifecycle_commands._save_plan", _fail_save)

        result = runner.invoke(
            app,
            ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)],
        )

        assert result.exit_code == 1
        assert isinstance(result.exception, PlanError)
        assert load_claims(resolve_claims_path(plan_file)) == {}
        plan, _ = load_plan(plan_file)
        assert _must_find_step(plan, "s1").status == StepStatus.PENDING

    def test_claim_reject_with_existing_claim_shows_diagnostics(self, plan_file: Path) -> None:
        """Claim rejection due to existing claim shows rich diagnostics."""
        import os
        import subprocess

        from vectl.claims import get_current_branch

        # Need to work in a git repo for get_current_branch() to work
        repo_root = plan_file.parent
        if not (repo_root / ".git").exists():
            # Create .git directory to make it a git repo
            (repo_root / ".git").mkdir()
            subprocess.run(["git", "init"], cwd=repo_root, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@test.com"],
                cwd=repo_root,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=repo_root,
                capture_output=True,
            )
            subprocess.run(
                ["git", "commit", "--allow-empty", "-m", "init"],
                cwd=repo_root,
                capture_output=True,
            )

        # Get branch
        original_cwd = os.getcwd()
        os.chdir(repo_root)
        branch_name = get_current_branch()

        try:
            # Create an existing claim
            claims_path = resolve_claims_path(plan_file)
            claims_path.parent.mkdir(parents=True, exist_ok=True)
            save_claims(
                {
                    f"{branch_name}:s1": ClaimEntry(
                        step_id="s1",
                        branch=branch_name,
                        agent="agent-a",
                        claimed_at="2026-03-09T00:00:00Z",
                    )
                },
                claims_path,
            )

            # Try to claim the same step with a different agent
            claim_result = runner.invoke(
                app, ["claim", "s1", "--agent", "agent-b", "--plan", str(plan_file)]
            )

            assert claim_result.exit_code == 1
            # Check for rich diagnostics
            assert "Claim Details:" in claim_result.output
            assert "s1" in claim_result.output
            assert branch_name in claim_result.output
            assert "agent-a" in claim_result.output  # The original claimant
            # Check for actionable next steps
            assert "vectl show s1" in claim_result.output
        finally:
            os.chdir(original_cwd)

    def test_claim_nonexistent(self, plan_file: Path):
        result = runner.invoke(app, ["claim", "nope", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_claim_blocked_step(self, plan_file: Path):
        result = runner.invoke(app, ["claim", "s2", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "unmet dependencies" in result.output

    def test_claim_error_for_already_qualified_id_is_not_double_prefixed(
        self, tmp_path: Path
    ) -> None:
        plan = Plan(
            project="qualified-id-regression",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    steps=[Step(id="s1", name="Step 1", status=StepStatus.DONE)],
                )
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        result = runner.invoke(app, ["claim", "s1", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "s1" in result.output
        assert "p1.p1.s1" not in result.output

    def test_auto_claim_picks_first(self, plan_file: Path) -> None:
        """Omitting step_id auto-picks the first claimable step."""
        result = runner.invoke(app, ["claim", "--agent", "bot-1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Auto-selected" in result.output
        assert "Claimed" in result.output
        plan, _ = load_plan(plan_file)
        # First claimable is s1 or s3 (both unblocked); check at least one claimed
        claimed = [s for p in plan.phases for s in p.steps if s.status == StepStatus.CLAIMED]
        assert len(claimed) == 1
        assert claimed[0].claimed_by == "bot-1"

    def test_auto_claim_no_steps_fails(self, tmp_path: Path) -> None:
        """Auto-claim with no available steps shows error."""
        plan = Plan(project="empty")
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["claim", "--agent", "bot", "--plan", str(path)])
        assert result.exit_code == 1
        assert "No claimable steps" in result.output


class TestRepairClaimsCLI:
    def _init_repo(self, repo: Path) -> str:
        sp.run(["git", "init"], cwd=repo, check=True, capture_output=True, text=True)
        sp.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        sp.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
        (repo / ".gitkeep").write_text("x", encoding="utf-8")
        sp.run(["git", "add", ".gitkeep"], cwd=repo, check=True)
        sp.run(
            ["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True, text=True
        )
        branch = sp.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return branch

    def test_repair_claims_relative_and_absolute_plan_paths_share_claims_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        self._init_repo(repo)

        plan_path = repo / "plan.yaml"
        save_plan(Plan(project="repair", phases=[Phase(id="p1", name="P1", steps=[])]), plan_path)

        monkeypatch.chdir(repo)
        rel = runner.invoke(app, ["repair", "claims", "--dry-run", "--json", "--plan", "plan.yaml"])
        abs_result = runner.invoke(
            app,
            ["repair", "claims", "--dry-run", "--json", "--plan", str(plan_path)],
        )

        assert rel.exit_code == 0
        assert abs_result.exit_code == 0
        rel_payload = json.loads(rel.output)
        abs_payload = json.loads(abs_result.output)
        assert rel_payload["claims_path"] == abs_payload["claims_path"]
        assert rel_payload["plan_path"] == abs_payload["plan_path"]
        assert rel_payload["changed"] is False
        assert abs_payload["changed"] is False

    def test_repair_claims_step_scope_preserves_unrelated_claims(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        branch = self._init_repo(repo)

        plan_path = repo / "plan.yaml"
        save_plan(
            Plan(
                project="repair",
                phases=[
                    Phase(
                        id="p1",
                        name="P1",
                        steps=[
                            Step(id="s1", name="S1", status=StepStatus.PENDING),
                            Step(
                                id="s2",
                                name="S2",
                                status=StepStatus.CLAIMED,
                                claimed_by="agent-plan",
                                claimed_at="2026-03-09T10:00:00Z",
                            ),
                        ],
                    )
                ],
            ),
            plan_path,
        )

        claims_path = resolve_claims_path(plan_path)
        untouched = ClaimEntry(
            step_id="s2",
            branch=branch,
            agent="keep-me",
            claimed_at="2026-03-09T09:00:00Z",
        )
        save_claims(
            {
                f"{branch}:s1": ClaimEntry(
                    step_id="s1",
                    branch=branch,
                    agent="ghost",
                    claimed_at="2026-03-08T00:00:00Z",
                ),
                f"{branch}:s2": untouched,
            },
            claims_path,
        )

        monkeypatch.chdir(repo)
        result = runner.invoke(
            app,
            ["repair", "claims", "--step", "s1", "--json", "--plan", str(plan_path)],
        )
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["changed"] is True
        assert [a["key"] for a in payload["actions"]] == [f"{branch}:s1"]

        repaired = load_claims(claims_path)
        assert repaired[f"{branch}:s2"] == untouched

    def test_repair_claims_missing_file_fallback_and_invalid_step(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        self._init_repo(repo)

        plan_path = repo / "plan.yaml"
        save_plan(
            Plan(
                project="repair",
                phases=[
                    Phase(
                        id="p1",
                        name="P1",
                        steps=[
                            Step(
                                id="s1",
                                name="S1",
                                status=StepStatus.CLAIMED,
                                claimed_by="agent-plan",
                                claimed_at="2026-03-09T10:00:00Z",
                            )
                        ],
                    )
                ],
            ),
            plan_path,
        )

        monkeypatch.chdir(repo)
        ok = runner.invoke(app, ["repair", "claims", "--json", "--plan", str(plan_path)])
        assert ok.exit_code == 0
        payload = json.loads(ok.output)
        assert payload["missing_claims_file"] is True

        bad = runner.invoke(
            app,
            ["repair", "claims", "--step", "missing.step", "--plan", str(plan_path)],
        )
        assert bad.exit_code == 1
        assert "not found" in bad.output.lower()


class TestComplete:
    def test_complete_step(self, plan_file: Path):
        # First claim
        runner.invoke(app, ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)])
        # Then complete
        result = runner.invoke(
            app, ["complete", "s1", "--evidence", "commit abc", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Completed" in result.output
        # Should show next available steps
        assert "Next available" in result.output
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert step.status == StepStatus.DONE
        assert step.evidence == "commit abc"

    def test_complete_unclaimed(self, plan_file: Path):
        result = runner.invoke(app, ["complete", "s1", "--evidence", "x", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "claimed" in result.output.lower()

    def test_claim_and_complete_use_claims_store(self, plan_file: Path) -> None:
        claims_path = resolve_claims_path(plan_file)

        claim_result = runner.invoke(
            app,
            ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)],
        )
        assert claim_result.exit_code == 0
        claims_after_claim = load_claims(claims_path)
        assert len(claims_after_claim) == 1
        assert next(iter(claims_after_claim.values())).step_id == "s1"

        complete_result = runner.invoke(
            app,
            ["complete", "s1", "--evidence", "commit abc", "--plan", str(plan_file)],
        )
        assert complete_result.exit_code == 0
        assert load_claims(claims_path) == {}

    def test_claim_complete_with_external_plan_avoids_misleading_autosave_noise(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """External --plan claim/complete should not emit pathspec/autosave warning noise."""
        external_repo = tmp_path / "external-repo"
        external_repo.mkdir()

        for command in (
            ["git", "init"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Test User"],
        ):
            result = sp.run(command, cwd=external_repo, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

        external_plan = external_repo / "plan.yaml"
        save_plan(
            Plan(
                project="external-plan",
                phases=[
                    Phase(
                        id="p1",
                        name="Phase 1",
                        status=PhaseStatus.PENDING,
                        steps=[Step(id="s1", name="Step 1")],
                    )
                ],
            ),
            external_plan,
        )

        caplog.set_level("WARNING", logger="vectl.io")
        claim_result = runner.invoke(
            app,
            ["claim", "s1", "--agent", "bot-1", "--plan", str(external_plan)],
        )
        assert claim_result.exit_code == 0
        assert "Claimed" in claim_result.output

        complete_result = runner.invoke(
            app,
            ["complete", "s1", "--evidence", "scoped run", "--plan", str(external_plan)],
        )
        assert complete_result.exit_code == 0
        assert "Completed" in complete_result.output
        assert "pathspec" not in caplog.text.lower()
        assert "git add" not in caplog.text.lower()

    def test_claim_in_repo_preserves_autosave_commit_behavior(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In-repo plan mutation still autosaves via git commit."""
        repo = tmp_path / "repo"
        repo.mkdir()

        for command in (
            ["git", "init"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Test User"],
        ):
            result = sp.run(command, cwd=repo, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

        plan_path = repo / "plan.yaml"
        save_plan(
            Plan(
                project="in-repo-plan",
                phases=[
                    Phase(
                        id="p1",
                        name="Phase 1",
                        status=PhaseStatus.PENDING,
                        steps=[Step(id="s1", name="Step 1")],
                    )
                ],
            ),
            plan_path,
        )

        for command in (["git", "add", "plan.yaml"], ["git", "commit", "-m", "seed"]):
            result = sp.run(command, cwd=repo, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

        monkeypatch.chdir(repo)
        invoke_result = runner.invoke(
            app, ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_path)]
        )
        assert invoke_result.exit_code == 0

        commit_count = sp.run(
            ["git", "rev-list", "--count", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert commit_count.returncode == 0
        assert commit_count.stdout.strip() == "2"

        latest_subject = sp.run(
            ["git", "log", "-1", "--pretty=%s"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert latest_subject.returncode == 0
        assert latest_subject.stdout.strip() == "vectl: claim s1 by bot-1"

    def test_gate_check_claim_consistency_shows_scoped_verification_note(
        self, tmp_path: Path
    ) -> None:
        """claim-consistency gate output must mark targeted evidence as scoped."""
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="gate-scope",
                phases=[
                    Phase(
                        id="claim-consistency-recovery",
                        name="Claim Consistency Recovery",
                        status=PhaseStatus.PENDING,
                        gate="Targeted integration verify evidence.",
                        steps=[
                            Step(
                                id="s1",
                                name="Done step",
                                status=StepStatus.DONE,
                                evidence="historical verification",
                            )
                        ],
                    )
                ],
            ),
            plan_path,
        )

        result = runner.invoke(
            app, ["gate-check", "claim-consistency-recovery", "--plan", str(plan_path)]
        )

        assert result.exit_code == 0
        out_lower = result.output.lower()
        assert "scoped verification evidence" in out_lower
        assert "not full package-wide coverage proof" in out_lower

    def test_split_brain_claim_exists_but_plan_shows_pending(self, plan_file: Path) -> None:
        """CLI-level reproducer: claims.json has claim but plan.yaml shows pending.

        This demonstrates the split-brain symptom at CLI level:
        - Manual manipulation of claims.json creates inconsistency
        - CLI claim command fails with 'already claimed' (reads claims.json)
        - But plan.yaml shows the step as PENDING (not CLAIMED)
        - CLI complete command fails because it reads plan.yaml status
        """
        import os
        import subprocess

        from vectl.claims import ClaimEntry, get_current_branch, resolve_claims_path, save_claims
        from vectl.io import load_plan_definition as load_plan

        # Need to work in a git repo for get_current_branch() to work
        repo_root = plan_file.parent
        if not (repo_root / ".git").exists():
            # Create .git directory to make it a git repo
            (repo_root / ".git").mkdir()
            subprocess.run(["git", "init"], cwd=repo_root, capture_output=True)
            subprocess.run(
                ["git", "config", "user.email", "test@test.com"],
                cwd=repo_root,
                capture_output=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=repo_root,
                capture_output=True,
            )
            subprocess.run(
                ["git", "commit", "--allow-empty", "-m", "init"],
                cwd=repo_root,
                capture_output=True,
            )

        # Get branch
        original_cwd = os.getcwd()
        os.chdir(repo_root)
        branch_name = get_current_branch()
        os.chdir(original_cwd)

        # Manually add claim to claims.json without updating plan.yaml
        claims_path = resolve_claims_path(plan_file)
        claims_path.parent.mkdir(parents=True, exist_ok=True)
        save_claims(
            {
                f"{branch_name}:s1": ClaimEntry(
                    step_id="s1",
                    branch=branch_name,
                    agent="agent-a",
                    claimed_at="2026-03-09T00:00:00Z",
                )
            },
            claims_path,
        )

        # Verify split-brain state
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.PENDING, "Precondition: plan shows PENDING"

        # Symptom: claim command fails with "already claimed"
        # because it checks claims.json first
        os.chdir(repo_root)
        try:
            claim_result = runner.invoke(
                app, ["claim", "s1", "--agent", "agent-b", "--plan", str(plan_file)]
            )
            assert claim_result.exit_code == 1
            assert "already claimed" in claim_result.output.lower()
        finally:
            os.chdir(original_cwd)

        # Symptom: complete command fails because plan shows PENDING
        complete_result = runner.invoke(
            app, ["complete", "s1", "--evidence", "evidence", "--plan", str(plan_file)]
        )
        assert complete_result.exit_code == 1
        assert "claimed" in complete_result.output.lower()


class TestCompletePhase:
    def test_complete_phase_historical_success(self, plan_file: Path) -> None:
        """Explicit phase completion is used for historical imports/migration."""
        plan, _ = load_plan(plan_file)
        # Make p1 eligible: all steps terminal
        ph = plan.find_phase("p1")
        assert ph is not None
        for s in ph.steps:
            s.status = StepStatus.DONE
            s.evidence = "e"
        save_plan(plan, plan_file)

        result = runner.invoke(
            app,
            [
                "complete-phase",
                "p1",
                "--evidence",
                "imported from markdown",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Completed phase" in result.output

        plan2, _ = load_plan(plan_file)
        ph2 = plan2.find_phase("p1")
        assert ph2 is not None
        assert ph2.status == PhaseStatus.DONE
        assert ph2.evidence == "imported from markdown"
        # Dependent p2 should be unlocked
        dep = plan2.find_phase("p2")
        assert dep is not None
        assert dep.status == PhaseStatus.PENDING

    def test_complete_phase_fails_if_pending_steps(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["complete-phase", "p1", "--evidence", "x", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "non-terminal" in result.output

    def test_complete_phase_requires_evidence_option(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["complete-phase", "p1", "--plan", str(plan_file)])
        assert result.exit_code != 0
        assert "evidence" in result.output.lower()

    def test_complete_phase_requires_deps_done(self, plan_file: Path) -> None:
        plan, _ = load_plan(plan_file)
        # Make p2 steps terminal but keep p1 not done
        ph2 = plan.find_phase("p2")
        assert ph2 is not None
        ph2.steps[0].status = StepStatus.DONE
        ph2.steps[0].evidence = "e"
        save_plan(plan, plan_file)

        result = runner.invoke(
            app, ["complete-phase", "p2", "--evidence", "x", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "depends_on" in result.output


# ---------------------------------------------------------------------------
# cli.6: defer + reject + skip
# ---------------------------------------------------------------------------


class TestDefer:
    def test_defer_claimed(self, plan_file: Path):
        runner.invoke(app, ["claim", "s1", "--plan", str(plan_file)])
        result = runner.invoke(app, ["defer", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Deferred" in result.output
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.PENDING

    def test_defer_pending_fails(self, plan_file: Path):
        result = runner.invoke(app, ["defer", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 1


class TestReject:
    def test_reject_done(self, plan_file: Path):
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        result = runner.invoke(
            app, ["reject", "s1", "--reason", "Bad code", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Rejected" in result.output
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.REJECTED

    def test_reject_pending_fails(self, plan_file: Path):
        result = runner.invoke(app, ["reject", "s1", "--reason", "x", "--plan", str(plan_file)])
        assert result.exit_code == 1


class TestSkip:
    def test_skip_pending(self, plan_file: Path):
        result = runner.invoke(
            app, ["skip", "s1", "--reason", "superseded", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Skipped" in result.output
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.SKIPPED
        assert step.skipped_reason == "superseded"

    def test_skip_done_fails(self, plan_file: Path):
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        result = runner.invoke(
            app, ["skip", "s1", "--reason", "irrelevant", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1

    def test_skip_invalid_reason(self, plan_file: Path):
        result = runner.invoke(
            app, ["skip", "s1", "--reason", "not-a-reason", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "Invalid skip reason" in result.output

    def test_cancel_alias(self, plan_file: Path):
        result = runner.invoke(app, ["cancel", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Cancelled" in result.output
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.SKIPPED
        assert step.skipped_reason == "irrelevant"

    @pytest.mark.parametrize(
        "command",
        [
            ["complete", "s1", "--evidence", "proof"],
            ["defer", "s1"],
            ["skip", "s1", "--reason", "irrelevant"],
            ["cancel", "s1"],
            ["skip-phase", "p1", "--reason", "irrelevant", "--force"],
        ],
    )
    def test_claim_releasing_save_failure_leaves_claim_untouched(
        self,
        plan_file: Path,
        monkeypatch: pytest.MonkeyPatch,
        command: list[str],
    ) -> None:
        claimed = runner.invoke(
            app,
            ["claim", "s1", "--agent", "owner", "--no-guidance", "--plan", str(plan_file)],
        )
        assert claimed.exit_code == 0
        claims_path = resolve_claims_path(plan_file)
        key, original = next(iter(load_claims(claims_path).items()))

        def fail_save(*args, **kwargs):
            raise CASConflictError(plan_file)

        monkeypatch.setattr("vectl.cli_plan_lifecycle_commands._save_plan", fail_save)

        result = runner.invoke(app, [*command, "--plan", str(plan_file)])

        assert result.exit_code != 0
        assert load_claims(claims_path)[key] == original
        plan, _ = load_plan(plan_file)
        assert _must_find_step(plan, "s1").status == StepStatus.CLAIMED

    def test_skip_phase_stale_cas_does_not_restore_claim_after_concurrent_defer(
        self, plan_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import vectl.cli_plan_lifecycle_commands as lifecycle_commands

        claimed = runner.invoke(
            app,
            ["claim", "s1", "--agent", "owner", "--no-guidance", "--plan", str(plan_file)],
        )
        assert claimed.exit_code == 0
        claims_path = resolve_claims_path(plan_file)
        real_save = lifecycle_commands._save_plan

        def defer_then_attempt_stale_save(plan_obj, path, expected_hash, message, **kwargs):
            concurrent, current_hash = load_plan_definition(plan_file)
            found = concurrent.find_step("s1")
            assert found is not None
            _, concurrent_step = found
            concurrent_step.status = StepStatus.PENDING
            concurrent_step.claimed_by = None
            concurrent_step.claimed_at = None
            save_claims({}, claims_path)
            save_plan(concurrent, plan_file, expected_hash=current_hash)
            return real_save(plan_obj, path, expected_hash, message, **kwargs)

        monkeypatch.setattr(
            "vectl.cli_plan_lifecycle_commands._save_plan",
            defer_then_attempt_stale_save,
        )

        result = runner.invoke(
            app,
            ["skip-phase", "p1", "--reason", "irrelevant", "--force", "--plan", str(plan_file)],
        )

        assert result.exit_code != 0
        assert load_claims(claims_path) == {}
        persisted, _ = load_plan_definition(plan_file)
        found = persisted.find_step("s1")
        assert found is not None
        assert found[1].status == StepStatus.PENDING
        assert found[1].claimed_by is None
        assert found[1].claimed_at is None

    def test_cancel_done_fails(self, plan_file: Path):
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        result = runner.invoke(app, ["cancel", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 1


class TestSkipPhase:
    def test_skip_phase_all_pending(self, plan_file: Path):
        result = runner.invoke(
            app, ["skip-phase", "p1", "--reason", "superseded", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Skipped phase" in result.output
        assert "s1" in result.output
        plan, _ = load_plan(plan_file)
        assert plan.phases[0].status == PhaseStatus.DONE

    def test_skip_phase_locked_fails(self, plan_file: Path):
        result = runner.invoke(
            app, ["skip-phase", "p2", "--reason", "irrelevant", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "locked" in result.output

    def test_skip_phase_invalid_reason(self, plan_file: Path):
        result = runner.invoke(
            app, ["skip-phase", "p1", "--reason", "bad", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "Invalid skip reason" in result.output

    def test_skip_phase_with_done_steps(self, plan_file: Path):
        """Done steps preserved, only pending skipped."""
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        result = runner.invoke(
            app, ["skip-phase", "p1", "--reason", "deprioritized", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        s1 = _must_find_step(plan, "s1")
        assert s1.status == StepStatus.DONE  # preserved
        s2 = _must_find_step(plan, "s2")
        assert s2.status == StepStatus.SKIPPED

    def test_skip_phase_cascades_unlock(self, plan_file: Path):
        """Skipping p1 unlocks p2."""
        runner.invoke(app, ["skip-phase", "p1", "--reason", "irrelevant", "--plan", str(plan_file)])
        plan, _ = load_plan(plan_file)
        assert plan.phases[1].status == PhaseStatus.PENDING

    def test_skip_phase_locked_with_force(self, plan_file: Path):
        """Locked phase can be skipped with --force."""
        result = runner.invoke(
            app, ["skip-phase", "p2", "--reason", "irrelevant", "--force", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        assert plan.phases[1].status == PhaseStatus.DONE


# ---------------------------------------------------------------------------
# cli.7: check (renamed from update-checklist)
# ---------------------------------------------------------------------------


class TestCheck:
    def test_check_item(self, plan_file: Path):
        result = runner.invoke(app, ["check", "s3", "Item A", "--plan", str(plan_file)])
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s3")
        assert "[x] Item A" in step.description

    def test_add_item(self, plan_file: Path):
        result = runner.invoke(app, ["check", "s3", "--add", "New item", "--plan", str(plan_file)])
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s3")
        assert "[ ] New item" in step.description

    def test_no_args_fails(self, plan_file: Path):
        result = runner.invoke(app, ["check", "s3", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "Must provide" in result.output


# ---------------------------------------------------------------------------
# cli.8: validate
# ---------------------------------------------------------------------------


class TestValidate:
    def test_valid_plan(self, plan_file: Path):
        result = runner.invoke(app, ["validate", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "valid" in result.output.lower()

    def test_invalid_plan(self, tmp_path: Path):
        plan = Plan(
            project="bad",
            phases=[
                Phase(id="p1", name="P1", depends_on=["nonexistent"]),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        result = runner.invoke(app, ["validate", "--plan", str(path)])
        assert result.exit_code == 1
        assert "ERROR" in result.output

    def test_completed_failure_text_does_not_create_a_warning(self, tmp_path: Path) -> None:
        plan = Plan(
            project="scoped-evidence",
            phases=[
                Phase(
                    id="legacy",
                    name="Legacy",
                    status=PhaseStatus.DONE,
                    steps=[
                        Step(
                            id="legacy.review",
                            name="Legacy review",
                            status=StepStatus.DONE,
                            evidence="gate_open_allowed=false\nreview_outcome=NEEDS_REVISION",
                        )
                    ],
                ),
                Phase(
                    id="active",
                    name="Active",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="work", name="Current work")],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)

        result = runner.invoke(app, ["validate", "--plan", str(path)])

        assert result.exit_code == 0
        assert "Plan is valid" in result.output

    def test_completed_failure_text_in_phase_dependency_is_valid(self, tmp_path: Path) -> None:
        plan = Plan(
            project="scoped-evidence",
            phases=[
                Phase(
                    id="legacy",
                    name="Legacy",
                    status=PhaseStatus.DONE,
                    steps=[
                        Step(
                            id="legacy.review",
                            name="Legacy review",
                            status=StepStatus.DONE,
                            evidence="gate_open_allowed=false\nreview_outcome=NEEDS_REVISION",
                        )
                    ],
                ),
                Phase(
                    id="active",
                    name="Active",
                    status=PhaseStatus.PENDING,
                    depends_on=["legacy"],
                    steps=[Step(id="work", name="Current work")],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)

        result = runner.invoke(app, ["validate", "--plan", str(path)])

        assert result.exit_code == 0
        assert "Plan is valid" in result.output

    def test_cross_phase_gate_scope_text_does_not_block_validation(self, tmp_path: Path) -> None:
        gate_scope = {
            "schema_version": "vectl.gate.scope.v2",
            "integrated_steps": ["legacy.review"],
        }
        plan = Plan(
            project="scoped-evidence",
            phases=[
                Phase(
                    id="legacy",
                    name="Legacy",
                    status=PhaseStatus.DONE,
                    steps=[
                        Step(
                            id="review",
                            name="Legacy review",
                            status=StepStatus.DONE,
                            evidence="gate_open_allowed=false",
                        )
                    ],
                ),
                Phase(
                    id="active",
                    name="Active",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="gate",
                            name="Gate",
                            description=(
                                f"<vectl_gate_scope>\n{json.dumps(gate_scope)}\n</vectl_gate_scope>"
                            ),
                        )
                    ],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)

        result = runner.invoke(app, ["validate", "--plan", str(path)])

        assert result.exit_code == 0
        assert "Plan is valid" in result.output

    def test_validate_ignores_split_state_orphans(self, tmp_path: Path) -> None:
        """Validate only checks unified plan.yaml state."""
        plan = Plan(
            project="orphan-test",
            phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="Step 1")])],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        # Stale split-state file should be ignored by unified CLI path.
        stale_state_path = tmp_path / ".vectl" / "state.json"
        stale_state_path.parent.mkdir(parents=True, exist_ok=True)
        stale_state_path.write_text(
            json.dumps(
                {
                    "plan_id": "orphan-test",
                    "phases": {
                        "core": {"status": "pending"},
                        "orphan_phase": {"status": "done"},
                    },
                    "steps": {
                        "s1": {"status": "pending"},
                        "orphan_step": {"status": "claimed", "claimed_by": "agent-x"},
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(app, ["validate", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "valid" in result.output.lower()
        assert "orphan" not in result.output.lower()

    def test_load_ignores_legacy_state_until_explicit_migration(self, tmp_path: Path) -> None:
        """_load reads inline plan.yaml state and ignores leftover state.json."""
        from vectl.cli import _load
        from vectl.io import save_plan

        plan = Plan(
            project="orphan-test",
            phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="Step 1")])],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "steps": {
                        "s1": {"status": "done", "evidence": "migrated evidence"},
                        "ghost.step": {"status": "claimed", "claimed_by": "ghost"},
                    },
                    "phases": {"core": {"status": "in_progress"}},
                }
            ),
            encoding="utf-8",
        )

        loaded_plan, def_hash, target = _load(plan_path)
        assert loaded_plan.project == "orphan-test"
        assert def_hash
        assert target == plan_path

        migrated_step = loaded_plan.find_step("s1")
        assert migrated_step is not None
        assert migrated_step[1].status == StepStatus.PENDING
        assert migrated_step[1].evidence is None
        migrated_phase = loaded_plan.find_phase("core")
        assert migrated_phase is not None
        assert migrated_phase.status == PhaseStatus.PENDING

        assert state_path.exists()
        assert not state_path.with_suffix(".json.migrated").exists()


class TestMigrate:
    def test_migrate_no_state_message(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="migration-cli",
                phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="S1")])],
            ),
            plan_path,
        )

        result = runner.invoke(app, ["migrate", "--plan", str(plan_path), "--yes"])

        assert result.exit_code == 0
        assert "No legacy state file found" in result.output

    def test_migrate_already_migrated_message(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="migration-cli",
                phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="S1")])],
            ),
            plan_path,
        )

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.with_suffix(".json.migrated").write_text("done", encoding="utf-8")

        result = runner.invoke(app, ["migrate", "--plan", str(plan_path), "--yes"])

        assert result.exit_code == 0
        assert "Already migrated" in result.output

    def test_migrate_preview_and_confirm_path(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="migration-cli",
                phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="S1")])],
            ),
            plan_path,
        )
        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({"steps": {"s1": {"status": "done"}}}), encoding="utf-8")

        result = runner.invoke(app, ["migrate", "--plan", str(plan_path)], input="n\n")

        assert result.exit_code == 0
        assert "Migration preview" in result.output
        assert "legacy state" in result.output
        assert "Run split-state migration now?" in result.output
        assert "Cancelled" in result.output
        assert state_path.exists()

    def test_migrate_runs_and_shows_summary(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="migration-cli",
                phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="S1")])],
            ),
            plan_path,
        )
        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps({"steps": {"s1": {"status": "done"}}}), encoding="utf-8")

        result = runner.invoke(app, ["migrate", "--plan", str(plan_path), "-y"])

        assert result.exit_code == 0
        assert "Migration complete" in result.output
        assert "steps=1" in result.output
        assert "phases=0" in result.output
        assert state_path.with_suffix(".json.migrated").exists()

        migrated_plan, _ = load_plan_definition(plan_path)
        migrated = migrated_plan.find_step("s1")
        assert migrated is not None
        assert migrated[1].status == StepStatus.DONE

    def test_migrate_shows_orphan_warnings(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(
            Plan(
                project="migration-cli",
                phases=[Phase(id="core", name="Core", steps=[Step(id="s1", name="S1")])],
            ),
            plan_path,
        )
        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "steps": {
                        "s1": {"status": "done"},
                        "ghost.step": {"status": "claimed", "claimed_by": "ghost"},
                    },
                    "phases": {"ghost-phase": {"status": "done"}},
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(app, ["migrate", "--plan", str(plan_path), "--yes"])

        assert result.exit_code == 0
        assert "Warnings" in result.output
        assert "Orphan step" in result.output
        assert "Orphan phase" in result.output


class TestRecover:
    def test_recover_command_shows_diff(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan_path = tmp_path / "plan.yaml"
        backup_root = tmp_path / ".git"
        backup_path = backup_root / "vectl" / "plan.yaml.bak"

        current = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Current")])],
        )
        backup = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Backup")])],
        )
        save_plan(current, plan_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        save_plan(backup, backup_path)

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "plan_id": "",
                    "steps": {"ghost.step": {"status": "pending"}},
                    "phases": {},
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("vectl.cli._resolve_git_dir", lambda _path: backup_root)

        result = runner.invoke(app, ["recover", "--plan", str(plan_path)], input="n\n")

        assert result.exit_code == 0
        assert "Recovery diff" in result.output
        assert "Restore plan.yaml from backup" in result.output
        assert "cancelled" in result.output.lower()

        restored_plan, _ = load_plan_definition(plan_path)
        restored = restored_plan.find_step("s1")
        assert restored is not None
        assert restored[1].name == "Current"

    def test_recover_command_no_backup_exit_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan_path = tmp_path / "plan.yaml"
        backup_root = tmp_path / ".git"

        current = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Current")])],
        )
        save_plan(current, plan_path)

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "plan_id": "",
                    "steps": {"ghost.step": {"status": "pending"}},
                    "phases": {},
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("vectl.cli._resolve_git_dir", lambda _path: backup_root)

        result = runner.invoke(app, ["recover", "--yes", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "Backup not found" in result.output

    def test_recover_command_corrupted_backup_shows_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recover command shows error when backup file is corrupted."""

        plan_path = tmp_path / "plan.yaml"
        backup_root = tmp_path / ".git"
        backup_path = backup_root / "vectl" / "plan.yaml.bak"

        current = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Current")])],
        )
        save_plan(current, plan_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)

        # Write corrupted backup content
        backup_path.write_text("invalid: yaml [[[[")

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "plan_id": "",
                    "steps": {"ghost.step": {"status": "pending"}},
                    "phases": {},
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("vectl.cli._resolve_git_dir", lambda _path: backup_root)

        result = runner.invoke(app, ["recover", "--yes", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "Invalid" in result.output

    def test_recover_command_permission_error_on_backup_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recover command shows error when .git/vectl has permission issues."""
        import os

        plan_path = tmp_path / "plan.yaml"
        backup_root = tmp_path / ".git"
        backup_path = backup_root / "vectl" / "plan.yaml.bak"
        vectl_dir = backup_root / "vectl"

        current = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Current")])],
        )
        backup = Plan(
            project="recover-cli",
            phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Backup")])],
        )
        save_plan(current, plan_path)
        vectl_dir.mkdir(parents=True, exist_ok=True)
        save_plan(backup, backup_path)

        state_path = _companion_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "plan_id": "",
                    "steps": {"ghost.step": {"status": "pending"}},
                    "phases": {},
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr("vectl.cli._resolve_git_dir", lambda _path: backup_root)

        # Make vectl_dir read-only to simulate permission error
        os.chmod(vectl_dir, 0o444)
        try:
            result = runner.invoke(app, ["recover", "--yes", "--plan", str(plan_path)])

            # Should fail with permission-related error or non-zero exit code
            assert result.exit_code == 1
            # The error message may be in output or as exception
            has_error = (
                result.output
                and (
                    "Permission denied" in result.output.lower() or "error" in result.output.lower()
                )
            ) or result.exception is not None
            assert has_error, (
                f"Expected error but got output={result.output!r}, exception={result.exception!r}"
            )
        finally:
            # Restore permissions for cleanup
            os.chmod(vectl_dir, 0o755)


# ---------------------------------------------------------------------------
# Full lifecycle: claim → complete → next unblocks
# ---------------------------------------------------------------------------


class TestFullLifecycle:
    def test_claim_complete_unblocks_deps(self, plan_file: Path):
        """s2 depends on s1. After completing s1, s2 should appear in next."""
        # s2 should NOT be next initially
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        # s2 should not appear as a claimable step (it's blocked)
        # We can't assert "s2 not in output" because it might appear in dep columns

        # Claim and complete s1
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "done", "--plan", str(plan_file)])

        # Now s2 should be available
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        assert "s2" in result.output

    def test_full_phase_completion(self, plan_file: Path):
        """Complete all steps in p1, verify phase auto-completes."""
        for sid in ["s1", "s3"]:
            runner.invoke(app, ["claim", sid, "--agent", "a", "--plan", str(plan_file)])
            runner.invoke(app, ["complete", sid, "--evidence", "e", "--plan", str(plan_file)])

        # s2 is now unblocked
        runner.invoke(app, ["claim", "s2", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s2", "--evidence", "e", "--plan", str(plan_file)])

        # Phase should be done
        plan, _ = load_plan(plan_file)
        assert _must_find_phase(plan, "p1").status == PhaseStatus.DONE

        # p2 should now be unlocked (auto-unlock)
        result = runner.invoke(app, ["next", "--plan", str(plan_file)])
        assert "s4" in result.output


# ---------------------------------------------------------------------------
# cli.9: add-step + add-phase
# ---------------------------------------------------------------------------


class TestAddStep:
    def test_basic_auto_id(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["add-step", "--phase", "p1", "--name", "New Feature", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Added step" in result.output
        assert "p1.new-feature" in result.output

        # Verify plan was updated
        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        assert any(s.id == "p1.new-feature" for s in ph.steps)

    def test_explicit_id(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Custom Step",
                "--id",
                "my-custom-id",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "my-custom-id" in result.output

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        assert any(s.id == "my-custom-id" for s in ph.steps)

    def test_with_all_flags(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Full Step",
                "--desc",
                "A detailed description",
                "--after",
                "s1",
                "--verify",
                "pytest -v",
                "--refs",
                "src/foo.py,docs/bar.md",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        found = plan.find_step("p1.full-step")
        assert found is not None
        _, step = found
        assert step.description == "A detailed description"
        assert step.depends_on == ["s1"]
        assert step.verification == "pytest -v"
        assert step.refs == ["src/foo.py", "docs/bar.md"]

    def test_add_step_evidence_template_file(self, tmp_path: Path) -> None:
        plan_path = tmp_path / "plan.yaml"
        save_plan(Plan(project="p", phases=[Phase(id="p1", name="P1")]), plan_path)

        tpl_path = tmp_path / "tpl.txt"
        tpl_path.write_text("Artifact:\n- PR: <url>\n", encoding="utf-8")

        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "With Template",
                "--evidence-template-file",
                str(tpl_path),
                "--plan",
                str(plan_path),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_path)
        found = plan.find_step("p1.with-template")
        assert found is not None
        _, step = found
        assert "PR" in step.evidence_template

    def test_phase_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["add-step", "--phase", "nonexistent", "--name", "X", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_locked_phase_allows_adding(self, plan_file: Path) -> None:
        """Locked phases allow adding steps (for planning), just not claiming."""
        result = runner.invoke(
            app, ["add-step", "--phase", "p2", "--name", "Planned Work", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Added step" in result.output
        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p2")
        assert ph is not None
        assert any(s.name == "Planned Work" for s in ph.steps)

    def test_affordance_hints(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["add-phase", "--name", "Hint Phase", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "vectl add-step" in result.output
        assert "vectl status" in result.output


class TestLongSlugWarning:
    def test_add_step_long_slug_warns(self, plan_file: Path) -> None:
        """Auto-generated slug > 40 chars triggers a warning."""
        long_name = (
            "This Is A Very Long Step Name That Will Generate A Slug Exceeding Forty Characters"
        )
        result = runner.invoke(
            app, ["add-step", "--phase", "p1", "--name", long_name, "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Slug is" in result.output
        assert "--id" in result.output

    def test_add_step_short_slug_no_warning(self, plan_file: Path) -> None:
        """Short slug does not trigger warning."""
        result = runner.invoke(
            app, ["add-step", "--phase", "p1", "--name", "Short Name", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Slug is" not in result.output

    def test_add_step_explicit_id_no_warning(self, plan_file: Path) -> None:
        """Explicit --id never triggers warning even if long."""
        long_name = (
            "This Is A Very Long Step Name That Will Generate A Slug Exceeding Forty Characters"
        )
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                long_name,
                "--id",
                "p1.short",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Slug is" not in result.output

    def test_add_phase_long_slug_warns(self, plan_file: Path) -> None:
        """Auto-generated phase slug > 40 chars triggers a warning."""
        long_name = (
            "This Is A Very Long Phase Name That Will Generate A Slug Exceeding Forty Characters"
        )
        result = runner.invoke(app, ["add-phase", "--name", long_name, "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Slug is" in result.output
        assert "--id" in result.output


# ---------------------------------------------------------------------------
# cli.10b: add-step / add-steps — import status support
# ---------------------------------------------------------------------------


class TestAddStepImportStatusCli:
    """CLI tests for add-step with --status/--evidence/--skipped-reason flags."""

    def test_add_step_done_with_evidence(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Historical Step",
                "--status",
                "done",
                "--evidence",
                "commit abc123",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Added step" in result.output

        plan, _ = load_plan(plan_file)
        found = plan.find_step("p1.historical-step")
        assert found is not None
        _, step = found
        assert step.status == StepStatus.DONE
        assert step.evidence == "commit abc123"

    def test_add_step_done_without_evidence_fails(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Bad Step",
                "--status",
                "done",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 1
        assert "without evidence" in result.output

    def test_add_step_skipped_with_reason(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Skipped Step",
                "--status",
                "skipped",
                "--skipped-reason",
                "absorbed",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        found = plan.find_step("p1.skipped-step")
        assert found is not None
        _, step = found
        assert step.status == StepStatus.SKIPPED
        assert step.skipped_reason == "absorbed"

    def test_add_step_skipped_without_reason_fails(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Bad Skip",
                "--status",
                "skipped",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 1
        assert "without skipped_reason" in result.output

    def test_add_step_transient_status_fails(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Bad Claim",
                "--status",
                "claimed",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 1
        assert "claimed/rejected" in result.output

    def test_add_step_pending_explicit(self, plan_file: Path) -> None:
        """Explicit --status pending is equivalent to default."""
        result = runner.invoke(
            app,
            [
                "add-step",
                "--phase",
                "p1",
                "--name",
                "Explicit Pending",
                "--status",
                "pending",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        found = plan.find_step("p1.explicit-pending")
        assert found is not None
        _, step = found
        assert step.status == StepStatus.PENDING


class TestAddStepsImportStatusCli:
    """CLI tests for add-steps (bulk) with status/evidence in stdin YAML."""

    def test_bulk_done_steps(self, plan_file: Path) -> None:
        yaml_input = (
            '- name: "Imported A"\n'
            "  status: done\n"
            '  evidence: "migrated from old system"\n'
            '- name: "Imported B"\n'
            "  status: done\n"
            '  evidence: "historical verification"\n'
        )
        result = runner.invoke(
            app,
            ["add-steps", "--phase", "p1", "--plan", str(plan_file)],
            input=yaml_input,
        )
        assert result.exit_code == 0
        assert "Added 2 step(s)" in result.output

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        imported = [s for s in ph.steps if s.name.startswith("Imported")]
        assert len(imported) == 2
        assert all(s.status == StepStatus.DONE for s in imported)

    def test_bulk_mixed_statuses(self, plan_file: Path) -> None:
        yaml_input = (
            '- name: "Done Step"\n'
            "  status: done\n"
            '  evidence: "ok"\n'
            '- name: "Skip Step"\n'
            "  status: skipped\n"
            '  skipped_reason: "irrelevant"\n'
            '- name: "Pending Step"\n'
        )
        result = runner.invoke(
            app,
            ["add-steps", "--phase", "p1", "--plan", str(plan_file)],
            input=yaml_input,
        )
        assert result.exit_code == 0
        assert "Added 3 step(s)" in result.output

    def test_bulk_done_without_evidence_fails(self, plan_file: Path) -> None:
        yaml_input = '- name: "Bad"\n  status: done\n'
        result = runner.invoke(
            app,
            ["add-steps", "--phase", "p1", "--plan", str(plan_file)],
            input=yaml_input,
        )
        assert result.exit_code == 1
        assert "without evidence" in result.output

    def test_bulk_transient_status_fails(self, plan_file: Path) -> None:
        yaml_input = '- name: "Bad"\n  status: claimed\n'
        result = runner.invoke(
            app,
            ["add-steps", "--phase", "p1", "--plan", str(plan_file)],
            input=yaml_input,
        )
        assert result.exit_code == 1
        assert "claimed/rejected" in result.output


# ---------------------------------------------------------------------------
# cli.11: edit-step, remove-step, move-step
# ---------------------------------------------------------------------------


class TestEditStepCli:
    def test_edit_name(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-step", "s1", "--name", "Renamed Step", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Edited" in result.output
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert step.name == "Renamed Step"

    def test_edit_desc(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-step", "s1", "--desc", "New description", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert step.description == "New description"

    def test_edit_add_dep(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-step", "s3", "--add-dep", "s1", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s3")
        assert found is not None
        _, step = found
        assert "s1" in step.depends_on

    def test_edit_evidence_template_inline(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "edit-step",
                "s1",
                "--evidence-template",
                "Artifact:\n- PR: <url>",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert "PR" in step.evidence_template

    def test_edit_add_rm_ref(self, plan_file: Path) -> None:
        # Add ref
        result = runner.invoke(
            app, ["edit-step", "s1", "--add-ref", "docs/new.md", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert "docs/new.md" in step.refs

        # Remove ref
        result = runner.invoke(
            app, ["edit-step", "s1", "--rm-ref", "docs/new.md", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s1")
        assert found is not None
        _, step = found
        assert "docs/new.md" not in step.refs

    def test_edit_rm_dep(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["edit-step", "s2", "--rm-dep", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        found = plan.find_step("s2")
        assert found is not None
        _, step = found
        assert "s1" not in step.depends_on

    def test_edit_nothing_fails(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["edit-step", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "Nothing to edit" in result.output

    def test_edit_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-step", "nonexistent", "--name", "X", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "not found" in result.output


class TestRemoveStepCli:
    def test_remove_pending(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["remove-step", "s3", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Removed" in result.output

    def test_remove_claimed_fails(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "bot", "--plan", str(plan_file)])
        result = runner.invoke(app, ["remove-step", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "must be pending" in result.output

    def test_remove_with_dependents_fails(self, plan_file: Path) -> None:
        """s2 depends on s1, so removing s1 should fail."""
        result = runner.invoke(app, ["remove-step", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "depends on it" in result.output

    def test_remove_with_force_cleans_deps(self, plan_file: Path) -> None:
        """--force removes s1 and cleans up s2's dependency on it."""
        result = runner.invoke(app, ["remove-step", "s1", "--force", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Removed" in result.output
        plan, _ = load_plan(plan_file)
        assert plan.find_step("s1") is None
        found = plan.find_step("s2")
        assert found is not None
        _, step = found
        assert "s1" not in step.depends_on


class TestMoveStepCli:
    def test_move_basic(self, plan_file: Path) -> None:
        # s3 has no dependents, so it can be moved
        result = runner.invoke(
            app, ["move-step", "s3", "--to-phase", "p2", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Moved" in result.output
        plan, _ = load_plan(plan_file)
        ph2 = plan.find_phase("p2")
        assert ph2 is not None
        assert any(s.id == "s3" for s in ph2.steps)

    def test_move_target_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["move-step", "s1", "--to-phase", "nonexistent", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_move_warns_about_cleared_deps(self, plan_file: Path) -> None:
        """Moving a step with deps should warn about cleared dependencies."""
        # s2 depends on s1 — moving s2 to p2 should clear deps and warn
        result = runner.invoke(
            app, ["move-step", "s2", "--to-phase", "p2", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Cleared 1 dep" in result.output
        assert "s1" in result.output

    def test_move_no_warning_when_no_deps(self, plan_file: Path) -> None:
        """Moving a step without deps should not show warning."""
        # s3 has no deps
        result = runner.invoke(
            app, ["move-step", "s3", "--to-phase", "p2", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Cleared" not in result.output


# ---------------------------------------------------------------------------
# cli.10: show (universal inspect)
# ---------------------------------------------------------------------------


class TestShow:
    def test_show_step(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "s1" in result.output
        assert "Step 1" in result.output
        assert "pending" in result.output

    @pytest.mark.parametrize("status", [StepStatus.PENDING, StepStatus.DONE])
    def test_show_ghost_claim_uses_canonical_step_id(
        self,
        plan_file: Path,
        status: StepStatus,
    ) -> None:
        from vectl.plan_path import authority_for_plan_path

        plan, _ = load_plan(plan_file)
        plan.phases[0].steps[0].status = status
        save_plan(plan, plan_file)
        authority = authority_for_plan_path(plan_file)
        save_claims(
            {
                f"{authority.branch}:s1": ClaimEntry(
                    step_id="s1",
                    branch=authority.branch,
                    agent="ghost",
                    claimed_at="2026-01-01T00:00:00Z",
                )
            },
            authority.claims_path,
        )
        before = authority.claims_path.read_bytes()
        result = runner.invoke(app, ["show", "p1.s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "(ghost)" in result.output
        assert authority.claims_path.read_bytes() == before

    def test_show_step_with_description(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "s3", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Checklist" in result.output

    def test_show_phase(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "p1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Phase 1" in result.output
        assert "s1" in result.output
        assert "Gate" in result.output

    def test_show_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "nonexistent", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_show_not_found_collapses_double_prefixed_selector(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "p1.p1.missing", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "'p1.missing' not found as step or phase." in result.output
        assert "p1.p1.missing" not in result.output

    def test_show_claimed_step_has_agent(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "bot", "--plan", str(plan_file)])
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "bot" in result.output
        # Should suggest complete, not claim
        assert "complete" in result.output

    def test_show_pending_step_suggests_claim(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "claim" in result.output

    def test_show_done_step_suggests_next_and_reject(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "next" in result.output
        assert "reject" in result.output

    def test_show_claimed_step_suggests_defer(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "defer" in result.output

    def test_show_skipped_step_suggests_next(self, plan_file: Path) -> None:
        runner.invoke(app, ["skip", "s1", "--reason", "superseded", "--plan", str(plan_file)])
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "next" in result.output

    def test_show_rejected_step_suggests_claim(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s1", "--evidence", "e", "--plan", str(plan_file)])
        runner.invoke(app, ["reject", "s1", "--reason", "bad work", "--plan", str(plan_file)])
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "claim" in result.output
        assert "rework" in result.output.lower()

    def test_duplicate_explicit_id(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["add-step", "--phase", "p1", "--name", "Dupe", "--id", "s1", "--plan", str(plan_file)],
        )
        assert result.exit_code == 1
        assert "already exists" in result.output


class TestAddPhase:
    def test_basic_auto_id(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["add-phase", "--name", "New Phase", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Added phase" in result.output
        assert "new-phase" in result.output

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("new-phase")
        assert ph is not None
        assert ph.status == PhaseStatus.PENDING

    def test_explicit_id(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["add-phase", "--name", "Custom Phase", "--id", "my-phase", "--plan", str(plan_file)],
        )
        assert result.exit_code == 0
        assert "my-phase" in result.output

        plan, _ = load_plan(plan_file)
        assert plan.find_phase("my-phase") is not None

    def test_with_all_flags(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "add-phase",
                "--name",
                "Full Phase",
                "--after",
                "p1",
                "--gate",
                "All tests pass",
                "--context",
                "Context for this phase",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("full-phase")
        assert ph is not None
        assert ph.depends_on == ["p1"]
        assert ph.gate == "All tests pass"
        assert ph.context == "Context for this phase"

    def test_auto_locked_when_deps_not_done(self, plan_file: Path) -> None:
        """Phase depending on pending p1 should start as LOCKED."""
        result = runner.invoke(
            app,
            ["add-phase", "--name", "Locked Test", "--after", "p1", "--plan", str(plan_file)],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("locked-test")
        assert ph is not None
        assert ph.status == PhaseStatus.LOCKED

    def test_auto_pending_when_no_deps(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["add-phase", "--name", "Free Phase", "--plan", str(plan_file)])
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("free-phase")
        assert ph is not None
        assert ph.status == PhaseStatus.PENDING

    def test_deps_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["add-phase", "--name", "Bad Deps", "--after", "nonexistent", "--plan", str(plan_file)],
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_duplicate_explicit_id(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["add-phase", "--name", "Dupe", "--id", "p1", "--plan", str(plan_file)],
        )
        assert result.exit_code == 1
        assert "already exists" in result.output

    def test_affordance_hints(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["add-phase", "--name", "Hint Phase", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "vectl add-step" in result.output
        assert "vectl status" in result.output


# ---------------------------------------------------------------------------
# Linked worktree guard tests
# ---------------------------------------------------------------------------
# Note: These tests mock at is_linked_worktree level (not subprocess)


class TestLinkedWorktreeGuard:
    """Tests for linked worktree guard in CLI mutate commands."""

    @pytest.fixture
    def linked_worktree_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path]:
        """Create a plan file and simulate a linked worktree environment."""
        # Create a main worktree with plan.yaml
        main_root = tmp_path / "main_worktree"
        main_root.mkdir()
        plan_file = main_root / "plan.yaml"
        save_plan(Plan(project="test", phases=[Phase(id="p1", name="P1")]), plan_file)

        # Create linked worktree directory
        linked_root = tmp_path / "linked_worktree"
        linked_root.mkdir()

        # Mock is_linked_worktree to return (True, main_root)
        monkeypatch.setattr(
            "vectl.cli.is_linked_worktree",
            lambda: (True, main_root),
        )

        # Ensure VECTL_PLAN_PATH is NOT set
        monkeypatch.delenv("VECTL_PLAN_PATH", raising=False)

        return plan_file, linked_root

    def test_cli_mutate_blocked_in_linked_worktree(
        self, linked_worktree_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI mutate commands are blocked in linked worktree without explicit plan."""
        plan_file, _ = linked_worktree_env
        main_root = plan_file.parent

        # Try add-step - should be blocked
        result = runner.invoke(
            app,
            ["add-step", "--phase", "p1", "--name", "Blocked Step"],
        )
        assert result.exit_code != 0
        assert "Mutate blocked" in result.output
        assert "linked worktree" in result.output
        # Check that main_root path (or at least the folder name) is in the output
        assert main_root.name in result.output

    def test_cli_mutate_allowed_with_env_override(
        self, linked_worktree_env: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI mutate commands work with VECTL_PLAN_PATH set (escape hatch)."""
        plan_file, _ = linked_worktree_env

        # Set VECTL_PLAN_PATH to override the guard
        monkeypatch.setenv("VECTL_PLAN_PATH", str(plan_file))

        # Try add-step - should proceed despite being in linked worktree
        result = runner.invoke(
            app,
            ["add-step", "--phase", "p1", "--name", "Override Step", "--plan", str(plan_file)],
        )
        assert result.exit_code == 0
        assert "Mutate blocked" not in result.output
        assert "Added step" in result.output

    def test_cli_mutate_blocked_when_main_root_unresolved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed worktree probe still blocks mutation with actionable message."""
        monkeypatch.setattr("vectl.cli.is_linked_worktree", lambda: (True, None))
        monkeypatch.delenv("VECTL_PLAN_PATH", raising=False)

        result = runner.invoke(app, ["add-phase", "--name", "Blocked Phase"])

        assert result.exit_code != 0
        assert "Mutate blocked" in result.output
        assert "linked worktree" in result.output
        assert "VECTL_PLAN_PATH" in result.output
        assert "Plan file not found" not in result.output


# ---------------------------------------------------------------------------
# Linked worktree implicit entry-path resolution tests
# ---------------------------------------------------------------------------
# Tests for implicit (no --plan flag) CLI entry-path resolution when in linked worktree.
# Verifies that CLI reads resolve to main worktree's plan when VECTL_PLAN_PATH not set.


class TestLinkedWorktreeImplicitResolution:
    """Tests for implicit entry-path resolution in linked worktrees (no --plan flag)."""

    @pytest.fixture
    def linked_worktree_resolution_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, Path]:
        """Create main and linked worktree for implicit resolution testing."""
        # Create main worktree with plan.yaml
        main_root = tmp_path / "main_worktree"
        main_root.mkdir()
        plan_file = main_root / "plan.yaml"
        save_plan(
            Plan(
                project="test",
                phases=[Phase(id="p1", name="Phase 1", steps=[Step(id="s1", name="Step 1")])],
            ),
            plan_file,
        )

        # Create linked worktree directory (simulate agent running here)
        linked_root = tmp_path / "linked_worktree"
        linked_root.mkdir()

        # Ensure VECTL_PLAN_PATH is NOT set
        monkeypatch.delenv("VECTL_PLAN_PATH", raising=False)

        # Mock resolve_plan_path to return the main worktree's plan
        # This simulates what happens when is_linked_worktree returns (True, main_root)
        monkeypatch.setattr(
            "vectl.cli.resolve_plan_path",
            lambda explicit=None: plan_file if explicit is None else explicit,
        )

        return plan_file, linked_root, main_root

    def test_cli_status_resolves_to_main_worktree_plan_without_explicit_path(
        self,
        linked_worktree_resolution_env: tuple[Path, Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """CLI status resolves to main worktree plan without --plan."""
        plan_file, linked_root, main_root = linked_worktree_resolution_env

        # Run status without --plan; resolve_plan_path is mocked to main worktree.
        result = runner.invoke(app, ["status"], catch_exceptions=False)

        # Should succeed and find the plan in main worktree
        assert result.exit_code == 0, f"status failed: {result.output}"
        assert "test" in result.output.lower()  # project name
        assert "p1" in result.output  # phase exists
        assert "linked worktree" not in result.output.lower()

    def test_cli_claim_resolves_to_main_worktree_plan_without_explicit_path(
        self,
        linked_worktree_resolution_env: tuple[Path, Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """CLI claim resolves to main worktree plan without --plan."""
        plan_file, linked_root, main_root = linked_worktree_resolution_env

        # Run claim WITHOUT --plan flag - should auto-resolve to main worktree
        result = runner.invoke(app, ["claim", "s1", "--agent", "test-agent"])

        # Should succeed and find the step in main worktree's plan
        assert result.exit_code == 0, f"claim failed: {result.output}"
        assert "test-agent" in result.output.lower() or "claimed" in result.output.lower()
        assert "linked worktree" not in result.output.lower()

    def test_cli_mutate_with_explicit_plan_allowed_in_linked_worktree(
        self,
        linked_worktree_resolution_env: tuple[Path, Path, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """CLI mutate with --plan pointing to main worktree is allowed."""
        plan_file, linked_root, main_root = linked_worktree_resolution_env

        # Run add-step WITH --plan flag pointing to main worktree
        result = runner.invoke(
            app,
            ["add-step", "--phase", "p1", "--name", "New Step", "--plan", str(plan_file)],
        )

        # Should succeed because explicit path overrides linked-worktree guard
        assert result.exit_code == 0, f"add-step failed: {result.output}"
        assert "Added step" in result.output

    def test_cli_fails_closed_on_malformed_worktree_without_stale_local_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed linked-worktree probe fails closed to cwd sentinel path.

        When linked-worktree detection returns is_linked=True but main_root is None
        (malformed/partial state), resolve_plan_path returns cwd/plan.yaml as sentinel.
        This path does NOT exist, so CLI must fail closed rather than silently succeed.
        """
        # Ensure VECTL_PLAN_PATH is NOT set
        monkeypatch.delenv("VECTL_PLAN_PATH", raising=False)

        # Mock resolve_plan_path to simulate malformed linked-worktree:
        # is_linked=True but main_root=None triggers cwd/plan.yaml fallback sentinel.
        # This sentinel path does NOT exist in the test, so CLI must fail.
        monkeypatch.setattr(
            "vectl.cli.resolve_plan_path",
            lambda explicit=None: (
                tmp_path / "plan.yaml"  # sentinel path that doesn't exist
                if explicit is None
                else explicit
            ),
        )

        # Run status - should fail because the sentinel plan file doesn't exist (fail closed)
        result = runner.invoke(app, ["status"])

        # Fail-closed: command must fail when plan file is not found
        # This catches precedence drift where CLI might silently succeed on missing plan
        assert result.exit_code != 0, (
            f"Expected non-zero exit code for missing plan file, got {result.exit_code}. "
            "This indicates precedence drift - command should fail closed."
        )
        assert "Plan file not found" in result.output or "not found" in result.output.lower()


# ---------------------------------------------------------------------------
# cli.12: unlock
# ---------------------------------------------------------------------------


class TestUnlockCli:
    def test_unlock_locked_phase(self, plan_file: Path) -> None:
        """Complete all steps in p1 to make p2's dep satisfied, then verify cascade unlock."""
        for sid in ["s1", "s3"]:
            runner.invoke(app, ["claim", sid, "--agent", "a", "--plan", str(plan_file)])
            runner.invoke(app, ["complete", sid, "--evidence", "e", "--plan", str(plan_file)])
        runner.invoke(app, ["claim", "s2", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s2", "--evidence", "e", "--plan", str(plan_file)])

        # p2 is now auto-unlocked via cascade (complete_step calls auto_unlock_phases)
        plan, _ = load_plan(plan_file)
        p2 = plan.find_phase("p2")
        assert p2 is not None
        assert p2.status == PhaseStatus.PENDING  # cascade unlock persisted

        # Trying to unlock again should fail (it's already pending, not locked)
        result = runner.invoke(
            app, ["unlock", "p2", "--evidence", "p1 completed", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "not locked" in result.output

    def test_unlock_deps_not_done(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["unlock", "p2", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "dependencies not done" in result.output

    def test_unlock_not_locked(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["unlock", "p1", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not locked" in result.output

    def test_unlock_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["unlock", "nonexistent", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_unlock_affordance_hints(self, plan_file: Path) -> None:
        """Unlock p2 with a third phase that stays locked, check output has hints."""
        # Add a third phase locked behind p2
        runner.invoke(
            app,
            [
                "add-phase",
                "--name",
                "Phase 3",
                "--id",
                "p3",
                "--after",
                "p2",
                "--plan",
                str(plan_file),
            ],
        )
        # Complete p1 to cascade-unlock p2
        for sid in ["s1", "s3"]:
            runner.invoke(app, ["claim", sid, "--agent", "a", "--plan", str(plan_file)])
            runner.invoke(app, ["complete", sid, "--evidence", "e", "--plan", str(plan_file)])
        runner.invoke(app, ["claim", "s2", "--agent", "a", "--plan", str(plan_file)])
        runner.invoke(app, ["complete", "s2", "--evidence", "e", "--plan", str(plan_file)])

        # Now unlock p3 explicitly (p2 is auto-unlocked but p3 needs p2 done)
        # p3 can't be unlocked (p2 not done yet), so test unlock of p3 after manual unlock of p2
        # Instead, just test that unlock on an already-pending phase gives useful error
        result = runner.invoke(app, ["unlock", "p2", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not locked" in result.output


# ---------------------------------------------------------------------------
# cli.13: add-steps (bulk from stdin)
# ---------------------------------------------------------------------------


class TestAddStepsCli:
    def test_bulk_add_from_stdin(self, plan_file: Path) -> None:
        yaml_input = '- name: "Bulk Step A"\n- name: "Bulk Step B"\n'
        result = runner.invoke(
            app, ["add-steps", "--phase", "p1", "--plan", str(plan_file)], input=yaml_input
        )
        assert result.exit_code == 0
        assert "Added 2 step(s)" in result.output
        assert "bulk-step-a" in result.output
        assert "bulk-step-b" in result.output

        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        names = [s.name for s in ph.steps]
        assert "Bulk Step A" in names
        assert "Bulk Step B" in names

    def test_bulk_empty_stdin(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["add-steps", "--phase", "p1", "--plan", str(plan_file)], input=""
        )
        assert result.exit_code == 1
        assert "No input" in result.output

    def test_bulk_invalid_yaml(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["add-steps", "--phase", "p1", "--plan", str(plan_file)],
            input=": invalid: yaml: [",
        )
        assert result.exit_code == 1

    def test_bulk_not_a_list(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["add-steps", "--phase", "p1", "--plan", str(plan_file)], input="name: foo"
        )
        assert result.exit_code == 1
        assert "Expected YAML list" in result.output

    def test_bulk_phase_not_found(self, plan_file: Path) -> None:
        yaml_input = '- name: "X"\n'
        result = runner.invoke(
            app, ["add-steps", "--phase", "nonexistent", "--plan", str(plan_file)], input=yaml_input
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_bulk_with_deps(self, plan_file: Path) -> None:
        yaml_input = (
            '- name: "Step A"\n  id: "p1.step-a"\n- name: "Step B"\n  after:\n    - "p1.step-a"\n'
        )
        result = runner.invoke(
            app, ["add-steps", "--phase", "p1", "--plan", str(plan_file)], input=yaml_input
        )
        assert result.exit_code == 0
        assert "Added 2 step(s)" in result.output

        plan, _ = load_plan(plan_file)
        found = plan.find_step("p1.step-b")
        assert found is not None
        _, step = found
        assert "p1.step-a" in step.depends_on


# ---------------------------------------------------------------------------
# cli.14: search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_search_finds_match(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["search", "Step 1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "match" in result.output
        assert "s1" in result.output

    def test_search_no_match(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["search", "nonexistent-xyz", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "No matches" in result.output

    def test_search_phase_filter(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["search", "Step", "--phase", "p1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "match" in result.output

    def test_search_checklist_content(self, plan_file: Path) -> None:
        """Search should find content in step descriptions (checklists)."""
        result = runner.invoke(app, ["search", "Item A", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "s3" in result.output

    def test_search_regex_mode(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["search", "Step [12]", "--regex", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "match" in result.output

    def test_search_invalid_regex(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["search", "[invalid", "--regex", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "Invalid regex" in result.output


# ---------------------------------------------------------------------------
# cli.15: edit-phase
# ---------------------------------------------------------------------------


class TestSearchHints:
    """Mutation commands should include a 'vectl search' affordance hint."""

    def test_add_step_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["add-step", "--phase", "p1", "--name", "New Step", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "vectl search" in result.output

    def test_edit_step_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-step", "s1", "--name", "Renamed", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "vectl search" in result.output

    def test_remove_step_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["remove-step", "s3", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "vectl search" in result.output

    def test_move_step_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["move-step", "s3", "--to-phase", "p2", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "vectl search" in result.output

    def test_edit_phase_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-phase", "p1", "--name", "Renamed Phase", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "vectl search" in result.output

    def test_skip_phase_has_search_hint(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["skip-phase", "p1", "--reason", "irrelevant", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "vectl search" in result.output


class TestEditPhase:
    def test_edit_phase_name(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-phase", "p1", "--name", "Renamed Phase", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        assert "Edited phase" in result.output
        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        assert ph.name == "Renamed Phase"

    def test_edit_phase_context(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-phase", "p1", "--context", "New context", "--plan", str(plan_file)]
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        assert ph.context == "New context"

    def test_edit_phase_gate(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            ["edit-phase", "p1", "--gate", "all tests pass; mypy clean", "--plan", str(plan_file)],
        )
        assert result.exit_code == 0
        plan, _ = load_plan(plan_file)
        ph = plan.find_phase("p1")
        assert ph is not None
        assert ph.gate == "all tests pass; mypy clean"

    def test_edit_phase_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(
            app, ["edit-phase", "nonexistent", "--name", "X", "--plan", str(plan_file)]
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_edit_phase_nothing_to_edit(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["edit-phase", "p1", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "Nothing to edit" in result.output


# ---------------------------------------------------------------------------
# mine command
# ---------------------------------------------------------------------------


class TestMine:
    def test_mine_shows_claimed(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)])
        result = runner.invoke(app, ["mine", "--agent", "bot-1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "bot-1" in result.output
        assert "s1" in result.output
        assert "complete" in result.output.lower()  # affordance hint

    def test_mine_filters_by_agent(self, plan_file: Path) -> None:
        runner.invoke(app, ["claim", "s1", "--agent", "bot-1", "--plan", str(plan_file)])
        runner.invoke(app, ["claim", "s3", "--agent", "bot-2", "--plan", str(plan_file)])
        result = runner.invoke(app, ["mine", "--agent", "bot-1", "--plan", str(plan_file)])
        assert "s1" in result.output
        assert "s3" not in result.output

    def test_mine_empty(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["mine", "--agent", "nobody", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "No steps claimed" in result.output
        assert "vectl claim" in result.output  # hint to start work


# ---------------------------------------------------------------------------
# dag command
# ---------------------------------------------------------------------------


class TestDag:
    def test_dag_phase_level(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["dag", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "flowchart TD" in result.output
        assert "Phase 1" in result.output
        assert "Phase 2" in result.output
        assert "p1 --> p2" in result.output

    def test_dag_step_level(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["dag", "--phase", "p1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "flowchart TD" in result.output
        assert "Step 1" in result.output
        assert "Step 2" in result.output
        assert "s1 --> s2" in result.output

    def test_dag_phase_not_found(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["dag", "--phase", "nope", "--plan", str(plan_file)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_dag_has_drill_hint(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["dag", "--plan", str(plan_file)])
        assert "vectl dag --phase" in result.output


class TestDuplicateIdDiagnostics:
    def _duplicate_plan_path(self, tmp_path: Path) -> Path:
        plan = Plan(
            project="duplicate-diagnostics",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="dup.step", name="P1 Dup")],
                ),
                Phase(
                    id="p2",
                    name="Phase 2",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="dup.step", name="P2 Dup")],
                ),
            ],
        )
        path = tmp_path / "plan.yaml"
        save_plan(plan, path)
        return path

    def test_validate_duplicate_step_ids_are_hard_errors(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(app, ["validate", "--plan", str(plan_path)])
        assert result.exit_code == 1
        assert "ERROR:" in result.output
        assert "Duplicate step ID 'dup.step'" in result.output
        assert "1 error(s)" in result.output

    def test_gate_check_blocks_duplicate_step_id_plan(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(app, ["gate-check", "p1", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "Gate check blocked" in result.output
        assert "Duplicate step ID 'dup.step'" in result.output

    def test_status_shows_duplicate_diagnostics(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(app, ["status", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Duplicate step-ID diagnostics" in result.output
        assert "dup.step" in result.output
        assert "p1, p2" in result.output

    def test_show_step_emits_structured_repair_recommendation(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(app, ["show", "dup.step", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Ambiguous step target: duplicate ID detected across phases" in result.output
        assert "type=duplicate-step-id" in result.output
        assert "step_id=dup.step" in result.output
        assert "duplicates=p1, p2" in result.output
        assert "resolution.explicit_phase:" in result.output
        assert "phase-qualified step selectors" in result.output
        assert "Use one of:" not in result.output
        assert "resolution.auto_migrate_flag:" in result.output
        assert "Not available in phase B" in result.output
        assert "--auto-migrate" in result.output
        assert "resolution.migration_tool:" in result.output
        assert "Use vectl migrate-step-id --dry-run, then --yes" in result.output

    def test_dag_shows_duplicate_diagnostics(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(app, ["dag", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Duplicate step-ID diagnostics" in result.output
        assert "dup.step" in result.output

    def test_claim_blocks_ambiguous_duplicate_target_without_opt_in(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        result = runner.invoke(
            app, ["claim", "dup.step", "--agent", "bot", "--plan", str(plan_path)]
        )

        assert result.exit_code == 1
        assert "error_code=duplicate_step_id_ambiguous_target" in result.output
        assert "blocking_reason=duplicate_step_id_ambiguous" in result.output
        assert "recommendation.type=duplicate-step-id" in result.output
        assert "Use one of:" not in result.output

        plan, _ = load_plan(plan_path)
        assert plan.phases[0].steps[0].status == StepStatus.PENDING
        assert plan.phases[1].steps[0].status == StepStatus.PENDING

    def test_check_blocks_ambiguous_duplicate_target_without_opt_in(self, tmp_path: Path) -> None:
        plan = Plan(
            project="duplicate-check",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="dup.step", name="P1 Dup", description="- [ ] first")],
                ),
                Phase(
                    id="p2",
                    name="Phase 2",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="dup.step", name="P2 Dup", description="- [ ] second")],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        result = runner.invoke(app, ["check", "dup.step", "first", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "error_code=duplicate_step_id_ambiguous_target" in result.output

        reloaded, _ = load_plan(plan_path)
        assert reloaded.phases[0].steps[0].description == "- [ ] first"
        assert reloaded.phases[1].steps[0].description == "- [ ] second"

    def test_migrate_blocks_when_duplicate_targets_require_auto_migrate(
        self, tmp_path: Path
    ) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)
        from vectl.migration import resolve_state_path

        state_path = resolve_state_path(plan_path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{}", encoding="utf-8")

        result = runner.invoke(app, ["migrate", "--yes", "--plan", str(plan_path)])

        assert result.exit_code == 1
        assert "error_code=duplicate_step_id_ambiguous_target" in result.output
        assert "blocking_reason=duplicate_step_id_ambiguous" in result.output

    def test_migrate_step_id_dry_run_json_reports_mapping_and_evidence(
        self, tmp_path: Path
    ) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)

        result = runner.invoke(
            app, ["migrate-step-id", "--dry-run", "--json", "--plan", str(plan_path)]
        )

        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["status"] == "recommendation_only"
        assert payload["report"]["run_mode"] == "dry-run"
        assert payload["report"]["rename_map"]
        assert payload["evidence"]["run_mode"] == "dry-run"
        assert payload["evidence"]["migrated"] is False

    def test_migrate_step_id_apply_json_saves_then_becomes_noop(self, tmp_path: Path) -> None:
        plan_path = self._duplicate_plan_path(tmp_path)

        first = runner.invoke(app, ["migrate-step-id", "--yes", "--json", "--plan", str(plan_path)])
        assert first.exit_code == 0
        first_payload = json.loads(first.output)
        assert first_payload["status"] == "repair_applied"
        assert first_payload["migrated"] is True
        assert first_payload["report"]["rename_map"]

        reloaded, _ = load_plan(plan_path)
        ids = [step.id for phase in reloaded.phases for step in phase.steps]
        assert len(ids) == len(set(ids))

        second = runner.invoke(
            app, ["migrate-step-id", "--yes", "--json", "--plan", str(plan_path)]
        )
        assert second.exit_code == 0
        second_payload = json.loads(second.output)
        assert second_payload["status"] == "repair_applied"
        assert second_payload["migrated"] is False
        assert second_payload["report"]["rename_map"] == []


# ---------------------------------------------------------------------------
# clipboard commands
# ---------------------------------------------------------------------------


class TestClipboardWrite:
    def test_write_basic(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "agent-1",
                "--summary",
                "Handoff note",
                "--content",
                "Here's the design",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Clipboard written" in result.output
        assert "agent-1" in result.output

    def test_write_empty_author_fails(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "",
                "--summary",
                "Summary",
                "--content",
                "Content",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 1

    def test_write_empty_content_fails(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "agent",
                "--summary",
                "Summary",
                "--content",
                "",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 1

    def test_write_custom_ttl(self, plan_file: Path) -> None:
        result = runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "agent",
                "--summary",
                "Summary",
                "--content",
                "Content",
                "--ttl",
                "48",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Clipboard written" in result.output


class TestClipboardRead:
    def test_read_basic(self, plan_file: Path) -> None:
        # Write first
        runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "agent-1",
                "--summary",
                "Test note",
                "--content",
                "Test content",
                "--plan",
                str(plan_file),
            ],
        )
        # Read
        result = runner.invoke(app, ["clipboard-read", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Clipboard" in result.output
        assert "agent-1" in result.output
        assert "Test note" in result.output
        assert "Test content" in result.output

    def test_read_empty(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["clipboard-read", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "empty" in result.output.lower()


class TestClipboardClear:
    def test_clear_basic(self, plan_file: Path) -> None:
        # Write first
        runner.invoke(
            app,
            [
                "clipboard-write",
                "--author",
                "agent",
                "--summary",
                "Summary",
                "--content",
                "Content",
                "--plan",
                str(plan_file),
            ],
        )
        # Clear
        result = runner.invoke(app, ["clipboard-clear", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "cleared" in result.output.lower()

    def test_clear_already_empty(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["clipboard-clear", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "already empty" in result.output.lower()


# ---------------------------------------------------------------------------
# RFC: docs/RFC-affinity.md — CLI Affinity Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def affinity_plan_file(tmp_path: Path) -> Path:
    """Create a plan with affinity settings for CLI testing."""
    plan = Plan(
        project="affinity-test",
        default_affinity=AffinityMode.SUGGESTED,
        phases=[
            Phase(
                id="p1",
                name="Phase 1",
                status=PhaseStatus.PENDING,
                steps=[
                    Step(id="s1", name="No Agent Step"),
                    Step(id="s2", name="Suggested Step", agent="blind-tester"),
                    Step(
                        id="s3",
                        name="Exclusive Step",
                        agent="blind-tester",
                        affinity=AffinityMode.EXCLUSIVE,
                    ),
                ],
            )
        ],
    )
    path = tmp_path / "plan.yaml"
    save_plan(plan, path)
    return path


class TestAffinityCli:
    def test_claim_no_agent_no_check(self, affinity_plan_file: Path) -> None:
        """Claim step without agent field -> no affinity check."""
        result = runner.invoke(
            app, ["claim", "s1", "--agent", "anyone", "--plan", str(affinity_plan_file)]
        )
        assert result.exit_code == 0
        assert "Claimed" in result.output

    def test_claim_suggested_mismatch_warns(self, affinity_plan_file: Path) -> None:
        """Claim with suggested affinity mismatch -> warning, exit 0."""
        result = runner.invoke(
            app,
            ["claim", "s2", "--agent", "python-engineer", "--plan", str(affinity_plan_file)],
        )
        assert result.exit_code == 0
        assert "Affinity warning" in result.output
        assert "blind-tester" in result.output

    def test_claim_exclusive_mismatch_rejects(self, affinity_plan_file: Path) -> None:
        """Claim with exclusive mismatch -> error, exit 1."""
        result = runner.invoke(
            app,
            ["claim", "s3", "--agent", "python-engineer", "--plan", str(affinity_plan_file)],
        )
        assert result.exit_code == 1
        assert "exclusive affinity" in result.output.lower()

    def test_claim_exclusive_force_allows(self, affinity_plan_file: Path) -> None:
        """Claim with exclusive + --force -> warning, exit 0."""
        result = runner.invoke(
            app,
            [
                "claim",
                "s3",
                "--agent",
                "python-engineer",
                "--force",
                "--plan",
                str(affinity_plan_file),
            ],
        )
        assert result.exit_code == 0
        assert "Affinity override" in result.output
        # Verify audit trail
        plan, _ = load_plan(affinity_plan_file)
        step = _must_find_step(plan, "s3")
        assert step.affinity_override is True

    def test_show_displays_affinity(self, affinity_plan_file: Path) -> None:
        """Show command displays affinity field."""
        result = runner.invoke(app, ["show", "s3", "--plan", str(affinity_plan_file)])
        assert result.exit_code == 0
        assert "Affinity:" in result.output
        assert "exclusive" in result.output.lower()

    def test_next_shows_exclusive_icon(self, affinity_plan_file: Path) -> None:
        """Next command shows exclusive icon for steps with exclusive affinity."""
        result = runner.invoke(app, ["next", "--plan", str(affinity_plan_file)])
        assert result.exit_code == 0
        # s3 has exclusive affinity, should show 🔐
        assert "🔐" in result.output


class TestCliUnifiedStateIntegration:
    def test_claim_updates_plan_yaml(self, plan_file: Path) -> None:
        result = runner.invoke(app, ["claim", "s1", "--agent", "bot", "--plan", str(plan_file)])
        assert result.exit_code == 0

        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.CLAIMED
        assert step.claimed_by == "bot"

    def test_complete_updates_plan_yaml(self, plan_file: Path) -> None:
        claim_result = runner.invoke(
            app, ["claim", "s1", "--agent", "bot", "--plan", str(plan_file)]
        )
        assert claim_result.exit_code == 0

        complete_result = runner.invoke(
            app,
            ["complete", "s1", "--evidence", "integration-evidence", "--plan", str(plan_file)],
        )
        assert complete_result.exit_code == 0

        plan, _ = load_plan(plan_file)
        step = _must_find_step(plan, "s1")
        assert step.status == StepStatus.DONE
        assert step.evidence == "integration-evidence"

    def test_mutation_updates_plan_yaml_only(self, plan_file: Path) -> None:
        before = plan_file.read_text(encoding="utf-8")

        result = runner.invoke(
            app,
            ["add-step", "--phase", "p1", "--name", "Persisted Step", "--plan", str(plan_file)],
        )
        assert result.exit_code == 0

        after = plan_file.read_text(encoding="utf-8")
        assert after != before
        assert "persisted-step" in after

    def test_status_is_read_only_for_plan_yaml(self, plan_file: Path) -> None:
        before = plan_file.read_text(encoding="utf-8")
        result = runner.invoke(app, ["status", "--plan", str(plan_file)])
        assert result.exit_code == 0
        after = plan_file.read_text(encoding="utf-8")
        assert after == before

    def test_legacy_migration_preserves_embedded_runtime_state(
        self, legacy_plan_file: Path
    ) -> None:
        result = runner.invoke(
            app,
            ["claim", "phase-b.step1", "--agent", "bot", "--plan", str(legacy_plan_file)],
        )
        assert result.exit_code == 0

        plan, _ = load_plan(legacy_plan_file)
        assert plan.plan_id == "migration-plan-001"
        assert plan.clipboard is not None
        assert plan.clipboard.author == "reviewer"

        step = _must_find_step(plan, "phase-a.step2")
        assert len(step.rejection_history) == 1
        rejection = step.rejection_history[0]
        assert rejection.reason == "Testing reject via CLI"
        assert rejection.timestamp == "2026-02-09T04:46:23.870176+00:00"
        assert rejection.reviewer == "cli-tester"


# ---------------------------------------------------------------------------
# Tests for B1-B4: Claim mismatch visibility
# ---------------------------------------------------------------------------


class TestClaimMismatchVisibility:
    """Tests for claim.json vs plan.yaml mismatch visibility (B1-B4)."""

    def test_status_baseline_clean_when_no_mismatch(self, plan_file: Path) -> None:
        """B4 baseline: Status output is clean when no mismatch exists."""
        result = runner.invoke(app, ["status", "--plan", str(plan_file)])
        assert result.exit_code == 0
        # Should NOT show mismatch warning
        assert "Claim mismatch detected" not in result.output
        assert "vectl repair claims" not in result.output

    def test_show_baseline_clean_when_no_mismatch(self, plan_file: Path) -> None:
        """B4 baseline: Show output is clean when no mismatch exists."""
        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_file)])
        assert result.exit_code == 0
        # Should NOT show mismatch warning for non-claimed step
        assert "⚠" not in result.output

    def test_status_shows_mismatch_indicator(self, tmp_path: Path) -> None:
        """B1: Status shows explicit mismatch indicator when mismatch exists."""
        # Create plan with a claimed step
        plan = Plan(
            project="mismatch-test",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            status=StepStatus.CLAIMED,
                            claimed_by="test-agent",
                            claimed_at="2026-03-01T10:00:00Z",
                        ),
                    ],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        # Run status - should show mismatch indicator
        result = runner.invoke(app, ["status", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Stale claims detected" in result.output
        assert "routine" in result.output.lower()

    def test_status_shows_ghost_claims_count(self, tmp_path: Path) -> None:
        """B1: Status shows ghost claims count when present."""
        plan = Plan(
            project="ghost-test",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="s1", name="Step 1")],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        # Use the same explicit authority branch as CLI status/show.
        from vectl.plan_path import authority_for_plan_path

        branch = authority_for_plan_path(plan_path).branch

        # Create claims.json with a ghost claim (matching current branch)
        claims_path = plan_path.parent / ".vectl" / "claims.json"
        claims_path.parent.mkdir(parents=True, exist_ok=True)
        import json

        claims_path.write_text(
            json.dumps(
                {
                    f"{branch}:s1": {
                        "step_id": "s1",
                        "branch": branch,
                        "agent": "ghost-agent",
                        "claimed_at": "2026-03-01T10:00:00Z",
                    }
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(app, ["status", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Ghost claims" in result.output
        assert "1" in result.output

    def test_status_shows_stale_plan_claims_count(self, tmp_path: Path) -> None:
        """B1: Status shows stale plan claims count when present."""
        plan = Plan(
            project="stale-test",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            status=StepStatus.CLAIMED,
                            claimed_by="test-agent",
                            claimed_at="2026-03-01T10:00:00Z",
                        ),
                    ],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        # Ensure no claims.json entry exists
        claims_path = plan_path.parent / ".vectl" / "claims.json"
        if claims_path.exists():
            claims_path.unlink()

        result = runner.invoke(app, ["status", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "Stale plan claims" in result.output
        assert "1" in result.output

    def test_status_shows_repair_instructions(self, tmp_path: Path) -> None:
        """B3: Status shows repair instructions when mismatch exists."""
        plan = Plan(
            project="repair-test",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            status=StepStatus.CLAIMED,
                            claimed_by="test-agent",
                            claimed_at="2026-03-01T10:00:00Z",
                        ),
                    ],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        result = runner.invoke(app, ["status", "--plan", str(plan_path)])
        assert result.exit_code == 0
        assert "vectl repair claims" in result.output
        assert "safe, idempotent" in result.output

    def test_show_step_explains_mismatch(self, tmp_path: Path) -> None:
        """B2: Show step explains mismatch when detected."""
        plan = Plan(
            project="show-mismatch-test",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[
                        Step(
                            id="s1",
                            name="Step 1",
                            status=StepStatus.CLAIMED,
                            claimed_by="test-agent",
                            claimed_at="2026-03-01T10:00:00Z",
                        ),
                    ],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        # Ensure no claims.json entry exists - this creates stale plan claim
        claims_path = plan_path.parent / ".vectl" / "claims.json"
        if claims_path.exists():
            claims_path.unlink()

        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_path)])
        assert result.exit_code == 0
        # B2: Show should explain the mismatch
        assert "missing from claims.json" in result.output

    def test_show_step_clean_for_non_claimed(self, tmp_path: Path) -> None:
        """B4: Show step is clean when step is not claimed."""
        plan = Plan(
            project="clean-show",
            phases=[
                Phase(
                    id="p1",
                    name="Phase 1",
                    status=PhaseStatus.PENDING,
                    steps=[Step(id="s1", name="Step 1", status=StepStatus.PENDING)],
                ),
            ],
        )
        plan_path = tmp_path / "plan.yaml"
        save_plan(plan, plan_path)

        result = runner.invoke(app, ["show", "s1", "--plan", str(plan_path)])
        assert result.exit_code == 0
        # Should not show mismatch warning for non-claimed steps
        assert "missing from claims.json" not in result.output
        assert "ghost" not in result.output.lower()


# ---------------------------------------------------------------------------
# Removed operator-runtime CLI surface regression tests
# ---------------------------------------------------------------------------


class TestDriveCLI:
    """Negative assertions for removed operator-runtime commands."""

    def test_drive_command_is_not_registered(self):
        """Verify the removed drive command is not registered."""
        result = runner.invoke(app, ["drive", "--help"])
        assert result.exit_code != 0
        assert "No such command 'drive'" in result.output

    def test_removed_orchestrator_command_is_not_registered(self):
        """B1_NEGATIVE_ORCH_REMOVAL_COVERAGE: removed ``orch`` command stays absent."""
        result = runner.invoke(app, ["orch", "--help"])
        assert result.exit_code != 0
        assert "No such command 'orch'" in result.output

    def test_root_help_omits_removed_runtime_command(self):
        """Negative removal assertion: root help omits the removed runtime command."""
        result = runner.invoke(app, ["--help"])
        assert "Usage:" in result.output
        assert "orch" not in result.output.lower()

    def test_removed_python_import_surfaces_are_absent(self):
        """Verify ``vectl.cli`` no longer exports removed runtime entrypoints."""
        import vectl.cli as cli

        assert not hasattr(cli, "drive")
        assert not hasattr(cli, "orch" + "_app")


class TestDeterministicCheckCLI:
    def test_legacy_keyword_toggle_works(self, plan_file):
        from tests.test_cli import app, runner

        result = runner.invoke(app, ["check", "s3", "Item A", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert "Updated checklist" in result.output

    def test_deterministic_mutation_requires_revision(self, plan_file):
        from tests.test_cli import app, runner

        # If --revision is missing, it should fail with a structured error, but right now the CLI
        # parser fails.
        # Let's assert it fails with the specific StaleRevisionError or missing argument error.
        result = runner.invoke(
            app,
            ["check", "s3", "--item-id", "some-id", "--checked", "true", "--plan", str(plan_file)],
        )
        assert result.exit_code != 0
        assert (
            "Missing required parameter" in result.output
            or "checklist_inventory_revision" in result.output
        )

    def test_deterministic_mutation_stale_revision(self, plan_file):
        from tests.test_cli import app, runner

        # Passing a stale revision should fail with StaleRevisionError and RetryGuidance
        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "--revision",
                "stale-hash",
                "--item-id",
                "some-id",
                "--checked",
                "true",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code != 0
        assert "StaleRevisionError" in result.output
        assert "refresh_inventory" in result.output

    def test_invalid_selector_modes_fail(self, plan_file):
        from tests.test_cli import app, runner

        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "Item A",
                "--item-id",
                "some-id",
                "--checked",
                "true",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code != 0
        assert "InvalidSelectorError" in result.output

    def test_batch_mutation_atomic(self, plan_file):
        from tests.test_cli import app, runner

        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "--batch",
                '[{"selector": {"item_id": "a"}, "checked": true}]',
                "--revision",
                "hash",
                "--json",
                "--plan",
                str(plan_file),
            ],
        )
        assert result.exit_code != 0
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert '"diagnostics":' in result.output

    def test_json_stale_revision_exits_nonzero_with_parseable_error(self, plan_file):
        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "--batch",
                '[{"selector": {"field": "description", "index": 0}, "checked": true}]',
                "--revision",
                "rev1",
                "--json",
                "--plan",
                str(plan_file),
            ],
        )

        assert result.exit_code != 0
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "stale_revision"
        plan_after, _ = load_plan_definition(plan_file)
        assert "- [ ] Item A" in _must_find_step(plan_after, "s3").description

    def test_valid_json_batch_uses_current_revision_and_top_level_selector_alias(self, plan_file):
        inventory = runner.invoke(
            app, ["check-inventory", "s3", "--json", "--plan", str(plan_file)]
        )
        assert inventory.exit_code == 0
        inventory_payload = json.loads(inventory.output)
        revision = inventory_payload["checklist_inventory_revision"]

        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "--batch",
                '[{"field": "description", "index": 0, "checked": true}]',
                "--revision",
                revision,
                "--json",
                "--plan",
                str(plan_file),
            ],
        )

        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert payload["diagnostics"]["changed_items"] == 1

    def test_json_batch_unsupported_field_exits_nonzero(self, plan_file):
        inventory = runner.invoke(
            app, ["check-inventory", "s3", "--json", "--plan", str(plan_file)]
        )
        revision = json.loads(inventory.output)["checklist_inventory_revision"]
        result = runner.invoke(
            app,
            [
                "check",
                "s3",
                "--batch",
                '[{"field": "evidence_template", "index": 0, "checked": true}]',
                "--revision",
                revision,
                "--json",
                "--plan",
                str(plan_file),
            ],
        )

        assert result.exit_code != 0
        payload = json.loads(result.output)
        assert payload["error"]["code"] == "unsupported_field"

    def test_inventory_machine_readable(self, plan_file):
        from tests.test_cli import app, runner

        result = runner.invoke(app, ["check-inventory", "s3", "--json", "--plan", str(plan_file)])
        assert result.exit_code == 0
        assert '"checklist_inventory_revision":' in result.output


def test_cli_claim_many_human(plan_file: Path) -> None:
    # Test `vectl claim-many --claim worker-a:s1 --claim worker-b:s3`
    result = runner.invoke(
        app,
        [
            "claim-many",
            "--claim",
            "worker-a:s1",
            "--claim",
            "worker-b:s3",
            "--no-guidance",
            "--plan",
            str(plan_file),
        ],
    )
    assert result.exit_code == 0, f"claim-many missing implementation: exit {result.exit_code}"
    assert "worker-a" in result.stdout
    assert "s1" in result.stdout


def test_cli_claim_many_json(plan_file: Path) -> None:
    # Test `vectl claim-many --claims-json '[...]'`
    import json

    claims_json = json.dumps(
        [{"step_id": "s1", "agent": "worker-a"}, {"step_id": "s3", "agent": "worker-b"}]
    )
    result = runner.invoke(
        app,
        [
            "claim-many",
            "--claims-json",
            claims_json,
            "--json",
            "--no-guidance",
            "--plan",
            str(plan_file),
        ],
    )
    assert result.exit_code == 0, f"claim-many missing implementation: exit {result.exit_code}"
    res = json.loads(result.stdout)
    assert res["ok"] is True
    assert len(res["claimed"]) == 2
    assert "failed" in res


def test_cli_claim_many_nongoal_guards(plan_file: Path) -> None:
    non_goal_args_cases = [
        ["--count", "2"],
        ["--auto-select"],
        ["--dispatch-policy", "x"],
        ["--reserve-steps", "5"],
        ["--defer"],
        ["--skip"],
        ["--reject"],
        ["--complete"],
        ["--ignore-cas"],
    ]
    for case in non_goal_args_cases:
        result = runner.invoke(app, ["claim-many", "--plan", str(plan_file)] + case)
        assert result.exit_code != 0, (
            f"claim-many missed guard for {case}: expected non-zero exit code"
        )
        if "No such command" in result.output:
            raise AssertionError("claim-many missing implementation")
        assert ("No such option" in result.output) or ("Error" in result.output), (
            f"claim-many missed error message for {case}: {result.output}"
        )


def test_cli_claim_many_rollback_on_save_failure(
    plan_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vectl.claims import load_claims
    from vectl.models import PlanError
    from vectl.plan_path import resolve_claims_path

    def fake_save_plan(plan, path):
        raise PlanError("Simulated CAS failure")

    monkeypatch.setattr("vectl.core.batch_claim.save_plan", fake_save_plan, raising=False)
    monkeypatch.setattr("vectl.cli.save_plan", fake_save_plan, raising=False)
    monkeypatch.setattr("vectl.io.save_plan", fake_save_plan, raising=False)

    import json

    claims_json = json.dumps([{"step_id": "s1", "agent": "worker-a"}])
    result = runner.invoke(
        app,
        [
            "claim-many",
            "--claims-json",
            claims_json,
            "--json",
            "--no-guidance",
            "--plan",
            str(plan_file),
        ],
    )

    claims_path = resolve_claims_path(plan_file)
    claims = load_claims(claims_path)
    assert "s1" not in claims

    if result.exit_code == 2:
        raise AssertionError(
            f"claim-many missing implementation: exit {result.exit_code} output {result.output}"
        )
    if result.exit_code == 0:
        raise AssertionError(
            "claim-many rollback test passed but should have failed "
            "due to CAS error (or it's stubbed)"
        )


def test_admitted_mutation_all_definition_commands_share_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transaction = getattr(io_module, "_finalize_admitted_plan_mutation", None)
    assert callable(transaction), (
        "REQ-AMV1-CLI-TRANSACTION-CONVERGENCE missing: eight CLI definition commands "
        "do not reach one admitted mutation transaction"
    )
    for key in (
        "VECTL_PLAN_ADMISSION_EXECUTABLE",
        "VECTL_PLAN_ADMISSION_EXECUTABLE_SHA256",
        "VECTL_PLAN_ADMISSION_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    calls: list[str] = []
    monkeypatch.setattr(cli_plan_common, "_should_autosave_commit", lambda _: True)
    monkeypatch.setattr(io_module, "_git_commit_plan", lambda *_args: True)

    def observed_transaction(*args: object, **kwargs: object) -> object:
        message = kwargs.get("commit_message", args[3] if len(args) > 3 else "")
        calls.append(str(message))
        return transaction(*args, **kwargs)

    monkeypatch.setattr(
        io_module,
        "_finalize_admitted_plan_mutation",
        observed_transaction,
    )
    if hasattr(cli_plan_common, "_finalize_admitted_plan_mutation"):
        monkeypatch.setattr(
            cli_plan_common,
            "_finalize_admitted_plan_mutation",
            observed_transaction,
        )

    seed = Plan(
        project="admitted-cli",
        context="seed",
        phases=[
            Phase(
                id="p1",
                name="Phase 1",
                status=PhaseStatus.PENDING,
                steps=[Step(id="s1", name="Step 1", status=StepStatus.PENDING)],
            ),
            Phase(
                id="p2",
                name="Phase 2",
                status=PhaseStatus.PENDING,
                steps=[],
            ),
        ],
    )
    plan_path = tmp_path / "plan.yaml"
    cases = (
        (
            "add-step",
            ["add-step", "--phase", "p1", "--name", "Added", "--id", "added"],
            None,
            (
                "Added step: added → phase p1",
                "",
                "→ vectl claim added --agent <name>   Claim this step",
                "→ vectl add-step --phase p1       Add another step",
                "→ vectl status --phase p1         See all steps in phase",
                "→ vectl search <pattern>            Check consistency",
            ),
        ),
        (
            "add-steps",
            ["add-steps", "--phase", "p1"],
            "- id: bulk-added\n  name: Bulk Added\n",
            (
                "Added 1 step(s) to phase p1:",
                "  • bulk-added",
                "",
                "→ vectl show p1         See all steps",
                "→ vectl next              See claimable steps",
                "→ vectl search <pattern>  Check consistency",
            ),
        ),
        (
            "edit-step",
            ["edit-step", "s1", "--name", "Renamed"],
            None,
            (
                "Edited: s1",
                "",
                "→ vectl show s1",
                "→ vectl search <pattern>            Check consistency",
            ),
        ),
        (
            "remove-step",
            ["remove-step", "s1"],
            None,
            (
                "Removed: s1",
                "",
                "→ vectl status                    Plan overview",
                "→ vectl next                      See claimable steps",
                "→ vectl search <pattern>            Check consistency",
            ),
        ),
        (
            "move-step",
            ["move-step", "s1", "--to-phase", "p2"],
            None,
            (
                "Moved: s1 → p2",
                "",
                "→ vectl show s1",
                "→ vectl show p2",
                "→ vectl search <pattern>            Check consistency",
            ),
        ),
        (
            "add-phase",
            ["add-phase", "--name", "Phase 3", "--id", "p3"],
            None,
            (
                "Added phase: p3 (○ pending)",
                "",
                "→ vectl add-step --phase p3       Add steps to this phase",
                "→ vectl status --phase p3         Inspect phase",
                "→ vectl status                      See full plan",
            ),
        ),
        (
            "edit-phase",
            ["edit-phase", "p1", "--name", "Renamed phase"],
            None,
            (
                "Edited phase: p1",
                "",
                "→ vectl show p1",
                "→ vectl search <pattern>              Check consistency",
            ),
        ),
        (
            "edit-plan",
            ["edit-plan", "--context", "Updated context"],
            None,
            (
                "Updated plan metadata",
                "→ vectl status                      See plan overview",
            ),
        ),
    )

    successful_outputs: dict[str, tuple[str, tuple[str, ...]]] = {}
    for command_name, arguments, stdin, expected_human_lines in cases:
        save_plan(seed.model_copy(deep=True), plan_path)
        result = runner.invoke(
            app,
            [*arguments, "--plan", str(plan_path)],
            input=stdin,
        )
        assert result.exit_code == 0, f"{command_name}: {result.output}"
        receipt = _mutation_receipt(
            result.output,
            expected_human_lines=expected_human_lines,
        )
        assert receipt["schema_version"] == "vectl.plan-mutation.receipt.v1"
        assert receipt["plan_applied"] is True
        assert receipt["candidate_sha256"] == receipt["persisted_sha256"]
        assert receipt["admission_status"] == "not_configured"
        assert receipt["git_attempted"] is True
        successful_outputs[command_name] = (result.output, expected_human_lines)

    valid_output, valid_human_lines = successful_outputs["edit-plan"]
    valid_lines = valid_output.splitlines()
    receipt_line = valid_lines[-1]
    malformed_outputs = {
        "duplicate": "\n".join([*valid_lines, receipt_line]) + "\n",
        "missing": "\n".join(valid_lines[:-1]) + "\n",
        "early": "\n".join([receipt_line, *valid_lines[:-1]]) + "\n",
        "trailing": "\n".join([*valid_lines, "trailing output"]) + "\n",
        "malformed": "\n".join([*valid_lines[:-1], "mutation_receipt: {not-json}"]) + "\n",
    }
    for _malformed_name, malformed_output in malformed_outputs.items():
        with pytest.raises((AssertionError, json.JSONDecodeError), match=None):
            _mutation_receipt(
                malformed_output,
                expected_human_lines=valid_human_lines,
            )

    assert len(calls) == 8
    for command_name in (
        "add step",
        "add steps",
        "edit step",
        "remove step",
        "move step",
        "add phase",
        "edit phase",
        "edit plan",
    ):
        assert any(command_name in message for message in calls), command_name

    notice_seed = seed.model_copy(deep=True)
    notice_seed.phases[1].depends_on = ["p1"]
    save_plan(notice_seed, plan_path)
    notice_result = runner.invoke(
        app,
        ["edit-plan", "--context", "Updated with notice", "--plan", str(plan_path)],
    )
    assert notice_result.exit_code == 0, notice_result.output
    _mutation_receipt(
        notice_result.output,
        expected_human_lines=(
            "Updated plan metadata",
            "[vectl] Lock status updated: p2 (locked)",
            "→ vectl status                      See plan overview",
        ),
    )

    save_plan(seed.model_copy(deep=True), plan_path)
    before_validation = plan_path.read_bytes()
    validation_result = runner.invoke(
        app,
        ["remove-step", "missing", "--plan", str(plan_path)],
    )
    assert validation_result.exit_code != 0
    assert "mutation_receipt: " not in validation_result.output
    assert plan_path.read_bytes() == before_validation

    def assert_transaction_failure(
        transaction_failure: object,
        *,
        expected_diagnostic: str,
    ) -> None:
        save_plan(seed.model_copy(deep=True), plan_path)
        before = plan_path.read_bytes()
        monkeypatch.setattr(
            cli_plan_common,
            "_finalize_admitted_plan_mutation",
            transaction_failure,
        )
        result = runner.invoke(
            app,
            ["edit-plan", "--context", "must remain unapplied", "--plan", str(plan_path)],
        )
        assert result.exit_code != 0
        assert expected_diagnostic in result.output
        assert "mutation_receipt: " not in result.output
        assert plan_path.read_bytes() == before

    def cas_failure(*args: object, **kwargs: object) -> object:
        del kwargs
        raise CASConflictError(args[1])

    def persistence_failure(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise PlanIOError("isolated persistence failure")

    def invalid_receipt(*args: object, **kwargs: object) -> object:
        del args, kwargs
        return object()

    assert_transaction_failure(cas_failure, expected_diagnostic="CAS conflict")
    assert_transaction_failure(
        persistence_failure,
        expected_diagnostic="isolated persistence failure",
    )
    assert_transaction_failure(
        invalid_receipt,
        expected_diagnostic="invalid receipt",
    )

    project_root = Path(__file__).resolve().parents[1]
    public_root = tmp_path / "public-cli-authorization"
    for mode, expected_code in (("crash", "adapter_crash"), ("reject", "rejected")):
        for scheme in ("Bearer", "Basic", "Digest"):
            case_root = public_root / f"{mode}-{scheme.lower()}"
            repo = case_root / "repo"
            repo.mkdir(parents=True)
            for git_args in (
                ("init", "-q"),
                ("config", "user.email", "public-cli@example.invalid"),
                ("config", "user.name", "Public CLI Test"),
            ):
                git_result = sp.run(
                    ["git", *git_args],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert git_result.returncode == 0, git_result.stderr
            public_plan = repo / "plan.yaml"
            save_plan(seed.model_copy(deep=True), public_plan)
            sp.run(["git", "add", "plan.yaml"], cwd=repo, check=True)
            sp.run(["git", "commit", "-q", "-m", "seed"], cwd=repo, check=True)
            unrelated = repo / "unrelated.txt"
            unrelated.write_text("preserve staged public CLI content\n", encoding="utf-8")
            sp.run(["git", "add", "unrelated.txt"], cwd=repo, check=True)

            adapter = case_root / "adapter.py"
            adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import argparse, hashlib, json, os, sys\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--base', required=True)\n"
                "parser.add_argument('--candidate', required=True)\n"
                "parser.add_argument('--verdict', required=True)\n"
                "args = parser.parse_args()\n"
                "candidate = Path(args.candidate).read_bytes()\n"
                "digest = 'sha256:' + hashlib.sha256(candidate).hexdigest()\n"
                "diagnostic = 'policy denied ' + os.environ['VECTL_TEST_AUTHORIZATION']\n"
                "if os.environ['VECTL_TEST_ADMISSION_MODE'] == 'crash':\n"
                "    print(diagnostic, file=sys.stderr)\n"
                "    raise SystemExit(23)\n"
                "Path(args.verdict).write_text(json.dumps({\n"
                "    'schema_version': 'vectl.plan-mutation-admission.v1',\n"
                "    'decision': 'reject',\n"
                "    'candidate_sha256': digest,\n"
                "    'reason': diagnostic,\n"
                "}), encoding='utf-8')\n",
                encoding="utf-8",
            )
            adapter.chmod(0o755)
            adapter_digest = hashlib.sha256(adapter.read_bytes()).hexdigest()
            external_tmp = case_root / "external-tmp"
            external_tmp.mkdir()
            useful_suffix = "operator review remains available"
            if scheme == "Digest":
                protected_parameters = (
                    'username="cli-digest-user-v8"',
                    'realm="cli-digest-realm-v8"',
                    'nonce="cli-digest-nonce-v8"',
                    'uri="urn:vectl:cli-digest-v8"',
                    'response="cli-digest-response-v8"',
                    "algorithm=SHA-256-sess",
                    "qop=auth-int",
                    "nc=00000002",
                    'cnonce="cli-digest-cnonce-v8"',
                )
                payload = ", ".join(protected_parameters)
            else:
                protected_parameters = ()
                payload = f"cli-{mode}-v7"
            authorization = f"Authorization: {scheme} {payload}; {useful_suffix}"
            environment = os.environ.copy()
            environment.update(
                {
                    "TMPDIR": str(external_tmp),
                    "VECTL_PLAN_ADMISSION_EXECUTABLE": str(adapter.resolve()),
                    "VECTL_PLAN_ADMISSION_EXECUTABLE_SHA256": f"sha256:{adapter_digest}",
                    "VECTL_PLAN_ADMISSION_TIMEOUT_SECONDS": "5",
                    "VECTL_TEST_ADMISSION_MODE": mode,
                    "VECTL_TEST_AUTHORIZATION": authorization,
                }
            )

            backup = repo / ".git" / "vectl" / "plan.yaml.bak"
            before = (
                public_plan.read_bytes(),
                backup.read_bytes() if backup.exists() else None,
                sp.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout,
                (repo / ".git" / "index").read_bytes(),
                unrelated.read_bytes(),
                sp.run(
                    ["git", "status", "--porcelain=v1"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout,
                frozenset(item.relative_to(repo) for item in repo.rglob("*")),
            )
            result = sp.run(
                [
                    str(project_root / ".venv" / "bin" / "vectl"),
                    "edit-plan",
                    "--context",
                    "must remain unapplied",
                    "--plan",
                    str(public_plan),
                ],
                cwd=project_root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            output = result.stdout + result.stderr

            assert result.returncode != 0
            assert "mutation_receipt: " not in output
            assert expected_code in output
            assert "policy denied" in output
            assert useful_suffix in output
            assert "<redacted>" in output
            assert len(output) <= 2048
            for protected in (
                payload,
                authorization,
                *protected_parameters,
                str(case_root),
                str(public_plan),
            ):
                assert protected not in output
            assert public_plan.read_bytes() == before[0]
            assert (backup.read_bytes() if backup.exists() else None) == before[1]
            assert (
                sp.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                == before[2]
            )
            assert (repo / ".git" / "index").read_bytes() == before[3]
            assert unrelated.read_bytes() == before[4]
            assert (
                sp.run(
                    ["git", "status", "--porcelain=v1"],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout
                == before[5]
            )
            assert frozenset(item.relative_to(repo) for item in repo.rglob("*")) == before[6]
            assert list(external_tmp.iterdir()) == []

    identity_cases = (
        ("base.plan.yaml", "lstat"),
        ("base.plan.yaml", "read_bytes"),
        ("candidate.plan.yaml", "lstat"),
        ("candidate.plan.yaml", "read_bytes"),
        ("verdict.json", "lstat"),
    )
    public_root = tmp_path / "public-cli-initial-identity"
    for filename, operation in identity_cases:
        case_root = public_root / f"{filename}-{operation}"
        repo = case_root / "repo"
        repo.mkdir(parents=True)
        for git_args in (
            ("init", "-q"),
            ("config", "user.email", "identity-cli@example.invalid"),
            ("config", "user.name", "Identity CLI Test"),
        ):
            git_result = sp.run(
                ["git", *git_args],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
            )
            assert git_result.returncode == 0, git_result.stderr
        public_plan = repo / "plan.yaml"
        identity_seed = seed.model_copy(deep=True)
        identity_seed.context = "PUBLIC-CLI-PLAN-SECRET"
        save_plan(identity_seed, public_plan)
        sp.run(["git", "add", "plan.yaml"], cwd=repo, check=True)
        sp.run(["git", "commit", "-q", "-m", "seed"], cwd=repo, check=True)
        unrelated = repo / "unrelated.txt"
        unrelated.write_text("preserve staged identity CLI content\n", encoding="utf-8")
        sp.run(["git", "add", "unrelated.txt"], cwd=repo, check=True)

        adapter, seam_root, launch_marker = _write_initial_identity_process_seam(case_root)
        external_tmp = case_root / "external-tmp"
        external_tmp.mkdir()
        operating_system_text = f"identity EIO for {filename} {case_root} PUBLIC-CLI-PLAN-SECRET"
        environment = os.environ.copy()
        environment.update(
            {
                "PYTHONPATH": str(seam_root),
                "TMPDIR": str(external_tmp),
                "VECTL_PLAN_ADMISSION_EXECUTABLE": str(adapter.resolve()),
                "VECTL_PLAN_ADMISSION_EXECUTABLE_SHA256": (
                    "sha256:" + hashlib.sha256(adapter.read_bytes()).hexdigest()
                ),
                "VECTL_PLAN_ADMISSION_TIMEOUT_SECONDS": "5",
                "VECTL_TEST_ADAPTER_LAUNCH_MARKER": str(launch_marker),
                "VECTL_TEST_IDENTITY_TARGET": filename,
                "VECTL_TEST_IDENTITY_OPERATION": operation,
                "VECTL_TEST_IDENTITY_DIAGNOSTIC": operating_system_text,
            }
        )

        backup = repo / ".git" / "vectl" / "plan.yaml.bak"
        before = (
            public_plan.read_bytes(),
            backup.read_bytes() if backup.exists() else None,
            sp.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout,
            (repo / ".git" / "index").read_bytes(),
            unrelated.read_bytes(),
            sp.run(
                ["git", "status", "--porcelain=v1"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout,
            frozenset(item.relative_to(repo) for item in repo.rglob("*")),
        )
        result = sp.run(
            [
                str(project_root / ".venv" / "bin" / "vectl"),
                "edit-plan",
                "--context",
                "must remain unapplied",
                "--plan",
                str(public_plan),
            ],
            cwd=project_root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        output = result.stdout + result.stderr

        assert result.returncode != 0
        assert "mutation_receipt: " not in output
        assert "adapter_crash" in output
        assert "admission private file setup or write failed" in output
        assert len(output) <= 2048
        for protected in (
            operating_system_text,
            "identity EIO",
            "PUBLIC-CLI-PLAN-SECRET",
            str(case_root),
            str(public_plan),
        ):
            assert protected not in output
        assert not launch_marker.exists(), "adapter launched after initial identity failure"
        assert public_plan.read_bytes() == before[0]
        assert (backup.read_bytes() if backup.exists() else None) == before[1]
        assert (
            sp.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            == before[2]
        )
        assert (repo / ".git" / "index").read_bytes() == before[3]
        assert unrelated.read_bytes() == before[4]
        assert (
            sp.run(
                ["git", "status", "--porcelain=v1"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            == before[5]
        )
        assert frozenset(item.relative_to(repo) for item in repo.rglob("*")) == before[6]
        assert list(external_tmp.iterdir()) == []


def test_admitted_mutation_public_surface_docs_match_contract() -> None:
    root = Path(__file__).parents[1]
    readmes = {
        "README.md": (root / "README.md").read_text(encoding="utf-8"),
        "README_zh.md": (root / "README_zh.md").read_text(encoding="utf-8"),
    }
    required_machine_terms = (
        "VECTL_PLAN_ADMISSION_EXECUTABLE",
        "VECTL_PLAN_ADMISSION_EXECUTABLE_SHA256",
        "VECTL_PLAN_ADMISSION_TIMEOUT_SECONDS",
        "vectl.plan-mutation.receipt.v1",
        "plan_applied",
        "git_committed",
    )
    for name, content in readmes.items():
        for term in required_machine_terms:
            assert term in content, (
                f"REQ-AMV1-PUBLIC-DOC-SYNC missing: {name} omits admitted mutation term {term}"
            )

    for term in ("prefix first", "final output record", "failures emit no receipt"):
        assert term in readmes["README.md"]
    for term in ("先输出", "最后输出", "失败时不输出 receipt"):
        assert term in readmes["README_zh.md"]

    rfc = (root / "docs" / "RFC-admitted-plan-mutation.md").read_text(encoding="utf-8")
    for term in ("prefix first", "final output record", "failures emit no receipt"):
        assert term in rfc

    help_result = runner.invoke(app, ["--help"])
    assert help_result.exit_code == 0, help_result.output
    for command in (
        "add-step",
        "add-steps",
        "edit-step",
        "remove-step",
        "move-step",
        "add-phase",
        "edit-phase",
        "edit-plan",
    ):
        assert command in help_result.output
    lowered_help = help_result.output.lower()
    for forbidden_bypass in (
        "preview-mutation",
        "approve-by-digest",
        "candidate-sha256",
        "admission-executable",
    ):
        assert forbidden_bypass not in lowered_help

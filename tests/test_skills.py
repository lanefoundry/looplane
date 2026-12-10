from __future__ import annotations

import pytest

from looplane.skills import (
    ProjectSkill,
    SkillError,
    curate_project_skills,
    load_project_skills,
    render_skill_context,
    render_skill_metadata,
    select_project_skills,
    skill_setup_hint,
    skill_unavailable_reason,
)


def test_load_project_skills_reads_bounded_markdown_frontmatter(tmp_path) -> None:
    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "review.md").write_text(
        """---
name: reviewer
description: Review patch risks.
---
# Review

Check regression risk before final output.
""",
        encoding="utf-8",
    )

    loaded = load_project_skills(tmp_path)
    rendered = render_skill_context(loaded)

    assert len(loaded) == 1
    assert loaded[0].name == "reviewer"
    assert loaded[0].description == "Review patch risks."
    assert loaded[0].source == ".looplane/skills/review.md"
    assert "Project skills from .looplane/skills" in rendered
    assert "Check regression risk" in rendered


def test_load_project_skills_rejects_symlink_and_bad_frontmatter(tmp_path) -> None:
    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    target = tmp_path / "outside.md"
    target.write_text("outside", encoding="utf-8")
    (skills / "linked.md").symlink_to(target)

    with pytest.raises(SkillError, match="regular markdown file"):
        load_project_skills(tmp_path)

    (skills / "linked.md").unlink()
    (skills / "bad.md").write_text("---\nunsupported: value\n---\nbody", encoding="utf-8")

    with pytest.raises(SkillError, match="unsupported"):
        load_project_skills(tmp_path)


def test_select_project_skills_uses_exact_on_demand_names(tmp_path) -> None:
    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "review.md").write_text("---\nname: reviewer\n---\nReview.", encoding="utf-8")
    (skills / "test.md").write_text("---\nname: test-writer\n---\nTest.", encoding="utf-8")
    loaded = load_project_skills(tmp_path)

    selected = select_project_skills(loaded, ("test-writer",))

    assert [skill.name for skill in selected] == ["test-writer"]
    with pytest.raises(SkillError, match="unknown enabled skill"):
        select_project_skills(loaded, ("missing",))


def test_render_skill_metadata_lists_names_and_descriptions(tmp_path) -> None:
    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text(
        "---\nname: deploy\ndescription: Deploy to production.\n---\nDeploy steps.",
        encoding="utf-8",
    )
    (skills / "review.md").write_text(
        "---\nname: review\n---\nReview checklist.",
        encoding="utf-8",
    )
    loaded = load_project_skills(tmp_path)
    metadata = render_skill_metadata(loaded)

    assert "invoke_skill" in metadata
    assert "deploy - Deploy to production." in metadata
    assert "review" in metadata
    assert "Deploy steps." not in metadata
    assert "Review checklist." not in metadata


def test_render_skill_metadata_empty_returns_empty_string() -> None:
    assert render_skill_metadata(()) == ""


def test_execute_invoke_skill_finds_by_name(tmp_path) -> None:
    from looplane.agent.skill_dispatch import execute_invoke_skill
    from looplane.contracts import ToolCall

    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text("---\nname: deploy\n---\nDeploy.", encoding="utf-8")
    (skills / "review.md").write_text("---\nname: review\n---\nReview.", encoding="utf-8")
    loaded = load_project_skills(tmp_path)

    call = ToolCall(tool_call_id="tc1", name="invoke_skill", arguments={"name": "deploy"})
    obs = execute_invoke_skill(call, loaded)
    assert obs.ok is True
    assert "Deploy." in obs.content

    call_miss = ToolCall(tool_call_id="tc2", name="invoke_skill", arguments={"name": "nonexistent"})
    obs_miss = execute_invoke_skill(call_miss, loaded)
    assert obs_miss.ok is False


def test_invoke_skill_definition_includes_skill_metadata(tmp_path) -> None:
    from looplane.agent.skill_dispatch import invoke_skill_definition

    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text(
        "---\nname: deploy\ndescription: Ship it.\n---\nSteps.",
        encoding="utf-8",
    )
    loaded = load_project_skills(tmp_path)
    pairs = tuple((s.name, s.description) for s in loaded)
    definition = invoke_skill_definition(pairs)

    assert definition.name == "invoke_skill"
    assert definition.read_only is True
    assert "deploy - Ship it." in definition.description
    assert definition.input_schema["required"] == ["name"]


def test_execute_invoke_skill_returns_body(tmp_path) -> None:
    from looplane.agent.skill_dispatch import execute_invoke_skill
    from looplane.contracts import ToolCall

    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text(
        "---\nname: deploy\ndescription: Ship it.\n---\nRun deploy script.",
        encoding="utf-8",
    )
    loaded = load_project_skills(tmp_path)
    call = ToolCall(tool_call_id="tc1", name="invoke_skill", arguments={"name": "deploy"})

    obs = execute_invoke_skill(call, loaded)

    assert obs.ok is True
    assert "Run deploy script." in obs.content
    assert "Ship it." in obs.content


def test_execute_invoke_skill_unknown_name(tmp_path) -> None:
    from looplane.agent.skill_dispatch import execute_invoke_skill
    from looplane.contracts import ToolCall

    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True)
    (skills / "deploy.md").write_text("---\nname: deploy\n---\nDeploy.", encoding="utf-8")
    loaded = load_project_skills(tmp_path)
    call = ToolCall(tool_call_id="tc1", name="invoke_skill", arguments={"name": "missing"})

    obs = execute_invoke_skill(call, loaded)

    assert obs.ok is False
    assert "Unknown skill" in (obs.error or "")


def _write_skill(tmp_path, filename: str, text: str):
    skills = tmp_path / ".looplane" / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    path = skills / filename
    path.write_text(text, encoding="utf-8")
    return path


def test_skill_requires_gating_marks_unavailable(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LOOPLANE_TEST_SKILL_TOKEN", raising=False)
    _write_skill(
        tmp_path,
        "deploy.md",
        "---\nname: deploy\nrequires_bins: definitely-missing-bin-xyz\n"
        "requires_env: LOOPLANE_TEST_SKILL_TOKEN\n---\nDeploy.",
    )
    _write_skill(tmp_path, "plain.md", "---\nname: plain\n---\nPlain.")

    loaded = load_project_skills(tmp_path)
    by_name = {skill.name: skill for skill in loaded}

    assert skill_unavailable_reason(by_name["deploy"]) is not None
    assert "definitely-missing-bin-xyz" in (skill_unavailable_reason(by_name["deploy"]) or "")
    assert skill_unavailable_reason(by_name["plain"]) is None
    assert "unavailable" in render_skill_metadata(loaded)

    with pytest.raises(SkillError, match="unavailable"):
        select_project_skills(loaded, ("deploy",))
    assert select_project_skills(loaded, ("plain",))[0].name == "plain"


def test_execute_invoke_skill_rejects_unavailable(tmp_path, monkeypatch) -> None:
    from looplane.agent.skill_dispatch import execute_invoke_skill
    from looplane.contracts import ToolCall

    monkeypatch.setenv("LOOPLANE_TEST_SKILL_TOKEN", "set")
    _write_skill(
        tmp_path,
        "deploy.md",
        "---\nname: deploy\nrequires_env: LOOPLANE_TEST_SKILL_TOKEN\n---\nDeploy.",
    )
    loaded = load_project_skills(tmp_path)
    call = ToolCall(tool_call_id="tc1", name="invoke_skill", arguments={"name": "deploy"})

    obs = execute_invoke_skill(call, loaded)

    assert obs.ok is True
    assert "Deploy." in obs.content


def test_skill_setup_hint_extracts_first_setup_section_bounded() -> None:
    skill = ProjectSkill(
        name="deploy",
        body=(
            "# Deploy\n\nIntro.\n\n## setup\n\nExport   the token\n"
            "(`export TOKEN=...`)  before running.\n\n## Usage\n\nIgnore this part."
        ),
        source=".looplane/skills/deploy.md",
    )

    hint = skill_setup_hint(skill)

    assert hint == "Export the token (`export TOKEN=...`) before running."
    long_skill = ProjectSkill(
        name="long",
        body=f"## Setup\n\n{'x' * 600}\n\n## Next\n\ntail",
        source=".looplane/skills/long.md",
    )
    assert skill_setup_hint(long_skill) == "x" * 500
    assert (
        skill_setup_hint(
            ProjectSkill(name="plain", body="No setup here.", source=".looplane/skills/p.md")
        )
        is None
    )
    assert (
        skill_setup_hint(
            ProjectSkill(
                name="empty",
                body="## Setup\n\n## Next\n\nbody",
                source=".looplane/skills/e.md",
            )
        )
        is None
    )


def test_unavailable_skill_metadata_and_invoke_error_include_setup_hint(
    tmp_path, monkeypatch
) -> None:
    from looplane.agent.skill_dispatch import execute_invoke_skill
    from looplane.contracts import ToolCall

    monkeypatch.delenv("LOOPLANE_TEST_SKILL_TOKEN", raising=False)
    _write_skill(
        tmp_path,
        "deploy.md",
        "---\nname: deploy\nrequires_env: LOOPLANE_TEST_SKILL_TOKEN\n---\n"
        "Deploy steps.\n\n## Setup\n\n"
        "Set LOOPLANE_TEST_SKILL_TOKEN in your env.\n\n## Usage\n\nRun it.",
    )
    loaded = load_project_skills(tmp_path)

    metadata = render_skill_metadata(loaded)
    assert "unavailable:" in metadata
    assert "setup: Set LOOPLANE_TEST_SKILL_TOKEN in your env." in metadata

    call = ToolCall(tool_call_id="tc-setup", name="invoke_skill", arguments={"name": "deploy"})
    obs = execute_invoke_skill(call, loaded)
    assert obs.ok is False
    assert "Setup: Set LOOPLANE_TEST_SKILL_TOKEN in your env." in (obs.error or "")


def test_curate_archives_old_unpinned_and_keeps_pinned(tmp_path) -> None:
    import os
    from datetime import UTC, datetime

    old = _write_skill(tmp_path, "old.md", "---\nname: oldskill\n---\nOld.")
    stale = _write_skill(tmp_path, "stale.md", "---\nname: staleskill\n---\nStale.")
    pinned = _write_skill(
        tmp_path, "pinned.md", "---\nname: pinnedskill\npinned: true\n---\nPinned."
    )
    now = datetime.now(UTC).timestamp()
    os.utime(old, (now - 40 * 86400, now - 40 * 86400))
    os.utime(pinned, (now - 40 * 86400, now - 40 * 86400))
    os.utime(stale, (now - 20 * 86400, now - 20 * 86400))

    report = curate_project_skills(tmp_path, now=datetime.now(UTC))

    assert report.archived == ("oldskill",)
    assert report.stale == ("staleskill",)
    assert report.pinned_skipped == ("pinnedskill",)
    assert not old.exists()
    assert (tmp_path / ".looplane" / "skills" / ".archive" / "old.md").exists()
    assert stale.exists() and pinned.exists()
    # Archived skills no longer load.
    assert {skill.name for skill in load_project_skills(tmp_path)} == {"staleskill", "pinnedskill"}

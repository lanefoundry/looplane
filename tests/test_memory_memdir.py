"""Tests for the Markdown memdir memory system and session extraction."""

from __future__ import annotations

from pathlib import Path

from looplane.contracts import (
    Message,
    RunStatus,
    ToolCall,
    ToolObservation,
    VerificationOutcome,
)
from looplane.memory import (
    MemoryFile,
    load_memory_files,
    relevant_memory_files,
    render_known_context,
    save_memory_file,
)


class TestSaveAndLoad:
    def test_save_creates_markdown_with_frontmatter(self, tmp_path: Path) -> None:
        mem = save_memory_file(
            memory_type="project_fact",
            description="Uses pytest for testing",
            body="The project runs pytest with -x -q flags.",
            slug="testing-setup",
            project=tmp_path / "repo",
            memory_dir=tmp_path / "memory",
        )
        assert mem.slug == "testing-setup"
        assert mem.type == "project_fact"
        path = tmp_path / "memory" / "testing-setup.md"
        assert path.exists()
        content = path.read_text()
        assert "type: project_fact" in content
        assert "description: Uses pytest for testing" in content
        assert "The project runs pytest with -x -q flags." in content

    def test_load_reads_saved_files(self, tmp_path: Path) -> None:
        mem_dir = tmp_path / "memory"
        save_memory_file(
            memory_type="session_summary",
            description="Worked on auth module",
            body="Fixed login bug in auth.py, added tests.",
            slug="session-abc",
            memory_dir=mem_dir,
        )
        save_memory_file(
            memory_type="user_preference",
            description="Prefers concise answers",
            body="User asked for terse responses.",
            slug="user-concise",
            memory_dir=mem_dir,
        )
        loaded = load_memory_files(mem_dir)
        assert len(loaded) == 2
        slugs = {m.slug for m in loaded}
        assert "session-abc" in slugs
        assert "user-concise" in slugs

    def test_load_skips_malformed_files(self, tmp_path: Path) -> None:
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir(parents=True)
        (mem_dir / "bad.md").write_text("no frontmatter here")
        (mem_dir / "empty.md").write_text("---\ntype: project_fact\n---\n")
        save_memory_file(
            memory_type="project_fact",
            description="Good file",
            body="This one is valid.",
            slug="good",
            memory_dir=mem_dir,
        )
        loaded = load_memory_files(mem_dir)
        assert len(loaded) == 1
        assert loaded[0].slug == "good"

    def test_auto_slugify_from_description(self, tmp_path: Path) -> None:
        mem = save_memory_file(
            memory_type="session_summary",
            description="Debugged the WebSocket reconnect issue",
            body="Found the root cause in connection handler.",
            memory_dir=tmp_path / "memory",
        )
        assert mem.slug
        assert "/" not in mem.slug
        assert " " not in mem.slug

    def test_load_empty_directory(self, tmp_path: Path) -> None:
        assert load_memory_files(tmp_path / "nonexistent") == ()

    def test_load_respects_max_files(self, tmp_path: Path) -> None:
        mem_dir = tmp_path / "memory"
        for i in range(5):
            save_memory_file(
                memory_type="project_fact",
                description=f"Fact {i}",
                body=f"Body {i}",
                slug=f"fact-{i}",
                memory_dir=mem_dir,
            )
        loaded = load_memory_files(mem_dir, max_files=3)
        assert len(loaded) == 3


class TestRelevantMemoryFiles:
    def test_filters_by_project(self, tmp_path: Path) -> None:
        mem_dir = tmp_path / "memory"
        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()
        save_memory_file(
            memory_type="session_summary",
            description="Work on repo A",
            body="Fixed bugs in repo A.",
            slug="session-a",
            project=repo_a,
            memory_dir=mem_dir,
        )
        save_memory_file(
            memory_type="session_summary",
            description="Work on repo B",
            body="Fixed bugs in repo B.",
            slug="session-b",
            project=repo_b,
            memory_dir=mem_dir,
        )
        save_memory_file(
            memory_type="user_preference",
            description="Global preference",
            body="Likes concise code.",
            slug="user-pref",
            memory_dir=mem_dir,
        )
        relevant = relevant_memory_files(project=repo_a, memory_dir=mem_dir)
        slugs = {m.slug for m in relevant}
        assert "session-a" in slugs
        assert "user-pref" in slugs
        assert "session-b" not in slugs

    def test_scores_by_instruction_relevance(self, tmp_path: Path) -> None:
        mem_dir = tmp_path / "memory"
        repo = tmp_path / "repo"
        repo.mkdir()
        save_memory_file(
            memory_type="session_summary",
            description="Fixed authentication login bug",
            body="Corrected session token expiry in auth.py.",
            slug="auth-fix",
            project=repo,
            memory_dir=mem_dir,
        )
        save_memory_file(
            memory_type="session_summary",
            description="Refactored database migrations",
            body="Moved alembic scripts to new directory structure.",
            slug="db-refactor",
            project=repo,
            memory_dir=mem_dir,
        )
        save_memory_file(
            memory_type="session_summary",
            description="Updated CSS styling for dashboard",
            body="Changed color theme and layout grid.",
            slug="css-update",
            project=repo,
            memory_dir=mem_dir,
        )
        # With limit=2 and instruction about auth, the auth memory should rank first
        relevant = relevant_memory_files(
            project=repo,
            memory_dir=mem_dir,
            limit=2,
            instruction="Fix the authentication token validation bug",
        )
        assert len(relevant) == 2
        slugs = [m.slug for m in relevant]
        assert slugs[0] == "auth-fix"


class TestRenderKnownContext:
    def test_renders_both_entries_and_files(self, tmp_path: Path) -> None:
        from looplane.memory import MemoryEntry, remember

        remember("user: likes tests", memory_path=tmp_path / "m.jsonl")
        entries = (
            MemoryEntry(
                type="user_preference",
                name="user preference",
                description="likes tests",
            ),
        )
        files = (
            MemoryFile(
                slug="session-x",
                type="session_summary",
                description="Worked on auth",
                body="Fixed login flow.",
            ),
        )
        rendered = render_known_context(entries, files)
        assert "[user] likes tests" in rendered
        assert "Worked on auth" in rendered
        assert "Fixed login flow." in rendered

    def test_empty_returns_empty(self) -> None:
        assert render_known_context((), ()) == ""


class TestSessionExtraction:
    def test_extract_session_memory(self, tmp_path: Path) -> None:
        from looplane.agent.memory_extraction import extract_session_memory

        messages = [
            Message(role="user", content="Fix the login bug"),
            Message(
                role="assistant",
                content="I'll look at auth.py",
                tool_calls=(ToolCall(name="read_file", arguments={"path": "src/auth.py"}),),
            ),
            ToolObservation(tool_call_id="tc1", name="read_file", ok=True, content="file content"),
            Message(
                role="assistant",
                content="Found the issue, fixing now",
                tool_calls=(
                    ToolCall(
                        name="apply_patch",
                        arguments={"path": "src/auth.py"},
                    ),
                ),
            ),
            ToolObservation(tool_call_id="tc2", name="apply_patch", ok=True, content="applied"),
            Message(role="assistant", content="Fixed the login bug."),
        ]
        repo = tmp_path / "repo"
        repo.mkdir()
        mem = extract_session_memory(
            run_id="abc123",
            instruction="Fix the login bug in auth.py",
            messages=messages,
            status=RunStatus.COMPLETED,
            summary="Fixed login bug by correcting session check.",
            verification=(
                VerificationOutcome(name="pytest", argv=("pytest",), ok=True, exit_code=0),
            ),
            step_count=5,
            project=repo,
            memory_dir=tmp_path / "memory",
        )
        assert mem is not None
        assert mem.type == "session_summary"
        assert "auth.py" in mem.body
        assert "pytest: passed" in mem.body
        assert "read_file" in mem.body

    def test_extract_captures_errors(self, tmp_path: Path) -> None:
        from looplane.agent.memory_extraction import extract_session_memory

        messages = [
            Message(role="user", content="Run tests"),
            Message(
                role="assistant",
                content="Running tests",
                tool_calls=(ToolCall(name="shell", arguments={"command": "pytest"}),),
            ),
            ToolObservation(
                tool_call_id="tc1",
                name="shell",
                ok=False,
                content="",
                error="FileNotFoundError: conftest.py not found",
            ),
        ]
        repo = tmp_path / "repo"
        repo.mkdir()
        mem = extract_session_memory(
            run_id="def456",
            instruction="Run tests",
            messages=messages,
            status=RunStatus.FAILED,
            summary="Tests failed.",
            verification=(),
            step_count=2,
            project=repo,
            memory_dir=tmp_path / "memory",
        )
        assert mem is not None
        assert "FileNotFoundError" in mem.body
        assert "failed" in mem.body

    def test_persist_compaction_summary(self, tmp_path: Path) -> None:
        from looplane.agent.memory_extraction import persist_compaction_summary

        repo = tmp_path / "repo"
        repo.mkdir()
        mem = persist_compaction_summary(
            run_id="run-789",
            summary_text="The user asked about authentication. "
            "We found a bug in session handling and fixed it by adding a check for expired tokens.",
            project=repo,
            memory_dir=tmp_path / "memory",
        )
        assert mem is not None
        assert mem.type == "session_summary"
        assert "authentication" in mem.body

    def test_persist_compaction_skips_short_summaries(self, tmp_path: Path) -> None:
        from looplane.agent.memory_extraction import persist_compaction_summary

        repo = tmp_path / "repo"
        repo.mkdir()
        mem = persist_compaction_summary(
            run_id="run-short",
            summary_text="ok",
            project=repo,
            memory_dir=tmp_path / "memory",
        )
        assert mem is None


def _write_backdated_memory(
    mem_dir: Path,
    *,
    slug: str,
    memory_type: str,
    body: str,
    days_ago: int,
    repo: Path,
) -> Path:
    import os
    import time

    mem = save_memory_file(
        memory_type=memory_type,  # type: ignore[arg-type]
        description=f"Fact {slug}",
        body=body,
        slug=slug,
        project=repo,
        memory_dir=mem_dir,
    )
    path = mem_dir / f"{slug}.md"
    stamp = time.time() - days_ago * 86400
    os.utime(path, (stamp, stamp))
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    lines = [
        f"created_at: {mem.created_at.isoformat()}" if line.startswith("created_at:") else line
        for line in lines
    ]
    # created_at derives from frontmatter when present; rewrite it to the old date.
    from datetime import UTC, datetime

    old_iso = datetime.fromtimestamp(stamp, tz=UTC).isoformat()
    lines = [f"created_at: {old_iso}" if line.startswith("created_at:") else line for line in lines]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestMemoryDream:
    def test_relevant_files_record_recall_usage(self, tmp_path: Path) -> None:
        import json

        repo = tmp_path / "repo"
        mem_dir = tmp_path / "memory"
        save_memory_file(
            memory_type="project_fact",
            description="Uses pytest",
            body="pytest -x -q",
            slug="testing",
            project=repo,
            memory_dir=mem_dir,
        )

        relevant_memory_files(project=repo, memory_dir=mem_dir)
        usage = json.loads((mem_dir / ".usage.json").read_text(encoding="utf-8"))
        assert usage["testing"]["recalls"] == 1

        relevant_memory_files(project=repo, memory_dir=mem_dir)
        usage = json.loads((mem_dir / ".usage.json").read_text(encoding="utf-8"))
        assert usage["testing"]["recalls"] == 2

    def test_dream_archives_stale_unrecalled_and_duplicates(self, tmp_path: Path) -> None:
        from looplane.memory import run_memory_dream

        repo = tmp_path / "repo"
        mem_dir = tmp_path / "memory"
        _write_backdated_memory(
            mem_dir,
            slug="stale",
            memory_type="project_fact",
            body="old fact",
            days_ago=120,
            repo=repo,
        )
        _write_backdated_memory(
            mem_dir,
            slug="recalled",
            memory_type="project_fact",
            body="used fact",
            days_ago=120,
            repo=repo,
        )
        _write_backdated_memory(
            mem_dir,
            slug="pref",
            memory_type="user_preference",
            body="likes concise output",
            days_ago=120,
            repo=repo,
        )
        _write_backdated_memory(
            mem_dir,
            slug="dup-new",
            memory_type="project_fact",
            body="same body",
            days_ago=1,
            repo=repo,
        )
        _write_backdated_memory(
            mem_dir,
            slug="dup-old",
            memory_type="project_fact",
            body="same body",
            days_ago=1,
            repo=repo,
        )
        # dup-old must sort older in load order (mtime desc): backdate its mtime more.
        import os
        import time

        old_stamp = time.time() - 2 * 86400
        os.utime(mem_dir / "dup-old.md", (old_stamp, old_stamp))
        # Mark "recalled" as recalled once via the sidecar.
        (mem_dir / ".usage.json").write_text(
            '{"recalled": {"recalls": 3, "last_recalled_at": "2026-01-01T00:00:00+00:00"}}',
            encoding="utf-8",
        )

        report = run_memory_dream(memory_dir=mem_dir)

        assert report.archived == ("stale",)
        assert report.duplicates_archived == ("dup-old",)
        assert (mem_dir / ".archive" / "stale.md").exists()
        assert (mem_dir / ".archive" / "dup-old.md").exists()
        assert (mem_dir / "recalled.md").exists()
        assert (mem_dir / "pref.md").exists()
        assert (mem_dir / "dup-new.md").exists()
        assert {m.slug for m in load_memory_files(mem_dir)} == {"recalled", "pref", "dup-new"}

    def test_dream_dry_run_moves_nothing(self, tmp_path: Path) -> None:
        from looplane.memory import run_memory_dream

        repo = tmp_path / "repo"
        mem_dir = tmp_path / "memory"
        path = _write_backdated_memory(
            mem_dir, slug="stale", memory_type="project_fact", body="old", days_ago=120, repo=repo
        )

        report = run_memory_dream(memory_dir=mem_dir, dry_run=True)

        assert report.archived == ("stale",)
        assert path.exists()
        assert not (mem_dir / ".archive").exists()

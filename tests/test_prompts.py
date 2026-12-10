from looplane.contracts import Message, ToolDefinition, ToolObservation, VerificationCommand
from looplane.prompts import (
    A10_SUBAGENT_PLANNER_POLICY_VERSION,
    CODING_AGENT_PROMPT_VERSION,
    CODING_AGENT_SYSTEM_PROMPT,
    CONTEXT_PRESSURE_REMINDER_VERSION,
    CONTEXT_SUMMARY_FALLBACK_VERSION,
    INTERACTION_CONTEXT_VERSION,
    WORKSPACE_CONTEXT_REMINDER_VERSION,
    WORKSPACE_STATE_CONTEXT_VERSION,
    PromptSection,
    build_coding_agent_system_prompt,
    build_context_pressure_reminder,
    build_history_summary_fallback_message,
    build_workspace_context_reminder,
    prune_tool_result_items,
    render_interaction_prompt_context,
    render_prompt_sections,
    render_runtime_prompt_context,
    render_subagent_planner_policy,
    render_task_request,
    render_tool_prompt_context,
    render_workspace_prompt_context,
)


def test_m3_prompt_versions_the_observed_exact_edit_guidance() -> None:
    assert CODING_AGENT_PROMPT_VERSION == "m3-exact-edit-v7"
    assert "read a file before editing" in CODING_AGENT_SYSTEM_PROMPT
    assert "Prefer replace_text" in CODING_AGENT_SYSTEM_PROMPT
    assert "Use apply_patch for multi-hunk" in CODING_AGENT_SYSTEM_PROMPT
    assert "Correct replace_text flow" in CODING_AGENT_SYSTEM_PROMPT
    assert "Incorrect replace_text flow" in CODING_AGENT_SYSTEM_PROMPT


def test_publication_policy_uses_host_capability_instead_of_blanket_refusal() -> None:
    assert "NEVER attempt Git remote writes" not in CODING_AGENT_SYSTEM_PROMPT
    assert "only when the user has requested publication" in CODING_AGENT_SYSTEM_PROMPT
    assert "do not refuse merely because" in CODING_AGENT_SYSTEM_PROMPT
    assert "Do not add a remote to the clone" in CODING_AGENT_SYSTEM_PROMPT
    assert "Do not use shell commands to bypass" in CODING_AGENT_SYSTEM_PROMPT
    assert "Never read or expose credentials" in CODING_AGENT_SYSTEM_PROMPT


def test_prompt_directs_conversational_input_to_a_plain_reply() -> None:
    assert "greetings" in CODING_AGENT_SYSTEM_PROMPT
    assert "small talk" in CODING_AGENT_SYSTEM_PROMPT
    assert "capability questions" in CODING_AGENT_SYSTEM_PROMPT
    assert "answer in text without calling tools" in CODING_AGENT_SYSTEM_PROMPT
    assert "do not call tools" in CODING_AGENT_SYSTEM_PROMPT
    assert "use read-only tools as needed" in CODING_AGENT_SYSTEM_PROMPT
    assert "without editing files or running checks" in CODING_AGENT_SYSTEM_PROMPT
    assert "Do not modify files" in CODING_AGENT_SYSTEM_PROMPT
    assert "answerable from the conversation alone" in CODING_AGENT_SYSTEM_PROMPT


def test_task_request_does_not_require_a_patch_or_check_for_read_only_work() -> None:
    prompt = render_task_request(
        instruction="Can you read README.md?",
        base_sha="a" * 40,
        allowed_paths=("**",),
        verification=(VerificationCommand(name="check-1", argv=("git", "diff", "--check")),),
    )

    assert "Task: Can you read README.md?" in prompt
    assert "Verification required after file changes:" in prompt
    assert "Modify files only when the request requires a change." in prompt
    assert "For a read-only request" in prompt
    assert "without running verification" in prompt
    assert "make the smallest correct patch, and verify it" not in prompt


def test_prompt_builder_appends_known_context() -> None:
    prompt = build_coding_agent_system_prompt(known_context="Known context:\n- [user] terse")

    assert "<section name='core_policy' cache='stable'>" in prompt
    assert "Known context:\n- [user] terse" in prompt


def test_prompt_builder_appends_instruction_context_before_memory() -> None:
    prompt = build_coding_agent_system_prompt(
        tool_context="Tool policy",
        interaction_context="Interaction policy",
        runtime_context="Runtime facts",
        instruction_context="Additional instructions:\n- project rule",
        skill_context="Project skills:\n- review carefully",
        workspace_context="Workspace state",
        known_context="Known context:\n- memory rule",
    )

    assert prompt.index("Tool policy") < prompt.index("Runtime facts")
    assert prompt.index("Tool policy") < prompt.index("Interaction policy")
    assert prompt.index("Interaction policy") < prompt.index("Runtime facts")
    assert prompt.index("Runtime facts") < prompt.index("Additional instructions")
    assert prompt.index("Additional instructions") < prompt.index("Known context")
    assert prompt.index("Additional instructions") < prompt.index("Project skills")
    assert prompt.index("Project skills") < prompt.index("Known context")
    assert prompt.index("Workspace state") < prompt.index("Known context")


def test_prompt_builder_renders_broader_context_sections() -> None:
    tool_context = render_tool_prompt_context(
        (
            ToolDefinition(
                name="read_file",
                description="Read one file.",
                input_schema={"type": "object"},
                read_only=True,
                concurrency_safe=True,
            ),
        )
    )
    workspace_context = render_workspace_prompt_context(
        base_sha="a" * 40,
        allowed_paths=("src/**",),
        verification=(VerificationCommand(name="tests", argv=("pytest", "-q")),),
        git_status=("## main", " M src/app.py"),
    )
    interaction_context = render_interaction_prompt_context()
    runtime_context = render_runtime_prompt_context({"mode": "native_loop", "sandbox_checks": True})
    prompt = build_coding_agent_system_prompt(
        tool_context=tool_context,
        interaction_context=interaction_context,
        workspace_context=workspace_context,
        runtime_context=runtime_context,
    )

    assert "<section name='tool_policy' cache='stable'>" in prompt
    assert "<section name='interaction_policy' cache='stable'>" in prompt
    assert "<section name='runtime_context' cache='dynamic'>" in prompt
    assert "<section name='workspace_state' cache='dynamic'>" in prompt
    assert "[b1-tool-policy-v1]" in prompt
    assert f"[{INTERACTION_CONTEXT_VERSION}]" in prompt
    assert "ask_mode: ask_only_when_required_or_high_risk" in prompt
    assert "- read_file (read_only, concurrency_safe): Read one file." in prompt
    assert f"[{WORKSPACE_STATE_CONTEXT_VERSION}]" in prompt
    assert "base_sha: " + "a" * 40 in prompt
    assert "verification_required_after_file_changes:" in prompt
    assert "git_status_short:" in prompt
    assert "- M src/app.py" in prompt
    assert "[b1-runtime-context-v1]" in prompt


def test_runtime_prompt_context_renders_iso_datetime_date_only() -> None:
    from datetime import UTC, datetime

    rendered = render_runtime_prompt_context(
        {
            "today": "2026-12-10T14:30:45Z",
            "captured_at": datetime(2026, 12, 10, 9, 15, tzinfo=UTC),
            "mode": "native_loop",
        }
    )

    assert "today: 2026-12-10" in rendered
    assert "captured_at: 2026-12-10" in rendered
    assert "14:30:45" not in rendered
    assert "09:15" not in rendered
    assert "mode: native_loop" in rendered


def test_subagent_planner_policy_is_versioned_and_actionable() -> None:
    prompt = render_subagent_planner_policy()

    assert prompt.startswith(f"[{A10_SUBAGENT_PLANNER_POLICY_VERSION}]")
    assert "agent tool" in prompt
    assert "general" in prompt
    assert "depends_on" in prompt
    assert "coder" in prompt
    assert "fork" in prompt
    assert "trivial single-file edits" in prompt


def test_prompt_sections_are_named_and_cache_annotated() -> None:
    prompt = render_prompt_sections(
        (
            PromptSection("core", "Stable rules", cache_stable=True),
            PromptSection("workspace", "Dynamic state"),
        )
    )

    assert "<section name='core' cache='stable'>" in prompt
    assert "<section name='workspace' cache='dynamic'>" in prompt
    assert prompt.index("Stable rules") < prompt.index("Dynamic state")


def test_context_pressure_reminder_builder_is_versioned_and_concrete() -> None:
    prompt = build_context_pressure_reminder(total_tokens=85_000, max_total_tokens=100_000)

    assert prompt.startswith(f"[{CONTEXT_PRESSURE_REMINDER_VERSION}]")
    assert "85,000" in prompt
    assert "100,000" in prompt
    assert "hard token budget" in prompt


def test_history_summary_fallback_message_is_versioned_and_bounded() -> None:
    message = build_history_summary_fallback_message(
        [
            Message(role="assistant", content="Read the file."),
            ToolObservation(
                tool_call_id="call-1",
                name="read_file",
                ok=True,
                content="line\n" * 500,
            ),
        ],
        source_start_index=2,
        source_end_index=4,
        max_chars=700,
        max_field_chars=120,
    )

    assert message.role == "user"
    assert message.content is not None
    assert message.content.startswith(f"[{CONTEXT_SUMMARY_FALLBACK_VERSION}]")
    assert "2..3" in message.content
    assert "assistant" in message.content
    assert "tool read_file" in message.content
    assert len(message.content) <= 700


def test_prune_tool_result_items_stubs_only_oversized_tool_outputs() -> None:
    big = ToolObservation(tool_call_id="c1", name="shell", ok=True, content="x" * 5_000)
    small = ToolObservation(tool_call_id="c2", name="read_file", ok=True, content="tiny")
    message = Message(role="user", content="y" * 5_000)

    pruned, count = prune_tool_result_items([big, small, message], max_chars=2_000)

    assert count == 1
    assert pruned[0].content.startswith("[tool output pruned by compaction:")
    assert "shell" in pruned[0].content
    assert pruned[1] is small
    assert pruned[2] is message


def test_history_summary_carries_previous_summary_and_touched_files() -> None:
    message = build_history_summary_fallback_message(
        [Message(role="assistant", content="Did more work.")],
        source_start_index=4,
        source_end_index=5,
        previous_summary="Earlier: explored the parser.",
        touched_files=("src/app.py", "src/util.py"),
    )

    assert message.content is not None
    assert "Previous summary (superseded by this compaction)" in message.content
    assert "explored the parser" in message.content
    assert "Files touched in earlier history: src/app.py, src/util.py" in message.content


def test_workspace_context_reminder_is_versioned_deterministic_and_bounded() -> None:
    message = build_workspace_context_reminder(
        changed_files=[f"src/file_{index}.py" for index in range(20)],
        check_status=["tests: failed (exit 1)"],
        recent_paths=["src/file_0.py", "tests/test_file.py"],
        constraints=["allowed_paths=src/**, tests/**", "verification=tests"],
        max_chars=900,
        max_items=3,
    )

    assert message.role == "user"
    assert message.content is not None
    assert message.content.startswith(f"[{WORKSPACE_CONTEXT_REMINDER_VERSION}]")
    assert "Changed files:" in message.content
    assert "src/file_0.py" in message.content
    assert "... 17 more omitted" in message.content
    assert "tests: failed" in message.content
    assert "Active constraints:" in message.content
    assert len(message.content) <= 900

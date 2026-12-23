from looplane.contracts import VerificationCommand
from looplane.prompts import render_task_request, render_workspace_prompt_context


def test_only_complete_matching_workspace_can_replace_task_details():
    task = dict(
        base_sha="a" * 40,
        allowed_paths=("src/範例/**", "test/**/*.ts"),
        verification=(VerificationCommand(name="check", argv=("node", "test.js")),),
    )
    workspace = render_workspace_prompt_context(**task)
    user = render_task_request(instruction="Fix", workspace_context=workspace, **task)
    assert "Verification required after file changes: see workspace_state." in user
    for fact in ("a" * 40, "src/範例/**", "test/**/*.ts", "['node', 'test.js']"):
        assert fact in workspace and fact not in user
    standalone = render_task_request(instruction="Fix", **task)
    changed = workspace.replace("test.js", "another.js")
    assert render_task_request(instruction="Fix", workspace_context=changed, **task) == standalone


def test_truncated_workspace_keeps_all_constraints():
    paths = tuple(f"src/範例/{n}/**" for n in range(1200))
    task = dict(
        base_sha="b" * 40,
        allowed_paths=paths,
        verification=(VerificationCommand(name="check", argv=("node", "test.js")),),
    )
    workspace = render_workspace_prompt_context(**task)
    assert "[truncated]" in workspace and paths[-1] not in workspace
    user = render_task_request(instruction="Fix", workspace_context=workspace, **task)
    assert all(path in user for path in paths)
    assert "['node', 'test.js']" in user and "b" * 40 in user

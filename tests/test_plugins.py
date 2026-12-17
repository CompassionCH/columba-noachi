"""Columba's checkout of the team's rules plugins (story 9.2). Git runs for
real against a local toolkit."""

import json
from dataclasses import replace

import pytest

from columba.controller import plugins, stack
from columba.controller.stack import StackError, StackInUse
from tests.toolkit_world import Toolkit


@pytest.fixture
def toolkit(cfg, tmp_path, monkeypatch):
    return Toolkit(cfg, tmp_path, monkeypatch)


def names(toolkit) -> list[str]:
    return sorted(p.name for p in toolkit.cfg.state_dir.glob("*toolkit*"))


def test_a_sync_clones_the_toolkit_then_follows_it(toolkit, tmp_path):
    assert plugins.is_stale(toolkit.cfg)
    first = plugins.sync(toolkit.cfg)
    assert not plugins.is_stale(toolkit.cfg)
    toolkit.write("code-rules/skills/rules/SKILL.md", "newer rules\n")
    newer = toolkit.push()
    assert plugins.sync(toolkit.cfg) == newer != first
    assert toolkit.rules() == "newer rules\n"
    assert names(toolkit) == ["toolkit"]
    plugins.give(toolkit.cfg, tmp_path / "given")
    assert plugins.given(tmp_path / "given") == (["code-rules", "odoo-rules"], newer)


@pytest.mark.parametrize("failure", ["unreachable", "hooks", "gone"])
def test_a_failed_sync_keeps_the_current_checkout(toolkit, monkeypatch, failure):
    plugins.sync(toolkit.cfg)
    toolkit.write("code-rules/skills/rules/SKILL.md", "newer rules\n")
    if failure == "hooks":
        toolkit.write("code-rules/hooks/hooks.json", "{}")
    if failure == "gone":
        (toolkit.work / "plugins/odoo-rules/.claude-plugin/plugin.json").unlink()
    toolkit.push()
    if failure == "unreachable":
        monkeypatch.setattr(plugins, "remote_url", lambda *a: "file:///nowhere")
    with pytest.raises(StackError):
        plugins.sync(toolkit.cfg)
    assert toolkit.rules() == "rules\n"
    assert names(toolkit) == ["toolkit"]


def test_no_sync_while_a_review_holds_the_stack(toolkit):
    plugins.sync(toolkit.cfg)
    with stack.using(toolkit.cfg), pytest.raises(StackInUse):
        plugins.sync(toolkit.cfg)


@pytest.mark.parametrize(
    "path, text, refused",
    [
        ("hooks/hooks.json", "{}", "hooks"),
        (".mcp.json", "{}", ".mcp.json"),
        ("settings.json", "{}", "settings.json"),
        ("bin/tool", "", "bin"),
        (
            ".claude-plugin/plugin.json",
            json.dumps({"name": "code-rules", "mcpServers": {}, "hooks": "./h.json"}),
            "hooks, mcpServers",
        ),
    ],
)
def test_a_plugin_that_brings_more_than_skills_and_agents_is_refused(
    toolkit, path, text, refused
):
    toolkit.write(f"code-rules/{path}", text)
    toolkit.push()
    with pytest.raises(StackError, match=f"code-rules brings .*: {refused}$"):
        plugins.sync(toolkit.cfg)


@pytest.mark.parametrize(
    "link, target",
    [
        ("code-rules/skills/rules/tests.md", "/review/head/tests.md"),
        ("code-rules/skills/more", "/review/head"),
        ("code-rules/.claude-plugin/plugin.json", "../../ticket/plugin.json"),
        ("code-rules", "ticket"),
        (".", "elsewhere"),  # the folder that holds the plugins
    ],
)
def test_a_plugin_with_a_symbolic_link_is_refused_unread(
    toolkit, monkeypatch, link, target
):
    plugins.sync(toolkit.cfg)
    path = toolkit.work / "plugins" / link
    if path.is_dir():
        path.rename(toolkit.work / "elsewhere")
    path.unlink(missing_ok=True)
    path.symlink_to(target)
    toolkit.push()
    with monkeypatch.context() as patch:
        patch.setattr(plugins.json, "loads", lambda *a: pytest.fail("read"))
        with pytest.raises(StackError, match="symbolic link"):
            plugins.sync(toolkit.cfg)
    assert toolkit.rules() == "rules\n"


@pytest.mark.parametrize("file", ["agents/rules-reviewer.md", "skills/rules/SKILL.md"])
@pytest.mark.parametrize(
    "fields, refused",
    [
        ("hooks:\n  PreToolUse: []", "hooks"),
        ("mcpServers: [tool]", "mcpServers"),
        ('{"name": x, "hooks": {}}', "hooks"),
        ("name: [unclosed", "front matter"),
    ],
)
def test_hooks_and_mcp_servers_in_a_front_matter_are_refused(
    toolkit, file, fields, refused
):
    plugins.sync(toolkit.cfg)
    toolkit.write(f"code-rules/{file}", f"---\n{fields}\n---\nhooks: in the text\n")
    toolkit.push()
    with pytest.raises(StackError, match=f"code-rules.*{refused}"):
        plugins.sync(toolkit.cfg)
    assert toolkit.rules() == "rules\n"


@pytest.mark.parametrize(
    "file", [f"{name}/{file}" for name, files in plugins.USED.items() for file in files]
)
def test_a_toolkit_without_a_file_the_prompt_names_is_refused(toolkit, file):
    plugins.sync(toolkit.cfg)
    path = toolkit.work / "plugins" / file
    path.rename(path.with_name("renamed.md"))
    toolkit.push()
    with pytest.raises(StackError, match=f"the toolkit has no {file}"):
        plugins.sync(toolkit.cfg)
    assert toolkit.rules() == "rules\n"


def test_without_plugins_nothing_is_cloned_nor_given(toolkit, tmp_path):
    none = replace(toolkit.cfg, review=replace(toolkit.cfg.review, plugins=()))
    assert not plugins.is_stale(none)
    plugins.give(none, tmp_path / "given")
    assert plugins.given(tmp_path / "given") == ([], None)

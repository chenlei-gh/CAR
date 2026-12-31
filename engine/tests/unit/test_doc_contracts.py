from __future__ import annotations

import argparse
import re
import sys
import unittest
from pathlib import Path
from typing import Dict, Set, Tuple

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "engine" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cost_aware_router import cli  # noqa: E402


def _extract_cli_grammar(parser: argparse.ArgumentParser) -> Tuple[Dict[str, Set[str]], Dict[Tuple[str, str], Set[str]]]:
    """Return (top_commands -> flags, (cmd, subcmd) -> flags) directly from argparse."""
    top_cmds: Dict[str, Set[str]] = {}
    nested_cmds: Dict[Tuple[str, str], Set[str]] = {}

    def _collect_flags(p: argparse.ArgumentParser) -> Set[str]:
        flags: Set[str] = set()
        for act in p._actions:
            for opt in act.option_strings:
                if opt.startswith("--"):
                    flags.add(opt)
        return flags

    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    for sa in sub_actions:
        for cmd_name, cmd_parser in sa.choices.items():
            top_cmds[cmd_name] = _collect_flags(cmd_parser)
            for nsa in [a for a in cmd_parser._actions if isinstance(a, argparse._SubParsersAction)]:
                for sub_name, sub_parser in nsa.choices.items():
                    nested_cmds[(cmd_name, sub_name)] = _collect_flags(sub_parser) | top_cmds[cmd_name]
    return top_cmds, nested_cmds


DOC_FILES = (
    ROOT / "SKILL.md",
    ROOT / "README.md",
    ROOT / "references" / "engine-operations.md",
    ROOT / "references" / "zed-runtime.md",
)

# Match inline backtick snippets starting with `car <command> ...`
_CAR_SNIPPET_RE = re.compile(r"`(car [a-z][a-z0-9_-]*(?: [^`\n]+)?)`")
_TOKEN_FLAG_RE = re.compile(r"^--[a-z][a-z0-9-]*$")
_SUBCMD_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class TestDocContracts(unittest.TestCase):
    def test_documented_car_commands_and_flags_exist_in_argparse(self) -> None:
        parser = cli.build_parser()
        top_cmds, nested_cmds = _extract_cli_grammar(parser)
        global_flags = {"--data-dir", "--help"}

        violations = []
        for path in DOC_FILES:
            text = path.read_text(encoding="utf-8")
            for match in _CAR_SNIPPET_RE.finditer(text):
                snippet = match.group(1)
                # Strip alternation annotations like `status|discover|candidates` and placeholders
                tokens = snippet.split()
                if len(tokens) < 2:
                    continue
                cmd = tokens[1]
                if cmd not in top_cmds:
                    violations.append(f"{path.name}: unknown command '{cmd}' in `{snippet}`")
                    continue
                sub = None
                idx = 2
                if idx < len(tokens) and "|" not in tokens[idx] and _SUBCMD_RE.match(tokens[idx]):
                    candidate_pair = (cmd, tokens[idx])
                    if candidate_pair in nested_cmds:
                        sub = tokens[idx]
                        idx += 1
                    elif any(c == cmd for c, _ in nested_cmds):
                        violations.append(f"{path.name}: unknown subcommand '{cmd} {tokens[idx]}' in `{snippet}`")
                        continue
                allowed_flags = (
                    nested_cmds[(cmd, sub)] if sub is not None else top_cmds[cmd]
                ) | global_flags
                for tok in tokens[idx:]:
                    cleaned = tok.strip("[](),")
                    if _TOKEN_FLAG_RE.match(cleaned) and cleaned not in allowed_flags:
                        violations.append(
                            f"{path.name}: unknown flag '{cleaned}' for '{cmd}{' ' + sub if sub else ''}' in `{snippet}`"
                        )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_docs_agree_on_route_hot_path_and_rules(self) -> None:
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        eng_ops = (ROOT / "references" / "engine-operations.md").read_text(encoding="utf-8")
        zed_rt = (ROOT / "references" / "zed-runtime.md").read_text(encoding="utf-8")

        # Single authoritative pre-dispatch command across SKILL.md and README.md hook template.
        self.assertIn("car route --record --compact", skill)
        self.assertIn("car route --record --compact", readme)
        self.assertNotIn("派发 `executor` 写代码前，若 `car` 可用先跑一次 `car models --rank`", readme)

        # New capabilities and honest boundaries stay documented consistently.
        self.assertIn("route_snapshots", skill)
        self.assertIn("route_snapshots", eng_ops)
        self.assertIn("route_snapshots", readme)
        self.assertIn("sample_pending", skill)
        self.assertIn("sample_pending", eng_ops)
        self.assertIn("log_vs_ledger_lines_delta", eng_ops)
        self.assertIn("`info`", eng_ops)
        self.assertIn("`info`", readme)
        self.assertIn("Repeatable New-Session Acceptance Checklist", zed_rt)
        self.assertIn("Advisory skill compliance", zed_rt)
        self.assertIn("unverified", skill)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["packaging"]
# ///
"""Unit tests for ``create_gh_release.py`` (fixture-driven, no network).

Run with:
    scripts/gh/test_create_gh_release.py
    # or:
    python -m unittest scripts.gh.test_create_gh_release
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone
import os
from pathlib import Path
import subprocess  # nosec B404 — only to build CalledProcessError fixtures for wait tests
import sys
import tempfile
import textwrap
from typing import Any
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent))

from create_gh_release import _GH_RELEASE_REQUIRED_FLAGS  # noqa: E402
from create_gh_release import _RELEASE_SCRIPT_BRANCH_NAME  # noqa: E402
from create_gh_release import _RELEASE_SCRIPT_BRANCH_URL  # noqa: E402
from create_gh_release import _RELEASE_SCRIPT_PATH  # noqa: E402
from create_gh_release import CI_KIND_PRODUCT  # noqa: E402
from create_gh_release import CI_KIND_RETRY_INFRA  # noqa: E402
from create_gh_release import CI_KIND_ROLLUP  # noqa: E402
from create_gh_release import CI_KIND_UNKNOWN  # noqa: E402
from create_gh_release import SLACK_CHANNEL_DEFAULT  # noqa: E402
from create_gh_release import SLACK_CHANNEL_GUILD_ENV  # noqa: E402
from create_gh_release import SLACK_CHANNEL_PROD_ENV  # noqa: E402
from create_gh_release import SLACK_CHANNEL_PROD_ENV_LEGACY  # noqa: E402
from create_gh_release import SLACK_CHANNEL_PROD_ID  # noqa: E402
from create_gh_release import SLACK_DM_ENV  # noqa: E402
from create_gh_release import SLACK_RELEASERS_HANDLE  # noqa: E402
from create_gh_release import SLACK_RELEASERS_SUBTEAM_ENV  # noqa: E402
from create_gh_release import SLACK_WORKFLOW_STRUCTURED_ENV  # noqa: E402
from create_gh_release import CiFailureDetail  # noqa: E402
from create_gh_release import ReleaseState  # noqa: E402
from create_gh_release import WaitingOn  # noqa: E402
from create_gh_release import _is_version_bump_pr_title  # noqa: E402
from create_gh_release import auto_created_footer  # noqa: E402
from create_gh_release import build_gh_release_args  # noqa: E402
from create_gh_release import build_parser  # noqa: E402
from create_gh_release import build_version_bump_pr_body  # noqa: E402
from create_gh_release import classify_ci_failure  # noqa: E402
from create_gh_release import compose_release_body  # noqa: E402
from create_gh_release import compute_final_version  # noqa: E402
from create_gh_release import compute_first_line_eol_block  # noqa: E402
from create_gh_release import compute_next_minor_rc1  # noqa: E402
from create_gh_release import compute_next_patch  # noqa: E402
from create_gh_release import compute_next_rc  # noqa: E402
from create_gh_release import draft_kind_phrase  # noqa: E402
from create_gh_release import find_eol_block  # noqa: E402
from create_gh_release import format_ci_detail  # noqa: E402
from create_gh_release import format_ci_failure_guidance  # noqa: E402
from create_gh_release import format_included_since_section  # noqa: E402
from create_gh_release import format_notes_for_version  # noqa: E402
from create_gh_release import format_slack_announce  # noqa: E402
from create_gh_release import format_workflow_rendered_mock  # noqa: E402
from create_gh_release import format_workflow_trigger_payload  # noqa: E402
from create_gh_release import generated_by_pr_line  # noqa: E402
from create_gh_release import is_incoming_webhook_url  # noqa: E402
from create_gh_release import is_rc_version  # noqa: E402
from create_gh_release import is_stable_version  # noqa: E402
from create_gh_release import is_workflow_trigger_url  # noqa: E402
from create_gh_release import load_local_env  # noqa: E402
from create_gh_release import print_slack_announce_preview  # noqa: E402
from create_gh_release import refuse_freeform_mrkdwn_on_workflow_trigger  # noqa: E402
from create_gh_release import render_slack_announce_resolved  # noqa: E402
from create_gh_release import resolve_runner_display  # noqa: E402
from create_gh_release import review_text  # noqa: E402
from create_gh_release import should_mark_latest  # noqa: E402
from create_gh_release import slack_mention  # noqa: E402
from create_gh_release import slack_releasers_mention  # noqa: E402
from create_gh_release import use_workflow_structured_payload  # noqa: E402
from create_gh_release import write_pyproject_version  # noqa: E402
from create_gh_release import xy_branch_for_version  # noqa: E402


_FAKE_RUNNER: str = "<https://github.com/test-runner|test-runner>"


def dedent(s: str) -> str:
    return textwrap.dedent(s).lstrip("\n")


class VersionMathTests(unittest.TestCase):
    def test_compute_next_rc(self) -> None:
        self.assertEqual(compute_next_rc("4.9.0rc1"), "4.9.0rc2")
        self.assertEqual(compute_next_rc("4.9.0rc9"), "4.9.0rc10")

    def test_compute_next_rc_rejects_stable(self) -> None:
        with self.assertRaises(SystemExit):
            compute_next_rc("4.9.0")

    def test_compute_next_patch(self) -> None:
        self.assertEqual(compute_next_patch("4.16.1"), "4.16.2")
        self.assertEqual(compute_next_patch("v4.16.2"), "4.16.3")

    def test_compute_next_minor_rc1(self) -> None:
        self.assertEqual(compute_next_minor_rc1("4.16.0"), "4.17.0rc1")

    def test_compute_final_version(self) -> None:
        self.assertEqual(compute_final_version("4.17"), "4.17.0")

    def test_is_rc_and_stable(self) -> None:
        self.assertTrue(is_rc_version("4.17.0rc3"))
        self.assertFalse(is_rc_version("4.16.2"))
        self.assertTrue(is_stable_version("4.16.2"))
        self.assertFalse(is_stable_version("4.17.0rc1"))

    def test_xy_branch_for_version(self) -> None:
        self.assertEqual(xy_branch_for_version("4.16.2"), "4.16")
        self.assertEqual(xy_branch_for_version("v4.17.0rc1"), "4.17")


class LatestFlagTests(unittest.TestCase):
    def test_patch_on_latest_line_is_latest(self) -> None:
        published: list[str] = ["v4.15.3", "v4.16.1"]
        self.assertTrue(should_mark_latest("4.16.2", published))

    def test_older_line_patch_is_not_latest(self) -> None:
        published: list[str] = ["v4.15.3", "v4.16.1"]
        self.assertFalse(should_mark_latest("4.15.4", published))

    def test_rc_never_latest(self) -> None:
        self.assertFalse(should_mark_latest("4.17.0rc1", ["v4.16.1"]))

    def test_equal_to_published_is_not_latest(self) -> None:
        self.assertFalse(should_mark_latest("4.16.1", ["v4.16.1"]))


class GhReleaseFlagTests(unittest.TestCase):
    def test_required_flags_are_draft_only(self) -> None:
        self.assertEqual(_GH_RELEASE_REQUIRED_FLAGS, ("--draft",))
        self.assertNotIn("--prerelease", _GH_RELEASE_REQUIRED_FLAGS)

    def test_rc_args_include_prerelease_and_not_latest(self) -> None:
        args: list[str] = build_gh_release_args("4.17.0rc2", "abc", "notes.md", latest=False)
        self.assertIn("--draft", args)
        self.assertIn("--prerelease", args)
        self.assertIn("--latest=false", args)

    def test_patch_args_latest_true(self) -> None:
        args: list[str] = build_gh_release_args("4.16.2", "abc", "notes.md", latest=True)
        self.assertIn("--draft", args)
        self.assertNotIn("--prerelease", args)
        self.assertIn("--latest=true", args)

    def test_older_patch_args_latest_false(self) -> None:
        args: list[str] = build_gh_release_args("4.15.4", "abc", "notes.md", latest=False)
        self.assertIn("--latest=false", args)
        self.assertNotIn("--prerelease", args)


class NotesFormattingTests(unittest.TestCase):
    def test_format_notes_for_version_uses_formatter(self) -> None:
        raw: str = dedent(
            """
            # Release Notes

            ## Unreleased

            ### Bug Fixes

            - tracing: Fixes a thing.

            ## v4.16.1

            ### Bug Fixes

            - profiling: Already shipped.
            """
        )
        body: str = format_notes_for_version(raw, "v4.16.2")
        self.assertIn("tracing", body)
        self.assertNotIn("Already shipped", body)
        # Unpublished patch falls back to Unreleased content without the
        # reno "## Unreleased" wrapper (matches 4.16.1 / 4.15.7 GitHub bodies).
        self.assertNotIn("## Unreleased", body)
        self.assertIn("### Bug Fixes", body)
        self.assertTrue(body.lstrip().startswith("### "), body)

    def test_format_notes_omits_empty_upgrade_and_features(self) -> None:
        raw: str = dedent(
            """
            # Release Notes

            ## Unreleased

            ### Bug Fixes

            - internal: Fixes only bugs this cycle.
            """
        )
        body: str = format_notes_for_version(raw, "v4.15.8")
        self.assertNotIn("## Unreleased", body)
        self.assertIn("### Bug Fixes", body)
        self.assertNotIn("### Upgrade Notes", body)
        self.assertNotIn("### New Features", body)

    def test_collapse_rcs_for_final(self) -> None:
        raw: str = dedent(
            """
            # Release Notes

            ## v4.17.0rc2

            ### New Features

            - tracing: Feature two.

            ## v4.17.0rc1

            ### New Features

            - tracing: Feature one.

            ## v4.16.0

            ### Bug Fixes

            - other: Prior line.
            """
        )
        body: str = format_notes_for_version(
            raw,
            "v4.17.0rc1",
            collapse_release_candidates=True,
            exclude_unreleased=True,
        )
        self.assertIn("Feature one", body)
        self.assertIn("Feature two", body)
        self.assertNotIn("Prior line", body)


class EolComposeTests(unittest.TestCase):
    def test_compose_appends_support_link_when_missing(self) -> None:
        body: str = compose_release_body("- note", "Estimated end-of-life date: 05-2027")
        self.assertIn("Estimated end-of-life date: 05-2027", body)
        self.assertIn("support level definitions", body)
        self.assertIn("- note", body)

    def test_find_eol_block_walks_older_when_newest_omits(self) -> None:
        releases: list[dict[str, object]] = [
            {"tagName": "v4.15.7", "isDraft": False},
            {"tagName": "v4.15.0", "isDraft": False},
        ]
        bodies: dict[str, str] = {
            "v4.15.7": "### Bug Fixes\n\n- something\n",
            "v4.15.0": "Estimated end-of-life date, accurate to within three months: 05-2027\n\n### Notes\n",
        }

        def fake_run_out(argv: list[str], cwd: object = None) -> str:  # noqa: ARG001
            # gh release view <tag> --json body --jq .body
            tag: str = argv[3]
            return bodies[tag]

        with mock.patch("create_gh_release.list_published_release_tags", return_value=releases):
            with mock.patch("create_gh_release.run_out", side_effect=fake_run_out):
                eol: str = find_eol_block("4.15.8")
        self.assertTrue(eol.startswith("Estimated end-of-life date"))
        self.assertIn("05-2027", eol)

    def test_compute_first_line_eol_block_adds_eighteen_months(self) -> None:
        start: datetime = datetime(2026, 12, 18, tzinfo=timezone.utc)
        eol: str = compute_first_line_eol_block(start=start)
        self.assertEqual(
            eol,
            "Estimated end-of-life date, accurate to within three months: 06-2028",
        )

    def test_find_eol_block_computes_when_no_same_line_release(self) -> None:
        with mock.patch("create_gh_release.list_published_release_tags", return_value=[]):
            with mock.patch(
                "create_gh_release.compute_first_line_eol_block",
                return_value="Estimated end-of-life date, accurate to within three months: 06-2028",
            ) as compute:
                eol: str = find_eol_block("4.19.0rc1")
        compute.assert_called_once_with()
        self.assertIn("06-2028", eol)

    def test_review_text_template(self) -> None:
        with mock.patch("create_gh_release.resolve_runner_display", return_value=_FAKE_RUNNER):
            text: str = review_text("4.16.2", "https://example/draft")
        self.assertIn("4.16.2", text)
        self.assertIn(":lgtm:", text)
        self.assertIn("https://example/draft", text)
        self.assertIn(f"Run by {_FAKE_RUNNER}", text)

    def test_draft_kind_phrase(self) -> None:
        self.assertEqual(draft_kind_phrase("4.17.0rc2"), "RC release")
        self.assertEqual(draft_kind_phrase("4.16.2"), "patch release")
        self.assertEqual(draft_kind_phrase("4.17.0"), "release")


class SlackDefaultsTests(unittest.TestCase):
    def test_releasers_handle_is_dd_trace_py_releasers(self) -> None:
        self.assertEqual(SLACK_RELEASERS_HANDLE, "dd-trace-py-releasers")

    def test_slack_releasers_mention_plain_without_subteam(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            mention: str = slack_releasers_mention()
        self.assertEqual(mention, f"@{SLACK_RELEASERS_HANDLE}")

    def test_slack_releasers_mention_subteam_env(self) -> None:
        with mock.patch.dict("os.environ", {SLACK_RELEASERS_SUBTEAM_ENV: "S0TESTSUBTEAM"}, clear=True):
            mention: str = slack_releasers_mention()
        self.assertEqual(mention, f"<!subteam^S0TESTSUBTEAM|{SLACK_RELEASERS_HANDLE}>")

    def test_slack_mention_helper_still_works(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            mention: str = slack_mention("DD_SLACK_USER_UNUSED", "UDEFAULT")
        self.assertEqual(mention, "<@UDEFAULT>")
        with mock.patch.dict("os.environ", {"DD_SLACK_USER_UNUSED": "UOVERRIDE"}, clear=True):
            mention_ov: str = slack_mention("DD_SLACK_USER_UNUSED", "UDEFAULT")
        self.assertEqual(mention_ov, "<@UOVERRIDE>")

    def test_intent_commands_accept_slack_flags(self) -> None:
        parser = build_parser()
        for argv in (
            ["patch", "1", "--branch", "4.16", "--test-dm", "--slack-precheck"],
            ["rc", "--slack", "--slack-channel", "prod"],
            ["final", "4.17", "--slack", "--test-dm"],
            ["draft-release", "--test-dm"],
            ["rc", "--slack", "--slack-channel", "guild"],
        ):
            ns = parser.parse_args(argv)
            self.assertTrue(hasattr(ns, "slack"))
            self.assertTrue(hasattr(ns, "test_dm"))
            self.assertTrue(hasattr(ns, "slack_channel"))
            self.assertTrue(hasattr(ns, "slack_precheck"))

    def test_slack_channel_defaults_to_prod(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["rc", "--slack"])
        self.assertEqual(ns.slack_channel, "prod")
        self.assertEqual(ns.slack_channel, SLACK_CHANNEL_DEFAULT)

    def test_slack_precheck_defaults_off(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["rc", "--slack"])
        self.assertFalse(ns.slack_precheck)
        ns_on = parser.parse_args(["rc", "--slack", "--slack-precheck"])
        self.assertTrue(ns_on.slack_precheck)

    def test_webhook_url_kind_helpers(self) -> None:
        self.assertTrue(is_workflow_trigger_url("https://hooks.slack.com/triggers/T/1/x"))
        self.assertFalse(is_workflow_trigger_url("https://hooks.slack.com/services/T/B/x"))
        self.assertTrue(is_incoming_webhook_url("https://hooks.slack.com/services/T/B/x"))
        self.assertFalse(is_incoming_webhook_url("https://hooks.slack.com/triggers/T/1/x"))

    def test_refuse_freeform_mrkdwn_on_workflow_trigger(self) -> None:
        trigger: str = "https://hooks.slack.com/triggers/T/1/secret"
        with self.assertRaises(SystemExit) as ctx:
            refuse_freeform_mrkdwn_on_workflow_trigger(trigger)
        self.assertIn("triggers/", str(ctx.exception))
        self.assertIn("structured", str(ctx.exception).lower())
        refuse_freeform_mrkdwn_on_workflow_trigger("https://hooks.slack.com/services/T/B/x")
        self.assertTrue(use_workflow_structured_payload(trigger))
        self.assertFalse(use_workflow_structured_payload("https://hooks.slack.com/services/T/B/x"))
        with mock.patch.dict("os.environ", {SLACK_WORKFLOW_STRUCTURED_ENV: "1"}, clear=True):
            self.assertTrue(use_workflow_structured_payload("https://example.test/not-triggers"))

    def test_format_slack_announce_template(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch("create_gh_release.resolve_runner_display", return_value=_FAKE_RUNNER):
                body: str = format_slack_announce("4.17.0rc2", "abc123", "https://example/draft")
        self.assertIn("*Draft RC release*", body)
        self.assertIn("`4.17.0rc2`", body)
        self.assertIn("<https://example/draft|Open draft release / notes>", body)
        self.assertIn(
            "target <https://github.com/DataDog/dd-trace-py/commit/abc123|abc123>",
            body,
        )
        self.assertIn(f"@{SLACK_RELEASERS_HANDLE}", body)
        self.assertNotIn("<@UD1N1U7JQ>", body)
        self.assertNotIn("<@U04HER8LNAZ>", body)
        self.assertIn(":lgtm:", body)
        self.assertNotIn(":+1:", body)
        self.assertIn("*Publish release*", body)
        self.assertIn(f"Run by {_FAKE_RUNNER}", body)
        self.assertIn("release automation", body)
        self.assertIn("scripts/gh/create_gh_release.py", body)
        self.assertIn(
            "https://github.com/DataDog/dd-trace-py/compare/main...vlad/release-create-release-rc-script",
            body,
        )
        self.assertIn("|vlad/release-create-release-rc-script>", body)
        self.assertNotIn("Draft patch release", body)

    def test_print_slack_announce_preview_services_prints_mrkdwn(self) -> None:
        env: dict[str, str] = {
            SLACK_CHANNEL_PROD_ENV: "https://hooks.slack.com/services/T/B/x",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            with mock.patch("create_gh_release.resolve_runner_display", return_value=_FAKE_RUNNER):
                expected: str = format_slack_announce("4.16.2", "deadbeef", "https://example/draft")
                with mock.patch("builtins.print") as print_mock:
                    print_slack_announce_preview(
                        version="4.16.2",
                        target_sha="deadbeef",
                        draft_url="https://example/draft",
                        test_dm=False,
                        channel="prod",
                    )
        printed: list[str] = [str(c.args[0]) for c in print_mock.call_args_list if c.args]
        self.assertTrue(any("#apm-python-release" in line for line in printed))
        self.assertIn("----- RESOLVED CHANNEL MESSAGE (Incoming Webhook mrkdwn) -----", printed)
        self.assertIn(expected, printed)
        self.assertIn("----- END RESOLVED CHANNEL MESSAGE -----", printed)
        self.assertFalse(any("WORKFLOW TRIGGER JSON" in line for line in printed))

    def test_print_slack_announce_preview_triggers_prints_resolved_first(self) -> None:
        env: dict[str, str] = {
            SLACK_CHANNEL_PROD_ENV: "https://hooks.slack.com/triggers/T/1/x",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            with mock.patch("create_gh_release.resolve_gh_login", return_value="test-runner"):
                fields: dict[str, str] = format_workflow_trigger_payload(
                    version="4.16.2",
                    target_sha="deadbeef",
                    draft_url="https://example/draft",
                    channel="prod",
                )
                mock_body: str = format_workflow_rendered_mock(fields)
                with mock.patch("builtins.print") as print_mock:
                    with mock.patch("sys.stderr"):
                        print_slack_announce_preview(
                            version="4.16.2",
                            target_sha="deadbeef",
                            draft_url="https://example/draft",
                            test_dm=False,
                            channel="prod",
                        )
        printed: list[str] = [str(c.args[0]) for c in print_mock.call_args_list if c.args]
        self.assertTrue(any("#apm-python-release" in line for line in printed))
        self.assertIn(
            "----- RESOLVED CHANNEL MESSAGE (Workflow FR, after rebuilt template) -----",
            printed,
        )
        self.assertIn(mock_body, printed)
        self.assertIn("----- END RESOLVED CHANNEL MESSAGE -----", printed)
        # Resolved text is primary; JSON is secondary.
        resolved_idx: int = printed.index("----- RESOLVED CHANNEL MESSAGE (Workflow FR, after rebuilt template) -----")
        json_idx: int = next(i for i, line in enumerate(printed) if "WORKFLOW TRIGGER JSON" in line)
        self.assertLess(resolved_idx, json_idx)
        self.assertTrue(any('"version": "4.16.2"' in line for line in printed))
        self.assertFalse(any("Incoming Webhook mrkdwn" in line for line in printed))

    def test_render_slack_announce_resolved_workflow_fills_template(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch("create_gh_release.resolve_gh_login", return_value="vlad-scherbich"):
                body: str = render_slack_announce_resolved(
                    version="4.16.4",
                    target_sha="593e9eaa255a",
                    draft_url="https://github.com/DataDog/dd-trace-py/releases/tag/untagged-6c4169f2cee574ee7099",
                    channel="prod",
                    workflow=True,
                )
        self.assertIn(":package: *Draft* patch release 4.16.4 is ready for review", body)
        self.assertIn(
            "https://github.com/DataDog/dd-trace-py/releases/tag/untagged-6c4169f2cee574ee7099  ·  "
            "target <https://github.com/DataDog/dd-trace-py/commit/593e9eaa255a|593e9eaa255a>",
            body,
        )
        self.assertIn(f"@{SLACK_RELEASERS_HANDLE}", body)
        self.assertIn(":lgtm:", body)
        self.assertNotIn(":+1:", body)
        self.assertIn("Try `patch` / `rc` / `final`", body)
        self.assertIn(_RELEASE_SCRIPT_BRANCH_URL, body)
        self.assertTrue(body.endswith("_Run by vlad-scherbich._"))
        self.assertNotIn("Run by vlad-scherbich. Try", body)

    def test_format_workflow_rendered_mock_matches_interim_template(self) -> None:
        fields: dict[str, str] = {
            "version": "4.16.4",
            "kind": "patch release",
            "draft_url": "https://example/draft",
            "target_sha": "9c767d7dd482",
            "target_url": "https://github.com/DataDog/dd-trace-py/commit/9c767d7dd482",
            "releasers_handle": SLACK_RELEASERS_HANDLE,
            "runner": "vlad-scherbich",
            "script": _RELEASE_SCRIPT_PATH,
            "script_branch": _RELEASE_SCRIPT_BRANCH_NAME,
            "script_branch_url": _RELEASE_SCRIPT_BRANCH_URL,
            "commands_hint": "`patch` / `rc` / `final`",
        }
        body: str = format_workflow_rendered_mock(fields)
        self.assertIn(":package: *Draft* patch release 4.16.4 is ready for review", body)
        self.assertIn(
            "https://example/draft  ·  "
            "target <https://github.com/DataDog/dd-trace-py/commit/9c767d7dd482|9c767d7dd482>",
            body,
        )
        self.assertIn(f"@{SLACK_RELEASERS_HANDLE}", body)
        self.assertIn("can I get a :lgtm:?", body)
        self.assertNotIn(":+1:", body)
        self.assertIn("*Publish release*", body)
        self.assertIn("_Brought to you by release automation —", body)
        self.assertIn("`scripts/gh/create_gh_release.py`", body)
        self.assertIn(
            f"<{_RELEASE_SCRIPT_BRANCH_URL}|{_RELEASE_SCRIPT_BRANCH_NAME}>",
            body,
        )
        self.assertNotIn(
            f"{_RELEASE_SCRIPT_BRANCH_URL} / {_RELEASE_SCRIPT_BRANCH_NAME}",
            body,
        )
        self.assertIn("Try `patch` / `rc` / `final`", body)
        self.assertTrue(body.endswith("_Run by vlad-scherbich._"))
        self.assertNotIn("Run by vlad-scherbich. Try", body)
        self.assertNotIn("<https://example/draft|Open draft release / notes>", body)

    def test_format_workflow_trigger_payload_fields(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with mock.patch("create_gh_release.resolve_gh_login", return_value="test-runner"):
                fields: dict[str, str] = format_workflow_trigger_payload(
                    version="4.16.2",
                    target_sha="824a3b275151",
                    draft_url="https://github.com/DataDog/dd-trace-py/releases/untagged-c75ab298b627dd470d8f",
                    channel="prod",
                )
        self.assertEqual(fields["version"], "4.16.2")
        self.assertEqual(fields["kind"], "patch release")
        self.assertNotIn("branch", fields)
        self.assertEqual(fields["target_sha"], "824a3b275151")
        self.assertEqual(
            fields["target_url"],
            "https://github.com/DataDog/dd-trace-py/commit/824a3b275151",
        )
        self.assertEqual(fields["releasers_handle"], SLACK_RELEASERS_HANDLE)
        self.assertNotIn("reviewer_brett", fields)
        self.assertNotIn("reviewer_emmett", fields)
        self.assertEqual(fields["channel_id"], SLACK_CHANNEL_PROD_ID)
        self.assertEqual(fields["runner"], "test-runner")
        self.assertEqual(fields["script"], _RELEASE_SCRIPT_PATH)
        self.assertEqual(fields["script_branch"], _RELEASE_SCRIPT_BRANCH_NAME)
        self.assertEqual(fields["script_branch_url"], _RELEASE_SCRIPT_BRANCH_URL)
        self.assertEqual(fields["commands_hint"], "`patch` / `rc` / `final`")
        self.assertTrue(fields["draft_url"].endswith("untagged-c75ab298b627dd470d8f"))

    def test_resolve_gh_login_prefers_personal_on_datadog_repo(self) -> None:
        import create_gh_release as mod

        mod._RUNNER_LOGIN_CACHE = None
        mod._RUNNER_DISPLAY_CACHE = None
        with mock.patch.object(mod, "_gh_api_user_login", side_effect=["vlad-scherbich_ddog", "vlad-scherbich"]):
            with mock.patch.object(
                mod,
                "_gh_auth_logins_github_com",
                return_value=["vlad-scherbich_ddog", "vlad-scherbich"],
            ):
                with mock.patch.object(mod, "_gh_auth_token_for_user", return_value="tok"):
                    login: str = mod.resolve_gh_login()
        self.assertEqual(login, "vlad-scherbich")
        self.assertEqual(mod.resolve_runner_plain(), "vlad-scherbich")
        display: str = mod.resolve_runner_display()
        self.assertEqual(display, "<https://github.com/vlad-scherbich|vlad-scherbich>")

    def test_auto_created_footer_includes_runner(self) -> None:
        with mock.patch("create_gh_release.resolve_runner_display", return_value=_FAKE_RUNNER):
            footer: str = auto_created_footer()
        self.assertIn("release automation", footer)
        self.assertIn("scripts/gh/create_gh_release.py", footer)
        self.assertIn("|vlad/release-create-release-rc-script>", footer)
        self.assertIn("Try `patch` / `rc` / `final`.", footer)
        self.assertTrue(footer.endswith(f"_Run by {_FAKE_RUNNER}._"))
        # Attribution sentence must not embed "Run by"; it is its own last line.
        first_line: str = footer.split("\n", 1)[0]
        self.assertIn("Brought to you", first_line)
        self.assertNotIn("Run by", first_line)

    def test_generated_by_pr_line_links_feature_branch(self) -> None:
        line: str = generated_by_pr_line()
        self.assertEqual(
            line,
            f"_note: generated by [scripts/gh/create_gh_release.py]({_RELEASE_SCRIPT_BRANCH_URL})._",
        )
        with_extra: str = generated_by_pr_line("bump-rc")
        self.assertEqual(
            with_extra,
            f"_note: generated by [scripts/gh/create_gh_release.py]({_RELEASE_SCRIPT_BRANCH_URL}) bump-rc._",
        )
        self.assertIn(
            "/compare/main...vlad/release-create-release-rc-script",
            line,
        )

    def test_is_version_bump_pr_title(self) -> None:
        self.assertTrue(_is_version_bump_pr_title("chore: bump version to 4.16.2"))
        self.assertTrue(_is_version_bump_pr_title("chore: set version to 4.17.0"))
        self.assertTrue(_is_version_bump_pr_title("chore: bump 4.17.0rc2"))
        self.assertFalse(_is_version_bump_pr_title("fix(falcon): support asgi apps [backport 4.16]"))

    def test_format_included_since_section(self) -> None:
        empty: str = format_included_since_section("v4.16.1", [])
        self.assertEqual(empty, "Included since v4.16.1:\n- (none yet)")
        filled: str = format_included_since_section(
            "v4.16.1",
            [
                {
                    "number": 21387,
                    "title": "fix(falcon): support asgi apps [backport 4.16]",
                    "url": "https://github.com/DataDog/dd-trace-py/pull/21387",
                },
                {
                    "number": 21391,
                    "title": "fix(compat): singledispatchmethod [backport 4.16]",
                    "url": "https://github.com/DataDog/dd-trace-py/pull/21391",
                },
            ],
        )
        self.assertIn("Included since v4.16.1:", filled)
        self.assertIn(
            "- [#21387](https://github.com/DataDog/dd-trace-py/pull/21387): "
            "fix(falcon): support asgi apps [backport 4.16]",
            filled,
        )
        self.assertIn("[#21391](https://github.com/DataDog/dd-trace-py/pull/21391)", filled)

    def test_build_version_bump_pr_body_lists_included_prs(self) -> None:
        prs: list[dict[str, Any]] = [
            {
                "number": 21387,
                "title": "fix(falcon): support asgi apps [backport 4.16]",
                "url": "https://github.com/DataDog/dd-trace-py/pull/21387",
            },
            {
                "number": 21391,
                "title": "fix(compat): singledispatchmethod [backport 4.16]",
                "url": "https://github.com/DataDog/dd-trace-py/pull/21391",
            },
        ]
        with mock.patch(
            "create_gh_release.resolve_previous_published_tag",
            return_value="v4.16.1",
        ):
            with mock.patch(
                "create_gh_release.list_merged_prs_since",
                return_value=prs,
            ) as list_mock:
                body: str = build_version_bump_pr_body(
                    base_branch="4.16",
                    new_version="4.16.2",
                )
        list_mock.assert_called_once_with("v4.16.1", "origin/4.16", base_branch="4.16")
        self.assertNotIn("chore: bump version to 4.16.2", body)
        self.assertTrue(body.startswith("Included since v4.16.1:"))
        self.assertIn("[#21387](https://github.com/DataDog/dd-trace-py/pull/21387)", body)
        self.assertIn("[#21391](https://github.com/DataDog/dd-trace-py/pull/21391)", body)
        self.assertIn(
            f"_note: generated by [scripts/gh/create_gh_release.py]({_RELEASE_SCRIPT_BRANCH_URL})._",
            body,
        )
        # Footer stays after the included list.
        self.assertLess(body.index("Included since"), body.index("note: generated by"))

    def test_build_version_bump_pr_body_omits_section_without_prev_tag(self) -> None:
        with mock.patch(
            "create_gh_release.resolve_previous_published_tag",
            return_value=None,
        ):
            body: str = build_version_bump_pr_body(
                base_branch="main",
                new_version="4.18.0rc1",
                generated_by_extra="bump-rc",
                body_extra="Once merged, run draft-release.",
            )
        self.assertNotIn("Included since", body)
        self.assertNotIn("chore: bump", body)
        self.assertIn("Once merged, run draft-release.", body)
        self.assertIn(
            f"_note: generated by [scripts/gh/create_gh_release.py]({_RELEASE_SCRIPT_BRANCH_URL}) bump-rc._",
            body,
        )

    def test_resolve_runner_display_prefers_gh_login(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(mod, "_RUNNER_DISPLAY_CACHE", None):
            with mock.patch.object(mod, "_RUNNER_LOGIN_CACHE", None):
                with mock.patch.object(mod, "resolve_gh_login", return_value="vlad-scherbich"):
                    display: str = resolve_runner_display()
        self.assertEqual(display, "<https://github.com/vlad-scherbich|vlad-scherbich>")

    def test_resolve_runner_display_falls_back_to_git_name(self) -> None:
        import create_gh_release as mod

        git_ok: mock.Mock = mock.Mock(returncode=0, stdout="Local Name\n", stderr="")

        with mock.patch.object(mod, "_RUNNER_DISPLAY_CACHE", None):
            with mock.patch.object(mod, "_RUNNER_LOGIN_CACHE", None):
                with mock.patch.object(mod, "resolve_gh_login", return_value=""):
                    with mock.patch("create_gh_release.subprocess.run", return_value=git_ok):
                        display: str = resolve_runner_display()
        self.assertEqual(display, "`Local Name`")

    def test_resolve_runner_display_caches(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(mod, "_RUNNER_DISPLAY_CACHE", None):
            with mock.patch.object(mod, "_RUNNER_LOGIN_CACHE", None):
                with mock.patch.object(mod, "resolve_gh_login", return_value="cached-user") as login_mock:
                    first: str = resolve_runner_display()
                    second: str = resolve_runner_display()
        self.assertEqual(first, second)
        self.assertEqual(first, "<https://github.com/cached-user|cached-user>")
        self.assertEqual(login_mock.call_count, 1)

    def test_preferred_env_names(self) -> None:
        self.assertEqual(SLACK_CHANNEL_PROD_ENV, "DDTRACE_RELEASE_APM_PYTHON_RELEASE_CHANNEL_URL")
        self.assertEqual(SLACK_CHANNEL_PROD_ENV_LEGACY, "DD_RELEASE_SLACK_WEBHOOK_URL_PROD")
        self.assertEqual(SLACK_CHANNEL_GUILD_ENV, "DDTRACE_RELEASE_GUILD_CHANNEL_URL")
        self.assertEqual(SLACK_DM_ENV, "DDTRACE_RELEASE_DM_URL")
        self.assertEqual(SLACK_CHANNEL_DEFAULT, "prod")

    def test_notify_slack_test_dm_only(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, str]] = []

        def fake_post(url: str, text: str) -> None:
            posted.append((url, text))

        with mock.patch.dict(
            "os.environ",
            {
                SLACK_DM_ENV: "https://example.test/dm",
                SLACK_CHANNEL_PROD_ENV: "https://example.test/prod",
            },
            clear=True,
        ):
            with mock.patch.object(mod, "post_webhook", fake_post):
                with mock.patch.object(mod, "resolve_runner_display", return_value=_FAKE_RUNNER):
                    mod.notify_slack(
                        version="4.16.2",
                        target_sha="deadbeef",
                        draft_url="https://example/draft",
                        test_dm=True,
                        channel="prod",
                        precheck=False,
                    )
        self.assertEqual(len(posted), 1)
        url: str
        body: str
        url, body = posted[0]
        self.assertEqual(url, "https://example.test/dm")
        self.assertTrue(body.startswith("[TEST] "))
        self.assertIn("*Draft patch release*", body)
        self.assertIn(f"Run by {_FAKE_RUNNER}", body)

    def test_notify_slack_prod_channel(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, str]] = []

        def fake_post(url: str, text: str) -> None:
            posted.append((url, text))

        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_PROD_ENV: "https://example.test/prod"},
            clear=True,
        ):
            with mock.patch.object(mod, "post_webhook", fake_post):
                mod.notify_slack(
                    version="4.17.0",
                    target_sha="cafebabe",
                    draft_url="https://example/final",
                    test_dm=False,
                    channel="prod",
                    precheck=False,
                )
        self.assertEqual(len(posted), 1)
        url: str
        body: str
        url, body = posted[0]
        self.assertEqual(url, "https://example.test/prod")
        self.assertIn("*Draft release*", body)
        self.assertNotIn("[TEST]", body)
        self.assertNotIn("[ping]", body)

    def test_notify_slack_prod_precheck_optional(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, str]] = []

        def fake_post(url: str, text: str) -> None:
            posted.append((url, text))

        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_PROD_ENV: "https://hooks.slack.com/services/T/B/x"},
            clear=True,
        ):
            with mock.patch.object(mod, "post_webhook", fake_post):
                with mock.patch.object(mod, "resolve_runner_display", return_value=_FAKE_RUNNER):
                    mod.notify_slack(
                        version="4.17.0",
                        target_sha="cafebabe",
                        draft_url="https://example/final",
                        test_dm=False,
                        channel="prod",
                        precheck=True,
                    )
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0][1], "[ping] release-script connectivity check")
        self.assertIn("*Draft release*", posted[1][1])

    def test_notify_slack_workflow_trigger_uses_structured_fields(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, dict[str, str]]] = []

        def fake_workflow(url: str, fields: dict[str, str]) -> None:
            posted.append((url, dict(fields)))

        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_PROD_ENV: "https://hooks.slack.com/triggers/T/1/x"},
            clear=True,
        ):
            with mock.patch.object(mod, "post_workflow_trigger", fake_workflow):
                with mock.patch.object(mod, "resolve_runner_display", return_value=_FAKE_RUNNER):
                    mod.notify_slack(
                        version="4.16.2",
                        target_sha="824a3b275151",
                        draft_url="https://github.com/DataDog/dd-trace-py/releases/untagged-c75ab298b627dd470d8f",
                        test_dm=False,
                        channel="prod",
                        precheck=False,
                    )
        self.assertEqual(len(posted), 1)
        url: str
        fields: dict[str, str]
        url, fields = posted[0]
        self.assertEqual(url, "https://hooks.slack.com/triggers/T/1/x")
        self.assertEqual(fields["version"], "4.16.2")
        self.assertEqual(fields["kind"], "patch release")
        self.assertEqual(fields["releasers_handle"], SLACK_RELEASERS_HANDLE)
        self.assertNotIn("reviewer_brett", fields)
        self.assertNotIn("text", fields)

    def test_notify_slack_prod_legacy_env(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, str]] = []

        def fake_post(url: str, text: str) -> None:
            posted.append((url, text))

        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_PROD_ENV_LEGACY: "https://example.test/prod-legacy"},
            clear=True,
        ):
            with mock.patch.object(mod, "post_webhook", fake_post):
                mod.notify_slack(
                    version="4.17.0",
                    target_sha="cafebabe",
                    draft_url="https://example/final",
                    test_dm=False,
                    channel="prod",
                    precheck=False,
                )
        self.assertEqual(len(posted), 1)
        url: str
        _body: str
        url, _body = posted[0]
        self.assertEqual(url, "https://example.test/prod-legacy")

    def test_notify_slack_guild_channel_escape_hatch(self) -> None:
        import create_gh_release as mod

        posted: list[tuple[str, str]] = []

        def fake_post(url: str, text: str) -> None:
            posted.append((url, text))

        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_GUILD_ENV: "https://example.test/guild"},
            clear=True,
        ):
            with mock.patch.object(mod, "post_webhook", fake_post):
                mod.notify_slack(
                    version="4.17.0",
                    target_sha="cafebabe",
                    draft_url="https://example/final",
                    test_dm=False,
                    channel="guild",
                    precheck=False,
                )
        self.assertEqual(len(posted), 1)
        url: str
        body: str
        url, body = posted[0]
        self.assertEqual(url, "https://example.test/guild")
        self.assertIn("*Draft release*", body)
        self.assertNotIn("[TEST]", body)


class WritePyprojectVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp: Path = Path(tempfile.mkstemp(suffix=".toml")[1])

    def tearDown(self) -> None:
        self.tmp.unlink(missing_ok=True)

    def test_double_quoted_version_rewritten(self) -> None:
        self.tmp.write_text('[project]\nname = "x"\nversion = "4.9.0rc1"\n')
        write_pyproject_version("4.9.0rc2", source=self.tmp)
        self.assertIn('version = "4.9.0rc2"', self.tmp.read_text())


class ReleaseStateResolverTests(unittest.TestCase):
    def test_report_prints_waiting_on(self) -> None:
        state: ReleaseState = ReleaseState(branch="4.16", version="4.16.2")
        state.did.append("loaded PR")
        state.waiting_on = "merge of backport"
        with mock.patch("builtins.print") as printed:
            state.report()
        calls: list[str] = [str(c.args[0]) for c in printed.call_args_list]
        self.assertTrue(any(c.startswith("did: loaded PR") for c in calls))
        self.assertTrue(any("waiting on: merge of backport" in c for c in calls))

    def test_waiting_on_exception_message(self) -> None:
        with self.assertRaises(WaitingOn) as ctx:
            raise WaitingOn("review of PR #1")
        self.assertEqual(ctx.exception.message, "review of PR #1")


class DraftReleaseMismatchTests(unittest.TestCase):
    def test_ensure_pyproject_matches_release_version_ok(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(mod, "read_pyproject_version_at", return_value="4.16.4"):
            mod.ensure_pyproject_matches_release_version(
                version="4.16.4",
                ref="deadbeef",
                dry_run=False,
                allow_mismatch=False,
            )

    def test_ensure_pyproject_matches_release_version_refuses_wet(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(mod, "read_pyproject_version_at", return_value="4.16.3"):
            with self.assertRaises(SystemExit) as ctx:
                mod.ensure_pyproject_matches_release_version(
                    version="4.16.4",
                    ref="be205bc3e6ae",
                    dry_run=False,
                    allow_mismatch=True,
                )
        msg: str = str(ctx.exception)
        self.assertIn("4.16.3", msg)
        self.assertIn("4.16.4", msg)
        self.assertIn("Bump version", msg)
        self.assertIn("dry-run only", msg)

    def test_ensure_pyproject_matches_release_version_dry_run_warns(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(mod, "read_pyproject_version_at", return_value="4.16.3"):
            with mock.patch("sys.stderr"):
                mod.ensure_pyproject_matches_release_version(
                    version="4.16.4",
                    ref="be205bc3e6ae",
                    dry_run=True,
                    allow_mismatch=True,
                )

    def test_mismatch_non_next_refuses_without_bump(self) -> None:
        import argparse as ap

        import create_gh_release as mod

        original_run: Any = mod.run
        original_run_out: Any = mod.run_out
        original_ensure_auth: Any = mod.ensure_gh_auth
        original_read_pyproject: Any = mod.read_pyproject_version_at
        try:
            setattr(mod, "ensure_gh_auth", lambda: None)
            setattr(mod, "run", lambda *a, **kw: None)

            def fake_run_out(cmd: list[str], cwd: object = None) -> str:
                return "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

            setattr(mod, "run_out", fake_run_out)
            setattr(mod, "read_pyproject_version_at", lambda ref: "4.9.0rc1")

            args = ap.Namespace(
                target="4.9",
                version="4.9.0rc99",
                allow_version_mismatch=False,
                allow_ci_failure=False,
                dry_run=True,
                slack=False,
                slack_channel="auto",
                slack_precheck=True,
                test_dm=False,
                collapse_rcs=False,
                earliest_version=None,
            )
            with self.assertRaises(SystemExit) as ctx:
                mod.cmd_draft_release(args)
            msg: str = str(ctx.exception)
            self.assertIn("Bump version", msg)
            self.assertIn("4.9.0rc1", msg)
            self.assertIn("4.9.0rc99", msg)
        finally:
            setattr(mod, "run", original_run)
            setattr(mod, "run_out", original_run_out)
            setattr(mod, "ensure_gh_auth", original_ensure_auth)
            setattr(mod, "read_pyproject_version_at", original_read_pyproject)

    def test_natural_next_mismatch_bump_first_waiting_on(self) -> None:
        import argparse as ap

        import create_gh_release as mod

        with mock.patch.object(mod, "ensure_gh_auth"):
            with mock.patch.object(mod, "run"):
                with mock.patch.object(
                    mod,
                    "run_out",
                    return_value="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                ):
                    with mock.patch.object(mod, "read_pyproject_version_at", return_value="4.16.3"):
                        with mock.patch.object(mod, "find_open_bump_prs", return_value=[]):
                            with mock.patch.object(
                                mod,
                                "open_version_bump_pr",
                                return_value=None,
                            ) as open_bump:
                                args = ap.Namespace(
                                    target="4.16",
                                    version="4.16.4",
                                    allow_version_mismatch=False,
                                    allow_ci_failure=False,
                                    dry_run=True,
                                    slack=False,
                                    slack_channel="prod",
                                    slack_precheck=False,
                                    test_dm=False,
                                    collapse_rcs=False,
                                    earliest_version=None,
                                )
                                with self.assertRaises(WaitingOn) as ctx:
                                    mod.cmd_draft_release(args)
        self.assertIn("merge of bump PR to 4.16.4", ctx.exception.message)
        self.assertIn("before CI/draft/Slack", ctx.exception.message)
        open_bump.assert_called_once()
        self.assertEqual(open_bump.call_args.kwargs["new_version"], "4.16.4")
        self.assertEqual(open_bump.call_args.kwargs["base_branch"], "4.16")

    def test_suggested_next_version_from_tip(self) -> None:
        import create_gh_release as mod

        self.assertEqual(mod.suggested_next_version_from_tip("4.16.3"), "4.16.4")
        self.assertEqual(mod.suggested_next_version_from_tip("4.17.0rc1"), "4.17.0rc2")
        self.assertIsNone(mod.suggested_next_version_from_tip("4.16.4.dev0"))

    def test_bump_pr_create_args_are_ready_not_draft(self) -> None:
        import create_gh_release as mod

        args: list[str] = mod.build_version_bump_pr_create_args(
            base_branch="4.16",
            head_branch="bump-version/4.16.4",
            title="chore: bump version to 4.16.4",
            pr_body="body",
        )
        self.assertNotIn("--draft", args)
        self.assertIn("--reviewer", args)
        self.assertIn(mod.BUMP_PR_REVIEWER_TEAM, args)
        self.assertEqual(args[args.index("--base") + 1], "4.16")

    def test_reuse_open_bump_ensures_ready(self) -> None:
        import create_gh_release as mod

        with mock.patch.object(
            mod,
            "find_open_bump_prs",
            return_value=[
                {"number": 21616, "url": "https://github.com/DataDog/dd-trace-py/pull/21616", "isDraft": True}
            ],
        ):
            with mock.patch.object(mod, "ensure_bump_pr_ready_for_review") as ensure_ready:
                with self.assertRaises(WaitingOn) as ctx:
                    mod.open_or_wait_version_bump(
                        base_branch="4.16",
                        new_version="4.16.4",
                        dry_run=False,
                    )
        ensure_ready.assert_called_once_with(21616, dry_run=False)
        self.assertIn("21616", ctx.exception.message)

    def test_draft_targets_tip_matches_sha_prefix(self) -> None:
        import create_gh_release as mod

        tip: str = "593e9eaa255a9cd29064735f3b92f60aee33804c"
        self.assertTrue(
            mod.draft_targets_tip({"target_commitish": tip}, tip),
        )
        self.assertTrue(
            mod.draft_targets_tip({"target_commitish": tip[:12]}, tip),
        )
        self.assertFalse(
            mod.draft_targets_tip(
                {"target_commitish": "be205bc3e6aecdda3968be4723fc1e0d09b6b47e"},
                tip,
            ),
        )

    def test_stale_draft_deleted_not_reused(self) -> None:
        import create_gh_release as mod

        tip: str = "593e9eaa255a9cd29064735f3b92f60aee33804c"
        stale: dict[str, Any] = {
            "id": 439466167,
            "draft": True,
            "html_url": "https://github.com/DataDog/dd-trace-py/releases/tag/untagged-stale",
            "target_commitish": "be205bc3e6aecdda3968be4723fc1e0d09b6b47e",
        }
        with mock.patch.object(mod, "existing_releases_for_version", return_value=([], [stale])):
            with mock.patch.object(mod, "delete_release_by_id") as delete_fn:
                url: str | None = mod.check_existing_release(
                    "4.16.4",
                    dry_run=False,
                    reuse_drafts=True,
                    required_tip_sha=tip,
                )
        self.assertIsNone(url)
        delete_fn.assert_called_once_with(439466167, dry_run=False)

    def test_tip_matching_draft_reused(self) -> None:
        import create_gh_release as mod

        tip: str = "593e9eaa255a9cd29064735f3b92f60aee33804c"
        good: dict[str, Any] = {
            "id": 1,
            "draft": True,
            "html_url": "https://github.com/DataDog/dd-trace-py/releases/tag/untagged-good",
            "target_commitish": tip,
        }
        with mock.patch.object(mod, "existing_releases_for_version", return_value=([], [good])):
            with mock.patch.object(mod, "delete_release_by_id") as delete_fn:
                url = mod.check_existing_release(
                    "4.16.4",
                    dry_run=False,
                    reuse_drafts=True,
                    required_tip_sha=tip,
                )
        self.assertEqual(url, good["html_url"])
        delete_fn.assert_not_called()

    def test_wet_allow_version_mismatch_still_refuses(self) -> None:
        import argparse as ap

        import create_gh_release as mod

        with mock.patch.object(mod, "ensure_gh_auth"):
            with mock.patch.object(mod, "run"):
                with mock.patch.object(
                    mod,
                    "run_out",
                    return_value="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                ):
                    with mock.patch.object(mod, "read_pyproject_version_at", return_value="4.16.3"):
                        args = ap.Namespace(
                            target="4.16",
                            version="4.16.4",
                            allow_version_mismatch=True,
                            allow_ci_failure=False,
                            dry_run=False,
                            slack=False,
                            slack_channel="prod",
                            slack_precheck=False,
                            test_dm=False,
                            collapse_rcs=False,
                            earliest_version=None,
                        )
                        with self.assertRaises(SystemExit) as ctx:
                            mod.cmd_draft_release(args)
        self.assertIn("dry-run only", str(ctx.exception))


class CiFailureClassifyTests(unittest.TestCase):
    def test_classify_rollup_and_infra(self) -> None:
        self.assertEqual(
            classify_ci_failure(CiFailureDetail(name="DDCI Status", description="Not required to merge")),
            CI_KIND_ROLLUP,
        )
        self.assertEqual(
            classify_ci_failure(CiFailureDetail(name="dd-gitlab/default-pipeline")),
            CI_KIND_ROLLUP,
        )
        self.assertEqual(
            classify_ci_failure(
                CiFailureDetail(
                    name="dd-gitlab/llmobs/vllm 2/6",
                    description="Pod was not scheduled due to insufficient resources",
                )
            ),
            CI_KIND_RETRY_INFRA,
        )
        self.assertEqual(
            classify_ci_failure(CiFailureDetail(name="dd-gitlab/microbenchmarks: [1, core_api fork_time]")),
            CI_KIND_RETRY_INFRA,
        )
        self.assertEqual(
            classify_ci_failure(CiFailureDetail(name="unit-tests (check-run, action_required)")),
            CI_KIND_PRODUCT,
        )
        self.assertEqual(
            classify_ci_failure(CiFailureDetail(name="dd-gitlab/some-integration")),
            CI_KIND_UNKNOWN,
        )

    def test_format_guidance_lists_retry_and_urls(self) -> None:
        mosaic: str = (
            "https://mosaic.us1.ddbuild.io/change-request/12551606129292880986?owner=DataDog&taskExecutionId=1"
        )
        text: str = format_ci_failure_guidance(
            "503be289517c45debc4c25db92e5f5c26cf419fe",
            [
                CiFailureDetail(
                    name="dd-gitlab/llmobs/vllm 2/6",
                    url=mosaic,
                    description="Pod was not scheduled due to insufficient resources",
                ),
                CiFailureDetail(
                    name="DDCI Status",
                    url="https://mosaic.us1.ddbuild.io/change-request/12551606129292880986",
                    description="Not required to merge",
                ),
            ],
        )
        self.assertIn("Waiting will not turn these green", text)
        self.assertIn("Needs Retry (likely platform/infra):", text)
        self.assertIn("dd-gitlab/llmobs/vllm 2/6", text)
        self.assertIn("Rollup contexts", text)
        self.assertIn("DDCI Status", text)
        self.assertIn(
            "https://github.com/DataDog/dd-trace-py/commit/503be289517c45debc4c25db92e5f5c26cf419fe/checks",
            text,
        )
        self.assertIn("https://mosaic.us1.ddbuild.io/change-request/12551606129292880986", text)

    def test_format_ci_detail_includes_kind_tags(self) -> None:
        detail: str = format_ci_detail(
            "deadbeefcafe",
            "failure",
            [
                CiFailureDetail(
                    name="dd-gitlab/microbenchmarks: [1, x]",
                    url="https://mosaic.us1.ddbuild.io/change-request/1?x=1",
                )
            ],
            [],
            10,
        )
        self.assertIn("[retry_infra]", detail)
        self.assertIn("Needs Retry", detail)
        self.assertIn("Waiting will not turn these green", detail)


class CiGreenPreflightTests(unittest.TestCase):
    def _patch_responses(self, state: str, statuses_ndjson: str, check_runs_ndjson: str) -> tuple[Any, Any]:
        import create_gh_release as mod

        original: Any = mod.run_out

        def fake(cmd: list[str], cwd: object = None) -> str:
            joined: str = " ".join(cmd)
            if "/check-runs" in joined:
                return check_runs_ndjson
            if "/statuses" in joined:
                return statuses_ndjson
            if "/status" in joined:
                return state
            return ""

        setattr(mod, "run_out", fake)
        return mod, original

    def test_failing_status_refuses(self) -> None:
        from create_gh_release import ensure_ci_green

        mod, original = self._patch_responses(
            state="failure",
            statuses_ndjson=(
                '{"context": "dd-gitlab/microbenchmarks: [1, core_api fork_time]", '
                '"state": "failure", '
                '"target_url": "https://mosaic.us1.ddbuild.io/change-request/99?job=1", '
                '"description": "Image pull failed"}\n'
            ),
            check_runs_ndjson="",
        )
        try:
            with self.assertRaises(SystemExit) as ctx:
                ensure_ci_green("dead")
            msg: str = str(ctx.exception)
            self.assertIn("non-green CI", msg)
            self.assertIn("Needs Retry", msg)
            self.assertIn("Waiting will not turn these green", msg)
            self.assertIn("mosaic.us1.ddbuild.io/change-request/99", msg)
        finally:
            mod.run_out = original

    def test_pending_without_wait_raises_waiting_on(self) -> None:
        from create_gh_release import ensure_ci_green

        mod, original = self._patch_responses(
            state="pending",
            statuses_ndjson='{"context": "dd-gitlab/build", "state": "pending"}\n',
            check_runs_ndjson="",
        )
        try:
            with self.assertRaises(WaitingOn) as ctx:
                ensure_ci_green("abc123deadbeef", wait=False)
            self.assertIn("CI green on abc123deadbe", str(ctx.exception))
        finally:
            mod.run_out = original


class WaitForCiGreenTests(unittest.TestCase):
    """Poll helper: fake gh status via summary_fn + fake clock (no real sleep)."""

    def test_already_green_returns_without_sleep(self) -> None:
        from create_gh_release import wait_for_ci_green

        sleeps: list[float] = []
        clock: list[float] = [0.0]

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            return ("success", [], [], 3)

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        wait_for_ci_green(
            "deadbeef",
            timeout_s=100.0,
            poll_interval_s=10.0,
            sleep_fn=sleep_fn,
            monotonic_fn=lambda: clock[0],
            summary_fn=summary,
        )
        self.assertEqual(sleeps, [])

    def test_pending_then_green_polls_once(self) -> None:
        from create_gh_release import wait_for_ci_green

        sleeps: list[float] = []
        clock: list[float] = [0.0]
        calls: list[int] = [0]

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            calls[0] += 1
            if calls[0] == 1:
                return ("pending", [], ["dd-gitlab/build"], 2)
            return ("success", [], [], 3)

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        wait_for_ci_green(
            "deadbeef",
            timeout_s=100.0,
            poll_interval_s=10.0,
            sleep_fn=sleep_fn,
            monotonic_fn=lambda: clock[0],
            summary_fn=summary,
        )
        self.assertEqual(sleeps, [10.0])
        self.assertEqual(calls[0], 2)

    def test_failure_raises_system_exit(self) -> None:
        from create_gh_release import wait_for_ci_green

        clock: list[float] = [0.0]

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            return ("failure", ["dd-gitlab/build"], [], 1)

        with self.assertRaises(SystemExit) as ctx:
            wait_for_ci_green(
                "deadbeef",
                timeout_s=100.0,
                poll_interval_s=10.0,
                max_job_retries=0,
                sleep_fn=lambda _s: None,
                monotonic_fn=lambda: clock[0],
                summary_fn=summary,
            )
        self.assertIn("CI failed while waiting", str(ctx.exception))

    def test_failure_retries_then_green(self) -> None:
        from create_gh_release import CiFailureDetail
        from create_gh_release import wait_for_ci_green

        sleeps: list[float] = []
        clock: list[float] = [0.0]
        calls: list[int] = [0]
        retry_rounds: list[int] = []
        mosaic: str = "https://mosaic.us1.ddbuild.io/change-request/1?taskExecutionId=99&pipelineId=7"
        fail: CiFailureDetail = CiFailureDetail(
            name="dd-gitlab/k8s",
            url=mosaic,
            description="Image pull failed",
        )

        def summary(_sha: str) -> tuple[str, list[CiFailureDetail], list[str], int]:
            calls[0] += 1
            if calls[0] <= 2:
                return ("failure", [fail], [], 1)
            return ("success", [], [], 2)

        def retry_fn(failing: Any) -> list[str]:
            retry_rounds.append(len(list(failing)))
            return ["gitlab retry job 99: ok"]

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        wait_for_ci_green(
            "deadbeef",
            timeout_s=100.0,
            poll_interval_s=10.0,
            max_job_retries=2,
            retry_backoff_s=5.0,
            sleep_fn=sleep_fn,
            monotonic_fn=lambda: clock[0],
            summary_fn=summary,
            retry_fn=retry_fn,
        )
        self.assertEqual(retry_rounds, [1, 1])
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertEqual(calls[0], 3)

    def test_failure_retries_exhausted_pings(self) -> None:
        from create_gh_release import CiFailureDetail
        from create_gh_release import wait_for_ci_green

        clock: list[float] = [0.0]
        retries: list[str] = []
        pings: list[str] = []
        fail: CiFailureDetail = CiFailureDetail(
            name="dd-gitlab/k8s",
            url="https://mosaic.us1.ddbuild.io/x?taskExecutionId=42",
        )

        def summary(_sha: str) -> tuple[str, list[CiFailureDetail], list[str], int]:
            return ("failure", [fail], [], 0)

        def retry_fn(_failing: Any) -> list[str]:
            retries.append("r")
            return ["retried"]

        with self.assertRaises(SystemExit) as ctx:
            wait_for_ci_green(
                "abc123deadbeef",
                timeout_s=100.0,
                poll_interval_s=1.0,
                max_job_retries=2,
                retry_backoff_s=1.0,
                sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
                monotonic_fn=lambda: clock[0],
                summary_fn=summary,
                retry_fn=retry_fn,
                notify_exhausted_fn=pings.append,
            )
        self.assertEqual(len(retries), 2)
        self.assertEqual(len(pings), 1)
        self.assertIn("PING:", pings[0])
        self.assertIn("after 2 auto-retry", str(ctx.exception))

    def test_parse_mosaic_and_attempt_retry_skips_rollup(self) -> None:
        from create_gh_release import CiFailureDetail
        from create_gh_release import attempt_retry_failed_ci_jobs
        from create_gh_release import leaf_failures_for_retry
        from create_gh_release import parse_github_actions_run_id
        from create_gh_release import parse_mosaic_job_and_pipeline_ids

        job_id, pipe_id = parse_mosaic_job_and_pipeline_ids(
            "https://mosaic.us1.ddbuild.io/change-request/1?taskExecutionId=2231548690&pipelineId=151644776"
        )
        self.assertEqual(job_id, "2231548690")
        self.assertEqual(pipe_id, "151644776")
        self.assertEqual(
            parse_github_actions_run_id("https://github.com/DataDog/dd-trace-py/actions/runs/12345"),
            "12345",
        )
        leaves = leaf_failures_for_retry(
            [
                CiFailureDetail(name="DDCI Status", description="Not required to merge"),
                CiFailureDetail(
                    name="dd-gitlab/k8s",
                    url="https://mosaic.us1.ddbuild.io/x?taskExecutionId=9",
                ),
            ]
        )
        self.assertEqual([d.name for d in leaves], ["dd-gitlab/k8s"])
        lines: list[str] = attempt_retry_failed_ci_jobs(leaves, dry_run=True)
        self.assertTrue(any("would POST" in line and "/jobs/9/retry" in line for line in lines))

    def test_timeout_raises_waiting_on(self) -> None:
        from create_gh_release import wait_for_ci_green

        clock: list[float] = [0.0]
        sleeps: list[float] = []

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            return ("pending", [], ["dd-gitlab/build"], 0)

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        with self.assertRaises(WaitingOn) as ctx:
            wait_for_ci_green(
                "deadbeefcafe",
                timeout_s=25.0,
                poll_interval_s=10.0,
                sleep_fn=sleep_fn,
                monotonic_fn=lambda: clock[0],
                summary_fn=summary,
            )
        self.assertIn("CI still pending after 25", str(ctx.exception))
        self.assertIn("deadbeefcafe", str(ctx.exception))
        # 10 + 10 + 5 (remaining) then deadline hit on next loop
        self.assertEqual(sleeps, [10.0, 10.0, 5.0])

    def test_ensure_ci_green_wait_continues_after_pending(self) -> None:
        from create_gh_release import ensure_ci_green

        clock: list[float] = [0.0]
        calls: list[int] = [0]

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            calls[0] += 1
            if calls[0] <= 2:
                return ("pending", [], ["dd-gitlab/build"], 1)
            return ("success", [], [], 2)

        with mock.patch("create_gh_release.get_commit_ci_summary", side_effect=summary):
            ensure_ci_green(
                "abc",
                wait=True,
                timeout_s=100.0,
                poll_interval_s=1.0,
                sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
                monotonic_fn=lambda: clock[0],
            )
        self.assertGreaterEqual(calls[0], 3)

    def test_resolve_wait_ci_dry_run_never_waits(self) -> None:
        from create_gh_release import resolve_wait_ci

        dry: Any = mock.Mock(dry_run=True, wait_ci=True)
        self.assertFalse(resolve_wait_ci(dry))
        wet_default: Any = mock.Mock(dry_run=False, wait_ci=None)
        self.assertTrue(resolve_wait_ci(wet_default))
        wet_off: Any = mock.Mock(dry_run=False, wait_ci=False)
        self.assertFalse(resolve_wait_ci(wet_off))

    def test_transient_api_error_retries_then_green(self) -> None:
        from create_gh_release import wait_for_ci_green

        sleeps: list[float] = []
        clock: list[float] = [0.0]
        calls: list[int] = [0]

        def summary(_sha: str) -> tuple[str, list[str], list[str], int]:
            calls[0] += 1
            if calls[0] == 1:
                raise subprocess.CalledProcessError(1, ["gh", "api", "status"])
            return ("success", [], [], 2)

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        wait_for_ci_green(
            "deadbeef",
            timeout_s=100.0,
            poll_interval_s=10.0,
            sleep_fn=sleep_fn,
            monotonic_fn=lambda: clock[0],
            summary_fn=summary,
        )
        self.assertEqual(sleeps, [10.0])
        self.assertEqual(calls[0], 2)


class WaitForPypiVersionTests(unittest.TestCase):
    """PyPI poll helper: fake has_version + clock (no network)."""

    def test_already_present_returns_without_sleep(self) -> None:
        from create_gh_release import wait_for_pypi_version

        sleeps: list[float] = []

        wait_for_pypi_version(
            "4.16.2",
            timeout_s=100.0,
            poll_interval_s=10.0,
            sleep_fn=lambda s: sleeps.append(s),
            monotonic_fn=lambda: 0.0,
            has_version_fn=lambda _v: True,
        )
        self.assertEqual(sleeps, [])

    def test_missing_then_present_polls_once(self) -> None:
        from create_gh_release import wait_for_pypi_version

        sleeps: list[float] = []
        clock: list[float] = [0.0]
        calls: list[int] = [0]

        def has_version(_v: str) -> bool:
            calls[0] += 1
            return calls[0] >= 2

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        wait_for_pypi_version(
            "v4.16.2",
            timeout_s=100.0,
            poll_interval_s=10.0,
            sleep_fn=sleep_fn,
            monotonic_fn=lambda: clock[0],
            has_version_fn=has_version,
        )
        self.assertEqual(sleeps, [10.0])
        self.assertEqual(calls[0], 2)

    def test_timeout_raises_waiting_on_with_tag_pipeline_url(self) -> None:
        from create_gh_release import gitlab_tag_pipelines_url
        from create_gh_release import wait_for_pypi_version

        clock: list[float] = [0.0]
        sleeps: list[float] = []

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        with self.assertRaises(WaitingOn) as ctx:
            wait_for_pypi_version(
                "4.16.2",
                timeout_s=25.0,
                poll_interval_s=10.0,
                sleep_fn=sleep_fn,
                monotonic_fn=lambda: clock[0],
                has_version_fn=lambda _v: False,
            )
        msg: str = str(ctx.exception)
        self.assertIn("PyPI still does not list ddtrace==4.16.2", msg)
        self.assertIn(gitlab_tag_pipelines_url("4.16.2"), msg)
        self.assertIn("release_pypi_prod", msg)
        self.assertIn("apm-reliability/dd-trace-py", msg)
        self.assertEqual(sleeps, [10.0, 10.0, 5.0])

    def test_format_failure_mentions_tag_not_branch_ci(self) -> None:
        from create_gh_release import format_pypi_wait_failure

        msg: str = format_pypi_wait_failure("4.16.2")
        self.assertIn("tag", msg.lower())
        self.assertIn("Branch CI green before drafting is not enough", msg)
        self.assertIn("Ref is the tag v4.16.2", msg)

    def test_gitlab_tag_pipelines_url_filters_ref(self) -> None:
        from create_gh_release import gitlab_tag_pipelines_url

        url: str = gitlab_tag_pipelines_url("v4.16.2")
        self.assertIn("ref=v4.16.2", url)
        self.assertIn("apm-reliability/dd-trace-py", url)

    def test_ensure_no_wait_pypi_raises_immediately(self) -> None:
        from create_gh_release import ensure_pypi_version_from_args

        args: Any = mock.Mock(
            dry_run=False,
            wait_pypi=False,
            pypi_wait_timeout=90.0,
            pypi_poll_interval=60.0,
        )
        with mock.patch("create_gh_release.pypi_has_version", return_value=False):
            with self.assertRaises(WaitingOn) as ctx:
                ensure_pypi_version_from_args("4.16.2", args)
        self.assertIn("release_pypi_prod", str(ctx.exception))


class DogfoodPhaseTests(unittest.TestCase):
    def test_parser_has_dogfood_subcommand(self) -> None:
        parser = build_parser()
        args: Any = parser.parse_args(["dogfood", "v4.19.0rc1", "--dry-run", "--status-only"])
        self.assertEqual(args.cmd, "dogfood")
        self.assertTrue(args.dry_run)
        self.assertFalse(args.run_smoke)
        self.assertTrue(args.status_only)

    def test_smoke_commands_cover_http_and_grpc(self) -> None:
        from create_gh_release import dogfood_smoke_commands

        cmds: list[str] = dogfood_smoke_commands()
        self.assertEqual(
            cmds,
            [
                "rapid td create -s rapid_python_http_smoke_test",
                "rapid td create -s rapid_python_grpc_smoke_test",
            ],
        )

    def test_waiting_on_encodes_human_gates(self) -> None:
        from create_gh_release import DOGFOOD_DASHBOARD_URL
        from create_gh_release import DOGFOOD_DOGWEB_TITLE_TMPL
        from create_gh_release import DOGFOOD_HEALTH_COMPANION_URLS
        from create_gh_release import DOGFOOD_HEALTH_CUSIM_URL
        from create_gh_release import DOGFOOD_HEALTH_PROD_URL
        from create_gh_release import DOGFOOD_HEALTH_STAGING_URL
        from create_gh_release import DOGFOOD_HEALTH_TRACER_URL
        from create_gh_release import format_dogfood_waiting_on

        msg: str = format_dogfood_waiting_on(
            "4.19.0rc1",
            dd_source_prs=[
                {
                    "url": "https://github.com/ddoghq/dd-source/pull/1",
                    "role": "pypi_pin",
                    "reviewDecision": "APPROVED",
                }
            ],
            dogweb_prs=[],
        )
        self.assertIn("#python", msg)
        self.assertIn("/propagate", msg)
        self.assertIn("/to-staging", msg)
        self.assertIn("https://github.com/ddoghq/dd-source/pull/1", msg)
        self.assertIn(DOGFOOD_DOGWEB_TITLE_TMPL.format(ver="4.19.0rc1"), msg)
        self.assertIn(DOGFOOD_DASHBOARD_URL, msg)
        hub_at: int = msg.index(DOGFOOD_DASHBOARD_URL)
        for companion in DOGFOOD_HEALTH_COMPANION_URLS:
            self.assertIn(companion, msg)
            self.assertGreater(msg.index(companion), hub_at)
        self.assertEqual(
            DOGFOOD_HEALTH_COMPANION_URLS,
            (
                DOGFOOD_HEALTH_STAGING_URL,
                DOGFOOD_HEALTH_PROD_URL,
                DOGFOOD_HEALTH_CUSIM_URL,
                DOGFOOD_HEALTH_TRACER_URL,
            ),
        )

    def test_waiting_on_mq_and_staging_bake(self) -> None:
        from datetime import timedelta

        from create_gh_release import format_dogfood_waiting_on

        msg: str = format_dogfood_waiting_on(
            "4.19.0rc1",
            dd_source_prs=[
                {
                    "url": "https://github.com/ddoghq/dd-source/pull/250158",
                    "role": "pypi_pin",
                    "mq_status": "in_progress",
                    "checks_pending": ["devflow/merge"],
                }
            ],
            dogweb_prs=[
                {
                    "url": "https://github.com/ddoghq/dogweb/pull/14380",
                    "role": "pypi_pin",
                    "to_staging_landed": True,
                    "staging_bake_remaining": timedelta(hours=10, minutes=5),
                    "staging_bake_done": False,
                }
            ],
        )
        self.assertIn("MQ in progress", msg)
        self.assertIn("staging bake remaining 10h 5m", msg)
        self.assertIn("250158", msg)
        self.assertIn("14380", msg)

    def test_dogfood_hub_and_companion_constants(self) -> None:
        from create_gh_release import DOGFOOD_DASHBOARD_URL
        from create_gh_release import DOGFOOD_HEALTH_COMPANION_URLS
        from create_gh_release import DOGFOOD_HEALTH_CUSIM_URL
        from create_gh_release import DOGFOOD_HEALTH_PROD_URL
        from create_gh_release import DOGFOOD_HEALTH_STAGING_URL
        from create_gh_release import DOGFOOD_HEALTH_TRACER_URL

        self.assertIn("/dashboard/eq6-7xy-cpu/", DOGFOOD_DASHBOARD_URL)
        self.assertTrue(DOGFOOD_DASHBOARD_URL.endswith("/dd-trace-py-rc-dogfood"))
        self.assertEqual(
            DOGFOOD_HEALTH_STAGING_URL,
            "https://ddstaging.datadoghq.com/dashboard/w9w-zhj-3y7",
        )
        self.assertEqual(
            DOGFOOD_HEALTH_PROD_URL,
            "https://app.datadoghq.com/dashboard/68h-qxm-ai6/dd-trace-py-dogfooding-production",
        )
        self.assertEqual(
            DOGFOOD_HEALTH_CUSIM_URL,
            "https://ddstaging.datadoghq.com/dashboard/h8c-888-v2e/python-reliability-env-dashboard",
        )
        self.assertEqual(
            DOGFOOD_HEALTH_TRACER_URL,
            "https://app.datadoghq.com/dashboard/qjh-vdj-7xy/apm-python-tracer-health",
        )
        self.assertEqual(len(DOGFOOD_HEALTH_COMPANION_URLS), 4)
        self.assertEqual(
            set(DOGFOOD_HEALTH_COMPANION_URLS),
            {
                DOGFOOD_HEALTH_STAGING_URL,
                DOGFOOD_HEALTH_PROD_URL,
                DOGFOOD_HEALTH_CUSIM_URL,
                DOGFOOD_HEALTH_TRACER_URL,
            },
        )

    def test_print_dogfood_status_board_hub_first_then_companions(self) -> None:
        from contextlib import redirect_stdout
        import io

        from create_gh_release import DOGFOOD_DASHBOARD_URL
        from create_gh_release import DOGFOOD_HEALTH_COMPANION_URLS
        from create_gh_release import print_dogfood_status_board

        buf: io.StringIO = io.StringIO()
        with redirect_stdout(buf):
            print_dogfood_status_board("4.19.0rc1", dd_source_prs=[], dogweb_prs=[])
        out: str = buf.getvalue()
        hub_line: str = f"  hub: {DOGFOOD_DASHBOARD_URL}"
        self.assertIn(hub_line, out)
        hub_at: int = out.index(hub_line)
        companions_at: int = out.index("  companions:")
        self.assertGreater(companions_at, hub_at)
        for companion in DOGFOOD_HEALTH_COMPANION_URLS:
            self.assertIn(companion, out)
            self.assertGreater(out.index(companion), companions_at)

    def test_print_dogfood_checklist_mentions_hub_and_companions(self) -> None:
        from contextlib import redirect_stdout
        import io

        from create_gh_release import DOGFOOD_DASHBOARD_URL
        from create_gh_release import print_dogfood_checklist

        buf: io.StringIO = io.StringIO()
        with redirect_stdout(buf):
            print_dogfood_checklist("4.19.0rc1")
        out: str = buf.getvalue()
        self.assertIn(DOGFOOD_DASHBOARD_URL, out)
        self.assertIn("companions:", out)
        self.assertIn("Tracer Health", out)
        self.assertIn("see hub", out)

    def test_classify_dogfood_pr_role(self) -> None:
        from create_gh_release import classify_dogfood_pr_role

        self.assertEqual(
            classify_dogfood_pr_role(
                "ddoghq/dd-source",
                "chore(deps): dogfood ddtrace 4.19.0rc1",
                "4.19.0rc1",
            ),
            "pypi_pin",
        )
        self.assertEqual(
            classify_dogfood_pr_role(
                "ddoghq/dd-source",
                "[requirements] Use ddtrace `4.19.0rc1+d705fd14aa27`",
                "4.19.0rc1",
            ),
            "internal_dogfood",
        )
        self.assertEqual(
            classify_dogfood_pr_role(
                "ddoghq/dogweb",
                "[requirements] Use ddtrace `4.19.0rc1+d705fd14aa27`",
                "4.19.0rc1",
            ),
            "internal_dogfood",
        )
        self.assertEqual(
            classify_dogfood_pr_role(
                "ddoghq/dogweb",
                "[requirements] Use ddtrace `4.19.0rc1`",
                "4.19.0rc1",
            ),
            "pypi_pin",
        )
        self.assertEqual(
            classify_dogfood_pr_role(
                "ddoghq/dogweb",
                "[requirements] Use ddtrace 4.19.0rc1",
                "4.19.0rc1",
            ),
            "pypi_pin",
        )

    def test_waiting_on_requires_dogweb_pypi_when_only_internal(self) -> None:
        from create_gh_release import DOGFOOD_DOGWEB_TITLE_TMPL
        from create_gh_release import format_dogfood_waiting_on

        msg: str = format_dogfood_waiting_on(
            "4.19.0rc1",
            dd_source_prs=[
                {
                    "url": "https://github.com/ddoghq/dd-source/pull/250158",
                    "role": "pypi_pin",
                    "state": "MERGED",
                    "mergedAt": "2026-12-23T12:00:00Z",
                }
            ],
            dogweb_prs=[
                {
                    "url": "https://github.com/ddoghq/dogweb/pull/14151",
                    "role": "internal_dogfood",
                    "to_staging_landed": True,
                    "staging_bake_done": True,
                }
            ],
        )
        self.assertIn("/propagate", msg)
        self.assertIn("internal-only", msg)
        self.assertIn(DOGFOOD_DOGWEB_TITLE_TMPL.format(ver="4.19.0rc1"), msg)
        self.assertNotIn("14151", msg)

    def test_summarize_to_staging_success_from_comments(self) -> None:
        from create_gh_release import summarize_dogfood_pr_comments

        signals: dict[str, Any] = summarize_dogfood_pr_comments(
            [
                {
                    "body": (
                        "Commit abc has been successfully integrated into "
                        "[staging-48](https://example) in merge commit xyz."
                    ),
                    "created_at": "2026-12-21T10:29:30Z",
                }
            ]
        )
        self.assertIsNotNone(signals["to_staging_ok_at"])
        self.assertIn("staging-48", signals["integrate_targets"])

    def test_run_dogfood_phase_requires_pypi(self) -> None:
        from create_gh_release import run_dogfood_phase

        with self.assertRaises(WaitingOn) as ctx:
            run_dogfood_phase(
                "4.19.0rc1",
                dry_run=False,
                require_pypi=True,
                has_version_fn=lambda _v: False,
            )
        self.assertIn("PyPI does not list", str(ctx.exception))

    def test_run_dogfood_phase_reuses_open_prs_and_waits(self) -> None:
        from create_gh_release import run_dogfood_phase

        def fake_gh(cmd: list[str]) -> Any:
            joined: str = " ".join(cmd)
            if "pr list" in joined and "dd-source" in joined:
                return [
                    {
                        "number": 1,
                        "title": "chore(deps): dogfood ddtrace 4.19.0rc1",
                        "url": "https://github.com/ddoghq/dd-source/pull/1",
                        "isDraft": True,
                        "labels": [],
                    }
                ]
            if "pr list" in joined and "dogweb" in joined:
                return []
            if "pr view" in joined:
                return {
                    "number": 1,
                    "title": "chore(deps): dogfood ddtrace 4.19.0rc1",
                    "url": "https://github.com/ddoghq/dd-source/pull/1",
                    "isDraft": True,
                    "state": "OPEN",
                    "labels": [],
                    "statusCheckRollup": [],
                }
            if "comments" in joined or "timeline" in joined:
                return []
            return []

        with self.assertRaises(WaitingOn) as ctx:
            run_dogfood_phase(
                "4.19.0rc1",
                dry_run=False,
                require_pypi=True,
                has_version_fn=lambda _v: True,
                gh_json_fn=fake_gh,
            )
        from create_gh_release import DOGFOOD_DASHBOARD_URL

        self.assertIn("#python", str(ctx.exception))
        self.assertIn("/propagate", str(ctx.exception))
        self.assertIn(DOGFOOD_DASHBOARD_URL, str(ctx.exception))

    def test_status_only_skips_pypi_gate(self) -> None:
        from create_gh_release import run_dogfood_phase

        def fake_gh(_cmd: list[str]) -> Any:
            return []

        with self.assertRaises(WaitingOn) as ctx:
            run_dogfood_phase(
                "4.19.0rc1",
                dry_run=False,
                status_only=True,
                require_pypi=True,
                has_version_fn=lambda _v: False,
                gh_json_fn=fake_gh,
            )
        self.assertNotIn("PyPI does not list", str(ctx.exception))
        self.assertIn("/to-staging", str(ctx.exception))

    def test_format_bake_remaining(self) -> None:
        from datetime import timedelta

        from create_gh_release import format_bake_remaining

        self.assertEqual(format_bake_remaining(None), "n/a")
        self.assertEqual(format_bake_remaining(timedelta(0)), "done")
        self.assertEqual(format_bake_remaining(timedelta(hours=12, minutes=5)), "12h 5m")

    def test_run_smoke_dry_run_prints_would(self) -> None:
        from create_gh_release import run_rapid_smoke_creates

        lines: list[str] = run_rapid_smoke_creates(dry_run=True)
        self.assertTrue(all(line.startswith("(dry-run) would:") for line in lines))
        self.assertEqual(len(lines), 2)


class LoadLocalEnvTests(unittest.TestCase):
    def test_missing_file_is_noop(self) -> None:
        missing: Path = Path(tempfile.mkdtemp()) / "no-such.env"
        with mock.patch.dict("os.environ", {}, clear=True):
            load_local_env(missing)
            self.assertEqual(os.environ.get(SLACK_CHANNEL_PROD_ENV), None)

    def test_loads_key_val_and_skips_comments(self) -> None:
        tmp: Path = Path(tempfile.mkdtemp()) / ".env.local"
        tmp.write_text(
            dedent(
                f"""
                # comment
                {SLACK_CHANNEL_PROD_ENV}=https://example.test/from-file
                export {SLACK_DM_ENV}="https://example.test/dm"
                """
            ),
            encoding="utf-8",
        )
        with mock.patch.dict("os.environ", {}, clear=True):
            load_local_env(tmp)
            self.assertEqual(os.environ[SLACK_CHANNEL_PROD_ENV], "https://example.test/from-file")
            self.assertEqual(os.environ[SLACK_DM_ENV], "https://example.test/dm")

    def test_existing_env_wins(self) -> None:
        tmp: Path = Path(tempfile.mkdtemp()) / ".env.local"
        tmp.write_text(
            f"{SLACK_CHANNEL_PROD_ENV}=https://example.test/from-file\n",
            encoding="utf-8",
        )
        with mock.patch.dict(
            "os.environ",
            {SLACK_CHANNEL_PROD_ENV: "https://example.test/exported"},
            clear=True,
        ):
            load_local_env(tmp)
            self.assertEqual(os.environ[SLACK_CHANNEL_PROD_ENV], "https://example.test/exported")


if __name__ == "__main__":
    unittest.main()

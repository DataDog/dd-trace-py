==============
 Contributing
==============

Contributions are welcome!

The best way to suggest a change to the library is to open a
`pull request <https://github.com/DataDog/dd-trace-py/pulls>`_.

You may also consider opening an `issue <https://github.com/DataDog/dd-trace-py/issues>`_
if you'd like to report a bug or request a new feature.

Before working on the library, install `docker <https://www.docker.com/products/docker>`_.

If you're trying to set up a local development environment, read `this <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-testing.rst>`_.

`Library design documentation for contributors <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-design.rst>`_.

`Architectural constraints for fork safety, background threads and layering <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-architecture.rst>`_.

`Fuzzing native code documentation for contributors <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-fuzzing.rst>`_.

`Python profiler documentation for contributors <https://github.com/DataDog/dd-trace-py/tree/main/ddtrace/internal/datadog/profiling/docs/README.md>`_.

`AI Guard documentation for contributors <https://github.com/DataDog/dd-trace-py/tree/main/.cursor/rules/ai-guard.mdc>`_.
Its MCP sections hold the contracts of the LangChain integration: where the MCP tool converter is wrapped, the
server that the MCP SDK transport sets on its read stream, the order of provider-managed MCP blocks and the
server numbering of the ToolNode check.

Thanks for working with us!

Coding assistant skills
=======================

Shared repository skills live in ``.agents/skills/<name>/SKILL.md``. Codex, Cursor,
OpenCode, and Pi discover this directory directly. Claude Code uses the relative
symlink ``.claude/skills`` pointing to ``../.agents/skills``.

Add and edit skills and their supporting files under ``.agents/skills``. Keep the
compatibility symlink intact so all assistants use the same skills.

Repository-wide instructions live in ``AGENTS.md``, which every assistant and sub-agent loads at the start of
a session. Keep it to the engineering standards and the rules that apply to every change, plus a short index
of where task-specific guidance lives. Put procedures and domain detail in a skill or in these contributor
documents, where an assistant reads them when the task needs them. Coding-agent guidance is evaluated in CI;
see ``.llm-validation/README.md``.

.. _change_process:

Change Process
==============

The process of making a change to the library starts with a pull request. When you open one,
reviewers are automatically assigned based on the CODEOWNERS file. Many different continuous integration
jobs are also triggered, including unit tests, integration tests, benchmarks, and linters.

Marking your pull request as a draft using the "Convert to draft" link communicates to potential reviewers
that your pull request is not ready to be reviewed. Use the "ready for review" button when this changes.
It's often beneficial to open an in-progress pull request and mark it as a draft while you confirm that the test
suite passes.

Within a few business days, one of the maintainers will respond with a code review. The review will
primarily focus on idiomatic Python usage, efficiency, testing, and adherence to the versioning policy.
Correctness and code style are automatically checked in continuous integration, with style linting managed by
various tools including Flake8, Ruff, and MyPy. This means that code reviews don't need to worry about style
and can focus on substance.

Pull Request Requirements
~~~~~~~~~~~~~~~~~~~~~~~~~

When submitting a pull request, ensure the following requirements are met:

* **PR title follows conventional commit standard** - See the `Branches and Pull Requests`_ section for details.
* **All changes are related to the pull request's stated goal** - Keep changes focused and avoid scope creep.
* **The change includes tests OR the PR description describes a testing strategy** - All code changes should be tested appropriately.
* **The change includes or references documentation updates if necessary** - Update user-facing documentation when adding new features or changing behavior.
* **Backport labels are set if applicable** - Apply appropriate backport labels for critical fixes as described in the `Backporting`_ section.
* **Avoids breaking API changes** - Follow the :doc:`versioning policy <versioning>` to maintain backward compatibility.
* **PR text, commit messages and release notes describe the change itself** - This repository is public. Keep internal
  discussions, tickets of other teams, backend or data-pipeline names, internal URLs and open internal questions out of
  them. Linking the PR's own Jira ticket is fine.
* **The PR description includes an overview of the change** - Clearly describe what the change does and why it's needed.
* **The PR description articulates the motivation for the change** - Explain the problem being solved or the improvement being made.
* **The PR description notes risks associated with the change, if any** - Document any potential impacts or considerations.
* **Newly-added code is easy to change** - Write maintainable code that follows established patterns.
* **Testing strategy adequately addresses listed risks** - Ensure tests cover the scenarios and edge cases relevant to your change.

Branches and Pull Requests
--------------------------

This library follows the practice of `trunk-based development <https://trunkbaseddevelopment.com/>`_.

The "trunk" branch, which new pull requests should target, is ``1.x``.
Roughly every two weeks, we checkpoint the current state of this branch as a new
release branch, whose naming follows `semantic versioning <https://semver.org/>`_.
You can find the list of past released versions `on this GitHub page <https://github.com/DataDog/dd-trace-py/releases>`_.

Pull requests are named according to the `conventional commit <https://www.conventionalcommits.org/en/v1.0.0/>`_
standard, which is enforced by a continuous integration job. The standardized "scopes" we use
in pull request names are enumerated :ref:`in the release notes documentation<release_notes_scope>`.

Pull requests with customer-facing changes require a :ref:`release note<release_notes>`; see that page for which
changes qualify. If your pull request has no customer-facing impact, apply the ``changelog/no-changelog`` label
(not required for ``ci``, ``test`` and ``docs`` PRs).
Release notes should be written from the user's perspective and clearly explain the impact or benefit of the change.

Once approved, pull requests should be merged with the "Squash and Merge" option.
At this time, do not use the merge queue option.

Merging Pull Requests from Forks
---------------------------------

Strongly prefer branches in ``DataDog/dd-trace-py`` whenever you have push access. Open a fork PR
only when the contributor lacks permission to push a branch here; fork PRs require the extra CI
workflow below.

Pull requests opened from a fork (i.e. by an external contributor) cannot run all required CI
directly. GitLab does not mirror branches from external forks. Pushing the fork's commit to a
branch in this repository can start GitLab, but it does not trigger the required System Tests
workflow; that requires a pull request owned by this repository.

If you're a maintainer merging a fork PR, cloning moves its code into a trusted CI context with
access to credentials. The reviewer owns that trust decision. Follow this process:

#. Complete the normal code review on the original fork PR. Before cloning, you should be willing
   to merge its exact current head commit as long as the final CI checks pass.
#. Review everything the internal CI pipeline might execute with extra scrutiny. This includes
   workflow definitions, scripts, tests, build and install configuration, dependency changes,
   network calls, artifact uploads, and code that accesses credentials or changes permissions.
   Involve the relevant code owners or security reviewers when appropriate.
#. Clone the PR with the head SHA you reviewed, previewing first with ``--dry-run``::

       scripts/mirror-fork-pr <PR#> --sha <reviewed-head-sha> --dry-run
       scripts/mirror-fork-pr <PR#> --sha <reviewed-head-sha>

   The script stops if the PR's head is no longer the reviewed SHA. Otherwise it adds the fork as a
   remote, pushes that exact commit to ``<you>/mirror-<PR#>`` in this repository, opens a
   replacement PR with the original title, description, labels, and a link back to the original,
   then closes the original PR with a comment pointing the contributor to the replacement. Commit
   authorship is preserved, so the contributor keeps credit for their commits. Pass
   ``--keep-open`` to leave the original PR open.
#. Make sure the replacement PR's title follows `Conventional Commits
   <https://www.conventionalcommits.org/en/v1.0.0/>`_ and its description meets the requirements
   above; edit it if the original's did not.
#. Treat the replacement PR as the PR of record: wait for its test and build checks, including
   System Tests, to pass, and obtain the required approvals on it. Because you opened it, another
   maintainer must approve it.
#. Merge the replacement PR as usual, then delete its branch and the fork remote
   (``git remote remove fork-<owner>``).

If the contributor pushes more commits to their fork after the clone, review them the same way,
then push the reviewed commit to the replacement PR's branch yourself::

    git fetch fork-<owner> <contributor-branch>
    git push origin <reviewed-head-sha>:refs/heads/<you>/mirror-<PR#>

Never clone speculative or partially reviewed code merely to obtain CI results.

On the replacement PR, comment ``/code blockers`` to identify remaining blockers, and
``/mergegate trigger`` to refresh MergeGate without updating the branch.

Backporting
-----------

Each minor version has its own branch.

* **Fix PRs** are backported to the most recent release branch only when they are critically important.
* **New features** (``feat`` PRs) are not backported.
* **Chore, documentation, and other PRs** are not backported.

If your pull request is a critical ``fix`` change, apply the backport labels corresponding to the minor
versions that need the change.

Tests
-----

If your change touches Python code, it should probably include at least one test. See the
`testing guidelines <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-testing.rst>`_ for details.

Releases
--------

If you're managing a new release of the library, follow the instructions
`here <https://github.com/DataDog/dd-trace-py/tree/main/docs/contributing-release.rst>`_.

Regressions
-----------

If a major regression is detected, please add a warning note at the top of the release introducing this regression.
The following information should be included:

- A link to a description of the regression (which can be included in the fix)
- The impacted product
- The release including a fix if available

Example for release v4.1.0::

    ⚠️ [An issue](https://github.com/DataDog/dd-trace-py/pull/15818) was detected with memory profiling in this release. Please consider upgrading to [v4.1.3](https://github.com/DataDog/dd-trace-py/releases/tag/v4.1.3) or newer

Documentation
-------------

Pull requests implementing new features should include documentation for those features. The audience for this
documentation is the public population of library users. The Products and Core logic are documented alongside
this document, in the ``docs`` directory. The documentation for each Integration is contained in a docstring
in that integration's ``__init__.py`` file. See :ref:`this page<integration_guidelines>` for more information
on writing documentation for Integrations.

Documentation builds in CI and Read the Docs use ``scripts/docs/build.sh``. The script downloads
Python's documentation inventory to ``docs/_build/python3.inv`` before starting Sphinx, retrying up to
five times with a two-second delay. If all attempts fail, the build stops. Use the same script for
local builds to get this retry behavior.

Docstrings and Comments
-----------------------

Choose the docstring style by whether Sphinx renders the docstring, not by whether the symbol or module is
private. Check the directives and member options under ``docs/`` when unsure; a leading underscore alone does
not establish that a docstring is unrendered. Integration ``__init__.py`` docstrings under
``ddtrace/contrib/internal/`` are rendered through ``docs/integrations.rst`` despite their private path.

Rendered docstrings use reStructuredText, including parameter and exception fields when useful::

    def enable(self, flush_interval: float = 1.0) -> None:
        """Start the writer, flushing every ``flush_interval`` seconds.

        :param flush_interval: Seconds between flushes.
        :raises RuntimeError: If the writer is already running.
        """

Unrendered docstrings (for example a ``_flush()`` helper that the docs do not include) and inline comments
use plain prose: write parameter names as they are, without emphasis or double backticks. A short summary is
usually enough, and field lists are optional. Explain non-obvious invariants rather than restating the next
line of code. Do not add ``AIDEV-*`` anchors; ``scripts/check_no_new_aidev_anchors.py`` enforces this.

Logging
-------

Use ``ddtrace.internal.logger.get_logger(__name__)`` to initialize/retrieve a ``DDLogger`` object you can use
to emit well-formatted log messages from your code.

Keep the following in mind when writing logging code:

* Logs should be generated with the level ``DEBUG``, ``INFO``, ``WARNING``, or ``ERROR`` according to conventions
  `like these <https://stackoverflow.com/a/2031209/735204>`_.
* Log messages should be grammatically correct and should not contain spelling errors.
* Log messages should be standalone and actionable. They should not require context from other logs, metrics or trace data.
* Log data is sensitive and should not contain application secrets or other sensitive data.

Instrumentation Telemetry
-------------------------

When you implement a new feature in ddtrace, you should usually have the library emit some Instrumentation
Telemetry about the feature. Instrumentation Telemetry provides data about the operation of the library in
real production environments and is often used to understand rates of product adoption.

Instrumentation Telemetry conforms to an internal Datadog API. You can find the API specification in the
private Confluence space. To send Instrumentation Telemetry data to this API from ddtrace, you can use
the ``ddtrace.internal.telemetry.telemetry_writer`` object that provides a Python interface to the API.

The most common ``telemetry_writer`` call you may use is ``add_count_metric``. This call generates timeseries
metrics that you can use to, for example, count the number of times a given feature is used. Another useful
call is ``add_integration``, which generates telemetry data about the integration with a particular module.

Read the docstrings in ``ddtrace/internal/telemetry/writer.py`` for more comprehensive usage information
about Instrumentation Telemetry.

CI Scripts
----------

Automatic retries on ``main`` are for infrastructure failures only. Jobs that need retries on other branches
extend ``.gitlab/retry-policies.yml``; do not add a job-level ``retry:`` or duplicate jobs per branch. Manual
retries are unaffected.

``curl`` calls in CI use ``--fail`` and retry transient errors (``--retry 5 --retry-delay 2
--retry-connrefused``, or an explicit loop). Download to a file before extracting or executing it; never pipe
a retried download into ``tar`` or ``sh``, and never merge stderr into a captured response. Status-aware
polling and best-effort lookups may use other approaches, as long as failures stay visible and the choice is
justified.

``gh`` calls in GitLab CI go through ``gh_retry`` from ``.gitlab/scripts/gh-retry.sh``, unless a polling loop
already retries the call. When the caller reads the output of ``gh api``, use ``gh_retry_capture`` instead: a
failed ``gh api`` attempt prints the error response body to stdout. Export ``GH_TOKEN`` rather than running
``gh auth login``, which calls the API.

Configuration Registry
----------------------

When you add a new ``DD_*`` or ``OTEL_*`` environment variable to ddtrace, you must also register it in
two places.

**1. Local registry** (``supported-configurations.json``)

Add an entry for the new variable following the existing schema, then regenerate the generated module::

    python scripts/supported_configurations.py

Stage and commit both ``supported-configurations.json`` and
``ddtrace/internal/settings/_supported_configurations.py``. The pre-commit hook will catch any mismatch
before commit, and the CI ``check`` job will enforce it on every PR.

**2. Central Configuration Registry** (FPD)

The key must also be added to the `Datadog Configuration Registry <https://feature-parity.us1.prod.dog/#/configurations?viewType=configurations>`_
by an **internal contributor**. If the key already exists with the same settings (default value, type)
because another tracer language already registered it, this step can be skipped. If the existing entry's
data doesn't match (e.g. different type or default), create a new implementation version in the registry
and reference that version's letter in ``supported-configurations.json``.

Not adding the config and implementation details to the central registry will cause the
``validate_supported_configurations_v2_local_file`` GitLab CI job to fail, displaying the missing keys
in its output. A Datadog maintainer must add the key to the registry before the PR can merge.

.. toctree::
    :hidden:

    contributing-design
    contributing-architecture
    contributing-integrations
    contributing-testing
    contributing-fuzzing
    contributing-tracing
    contributing-release
    releasenotes

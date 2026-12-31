# Contributing to Luma

Start with a single reproducible behavior. Include the revision, host distribution,
display mode, renderer, scale, input method and steps. For remote issues, add
the browser version and whether HD was enabled. Describe what happened and
what you expected. Write the report body in Chinese or English.

Use a fresh test session with synthetic data. Never attach a session directory,
`remote-url`, browser profile, clipboard contents, private files or an unedited
log. Omit credentials even for expired sessions. Keep security-sensitive
reports out of public issues and pull requests. See [SECURITY.md](SECURITY.md) for the private reporting
process.

## Issue titles and labels

Use `[Component] Short description` in English sentence case. Pick the
affected component for the prefix. Describe the symptom and trigger for a
bug, or start with an action verb for a proposed change. Use labels for the
type of work. If you cannot set labels, a maintainer can add them during triage.

| Issue title | Label |
| --- | --- |
| `[Terminal] Window closes on startup` | `bug` |
| `[Desktop] Add multi-monitor support` | `enhancement` |
| `[Remote] Reduce input latency` | `performance` |
| `[Docs] Update installation guide` | `documentation` |
| `[CI] Desktop test failures` | `ci` |
| `[CI] Linux app compatibility failures` | `ci` |

CI maintains one issue per workflow and applies the `ci` label automatically.
Keep run numbers, dates and failing cases in the body. Record investigation
notes in comments because the bot updates the body on subsequent runs.

## Pull requests

Use English Conventional Commits for PR titles and commit subjects. For
example, a fix for the Terminal issue above could be titled
`fix(terminal): prevent the window from closing on startup`.

Everyone, including the owner, changes `main` through a pull request. Use one
branch per change. If you cannot push to this repository, fork it and clone
your fork. In the example, `origin` is the repository you can push to.

1. **Start from upstream `main`.** In a clean checkout of this repository,
   run `git fetch origin main`. If you cloned a fork, use
   `git fetch upstream main` instead. If `upstream` is missing, copy the
   HTTPS or SSH clone URL from [Luma](https://github.com/tracyxiong1/luma-desktop)
   and run `git remote add upstream <clone-url>` once.

   Create a topic branch from the commit you just fetched. For example,
   run `git switch -c fix/restore-viewer-focus FETCH_HEAD`. To work in
   parallel, use `git worktree add --no-track -b fix/restore-viewer-focus ../luma-focus FETCH_HEAD`
   instead. Run subsequent commands from the new checkout.

2. **Reproduce and test.** Make the smallest change that addresses the issue.
   Add a regression test for a behavior change. Run the relevant
   [local checks](#local-checks) and inspect the staged diff. For a guide,
   check links and try the affected instructions. A docs-only contribution
   does not require a desktop setup.

   For user-facing changes, add a bullet under **Unreleased** in the
   [changelog](CHANGELOG.md). Describe the behavior or upgrade step. Use
   absolute GitHub links so they also work in release notes.

3. **Submit the branch.** After staging the intended files, use a focused
   commit message and push to your own branch.

   ```sh
   git diff --cached --check
   git commit -m "fix(viewer): restore keyboard focus after closing the toolbar"
   git push --set-upstream origin HEAD
   ```

   Open a PR against `tracyxiong1/luma-desktop:main`. Use the
   [PR template](.github/pull_request_template.md) to describe the original
   behavior, expected outcome, checks and any gaps. Mark a draft ready for
   review when the change is testable.

4. **Address review.** Push follow-up commits to the same branch. Reply to
   each blocking comment with the fix and a test result, or explain why it
   does not apply. Ask for another review. If `main` advances, use GitHub's
   **Update branch** when available or merge the latest upstream `main` into
   your branch. Check the new results.

For a fork, a maintainer may need to select **Approve and run** before GitHub
Actions starts. This only allows CI to run. Contributors do not need a private
runner, a Codex account, local desktop credentials or repository secrets.

## Review and merge

- **Request changes** for a reproducible regression, a concrete risk to data
  or session control, or missing evidence needed to assess the change. Give
  the location, trigger, impact and a way to verify the fix. Use **Comment**
  for questions and optional suggestions. **Approve** the latest revision
  once blocking findings are addressed.
- A maintainer with write access reviews another contributor's PR and handles
  the merge. Changes covered by [CODEOWNERS](.github/CODEOWNERS) need the
  named owner's review. When maintaining the project alone, the owner can
  self-check their own PR and use the exception for independent approval.
  Codex feedback and workflow approval never count as human code approval.
- Before merging, confirm the branch is current, the latest **baseline** passed
  and all review conversations are resolved. Check the run on `main` after
  merging. Follow the [review guide](docs/review.md) for examples and
  [delivery guide](docs/delivery.md) for repository settings.

## Licensing

Luma's own code uses [Apache-2.0](LICENSE) unless a file specifies another
license. Preserve existing copyright and license notices. Identify the source
and license of any third-party material you add.

For artwork, fonts, protocol files and license texts, record provenance in the
[asset inventory](docs/assets.md) or [third-party notices](THIRD_PARTY.md).
After reviewing the files and staging any new paths, regenerate the checksums
and inspect the diff before committing.

```sh
python3 -B scripts/check_source.py --list-materials > dependencies/source-materials.sha256
git diff -- dependencies/source-materials.sha256
```

## Making changes

- Keep window policy in the compositor, UI in the shell or app, and browser
  integration in the viewer and gateway. Test changes at the affected boundary.
- Use upstream releases and distribution packages for new integrations.
  Preserve existing dependency locks. For a patch retirement, show the
  same behavior before and after the change.
- Include a focused regression test. Record the command, result and anything
  you could not validate. Software rendering cannot establish GPU performance.
- Keep each commit focused on one change.

## Workspace files

For a trusted local branch, [worktree previews](docs/development.md) keep a
separate profile and session per checkout. Use `./luma dev setup --bootstrap`
once on a new machine, or `./luma dev setup` with a prepared main checkout.
Run `./luma dev start`, `./luma dev test`, then `./luma dev stop` and
`./luma dev clean` before removing the worktree. Restart the preview to pick
up edits. Local previews reuse a writable build cache within a clone. Keep
untrusted PRs in the isolated hosted workflow.

The full build scripts use the checkout's ignored `.local/` and `target/`
directories. Use `git archive HEAD` to
export source without local state. Keep personal profiles, debug captures,
credentials and raw test logs out of commits. Include a short reproduction
and the observed result in the change description.

Run `python3 -B scripts/check_source.py` in a complete clone to verify the
inventory and check for local paths in the index and commit history. Deleting
a file from the latest revision leaves earlier copies in the history. If you
find private data, stop before pushing and follow [SECURITY.md](SECURITY.md).

## Local checks

After [setup](README.md), run the tests that cover your change. For example,
the archive tests use only Python and local system tools.

```sh
python3 -B -m unittest discover -s tests -p 'test_release_source_archive.py'
git diff --check
```

For the portable suite, use a Git checkout with the pinned Rust toolchain,
the prepared Smithay and portal sources, Python test requirements, Node.js,
Wayland scanner and the native development libraries. See
[the CI workflow](.github/workflows/ci.yml) for the hosted setup.

```sh
scripts/check-ci.sh --portable
```

The additional desktop checks in `scripts/check-ci.sh --devbox` require a
trusted checkout with the full local runtime. Run interactive checks in a
separate session and keep the host desktop running.

See [the Devbox CI plan and reproduction guide](docs/ci.md) for the
headless test suites, browser prerequisites and failure reports.

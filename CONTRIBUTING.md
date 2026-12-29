# Contributing to Luma

Start with a single reproducible behavior. Include the revision, host distribution,
display mode, renderer, scale, input method and steps. For remote issues, add
the browser version and whether HD was enabled. Describe what happened and
what you expected. Chinese and English reports are welcome.

Use a fresh test session with synthetic data. Never attach a session directory,
`remote-url`, browser profile, clipboard contents, private files or an unedited
log. Omit credentials even for expired sessions. Keep security-sensitive
reports out of public issues and pull requests. See [SECURITY.md](SECURITY.md) for the private reporting
process.

## Pull requests

Everyone, including the repository owner, uses a pull request to change `main`.
Push one change to a topic branch in the repository or your fork and open a PR
against `main`. Push follow-up commits to the same branch. Wait for the latest
**baseline** check and resolve review conversations before merging. The owner's
exception for solo maintenance covers only the second person's approval.

Use the [PR template](.github/pull_request_template.md) to describe what you
verified and what still needs a maintainer's environment. A small documentation
change does not need a desktop setup.

For a fork, a maintainer may need to approve the workflow run before checks
start. That approval only allows CI to run. A maintainer reviews the code
separately. New changes can require another approval. Keep the branch current
with `main`.

The hosted jobs run on GitHub infrastructure. You do not need a private
runner, a Codex account or repository secrets. Do not send credentials or
run repository setup commands to unblock a check. See the
[delivery and review guide](docs/delivery.md) for the maintainer procedure.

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
- Keep commits focused. Use English Conventional Commits such as
  `fix(shell): preserve focus when closing the launcher`.

## Workspace files

Build tools, downloads and session data stay in the checkout's ignored
`.local/` directory. Cargo writes to `target/`. Use `git archive HEAD` to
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

# Repository Guidelines

## Project Structure & Ownership

- s3mirror is one script, `s3mirror.py`, at the repository root, and its tests
  are in `tests/`. The `S3Mirror` class does the mirroring; `build_parser()`,
  `load_config()` and `setup_logging()` handle the flags, the config file and
  output, and `main()` ties them together.
- Its runtime dependencies are `boto3`, `urllib3` and `PyYAML`, listed unpinned
  in `requirements.txt`. Don't add another lightly: the Dockerfile installs
  `requirements.txt`, but the Homebrew formula, `Formula/s3mirror.rb` in
  `netspeedy/homebrew-tap`, installs a fixed list of packages by name, so a new
  dependency has to be added there too or the Homebrew install breaks.
- Keep first-party automation, packaging and release assets at the root, under
  `.github/`, `scripts/` and `website/`. The Dockerfile copies only
  `requirements.txt` and `s3mirror.py` into the image.
- Treat `website/` as a first-party release surface, not a throwaway demo. It
  is the s3mirror documentation, built with Astro and Starlight; the pages are
  Markdown and MDX in `website/src/content/docs`. User-facing documentation
  lives there, with the README as the short version.
- When CLI behaviour, flags, defaults, config keys, log lines, deletion rules or
  exit codes change, update the matching site pages in the same change, and the
  README where it covers the same thing. The pages describe what the code does,
  including its rough edges, so a fix that changes behaviour changes the pages
  too. `test_cli_reference_covers_every_flag` in `tests/test_docs.py` fails when
  a flag is added or removed without updating
  `website/src/content/docs/reference/cli.mdx`; it reads the parser from
  `build_parser()`, so keep every flag registered there.
- The mark, the README banner, the social cards and the site's icons all come
  from `scripts/readme/build_readme_hero.py` via `make readme-hero`. Change the
  generator, not the generated files.
- Each sidebar group has its own colour and icon, and each header tab owns
  some of the groups and shows only those in its sidebar. Both are in
  `website/src/lib/sections.ts`, matched to the sidebar in
  `website/astro.config.mjs` by label, so adding or renaming a group means
  updating `sections` and `tabs` there.
- The site's components and styles are shared with the other netspeedy docs
  sites, so their classes, custom properties and elements use the neutral
  `ns-` prefix and they don't name s3mirror. s3ctl's site is the standard, so
  carry design changes over from there rather than diverging. What's
  particular to s3mirror (its name, description, links and footer columns, and
  the home page's directory line) lives in `website/src/lib/site.ts`, and the
  pages written for s3mirror are `HomeTop.astro`, `InstallTabs.astro` and
  `src/pages/404.astro`, alongside the content, `astro.config.mjs`,
  `src/lib/sections.ts` and the palette and mark colours at the top of
  `theme.css`. Keep it that way, so a change to a shared file can be copied
  between the sites as it is.
- The docs are versioned by release line, and `website/src/content/docs`
  always describes the latest one. Never copy pages into per-version folders.
  When the first release of a new line (`vX.Y.0`) is published, GitHub Release
  rebuilds the outgoing line from git with `SITE_ARCHIVE=vX.Y`, from the commit
  `scripts/release/docs-archive-commit.sh` picks, and attaches it to that
  line's last release as `s3mirror-docs-vX.Y.tar.gz`; Deploy Pages Site
  publishes it under `/s3mirror/vX.Y/`. Keep page links root-relative
  (`/s3mirror/...`): archived builds rewrite them into their own line. v1.0 is
  the first line with an archive. A line whose commit predates versioned docs,
  or whose last release has no GitHub release, is skipped.
- Keep the website out of `.github/`. Dependabot stopped being able to open npm
  pull requests for manifests under `.github/` in June 2026 (its create-PR call
  is rejected as "invalid or unauthorized changes"), which is why it lives at
  the root.

## Build, Lint, and Test Commands

- Install the runtime dependencies and the development tools:
  ```bash
  python3 -m pip install -r requirements.txt
  python3 -m pip install black isort pylint pytest "moto[s3,server]"
  ```
- Check formatting and imports, and run pylint and the tests, as the Lint
  workflow does:
  ```bash
  black --check s3mirror.py tests
  isort --check-only s3mirror.py tests
  pylint s3mirror.py tests
  make test
  ```
- Build the container image and check it starts. It needs Docker and network
  access to pull the base image:
  ```bash
  make container-smoke
  ```
- Lint workflow changes:
  ```bash
  actionlint .github/workflows/*.yml
  ```
- Build the docs site, then validate the built output (pages, search index,
  icons, share card, every internal link and whether the svgo override in
  `website/package.json` is still needed). The check reads `website/dist`, so
  it always runs after the build:
  ```bash
  make website-install
  make website-build
  make website-check
  ```
- When `make website-check` says the svgo override can go or holds svgo back,
  remove or update it in the same pull request as the svgo bump, usually
  Dependabot's, with a freshly written `website/package-lock.json`. Never
  remove it on its own while svgo still wants the old css-what major, which
  would bring the unpatched css-what back.
- Drive the site in headless Chrome: the theme controls, the header and its
  tabs, and the version menu. It builds its own copies under `website/.test/`,
  so it needs no release metadata:
  ```bash
  make website-test
  ```
- Screenshot the built site in both themes at desktop and phone widths:
  ```bash
  make website-capture
  ```
- Serve the site with live reload while editing pages with `make website-dev`.
  When Astro detects an agent it starts the server in the background and returns,
  so stop it afterwards with `cd website && npx astro dev stop`.
  `website/README.md` summarises the folder and its targets; keep it in step
  when either changes.
- Rebuild the banner, social cards and site icons with `make readme-hero`. It
  runs the generator with `uv`, renders with headless Chrome or Chromium (set
  `CHROME` if it isn't found), and needs network access the first time to fetch
  the pinned fonts. With unchanged copy every output should come out
  byte-identical. If you change the headline's words, measure them again with
  `uv run scripts/readme/measure_headline.py` and update `ADVANCE` to match.
  GitHub has no API for social previews, so when
  `assets/s3mirror-social-card.png` changes, the owner uploads it by hand in the
  repository settings.

## Python Style & Quality Rules

- black and isort at their defaults (88 columns; there's no `pyproject.toml`),
  and pylint clean with `.pylintrc`. Pushes to `main` are formatted with black
  and isort automatically, but pull requests have to pass the checks first.
- Keep s3mirror a single script that runs on Python 3.11 and newer. The Lint
  workflow checks 3.11 to 3.14; the image is built on `python:3.15-slim`.
- Keep exit codes stable: 0 for a run with no counted errors, 1 for counted
  errors, a failed connection check, a config problem or a fatal error, 2 for a
  usage error, 130 for Ctrl+C and 143 for SIGTERM. Schedulers alert on them.
- Log through the events near the top of `s3mirror.py`: a fixed phrase and its fields,
  `event("Copy retry", bucket=..., key=...)`, on the logger for its component. The
  formatter, field rendering and `event()`/`startup()` helpers there are a copy of
  infra-backup's (`backup/infra_backup.py` in netspeedy/containers), reflowed for black and
  Python 3.11; change both copies together. Helpers s3mirror doesn't call, such as
  `startup()`, `log_time()` and `log_until()`, stay so the copy is whole. Console and
  JSON are the only formats. `--log-format classic`, the banner-style output from before
  1.4.0, went in 1.4.3; naming it, with the flag or `S3MIRROR_LOG_FORMAT`, logs one
  `Log format retired` warning and runs as console, so a cron line that still has it
  keeps working.
- Never log or print secret keys, or access key IDs in full. Debug output and
  `--show-config` shorten access key IDs with `redact_key_id()`, and
  `--show-config` redacts both secret keys.
- Deletion is the dangerous part. A change that affects what gets deleted, or
  when, needs saying plainly in the pull request and a matching update to the
  Deletion page. `--no-delete` must keep winning over the config.

## Workflow & Security Rules

- Workflows that commit or tag do so as `netspeedy[bot]`
  (`372500979+netspeedy[bot]@users.noreply.github.com`), the netspeedy GitHub
  App, with a token each job mints from the App's key in the step before it's
  used; never as `github-actions[bot]`. `automated-only.sh` trusts that email,
  and netspeedybot's, which older commits carry, so nobody uses the App's key
  by hand. The one exception is
  the format commit on `main`, which Auto-format makes through GitHub's API
  with `GITHUB_TOKEN`, so it's `github-actions[bot]`'s. Workflows never
  `git push` a commit to `main` or to the tap; they go through
  `github-commit.sh`. Publish Homebrew Formula takes it from the workflow's own
  commit and runs it in its clone of `netspeedy/homebrew-tap` with `GH_REPO`
  set to the tap.
- Pull requests are squash-merged only. Merge commits and rebase merges are
  off in the repository settings, because both keep each commit's own author,
  which would let a commit naming Dependabot reach `main`.
- Treat workflow changes as security-sensitive. Keep GitHub Actions permissions
  least-privilege and scoped to the jobs that need them.
- Pull requests should validate code, the image build and the site without
  gaining access to release or publish credentials.
- Docker Hub refuses GitHub's runners often enough to break CI, so every job
  that pulls from it starts with the "Use the Docker Hub mirror" step, before
  QEMU and Buildx. It points dockerd at `DOCKER_HUB_MIRROR` (mirror.gcr.io, set
  in the workflow's `env`) and logs out of Docker Hub, and its
  `buildkitd-config` output goes to setup-buildx so BuildKit uses the mirror
  too. Pulls fall back to Docker Hub when the mirror can't serve an image, and
  an empty `DOCKER_HUB_MIRROR` turns the step off. A new job that pulls from
  Docker Hub needs the same step, copied as it is.
- The image carries the full OCI label set. The Dockerfile sets title,
  description, vendor, licences, source and url (the Pages site), and Container
  Image passes only version (the release tag), revision and created, as build
  arguments, which the Dockerfile reads last so they don't invalidate the cached
  layers. Don't hand `docker/metadata-action`'s labels to the build again: they
  override the Dockerfile's with the GitHub repository's description and URL.
  Before pushing, Container Image builds the image once for the runner and
  copies its `org.opencontainers.image.*` labels into `index:` and `manifest:`
  annotations, so the index and each platform's manifest carry the same set.
  After the push, `scripts/release/check-image.sh` inspects the image by digest
  and fails the run unless it lists `linux/amd64` and `linux/arm64`, every label
  is present and non-empty on both, version and revision are the release tag and
  its commit, and the index and manifest annotations match the labels. Automated
  Release Candidate waits on that run, and Promote Release Candidate runs the
  same check on the candidate's image, against the candidate's tag and commit,
  before it tags stable. When the candidate's image isn't published yet, it first waits for the
  candidate's Container Image run, so a promotion started as the candidate is
  tagged waits rather than fails. Both take the script from the workflow's own commit.
  Don't replay a tag older than v1.3.1: the check runs only after the push, so
  the replay rebuilds that release from its own Dockerfile, which has no vendor
  label, and retags it (`latest` too, for a stable tag) with fewer labels than
  its image has now before the run fails. The script is byte-identical to the
  copies in the other netspeedy image repositories; change them together.
- Releases are tagged `vX.Y.Z`, and each one is a release candidate,
  `vX.Y.Z-rc.N`, first. `scripts/release/next-release.sh` picks the version
  from the commit subjects since the last stable tag, and the release
  automation sets `__version__` in `s3mirror.py` to match, so don't bump it by
  hand: a bump in a pull request is set back to the computed version.
  - Lint runs on pull requests and on pushes to `main`. Automated Release
    Candidate runs after Lint succeeds for a push to `main`, and acts on the
    commit Lint checked, so a failed or cancelled Lint releases nothing. A
    newer push cancels the older push's Lint, and the newer commit's run covers
    both. A run does nothing once `main` has moved past its commit.
  - When something release-bearing has landed since the last stable tag and
    `__version__` doesn't match the next version, it commits the change as
    netspeedy[bot] (`scripts/release/update-release-metadata.sh`, subject
    `chore(release): update release metadata for vX.Y.Z`) through GitHub's
    `createCommitOnBranch` (`scripts/release/github-commit.sh`), so GitHub
    signs it, and stops. Lint runs
    on that commit, and the run after it tags `vX.Y.Z-rc.N` and waits for
    GitHub Release and Container Image to publish the candidate.
  - If every release-bearing commit since the last stable tag came from
    Dependabot, Renovate or this repository's workflows
    (`scripts/release/automated-only.sh`), the same run then tags that commit
    `vX.Y.Z` and waits for the stable publish workflows. A commit counts only
    when GitHub signed it as well as named it: the author email is one the
    script lists, GitHub's commits API reports the commit verified, and
    GitHub's `web-flow` committed it, as on a squash merge. The script asks
    GitHub through `gh`, so its step needs `GH_TOKEN`, and a commit it gets no
    answer about counts as a person's.
  - Otherwise the candidate waits for you to run Promote Release Candidate with
    its tag, which tags the same commit `vX.Y.Z` and waits for GitHub Release,
    Container Image and Publish Homebrew Formula. It's also how to finish a
    bot-only run that failed after its candidate was published. While a
    candidate waits, every validated push to `main` tags the next one,
    docs-only pushes included. That's expected.
  - Running Automated Release Candidate by hand acts on the tip of the branch
    it's run from, and refuses unless Lint has passed for a push of that
    commit.
  - Automated Release Candidate and Dependabot Merge trigger on Lint by its
    name, `Lint (Pull Requests)`, so renaming it means updating both.
  - The App's token pushes the metadata commits and the tags, because a push
    made with `GITHUB_TOKEN` starts no workflows. The `release` Environment
    holds its key, `NETSPEEDY_APP_PRIVATE_KEY`, and only `main` and `v*` tags
    can use it. Without it,
    Automated Release Candidate skips tagging and Promote Release Candidate
    fails.
  - Every tag gets its GitHub release (`github-release.yml`), with notes
    generated from the pull requests since the release before it. Candidates
    are prereleases, and only stable releases are marked latest. Container
    Image publishes a candidate as `vX.Y.Z-rc.N` and `rc`, and a stable release
    as `vX.Y.Z`, `X.Y.Z`, `X.Y` and `latest`. Publish Homebrew Formula only
    publishes stable releases.
- `feat:`, `fix:`, `perf:`, `revert:`, `build:`, `deps:`, `packaging:` and
  `release:` commits, and breaking changes, are release-bearing
  (`scripts/release/next-release.sh` decides); `docs:`, `ci:`, `chore:` and
  `test:` aren't. `feat:` is a minor release, `!` or `BREAKING CHANGE:` a
  major, and the rest a patch. `automated-only.sh` recognises automated
  commits by their author's noreply email, not by name, and only when GitHub
  made and signed them; anyone who can push can type a bot's email into a
  commit. It's byte-identical to the copies in the other netspeedy release
  repositories; change them together. Dependabot titles
  Python and base-image updates `deps:`, so they release themselves, while
  Actions updates are `ci:` and website updates `chore:`.
- Dependabot checks the Python packages, the base image, the Actions and the
  website every week, and Dependabot Merge merges its pull requests once
  they're green. Before it merges one, it runs `automated-only.sh --commit` on
  every commit the branch adds over `main` (`scripts/release/automated-pr.sh`),
  because a squash makes a person's commit on that branch Dependabot's; if any
  fails, the pull request is left for a person and the run's summary names the
  commit and why.
  Anything else that needs a person (a pull request whose newest validation
  run for its head failed, timed out or was cancelled, with none passing or
  still going; a check that can't run because GitHub doesn't list or serve
  the commits or gives no verdict on one; a merge or approval GitHub refuses;
  or a run that fails) goes in the issue "The merge
  sweep needs attention", which the run's last step opens or adds to
  (`scripts/release/automated-pr-issue.sh`) and which closes itself once every
  pull request it names has merged, been closed or gone through a run cleanly.
- Dependabot Merge also runs every day at 06:20 UTC, for its refresh job alone,
  which merges `main` into any Dependabot pull request that has fallen behind
  it; a dispatch runs the refresh too, after the merges. Dependabot rebases
  only when its update conflicts, so a pull request whose Lint failed against
  an older `main` would never run it again. `scripts/release/refresh-stale.sh`
  and `refresh-from-main.sh` (byte-identical to cctx's and access's copies)
  make the merge through GitHub's merge API with the App's token, marked
  `[dependabot skip]` so Dependabot keeps managing the branch. GitHub signs it
  as netspeedy[bot]'s, so the per-commit check accepts it, and the Lint run its
  push starts is netspeedy[bot]'s too, which is why the merge job's
  `workflow_run` condition admits that actor as well as Dependabot; the
  candidate step still only takes Dependabot's pull requests.
- Container Image and Publish Homebrew Formula only publish tags that are on
  `main` and match `s3mirror.py --version`; a candidate matches the version
  it's a candidate for.
- Deploy Pages Site runs on pushes to `main`, published releases, completed
  GitHub Release runs and by hand. GitHub Release creates releases with
  `GITHUB_TOKEN`, which doesn't start release-event workflows, so the
  `workflow_run` trigger is what puts a new version on the site. The docs
  archive jobs are in GitHub Release for the same reason: the archive is
  attached before the run completes. A candidate's run redeploys the site
  too, but the pages still name the latest stable release, because
  `releases/latest` skips prereleases.
- Deploy Pages Site passes the latest release and the archived lines to the
  build in `SITE_METADATA_FILE` (the lines as `docs_versions`, which the build
  writes to the root's `versions.json`), unpacks the archives into
  `website/dist` and runs `make website-check` over the result before
  deploying.
- A failed archive build is reported in GitHub Release's summary, leaves the
  line unpublished and doesn't fail the release. To build one by hand, check
  out the commit `docs-archive-commit.sh` picks and build it with the line set.
  The docs-archive job in `github-release.yml` shows how it writes the
  `SITE_METADATA_FILE` the pages read their release from:
  ```bash
  git checkout "$(bash scripts/release/docs-archive-commit.sh v1.0.4 v1.1.0)"
  SITE_ARCHIVE=v1.0 make website-build
  SITE_ARCHIVE=v1.0 make website-check
  tar -C website/dist -czf s3mirror-docs-v1.0.tar.gz .
  gh release upload v1.0.4 s3mirror-docs-v1.0.tar.gz --clobber
  ```
- Workflows that build the site set up Node 22 with `check-latest`, because the
  Node 22 a runner has cached can be older than Astro's minimum (`engines` in
  `website/package.json`).

## Testing Expectations

- Minimum validation for changes to `s3mirror.py`:
  ```bash
  black --check s3mirror.py tests
  isort --check-only s3mirror.py tests
  pylint s3mirror.py tests
  make test
  python3 s3mirror.py --help
  ```
- `tests/test_mirror.py` runs `main()` against two moto S3 servers that
  `tests/conftest.py` starts on localhost, one per side, so the source and the
  destination keep separate state, and `tls_source` is a third that serves HTTPS
  with a self-signed certificate. The `faults` fixture makes chosen calls from
  s3mirror's own clients fail, with an S3 error or a raised exception, and can
  shrink listing pages to test pagination. A change to mirroring behaviour gets a
  test there. Never point a test at a real endpoint.
- If you change shell scripts, also run:
  ```bash
  bash -n scripts/release/*.sh
  shellcheck scripts/release/*.sh
  ```
- If you change the website, run `make website-build`, `make website-check` and
  `make website-test`, and look at `make website-capture` output for layout
  changes.
- If you change release tagging, also run:
  ```bash
  bash scripts/release/next-release.sh
  bash scripts/release/automated-only.sh "$(git describe --tags --abbrev=0 --exclude '*-rc.*')" HEAD
  bash scripts/release/check-version-consistency.sh
  ```
- If you change the docs archive, rehearse it in a disposable clone. Tag `HEAD`
  there with the next line's first version (`git tag v1.1.0`) and run by hand
  what the docs-archive job and Deploy Pages Site do: the archive build and its
  check, then the latest build with `docs_versions` in its metadata, the
  archive unpacked into `website/dist/v1.0/`, and `make website-check` over the
  result. Never push a rehearsal tag.

## Commit & PR Rules

- Do not create commits unless the user explicitly asks for a commit in the
  current turn.
- Use conventional commit subjects such as `feat:`, `fix:`, `docs:`, `ci:`,
  `deps:`, `chore:` or `test:`, and pick the type for its release effect: site
  changes are `docs:` and workflow changes are `ci:`.
- Keep changes focused by concern: runtime logic, automation, docs, packaging
  and website work shouldn't be bundled casually. A bug found while working on
  something else gets its own pull request.
- PR descriptions should explain the operational reason for the change, the
  validation performed, and any release, deletion or upgrade impact.

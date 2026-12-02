# s3mirror website

This folder is the source of the s3mirror documentation site,
<https://netspeedy.github.io/s3mirror/>, built with Astro and Starlight. The pages are
Markdown and MDX in `src/content/docs`, and some of them use components that only
render on the site, so read the docs there rather than here.

The components and styles are the same in every netspeedy docs site and use the
`ns-` prefix; s3ctl's site is the standard they follow, so copy changes to them
from there rather than editing them here. What's particular to s3mirror, such as
its name, description, links and footer columns, is in `src/lib/site.ts`. The
sidebar groups, their colours and icons, and which header tab shows which group
are defined in `src/lib/sections.ts` and matched to the sidebar in
`astro.config.mjs` by label. The other files written for s3mirror are the pages,
`src/components/HomeTop.astro`, `src/components/InstallTabs.astro`,
`src/pages/404.astro` and the palette at the top of `src/styles/theme.css`.

## Working on it

You need Node.js at or above the version in `engines` in `package.json`, which is
Astro's minimum. Run these from the repository root:

```bash
make website-install   # npm ci, from package-lock.json
make website-dev       # local server with live reload
make website-build     # production build into website/dist/
make website-check     # every page, the search index, icons, share card and internal links
make website-test      # theme, header, tabs, version menu and an archived line in headless Chrome
make website-capture   # desktop and phone screenshots in both themes into website/.captures/
```

`make website-check` reads `website/dist`, so it always runs after the build. `make
website-test` builds its own copies into `website/.test/`. The first test or capture
run downloads the Chrome build Puppeteer pins.

`public/og-image.png`, `public/og-image.svg`, the favicons, the Apple touch icon and
`src/assets/mark.svg` are generated along with the README banner, so don't edit them
by hand.

`tests/test_docs.py` fails when an option is added to or removed from s3mirror's
parser without updating `src/content/docs/reference/cli.mdx`.

## Versions

The docs are versioned by release line. The latest line is built at the site
root, and each older line is served under its own path, such as
`https://netspeedy.github.io/s3mirror/v1.0/`. The version menu in the header lists
them, and an older line's pages open with a notice that links to the same page in
the latest docs.

Only the latest line's pages live here; never copy pages into per-version folders,
and keep page links root-relative (`/s3mirror/...`) so archived builds can rewrite
them.

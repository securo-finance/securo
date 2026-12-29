# 0074. Plugin README images load only from the plugin's repository at the pinned commit

- Status: Accepted
- Date: 2026-12-05
- Origin: #2190 (render images in plugin READMEs)
- Extends: [0016](0016-outbound-calls-and-no-telemetry.md), [0021](0021-plugin-icons.md)
- Extended by [0105](0105-release-notes-show-the-plugin-repositorys-images.md): a plugin's release notes show images by the same rules.

## Context

A plugin's page showed each README image as a link with its alt text, because loading it would tell whoever hosts it the visitor's address and which plugin they opened. A plugin author could point an image at their own server and read its logs, the same reason icons are served by Securo (ADR 0021). Screenshots are often the clearest part of a README, though, so the page lost them.

The catalog pins every plugin to a release commit, and its README links already resolve into the repository at that commit.

## Decision

- `PluginReadme` (`frontend/src/components/plugin-readme.tsx`) loads an image only when `readmeImageSrc` (`frontend/src/lib/plugin-readme-images.ts`) gives it an address, and that address is always `https://raw.githubusercontent.com/<owner>/<repo>/<commit>/<path>`: the plugin's own repository, at the commit its catalog entry pins.
- What qualifies: a relative path in the README (`<path>` or `/<path>`, both read from the repository root), or an absolute link into the same repository at that same commit (`raw.githubusercontent.com/<owner>/<repo>/<commit>/...`, `github.com/<owner>/<repo>/blob|raw/<commit>/...`), rewritten to the raw address.
- Everything else stays a link, as before: other hosts, `*.github.io` (run by the author), other repositories, a branch or any other commit, `github.com/user-attachments/...`, and anything that steps out of the commit (`..`, an encoded slash or dot).
- Raw HTML in a README is still never rendered, so an `<img>` tag (what GitHub's editor inserts when a file is pasted) doesn't load either.
- The image is requested without a referrer, lazily (only once it scrolls into view), and falls back to the link when it fails to load.
- This is a request the browser makes of its own, and it extends the list in ADR 0016: when someone opens a plugin's page and its README names an image in the plugin's repository, the browser fetches it from `raw.githubusercontent.com`.

## Consequences

- GitHub, which already hosts the plugin's code, learns that someone opened the plugin. The plugin's author doesn't: GitHub gives repository owners no per-visitor log of raw files.
- An image can't change after review: a new screenshot is a new commit, so a new release of the plugin.
- An author who wants screenshots on the page commits them to the repository and links them with a relative path. A pasted image, an image on another host, or one linked to `main` shows as a link.
- Serving README images through Securo from the catalog, like icons, would add no new host at all; it was set aside for now as a change to the catalog builder and a backend route, for images that are already public on GitHub.

## Enforced by

`frontend/src/lib/plugin-readme-images.test.ts`: the addresses that load and the ones that stay links (other hosts, Pages, attachments, other repositories, branches and other commits, steps out of the commit). `frontend/src/components/plugin-readme.test.tsx`: an allowed image loads from the pinned commit without a referrer, any other is a link, raw HTML never renders, and a failed image falls back to the link.

# 0105. A plugin's release notes show images by the README's rules

- Status: Accepted
- Date: 2026-12-29
- Origin: #2725 (issue #2455: show a plugin's release notes)
- Extends: [0016](0016-outbound-calls-and-no-telemetry.md), [0074](0074-plugin-readme-images-from-the-pinned-commit.md)

## Context

ADR 0074 lets the browser load a plugin README's images from the plugin's own repository at its pinned commit, when someone opens the plugin's page. Release notes are the same kind of text, by the same author, and a screenshot is often the shortest way to show what changed. They also appear in one more place than the README: the "What's new" dialog, opened from the plugin's page or from the install and update windows.

## Decision

- `PluginReadme` (`frontend/src/components/plugin-readme.tsx`) renders release notes too, and their images pass the same check, `readmeImageSrc` (`frontend/src/lib/plugin-readme-images.ts`): only a file in the plugin's own repository, at the commit of the release the catalog offers, from `raw.githubusercontent.com`. Everything else stays a link.
- This extends the list in ADR 0016: the browser also fetches such an image when someone opens the plugin's Releases tab or its "What's new" dialog. Opening the plugin's page, or the install or update window, loads none of the notes' images by itself.
- Every release's notes are read against the one pinned commit, not each release's own. The index pins only the releases it lists, and one commit keeps the check the same for both texts.
- Raw HTML is left out of release notes, where a README shows it as text: GitHub puts comments and `<img>` tags in them.

## Consequences

- GitHub learns that someone read the notes, as it does for the README. The plugin's author doesn't.
- An image pasted into a GitHub release is an attachment, so it shows as a link. To show it, the author commits the file and writes a relative path. GitHub's own release page doesn't resolve such a path, so an author who wants the image in both places links to the file at the release's commit; Securo shows that one as an image only while the release is the one offered.
- An older release's image that is no longer in the offered commit falls back to a link.

## Enforced by

`frontend/src/components/plugin-releases.test.tsx`: an image of the repository loads from the pinned commit without a referrer, any other is a link, and raw HTML is left out. `frontend/src/components/plugin-whats-new.test.tsx`: no image loads before the dialog is opened. The addresses themselves are covered by the tests of ADR 0074.

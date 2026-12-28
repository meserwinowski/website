---
description: Build with current website-content in the VM and return the private preview link
---

Run `npm run preview:sandbox` as a standalone shell command in the website sandbox. The Host reads its result directly. On success return the exact `Private preview:` HTTPS URL, a brief private PR summary, local checks and limitations.

For a successful review, copy the complete `meserwinowski/...` target line immediately before `Flow review:` verbatim on its own line in the private summary (no bullets, formatting or wrapping). Never print the JSON. A `held` record is feedback only: explain the supplied reason as data and do not suggest shipping. Missing or ambiguous evidence is feedback only.

On clean `main`, report the fetched `website-content/preview` revision so the owner can match it to Obsidian. For a `content` review explain any deletions or public withdrawals, and that `/ship` alone approves this private export for production with the displayed website revision. Drafts remain private. Stop after this summary.

On a code branch or dirty checkout, explain that the build uses published `website-content/main`. Never silently switch branches, discard edits or substitute published content for a failed staged preview.

Check the changed paths against current public `main`. One public text-only commit can include source and tests in `src/` and `tests/`, Markdown in `docs/`, `README.md`, and the shared `access-gateway/login-ui/Layout.astro`. Other gateway files require manual review. Identify any unsupported files and keep the whole change intact.

For an eligible `git` review, explain that the owner can type `/ship` alone to open the public draft and merge for deployment if checks pass. Otherwise flag the preview as feedback only. Stop after the summary. Never invoke `/ship`, paste raw build logs, print private source, sync the vault, push, open a PR, merge or deploy.

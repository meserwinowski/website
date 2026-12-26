---
description: Build with current website-content in the VM and return the private preview link
---

Run `npm run preview:sandbox` in the website sandbox. It fetches both repositories, runs fixture tests and builds with current website-content. On success return the exact `Private preview:` HTTPS URL, a brief private PR summary, local checks and limitations.

Before offering `/ship`, check every changed path against current public `main`. The publisher accepts one public text-only commit covering source and tests in `src/` and `tests/`, Markdown in `docs/`, and `README.md`. If a change also touches `access-gateway/` or another unsupported path, identify the blocker, explain that it requires manual review, and omit the review line. Never discard part of the change to make it eligible.

For an eligible build that printed a `Website review:` line, show the target `meserwinowski/website` and explain that the owner can type `/ship` alone to open a public draft and merge for deployment if checks pass. Copy the review line verbatim as the last line of the reply, without Markdown or indentation. Otherwise this preview is for feedback only. Stop after the summary. Never invoke `/ship`, fabricate a review line, print private source, sync the vault, push, open a PR, merge or deploy.

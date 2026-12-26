---
description: Build with current website-content in the VM and return the private preview link
---

Run `npm run preview:sandbox` in the website sandbox. It fetches both repositories, runs fixture tests and builds with current website-content. On success return the exact `Private preview:` HTTPS URL, a brief private PR summary, local checks and limitations. If the build printed a `Website review:` line, show the target `meserwinowski/website` and explain that the owner can type `/ship` here to open a public draft and merge for deployment if checks pass. Copy the review line verbatim as the last line of the reply, without Markdown or indentation. Otherwise this preview is for feedback only. Stop after the summary. Never invoke `/ship`, fabricate a review line, print private source, sync the vault, push, open a PR, merge or deploy.

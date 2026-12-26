---
description: Build with current website-content in the VM and return the private preview link
---

Run `npm run preview:sandbox` in the website sandbox. It fetches both repositories, runs fixture tests and builds with current website-content. On success return the exact `Private preview:` HTTPS URL, a brief private PR summary, local checks and limitations. If the command printed a `Website review:` line, copy it verbatim as the last line of the reply, without Markdown or indentation. Otherwise this preview is for feedback only. Report failures instead of linking an older build. Never fabricate a review line, print private source, sync the vault, push, open a PR, merge or deploy.

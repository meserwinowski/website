---
description: Build with current website-content in the VM and return the private preview link
---

Run `npm run preview:sandbox` in the website sandbox. It fetches both repositories, runs fixture tests and builds with current website-content. Return the exact `Private preview:` HTTPS URL as a clickable Markdown link and the content revision on success. Report a fetch, test, build or relay failure instead of linking an older build. Never fall back to demo content, print private source, sync the vault, publish host ports or deploy to production.

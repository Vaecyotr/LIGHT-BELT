---
name: find-docs
description: Look up library documentation in Context7 when the user explicitly invokes /find-docs.
disable-model-invocation: true
---

# Look up library documentation

Run only on explicit invocation. Use a short public technical query. Keep
credentials, private code, customer information and local paths out of the
request.

1. If the user has not supplied a Context7 library ID, resolve the package
   with `npx ctx7@latest library <name> "<query>"`. Check the publisher,
   package name and version before choosing a result.
2. Fetch the relevant documentation with
   `npx ctx7@latest docs <libraryId> "<query>"`. Prefer a matching version
   when the project pins one.
3. Cite the documentation used and distinguish library behavior from the
   project's configuration. If the query fails or the requested version is
   unavailable, state the limitation.

# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue:

**<https://github.com/Oxbrook-Dev/oxbrook/security/advisories/new>**

That form opens a private advisory only the maintainers can see. Include what
you can of:

- the version of Oxbrook, Python (and whether it is the free-threaded build),
  and the operating system;
- what an attacker can do, and what they need first;
- the smallest app and request that show it.

Reports are read on a best-effort basis by a small team. You will hear back
once the report has been reproduced, and again when a fix is released. A fix
ships as a patch release, listed under **Fixed (security)** in the
[changelog](CHANGELOG.md), and the advisory is published with it, crediting
you unless you would rather not be named.

## Supported versions

Oxbrook is in `0.x`. Security fixes go into the latest minor release only;
upgrade to it to receive them.

| version | supported |
|---|---|
| latest `0.x` minor | yes |
| anything older | no |

## Scope

In scope: the framework itself, in this repository — the Rust server, the
Python package, the test client, and what `oxbrook new` generates.

Not in scope: an application built with Oxbrook, unless the framework made the
mistake easy to make; vulnerabilities in a dependency, which belong with that
project, unless Oxbrook uses it unsafely; and denial of service that needs more
traffic than the documented limits (`max_connections`, `max_concurrency`,
`max_body`, rate limits) are configured to absorb.

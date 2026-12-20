# Security Policy

## Reporting a vulnerability

Please do not open a public issue for security vulnerabilities.

Report them privately to **luciano@lucianonery.dev** with:

- a clear description of the issue,
- steps to reproduce,
- affected commit or version,
- and, if available, a suggested fix.

Please do not include secrets, private keys, access tokens or real production
logs in the report.

## Response

This is a small volunteer-maintained project, so responses are best effort. I
will acknowledge valid reports as soon as practical and keep you informed while
a fix is prepared.

## Scope

T3 Fleet Dashboard is a local, read-only companion tool:

- The backend binds to `127.0.0.1` by default. Without a token it answers only
  requests whose `Host` header is a loopback name, and it refuses a non-loopback
  bind address unless it is started with `--token-file`, in which case every
  request needs `Authorization: Bearer <token>`. There is no TLS: do not expose
  it to untrusted networks.
- The GTK window and API show process command lines, local paths and hostnames.
  Keep the dashboard on a trusted machine.
- The project does not write to T3 state, signal processes, or transmit data to
  third-party services.

## Disclosure

Please allow a reasonable window for a fix before public disclosure. Reporters
who follow responsible disclosure will be credited unless they prefer otherwise.

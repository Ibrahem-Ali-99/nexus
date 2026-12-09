# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately** through GitHub's
[private vulnerability reporting](../../security/advisories/new) ("Report a vulnerability" on the
repository's Security tab). Do not open a public issue for a suspected vulnerability.

Include the affected version or commit, the component (gateway, admin API, console, deployment
files), reproduction steps and the impact you observed. Please do not test against deployments you
do not own, and never include real tenant data or credentials in a report.

We aim to acknowledge reports within 5 working days and to agree a disclosure timeline with the
reporter; fixes are released before details are published, and reporters are credited unless they
prefer otherwise.

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x (latest release) | Yes |
| Earlier commits | No |

## Scope and known limitations

The security model, threat model and design controls are described in
[docs/SECURITY.md](docs/SECURITY.md); the release audit and its evidence are in
[docs/RELEASE_AUDIT.md](docs/RELEASE_AUDIT.md). Known, documented limitations are **not**
vulnerabilities in themselves, in particular:

- the console has no OIDC, MFA or SSO; it must not be exposed to the internet without an
  access-control layer in front of it;
- the admin API is designed for loopback only;
- the bundled Compose stack is a local demonstration with generated secrets, not a hardened
  production deployment.

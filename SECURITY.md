# Security policy

## Reporting a vulnerability

Do not report security vulnerabilities in public issues or pull requests.

Report them privately through [GitHub private vulnerability reporting](https://github.com/genuineknowledge/psi-agent/security/advisories/new). Chinese or English is fine. Please include:

- the affected version or commit;
- steps to reproduce, or a minimal input that triggers the problem;
- the impact you see: what can be read or executed, and what an attacker needs first.

If you already have a patch, attach it to the advisory instead of opening a public pull request. A public patch discloses the problem before users can upgrade. Fixes are prepared in a private fork and published together with the advisory, credited as you prefer.

## Response times

| Stage | Target |
| --- | --- |
| Acknowledgement | 3 business days |
| Initial assessment (is it a vulnerability, and how severe) | 10 business days |
| Coordinated disclosure | 90 days by default |

High-severity issues are fixed and disclosed sooner, and complex ones can take longer by agreement. Whatever the conclusion, we tell you the reasoning. Please keep the details private during the disclosure window. If the window ends without a fix, you may publish.

## Supported versions

Only the latest release receives security fixes. There are no long-term support branches or backports.

## Design notes

- The desktop Gateway answers only the local user. Apart from the static frontend and `/health`, every route needs a loopback peer address, a loopback `Host` header and, when the request carries an `Origin`, the Gateway's own origin. Another machine, a DNS-rebinding page or a cross-site page gets 403 even with `--listen 0.0.0.0`.
- Tools with an `ask` rule run only after the user approves each call. The desktop pack asks before shell tools. Scheduled and triggered turns cannot ask, so they refuse such calls.
- Provider keys are kept in the OS keychain when one is available, otherwise in an owner-only `secrets.json`. No API response returns them.

## Out of scope

These can be discussed in a public issue:

- problems that require the attacker to already have the local user's privileges, since the agent runs tools with the user's own permissions by design;
- capabilities you granted the agent yourself, such as a shell tool executing commands;
- known CVEs in dependencies that this project's usage does not trigger (reporting upstream is faster);
- missing hardening without a reproducible exploit.

If you are not sure whether something counts, report it privately. Deciding the scope is our job.

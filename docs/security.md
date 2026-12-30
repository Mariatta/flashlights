---
title: Security
description: How to report a security problem in Flashlights or on a site that runs it
---

# Security

Please do not report a security problem in a public issue.

## A problem in the software

It would affect every site that runs Flashlights. Use the
[private report form](https://github.com/mariatta/flashlights/security/advisories/new)
on GitHub, which needs a GitHub account. Include the version or commit, the
steps to reproduce, and what an attacker could do.

## A problem with one site

For example, someone has access they should not have, or private information
is showing. This goes to the people who run that site. The "Report a security
issue" link at the bottom of every page says how to reach them.

If you are not sure which one it is, choose either.

## If you run an instance

Every instance has two addresses for this, with nothing to turn on:

- `/security/`, the page the footer links to
- `/.well-known/security.txt`, the same information in the
  [standard format](https://www.rfc-editor.org/rfc/rfc9116) that security
  researchers and scanners look for

Set `SECURITY_CONTACT` to an email address or an `https://` page that the
people running your instance read. Both addresses are public, so prefer a
shared address to a personal one. Without it, the page tells people to
contact the event's organizers and `security.txt` lists only the form for
the software.

A fix is published as a new release, described in the
[changelog](https://github.com/mariatta/flashlights/blob/main/CHANGELOG.md).
Run the latest release to have every fix.

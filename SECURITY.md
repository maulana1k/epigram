# Security policy

## Supported versions

Only the latest release receives security fixes while the project is before 1.0.

## Reporting a vulnerability

Please do not open a public issue for a security problem.

Report it privately on GitHub: open https://github.com/maulana1k/epigram/security/advisories/new, or use the
"Report a vulnerability" button on the Security tab of the repository.

Include what you found, the steps to reproduce it, the version or commit, and the impact you expect. You get a first
reply within 7 days, and we will tell you when a fix is released.

## Scope

In scope: the framework code in `python/`, the C++ core in `core/`, the build files, and the project templates that
`epigram new` writes. The vendored llama.cpp in `third_party/llama.cpp` is maintained upstream; report issues in it to
that project as well.

How the framework handles keys, personal data and unsafe options is described in
[the security guide](docs/content/guides/security.md).

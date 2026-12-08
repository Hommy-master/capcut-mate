# Code signing policy / 代码签名策略

Free code signing provided by SignPath.io, certificate by SignPath Foundation.

## Signed artifacts / 签名范围

Only Windows artifacts built from this repository are signed:

- `剪映小助手.exe`
- `capcut-mate-windows-x64-installer.exe`

Upstream Electron/Chromium binaries are left unchanged and are not signed with this project's certificate.

## Team roles / 角色

- Authors and reviewers: [@Hommy-master](https://github.com/Hommy-master)
- Approvers: [@Hommy-master](https://github.com/Hommy-master)

All people involved in signing must use multi-factor authentication for both GitHub and SignPath.

## Release process / 发布流程

- Release builds are produced by GitHub Actions on GitHub-hosted runners from the public repository.
- Each release signing request must be manually approved by an Approver in SignPath.
- Release signing is restricted to the `main` branch and `v*` release tags.

## Privacy / 隐私

This program does not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it.

See [PRIVACY.md](PRIVACY.md) for details.

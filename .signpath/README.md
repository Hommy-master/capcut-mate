# SignPath artifact configurations

These XML files are the source of truth for the SignPath.io artifact configurations used by the Windows desktop signing workflow.

Create matching artifact configurations in the SignPath project `capcut-mate` with these slugs:

- `windows-app` — signs `剪映小助手.exe` inside the uploaded ZIP
- `windows-installer` — signs `capcut-mate-windows-x64-installer.exe` inside the uploaded ZIP

The `version` parameter is supplied by the GitHub Actions workflow from the actual PE `ProductVersion` metadata:

- the application executable uses a four-part version (for example `0.0.100.0`)
- the NSIS installer uses a three-part version (for example `0.0.100`)

Keep `product-name` equal to the application's `ProductName` (`剪映小助手`). If the SignPath project display name differs, align it before the first release signing request.

SignPath cannot deep-sign files inside an NSIS installer, so the workflow signs the application executable first, rebuilds the installer with `electron-builder --prepackaged`, and then signs the installer in a second signing request.

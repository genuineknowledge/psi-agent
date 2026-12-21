# Redistribution

For anyone redistributing this repository or something built from it.

## This repository's license

Hefei Genuine Knowledge Artificial Intelligence Application Software Co., Ltd licenses its work in this version under the source-available [MIT + NO CLAUDE License (MITNC-1.0)](../LICENSE.md). The [v0.1.0 release](https://github.com/genuineknowledge/psi-agent/blob/v0.1.0/LICENSE.md) remains under MIT.

- Section 2 excludes Anthropic and the other parties it defines. It also reserves text and data mining rights against them.
- Include the copyright notice, permission notice and Section 2 in all copies or substantial portions. Section 2 continues to apply to redistributions, sublicenses and derivative works.
- Section 2(c) permits independent users to choose their own tools for their own non-Anthropic purposes. This grants Anthropic no rights to the work.

The copyright holder does not grant redistribution rights for third-party material. To redistribute a third-party component, follow that component's own license.

## Third-party components

[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) lists every component. `scripts/gen_third_party_notices.py` generates it from `uv.lock`, `agents/desktop/uv.lock`, the SPA's `package-lock.json` and [`packaging/assets-licenses.toml`](../packaging/assets-licenses.toml), and a test checks that it is current.

`scripts/check_license_exceptions.py` rejects AGPL, GPL, SSPL and unknown licenses. It exits 0 when clean, 1 on a violation, and 3 when there is no violation but an entry still awaits a decision. These entries are accepted in [`packaging/license-exceptions.toml`](../packaging/license-exceptions.toml):

| Kind | Name | License | Why it is accepted |
| --- | --- | --- | --- |
| npm | `jszip` | MIT OR GPL-3.0-or-later | Dual-licensed; used under MIT. A dependency of `docx-preview` and `pptx-preview`, shipped in the SPA build |
| Python | `clr-loader` | unknown | Package metadata is empty; the LICENSE in its wheel is MIT. Windows only |
| Python | `serper-mcp-server` | unknown | Package metadata is empty; its PyPI description states MIT |

## Not included in the source

| Item | In this repository | How to obtain or replace it |
| --- | --- | --- |
| Official cloud endpoints | Empty in source builds, so login and the free model stay off | Run your own service or leave them off |
| Third-party service credentials (Haibao ChatBI, iFLYTEK speech, multimodal models) | `agents/desktop/.env.*.example` templates | Apply to each provider |
| Installer definitions, installer artwork, signing certificates | Not included; the copyright holder builds official installers outside this repository | Write your own; see [Packaging and official installers](reference_en.md#packaging-and-official-installers) |

**Trademarks.** The company name, the Haitun name and the Haitun logo (`spa-v2/public/haitun-dolphin.png`) are excluded from MITNC-1.0 under [NOTICE.md](../NOTICE.md). Redistributions and derivative works must not use them to suggest affiliation with or endorsement by the copyright holder.

## Downloaded at run time

| Component | When | License |
| --- | --- | --- |
| `@playwright/mcp`, `mcp-excalidraw-server` and their dependencies | On first use of the browser or canvas tools, from `agents/desktop/tools/helpers/package-lock.json` | Each package's own |
| Serper search runtime via `uvx` | On first search | Each package's own |

These install on the user's machine and are not part of this repository or its builds.

## Legal texts

The user agreement and privacy policy are in `src/psi_agent/gateway/desktop/spa-v2/legal/`, and `scripts/gen_legal_html.py` renders them to HTML. They are the copyright holder's own texts.

## Installer contents

Official installers (Inno Setup on Windows, dmg on macOS) are built and signed outside this repository. The PyInstaller and Nuitka workflows here only build runnable executables. Before signing, the installer pipeline runs `scripts/check_bundle_contents.py` against [`packaging/expected-contents.toml`](../packaging/expected-contents.toml) to confirm the kernel, the pack and the desktop assets are present.

When you change the pack layout (`systems/system.py`, `tools/`, `skills/`) or add an `--add-data` resource to an executable, update `expected-contents.toml` in the same pull request. Every entry needs `provided_by`. `tests/test_check_bundle_contents.py` runs the pack group against `agents/desktop`, so a wrong path fails locally.

## Dependency updates

Dependabot version-update pull requests are disabled (`open-pull-requests-limit: 0`); maintainers update dependencies to address security problems. If a dependency has a CVE, open an issue.

The frontend `xlsx` (SheetJS) package is pinned to a tarball on `cdn.sheetjs.com`, because the npm release stops at 0.18.5, which has CVE-2023-30533 and CVE-2024-22363. Do not let Dependabot or `npm install xlsx` swap it back; `tests/deploy/test_spa_dependency_pins.py` fails if that happens. To upgrade, change the version in the URL in `spa-v2/package.json` and run `npm install`.

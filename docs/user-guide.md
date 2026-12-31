# User guide

## How NAPT works

### Discovery process (`napt discover`)

1. **Load configuration** - Merges code defaults, org, vendor, parent, and
   recipe (see [Configuration layers](#configuration-layers)).
2. **Check version** - Uses the configured discovery strategy to check for new
   versions.
3. **Skip or download**:
    - If the strategy reports the same version as last run and the
      installer's own version agreed (see
      [The installer's version is the version](#the-installers-version-is-the-version)),
      or, for `url_download`, the server answers `304 Not Modified`: skip the
      download.
    - Otherwise: download the installer.
4. **Read the version** - Takes the version from the installer itself (MSI
   ProductVersion, MSIX Identity), falling back to the version the strategy
   reported for installers that carry none (EXE).
   This is the version recorded and used everywhere after.
5. **Record pending release** - Updates `state/deployment/{app_id}.json` with
   the discovered release as the pending publication candidate when its
   installer (by SHA-256) differs from the published one.
   The pending slot holds one candidate and the newest discovery wins.

**Output**: Downloaded installer in `downloads/{app_id}/{version}/`, updated
deployment state.

**One folder per version**: Each download is filed under its version, the same
way builds and packages are.
A vendor that serves every release under one filename (Chrome's
`googlechromestandaloneenterprise64.msi`, for example) therefore cannot
overwrite an installer that is still waiting for approval.

**Saved filename**: The file is saved under the name the server announces, or
the URL's filename when it announces none.
NAPT keeps only the final part of that name, removes characters Windows
forbids in filenames (including `"`), and replaces `$`, `;`, backticks,
single quotes, and typographic quotes with `_`, because
`{{installer_filename}}` is substituted into your install script.
A warning shows the original and saved names when they differ.
Always put `{{installer_filename}}` inside quotes: unquoted, PowerShell runs
parentheses in a filename as code, and those are too common in real names to
replace.

**Version**: The version becomes a folder name
(`downloads/{app_id}/{version}/`), so it may contain only letters, digits, `.`,
`-`, `_`, and `+`.
It must also start with a digit: a device compares versions by each part's
leading digits, so `v2.0` would read as version 0 there, every device would
report it installed, and none would upgrade to it.
If discovery stops with "cannot be used as a folder name" or "does not start
with a number", tighten the recipe's `version_pattern` so it captures only the
version.
An MSI or MSIX is judged by its own version, so this only comes up for EXE
recipes whose pattern (or `api_json` value) keeps a prefix.

### Build process (`napt build`)

1. **Load configuration** - Merges code defaults, org, vendor, parent, and
   recipe (see [Configuration layers](#configuration-layers)).
2. **Find installer** - Reads the release to build from
   `state/deployment/{app_id}.json` (the pending release, or the published
   one when nothing is pending), looks in `downloads/{app_id}/{version}/`, and
   takes the file whose SHA-256 matches the recorded hash.
   A file that changed since discovery is refused.
   With no recorded release (a `--stateless` discover and no state), the
   single installer found in a version folder (`downloads/{app_id}/{version}/`)
   is used; more than one stops the build, and a file placed directly in
   `downloads/{app_id}/` is not found.
3. **Inspect installer** - The version is the name of the download folder.
   For an MSI or MSIX, build reads the installer's metadata once and refuses
   to continue if its version differs from the folder, since that means a
   file was moved by hand; the metadata also supplies the detection name and
   architecture.
   For an EXE, the recipe must supply `intune.detection.display_name`,
   `intune.detection.architecture`, and both `psadt.install` and
   `psadt.uninstall`.
   Every one of these checks runs before anything is written, so a failing
   recipe leaves an existing build of that version untouched.
4. **Get PSADT release** - Downloads PSADT Template_v4 from GitHub into
   `cache/psadt/{version}/` (under `directories.cache`) if not already
   cached.
   The GitHub API calls send `GITHUB_TOKEN` from the environment when it is
   set, since unauthenticated calls share a limit of 60 per hour per address.
5. **Create build directory** - Builds into a hidden staging folder beside
   `builds/{app_id}/{version}/` and swaps it in once every file is written.
   An earlier build of the version is moved aside only then and deleted
   once the new one is in place, so the version folder never holds a
   half-written or half-deleted build.
   A failed build, or an earlier build that cannot be moved aside because
   a file under it is open in another program, leaves the earlier build as
   it was.
   If NAPT is killed in the middle of the swap, the next build of that
   version puts the earlier one back before staging the new one.
6. **Copy PSADT template** - Copies the cached template into `packagefiles/`
   unchanged (see [Directory structure](#directory-structure)).
7. **Generate deployment script** - Generates `Invoke-AppDeployToolkit.ps1`
   from the template:
    - Writes the `$adtSession` values from `psadt.app_vars` (set `AppName`,
      `AppVendor`, and `AppVersion: "{{discovered_version}}"` there), plus
      `AppScriptDate`, the PSADT version, and `AppArch` (the installer's
      architecture).
    - Inserts `psadt.install` and `psadt.uninstall`.
      For MSI and MSIX they are generated from the installer unless
      overridden
      ([override_msi_commands](recipe-reference.md#override_msi_commands),
      [override_msix_commands](recipe-reference.md#override_msix_commands));
      EXE recipes must supply both.
    - Preserves PSADT's structure and comments.
8. **Copy installer** - Copies the downloaded installer to `Files/`:
    - Source: `downloads/{app_id}/{version}/{installer_filename}`
    - Destination: `builds/{app_id}/{version}/packagefiles/Files/{installer_filename}`
    - Scripts reach it through `$($adtSession.DirFiles)` (PSADT 4.x).
9. **Apply branding** - Replaces PSADT default assets with custom branding
   (if configured):
    - Reads `psadt.brand_pack` (usually set in `org.yaml`; a relative path
      resolves against `defaults/`).
      A configured path that does not exist fails the build.
    - Replaces files in `Assets/` (AppIcon.png, Banner.Classic.png, and so
      on).
    - Uses pattern matching to find source files in the brand pack directory.
10. **Generate detection and requirements scripts** - Detection is always
    generated; requirements only when `build_types` is `both` or
    `update_only`.
    See [Detection and requirements scripts](#detection-and-requirements-scripts).

**Output**: PSADT package in `builds/{app_id}/{version}/` with the detection
script, and the requirements script when `build_types` is `both` or
`update_only`.

#### Detection and requirements scripts

NAPT generates PowerShell scripts that Intune Win32 app entries use to check
installation state:

- **Detection script** (always): `{AppName}_{Version}-Detection.ps1`, used by
  the install entry and the update entry.
- **Requirements script** (when `build_types` is `both` or `update_only`):
  `{AppName}_{Version}-Requirements.ps1`, used by the update entry.

For MSI and EXE installers, both scripts share the same logic for registry
lookup, app name resolution, and installer-type filtering; they differ only in
how they interpret the version comparison (see below).
For MSIX installers, scripts query the AppX package database by identity name
instead of scanning the registry; which store is queried depends on
`intune.run_as_account` (see below).

**How the scripts work:**

- **Registry locations checked (architecture-aware):**
    - Scripts use an explicit `RegistryView` (Registry64 or Registry32), so
      the result does not depend on the PowerShell process bitness.
    - **For x64/arm64 architecture** (or the 64-bit view when architecture is
      `any`):
        - `HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall` (machine-level)
        - `HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall` (user-level)
    - **For x86 architecture** (or the 32-bit view when architecture is `any`
      on a 64-bit OS):
        - `HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall` (machine-level)
        - `HKCU:\SOFTWARE\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall` (user-level)
    - **For x86 architecture on a 32-bit OS**:
        - `HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall` (machine-level)
        - `HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall` (user-level)
    - **When architecture is `any`**: checks both 64-bit and 32-bit views
      (all applicable paths above).

- **App name determination:**
    - **MSI installers:** Uses the MSI `ProductName` property (the source of
      the registry `DisplayName`).
      For MSIs whose ProductName includes the version (for example
      "7-Zip 25.01"), set `intune.detection.override_msi_display_name: true`
      and a custom `display_name` pattern.
      See [detection](recipe-reference.md#detection).
    - **EXE installers:** Require `intune.detection.display_name`.
      Scripts match the registry `DisplayName` to this value.

- **Installer type filtering:**
    - **MSI installers (strict):** Match only MSI-based registry entries
      (`WindowsInstaller` = 1), which prevents false matches when both MSI
      and EXE versions exist.
    - **EXE installers (permissive):** Match any registry entry (MSI or not),
      to handle EXE installers that run an embedded MSI.

- **Architecture filtering:**
    - Controls which registry views are checked, based on the installer
      architecture NAPT resolves at build time (NAPT sets `AppArch` in the
      generated script; it is not a recipe `app_vars` key).
    - **MSI installers:** Architecture is read from the MSI package metadata.
    - **EXE installers:** Architecture must be set in `intune.detection`
      (for example `architecture: "x64"`); there is no default, and build
      stops without it.
    - **Architecture values:**
        - `x64` / `arm64`: checks only the 64-bit registry view (ARM64 uses
          the 64-bit registry).
        - `x86`: checks only the 32-bit registry view.
        - `any`: checks both 64-bit and 32-bit views.
          An allowed value for EXE recipes, and what a neutral MSIX
          resolves to.
    - Prevents false matches when both 32-bit and 64-bit versions of the same
      software are installed.

- **MSIX detection (AppX package-based):**
    - MSIX installers query the Windows AppX package database by package
      identity name (from `AppxManifest.xml`), not the registry.
    - Which store is queried depends on `intune.run_as_account`:
        - `"system"` (default): `Get-AppxProvisionedPackage -Online`
          (provisioned, all-users store)
        - `"user"`: `Get-AppxPackage -Name` (per-user store)
    - Architecture is read from the manifest's `ProcessorArchitecture`
      attribute.
    - The `intune.detection.display_name`, `architecture`, and
      `override_msi_display_name` fields are not used for MSIX installers.

- **Logging:**
    - **Format:** CMTrace, for compatibility with Intune diagnostics tools.
    - **Primary location** (both contexts):
      `C:\ProgramData\Microsoft\IntuneManagementExtension\Logs\`
        - Detection: `NAPTDetections.log` (system) / `NAPTDetectionsUser.log` (user)
        - Requirements: `NAPTRequirements.log` (system) / `NAPTRequirementsUser.log` (user)
    - **Fallback locations** (used if the primary location fails):
        - System context: `C:\ProgramData\NAPT\`
        - User context: `%LOCALAPPDATA%\NAPT\`
        - Same log file names as the primary locations
    - **Fallback behavior:** The script tries the primary location first
      (creating the directory if needed and verifying write access).
      If that fails, it tries the fallback.
      If both fail, the script continues with a warning to stderr and no log
      file.
    - **Log rotation:** Two files (`.log` and `.log.old`), 3MB maximum per
      file by default.

**Detection and requirements scripts compared:**

- **Detection script** - Checks whether the application is installed at the
  expected version:
    - Match modes: exact match (installed = expected) or minimum version
      (installed >= expected).
    - Exit codes: exits 0 and writes `Installed` to stdout when detected;
      exits 1 otherwise.
- **Requirements script** - Determines whether an installed application needs
  the update:
    - Version check: installed version < target version.
    - Output: writes `Required` to stdout if the update is needed, nothing
      otherwise.
    - Exit codes: always exits 0 (Intune evaluates stdout).
    - Intune configuration: requirement rule with output type String,
      operator Equals, value `Required`.

**Output location and packaging:**

Scripts are saved as siblings to the `packagefiles/` directory and are not
included in the `.intunewin` package:

```
builds/google-chrome/144.0.7559.110/
  ├── packagefiles/                                 # PSADT package (packaged into .intunewin)
  │   └── ...
  ├── Google-Chrome_144.0.7559.110-Detection.ps1    # Detection script
  ├── Google-Chrome_144.0.7559.110-Requirements.ps1 # Requirements script (if generated)
  └── build-manifest.json                           # Installer hash and metadata
```

**Configuration:** See
[Intune configuration](recipe-reference.md#intune-configuration) for the
`intune.detection` and `intune.build_types` options.

### App icons

During `napt build`, NAPT extracts the app's icon from the installer and
saves it to `{directories.icons}/{id}.png` (default `icons/`).
`napt upload` sends that file as the app's logo in Intune and the Company
Portal.

Extraction sources per installer type:

- **MSI** - The Icon table (preferring the row named by `ARPPRODUCTICON`).
  If the MSI has no usable Icon table entry, NAPT performs an
  administrative extract (`msiexec /a`) and scans the contained
  executables for icons
- **EXE** - The executable's own icon resources
- **MSIX** - Logo assets declared in `AppxManifest.xml`, including scale
  and targetsize variants

Extraction rules:

- Only icon frames that are already PNG-encoded and structurally complete
  are used; NAPT does not re-encode or upscale images, and a frame with a
  corrupt header or checksum is skipped as if it were not there
- Frames must be at least 128px wide and at most 700KB (Intune rejects
  icons over 750KB)
- Among qualifying frames, the one closest to Intune's recommended 256px
  is selected
- If no qualifying frame exists, the build prints a warning and continues
  without an icon.
  The failure is recorded in an `icons/{id}.no-icon` marker so expensive
  MSI extraction is not repeated on every build; the marker invalidates
  itself when the installer changes

Like `downloads/` and `builds/`, the icons directory is a machine-local
output directory (add it to `.gitignore` with them); each machine extracts
its own icons at build time, and NAPT never overwrites an existing icon file.

Icon resolution order at upload: `intune.logo_path` (if set), then
`icons/{id}.png`, then no icon with a warning.
To replace or pin an icon, see
[Set a custom app icon](common-tasks.md#set-a-custom-app-icon).

### Package process (`napt package`)

1. **Resolve the build** - Packages the build of the release recorded in
   deployment state (pending, else published), the same release `napt build`
   built, so every machine with the state file packages the same version.
   With no recorded release, the only completed build under
   `builds/{app_id}/` is used; several builds then need `--version VERSION`.
   Nothing is chosen by modification time.
2. **Verify the build** - Checks that `packagefiles/` has the required PSADT
   structure (`PSAppDeployToolkit/`, `Files/`,
   `Invoke-AppDeployToolkit.ps1`, `Invoke-AppDeployToolkit.exe`), that the
   installer inside it matches the hash in `build-manifest.json`, and that
   this hash is the recorded release's.
   A mismatch stops packaging; run `napt build` again.
3. **Get IntuneWinAppUtil** - Downloads `IntuneWinAppUtil.exe` from
   Microsoft's GitHub repository if not already cached.
   The release is controlled by `intunewin.release` in `defaults/org.yaml`
   (default: `"latest"`).
   The tool is cached under `cache/intunewin/{version}/` (under
   `directories.cache`), so each pinned release is stored independently.
4. **Create package** - Runs `IntuneWinAppUtil.exe` into a hidden staging
   folder beside `packages/{app_id}/{version}/`, which takes that name once
   the package, scripts, and manifest are all written:
    - Input: the build's `packagefiles/` subdirectory (PSADT structure)
    - Output: `Invoke-AppDeployToolkit.intunewin` in
      `packages/{app_id}/{version}/`
    - An earlier package of the version is moved aside only at the swap and
      deleted once the new one is in place; a failed run leaves it as it
      was, and other versions' package folders are never touched.
5. **Copy detection scripts and write the manifest** - Copies the detection
   and requirements scripts named in `build-manifest.json` from the build
   version directory into `packages/{app_id}/{version}/`, then writes the
   manifest there with the `.intunewin` filename and hash added, so
   `napt upload` does not need the builds directory and can verify the
   package before sending it.

**Output**: `.intunewin`, detection scripts, and the manifest in
`packages/{app_id}/{version}/`, ready for `napt upload`.
Two runs of `IntuneWinAppUtil.exe` never produce the same bytes (the tool
generates a fresh encryption key each time), so re-packaging always yields a
new `.intunewin`, and two packages of one version cannot be compared by hash.

### Upload process (`napt upload`)

Run `napt package` first.

1. **Locate and verify the package** - Opens
   `packages/{app_id}/{version}/` (`directories.package`) for the release
   recorded in deployment state (pending, else published), or the only
   package when none is recorded, and reads the `.intunewin` file and the
   scripts named in its `build-manifest.json`.
   Re-hashes the `.intunewin` against the hash `napt package` recorded, and
   verifies the package's installer hash (from the build manifest) against
   the pending release in the app's deployment state; a mismatch aborts the
   upload, so what was recorded at discovery is byte-for-byte what ships.
   A package matching the published release (a re-run after writeback, or
   `--force`) passes too.
   When it matches neither, the upload proceeds with a warning, or fails when
   `deployment.require_pending` is enabled.
   The recipe's `build_types` must be the one the package was built with;
   otherwise the upload stops before any Graph call.
2. **Authenticate** - Uses the CI/CD environment credential or the session
   from `napt auth login` (see [Authentication](#authentication) below).
3. **Parse package metadata** - Reads encryption metadata from `Detection.xml`
   inside the `.intunewin` ZIP.
4. **Create, upload, commit (install entry)** (steps 4 to 6) - Creates the
   Win32 app record using the base app name and detection script only,
   uploads the encrypted payload to Azure Blob Storage, and commits the
   content version.
   Skipped when `build_types` is `"update_only"`.
5. **Create, upload, commit (update entry)** (steps 7 to 9, or 4 to 6 with
   `update_only`) - Creates a
   second Win32 app record using `update_name_prefix + name` and the
   detection and requirements scripts, uploads the same encrypted payload,
   and commits.
   Skipped when `build_types` is `"app_only"`.
   When `build_types` is `"both"` (default), this runs after the install entry
   is fully committed.

Each created app entry carries a provenance stamp in its Intune notes field:
`napt/v1 id=<recipe-id> entry=<install|update> sha256=<installer-hash>`.
The stamp marks the app as NAPT-managed and ties it to the exact binary it was
built from; the notes field is reserved for NAPT and is not recipe-configurable.
On success, the app's deployment state records the published version, hash,
and Intune app IDs (null for an entry not created), and a matching pending
slot is cleared.

Re-running an upload is safe.
Before creating anything, NAPT lists the tenant's apps and looks for stamps
matching this release: a fully published match is adopted as-is, a match whose
content was never committed (a crashed previous run) is deleted and recreated
(it gets a new app ID), since Intune refuses new content on an app whose first
content was never committed, and only missing entries are created.
Apps without a NAPT stamp are never touched.

Adoption keeps the matched app exactly as it is: it does not re-send
metadata or package content, since the match key is the installer binary.
If you changed the recipe or package without a new installer release
(PSADT commands, detection settings, icon), pass `--force` to update the
matched apps' metadata and upload a fresh content version.
`--force` never creates duplicates.
With `deployment.require_pending: true`, upload refuses a package that has no
pending release, and republishing the already-published binary has none; add
a `pending` entry (the published release's `version`, `sha256`, and `url`) to
`state/deployment/<app_id>.json` by hand first.

**Output**: Intune Win32 App ID (install entry), Intune Win32 Update ID (update
entry), app name, version, and package path.
Each ID is omitted when its entry is not created.

#### Authentication

`napt upload`, `napt promote apply`, and
`napt promote plan --reconcile`/`--check-drift` all need a Microsoft Graph
token.
NAPT resolves it the same way every time; `napt auth status` shows which
source it picked:

| Method | When it's used |
|--------|---------------|
| Service principal (`EnvironmentCredential`) | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, and `AZURE_CLIENT_SECRET` (or `AZURE_CLIENT_CERTIFICATE_PATH`) are set (CI/CD) |
| Interactive session (`napt auth login`) | Nothing above is set and you have signed in on this machine (developers) |
| Azure CLI (`AzureCliCredential`) | Nothing above applies and the Azure CLI is signed in as a service principal (CI/CD with OIDC through a login step such as GitHub Actions `azure/login`). A CLI signed in as a person is refused, since its tokens belong to the Azure CLI's own application, not the NAPT registration. So is one that `az account show` does not identify as either |

NAPT never opens a browser on its own.
If no credential is available, commands fail with `Not authenticated.`
followed by a hint for each option: run `napt auth login` interactively, or
set the `AZURE_*` variables or sign in with `az login` for CI/CD.
A credential that is configured but rejected (an expired client secret in
`AZURE_CLIENT_SECRET`, an Azure CLI session whose token request Entra ID
refuses) is reported as rejected, with Entra ID's message, rather than as
not authenticated.

#### App registration setup

Create the app registration once per organization.

**Manual (Entra portal):**

1. Go to [entra.microsoft.com](https://entra.microsoft.com) →
   **App registrations** → **New registration**
2. Name it (e.g. "NAPT"), leave redirect URI blank, click **Register**
3. Note the **Application (client) ID** and **Directory (tenant) ID**
4. Go to **API permissions** → **Add a permission** →
   **Microsoft Graph** → **Application permissions** → add
   `DeviceManagementApps.ReadWrite.All` and `Group.Read.All`
   (used by CI/CD; `Group.Read.All` resolves Entra ID group names in
   `deployment:` configuration to object IDs)
5. Repeat for **Delegated permissions** → add the same two
   (used by interactive sign-in)
6. Click **Grant admin consent**
7. Go to **Authentication** → **Add a platform** →
   **Mobile and desktop applications** and add these redirect URIs:
    - `http://localhost` (browser sign-in)
    - `ms-appx-web://Microsoft.AAD.BrokerPlugin/<Application (client) ID>`
      (Windows broker sign-in)

**Automatic (`napt auth setup`):**

```bash
napt auth setup --tenant-id "<Directory (tenant) ID>"
```

Signs you in through the browser as an account holding the
**Application Administrator** role (or higher) and does
everything in the manual list through Microsoft Graph: creates the
registration (or finds one named `NAPT`; use `--name` or `--client-id` to
target another), adds the redirect URIs and the application + delegated
permissions, creates the service principal, and grants admin consent.
It then remembers the tenant and client ID, so the next sign-in needs only
`napt auth login`.

The registration is stamped in its **Internal notes** (Branding &
properties) with a provenance line such as
`napt/v1 spec=1 version=0.10.0 provisioned=2026-08-18`; any notes an
administrator adds below it are preserved.
Re-running is safe: NAPT compares the registration against what the
installed version needs and adds only what is missing.
After upgrading NAPT, re-run `napt auth setup` to add any new permission.
A registration that matches by name but carries no stamp (one made in the
portal, for example) is not touched until you pass `--adopt`, which adds
NAPT's redirect URIs, Graph permissions, and admin consent to it and
stamps it; nothing existing is ever removed.
Naming the registration explicitly with `--client-id` counts as that
consent.

Add `--federated-issuer` and `--federated-subject` to also create the
federated credential for OIDC CI/CD (below) in the same
run; the values come from your CI platform's OIDC documentation.
`--federated-audience` (default `api://AzureADTokenExchange`) and
`--federated-name` (default derived from the subject) override the
credential's audience and name.
The administrator sign-in uses the Microsoft Graph Command Line Tools app
(the same one `Connect-MgGraph` uses); NAPT does not store that account or
its tokens, though your browser may keep its own sign-in.
If your tenant blocks that app, `--print-only` prints the portal checklist
with the exact values for someone to click through instead.

**Developer setup:**

Sign in once; the client and tenant IDs are remembered for later logins:

```bash
napt auth login --tenant-id "<Directory (tenant) ID>" --client-id "<Application (client) ID>"
```

On Windows this opens the OS account picker (Web Account Manager),
signing you in with your work account, honoring device-based Conditional
Access, and keeping the refresh token device-bound.
Elsewhere, or with `--no-broker`, it opens your browser.
The broker needs an interactive Windows session: from a scheduled task,
service, `runas`, or SSH session, use a service principal or OIDC instead.
Tokens are cached in the OS credential store (DPAPI, Keychain, or
libsecret) and refreshed silently until the session expires or is revoked.
The remembered tenants and the cache live under `%LOCALAPPDATA%\napt`
(Windows), `~/Library/Application Support/napt` (macOS), or
`$XDG_CONFIG_HOME/napt` falling back to `~/.config/napt` (Linux); set
`NAPT_USER_DIR` to relocate them.
The `AZURE_*` environment variables play no part in interactive sign-in;
they are how CI/CD supplies a credential (below), and when they are set
they take precedence over your session.

Check what you are holding at any time:

```console
$ napt auth status
Method:      interactive (broker)
Account:     admin@contoso.com
Tenant:      00000000-0000-0000-0000-000000000000
Client ID:   11111111-1111-1111-1111-111111111111
Expires:     2026-08-16T19:04:11+00:00
Permissions: DeviceManagementApps.ReadWrite.All, Group.Read.All

Known tenants:
  * Contoso (contoso.com)
      Account:   admin@contoso.com
      Tenant ID: 00000000-0000-0000-0000-000000000000
      Client ID: 11111111-1111-1111-1111-111111111111
    Contoso Dev (contosodev.onmicrosoft.com)
      Account:   (signed out)
      Tenant ID: 22222222-2222-2222-2222-222222222222
      Client ID: 33333333-3333-3333-3333-333333333333
  (* = active; switch with 'napt auth login --tenant-id <id or domain>')
```

The tenant's default domain and display name are looked up once at login
through the delegated `User.Read` permission, which new app registrations
carry by default.
Without it the tenant is listed as `(name unknown)`; sign-in itself is
unaffected.
`napt auth status` exits 1 when no credential is available or a required
permission is missing, and names the missing permission.
For an interactive session, everything shown comes from the sign-in itself.
A service principal's sign-in does not report its permissions, so NAPT reads
them from the token.
If the permissions cannot be determined, they are listed as `(unknown)` with a
warning, and the command exits 0.
`napt auth logout` signs out of the active tenant (`--all` for every tenant);
the IDs stay remembered.

**Multiple tenants:**

Sign in to each tenant once with its own client ID.
NAPT remembers every tenant you have signed in to and which one is active;
`napt auth status` lists them.
Switch by passing only the tenant ID (or its default domain, once known),
with no prompt as long as that tenant's session is still valid:

```bash
napt auth login --tenant-id "<prod tenant ID>" --client-id "<prod client ID>"   # first time
napt auth login --tenant-id contosodev.onmicrosoft.com                           # switch back, silent
```

**CI/CD setup, OIDC federation (recommended):**

No secret to store or rotate.
Create a federated credential on the app registration that trusts your CI
platform's OIDC issuer for the workflow that runs NAPT.
Scope it to a deployment environment rather than a branch, so only the
jobs that declare that environment (the ones that touch Intune) can
obtain tokens; merges to `main` stay gated by your branch protection and
PR review as usual.
For GitHub Actions and an environment named `intune`:

```bash
napt auth setup --tenant-id "<Directory (tenant) ID>" \
  --federated-issuer https://token.actions.githubusercontent.com \
  --federated-subject "repo:owner@<owner id>/name@<repository id>:environment:intune"
```

Use the subject your repository actually emits.
GitHub's immutable format above embeds the owner and repository IDs so a
renamed or recreated repository cannot inherit the trust; repositories
created or renamed after 2026-07-15 emit it by default, older ones until
opted in emit `repo:owner/name:environment:intune`.
See
[Migrate GitHub Actions federated credentials to immutable subjects](https://learn.microsoft.com/en-us/entra/workload-id/workload-identities-github-immutable-subjects)
and GitHub's OIDC reference for the IDs and the opt-in.
Other platforms use their own subject format (see their OIDC
documentation); by hand, the same values go under **Certificates & secrets**
→ **Federated credentials** → **Add credential** → **Other issuer**.
Then sign in with `azure/login` before NAPT runs:

```yaml
permissions:
  id-token: write
  contents: read

jobs:
  upload:
    runs-on: ubuntu-latest
    environment: intune
    steps:
      - uses: azure/login@v2
        with:
          client-id: ${{ secrets.AZURE_CLIENT_ID }}
          tenant-id: ${{ secrets.AZURE_TENANT_ID }}
          allow-no-subscriptions: true
      - run: napt upload recipes/Google/chrome.yaml
```

`azure/login` exchanges the workflow's OIDC token for an Azure CLI session;
NAPT then obtains its Graph token from that session (`AzureCliCredential`),
so the job needs no `AZURE_*` variables at all.

**CI/CD setup, client secret:**

Create a client secret under **Certificates & secrets** → **New client secret**.
Set all three environment variables as pipeline secrets:

```bash
AZURE_CLIENT_ID="<Application (client) ID>"
AZURE_CLIENT_SECRET="<client secret value>"
AZURE_TENANT_ID="<Directory (tenant) ID>"
```

A certificate works the same way with `AZURE_CLIENT_CERTIFICATE_PATH`
instead of `AZURE_CLIENT_SECRET`.

### Directory structure

After a complete workflow, the project holds:

```
cache/
  ├── psadt/
  │   └── 4.1.7/                           # PSADT template, downloaded by napt build
  └── intunewin/
      └── <version>/                       # IntuneWinAppUtil.exe, downloaded by napt package

icons/
  └── google-chrome.png                   # Extracted by napt build, read by napt upload

downloads/
  └── google-chrome/
      ├── .download.json                   # What the last discover run resolved
      └── 142.0.7444.163/
          └── googlechromestandaloneenterprise64.msi

builds/
  └── google-chrome/
      └── 142.0.7444.163/
          ├── packagefiles/                # PSADT package contents
          │   ├── PSAppDeployToolkit/      # PSADT module (from template)
          │   ├── PSAppDeployToolkit.Extensions/
          │   ├── Assets/                  # Custom branding (if configured)
          │   ├── Config/
          │   ├── Strings/
          │   ├── Files/                   # Installer copied here
          │   │   └── googlechromestandaloneenterprise64.msi
          │   ├── SupportFiles/            # Empty (for additional files)
          │   ├── Invoke-AppDeployToolkit.ps1  # Generated script
          │   └── Invoke-AppDeployToolkit.exe  # From template
          ├── Google-Chrome_142.0.7444.163-Detection.ps1
          ├── Google-Chrome_142.0.7444.163-Requirements.ps1
          └── build-manifest.json              # Installer hash and metadata

packages/
  └── google-chrome/
      └── 142.0.7444.163/                              # One version kept at a time
          ├── Invoke-AppDeployToolkit.intunewin        # Encrypted package
          ├── Google-Chrome_142.0.7444.163-Detection.ps1    # Copied by napt package
          ├── Google-Chrome_142.0.7444.163-Requirements.ps1 # Copied by napt package
          └── build-manifest.json                      # Copied by napt package; read by napt upload

state/
  ├── deployment/
  │   └── google-chrome.json              # Deployment state (authoritative)
  └── plans/
      └── google-chrome.json              # Promotion plan, written by napt promote plan
```

## Commands reference

> **Tip:** All commands support `--help` (or `-h`) for detailed usage,
> options, and examples.

### napt init

Initializes a new NAPT project.
Creates `recipes/`, `defaults/org.yaml`, `defaults/vendors/`, and
`state/deployment/`.
Existing files are preserved by default; use `--force` to back up and
overwrite.

```bash
napt init [DIRECTORY] [OPTIONS]
```

### napt validate

Validates recipe syntax and configuration without making network calls.
Checks the effective configuration (`defaults/org.yaml`, vendor defaults,
parent, recipe): YAML syntax, required fields, strategy configuration, the
type, allowed values, and range of every documented field, and that every
`${VAR}` a recipe sends is declared under `secrets` and bound to the request
host.
A key that no section documents is a warning naming the closest known key,
so a misspelled field is reported instead of silently taking its default.
Given a directory, checks every recipe under it and reports two files that
resolve to the same id.
Build-time requirements such as the EXE `intune.detection` fields surface at
`napt build`, and it does not check that URLs are reachable or files can be
downloaded.

```bash
napt validate recipes/Google/chrome.yaml [OPTIONS]
napt validate recipes/ [OPTIONS]
```

### napt discover

Discovers the latest version and downloads the installer, skipping the
download when the installer has not changed.
See [Discovery process](#discovery-process-napt-discover) and
[Skipping downloads](#skipping-downloads).

```bash
napt discover recipes/Google/chrome.yaml [OPTIONS]
```

### napt build

Builds a PSADT package from a recipe and the downloaded installer.
See [Build process](#build-process-napt-build).

```bash
napt build recipes/Google/chrome.yaml [OPTIONS]
```

### napt package

Creates a `.intunewin` package for a recipe's build.
Without `--version`, packages the build of the release recorded in deployment
state, or the only build when none is recorded.
See [Package process](#package-process-napt-package).

```bash
napt package recipes/Google/chrome.yaml [OPTIONS]
napt package recipes/Google/chrome.yaml --version 130.0.6723.116
```

### napt promote

Plans and applies ring-based promotion of published apps.
`promote plan` computes which releases are ready to move through the
deployment rings (per `deployment.rings`) and writes one plan file per app
with work (see [Promotion plan files](#promotion-plan-files)).
It is read-only unless `--reconcile` is passed.

`promote apply` executes the plans against Intune: assigns install
entries, promotes releases through rings, unassigns displaced releases,
and retires them per `deployment.retain_versions`.
It consumes only the plan files of the recipes it was given; a recipe
without a plan file has nothing to apply, and plan files for other apps are
left untouched.
Each app is an independent unit: one app's failure, whether a plan file that
cannot be loaded, a Graph error, an unresolvable group, or a state file that
cannot be written, keeps its plan file for retry and never blocks the others.
Stale or already-applied actions are skipped with a warning, so re-running
after a partial failure is safe.
Assignments NAPT does not manage (admin-made groups, all-device targets,
exclusions) are always preserved.

Both commands report **assignment drift**: every discrepancy between what
deployment state says should be assigned and what Intune actually has.
That covers removed or changed NAPT assignments, unrecorded or foreign
assignments on NAPT-managed apps, releases missing from the tenant, stamped
apps no state file references, and stamped apps with no recipe.
Stamped apps with no recipe are reported only when the run covers a recipes
directory; a run over one recipe file leaves the other apps' entries alone.
An assignment NAPT has no record of making is classified by evidence: one
that matches a currently configured target is reported as *unrecorded* (a
lost apply writeback, which a later apply converges, or an admin pre-empting
configured policy), while one matching no configured target is reported as
*unexpected* (typically admin-made).
Drift is warned about and never corrected.
Apply checks automatically; plan checks with `--check-drift` (which needs
Graph credentials; without the flag, plan stays fully offline).

Both commands also **validate plan groups**.
Authenticated plan runs (`--check-drift` or `--reconcile`) resolve every
group named in the computed plan and fail, writing no plan files, when one
does not resolve, so a plan with a group typo never becomes a reviewable
promotion PR.
Apply preflights each app's actions the same way before executing any of
them, so an unresolvable group fails that app with zero tenant mutations
instead of stranding a half-applied plan; fix the configuration and re-plan.
A dead group referenced only by stale or already-applied actions never
blocks an app, so re-running after a partial failure stays safe.
Offline plans skip validation (warning when they produce actions), and the
apply preflight backstops whatever they produce.

Both commands also recover **lost publication writebacks**: when an upload
succeeded but the state commit recording it never landed (a CI push rejected
by branch protection, a crashed runner), the tenant holds a fully published
release that state still lists as pending.
Recovery re-derives the published record from the same provenance-stamp
evidence idempotent upload uses, and only when every entry of the release
has committed content; a partially published release is warned about
instead, since only a publish re-run can finish it.
Apply reconciles automatically; plan reconciles with `--reconcile` (which
needs Graph credentials and, unlike the rest of plan, writes deployment
state).
In `plan --reconcile`, reconciliation runs before planning, so a recovered
release is promotable in the same run; in apply, the plan files were
computed earlier, so a recovered release waits for the next plan run.

```bash
napt promote plan [RECIPE_OR_DIR] [OPTIONS]
napt promote plan --check-drift --reconcile
napt promote apply [RECIPE_OR_DIR] [OPTIONS]
napt promote apply --plan-file state/plans/<id>.json
```

For the full review-gated CI setup (publish PRs, promotion PRs, and
writeback commits) see
[Automate NAPT with GitHub Actions](common-tasks.md#automate-napt-with-github-actions).

### napt status

Shows deployment state across all apps: published version, pending
release, and which version holds each ring.
`--format json` for scripting.
The state directory comes from the recipes' `directories.state` setting,
the same one the pipeline wrote to; `--state-dir` overrides it.

```bash
napt status [RECIPE_OR_DIR] [OPTIONS]
```

A pending release whose version is lower than the published one is marked
`[DOWNGRADE]` in the table and `"pending_is_downgrade": true` in the JSON.
See [Downgrades](#downgrades).

### napt upload

Uploads the `.intunewin` package of the recorded release to Microsoft Intune
via the Graph API.
Uses the CI/CD environment credential when set, otherwise the session from
`napt auth login`.
See [Upload process](#upload-process-napt-upload).

```bash
napt upload recipes/Google/chrome.yaml [OPTIONS]
```

### napt auth

Manages the credential NAPT uses for Intune.
See [Authentication](#authentication).

```bash
napt auth setup --tenant-id ID [OPTIONS]
napt auth login [--tenant-id ID] [--client-id ID] [--no-broker]
napt auth status
napt auth logout [--all]
```

### napt upstream

Imports recipes from other git repositories as pinned copies, each with an
override you edit.
See [Upstream recipes](#upstream-recipes).

```bash
napt upstream add URL --path PATH [--path PATH ...] [--ref REF] [--dest DIR]
    [--id ID] [--exclude GLOB ...] [--dry-run]
napt upstream remove PATH [--delete-override]
napt upstream check [PATH ...] [--format text|json] [--exit-code]
napt upstream update [PATH ...] [--format text|json] [--force]
```

### Output modes

| Flag | What it shows |
|------|---------------|
| (none) | Clean output with step indicators (e.g., `[1/4]`) and progress |
| `--verbose` or `-v` | All of the above, plus HTTP requests/responses, file operations, SHA-256 hashes, and configuration loading |
| `--debug` or `-d` | All verbose output, plus full YAML config dumps (org/vendor/recipe/merged), backend selection details, and raw API responses |

Use `--verbose` for normal troubleshooting and `--debug` when you need to see
exactly what NAPT is doing internally.

## Discovery strategies

### Available strategies

| Strategy | Version source | Use case | How "unchanged" is detected |
|----------|---------------|----------|-----------------------------|
| **api_github** | Latest release tag | GitHub-hosted releases | Same version as last run (and the file agreed) |
| **api_json** | JSON API | REST APIs with metadata | Same version as last run (and the file agreed) |
| **url_download** | File metadata | Fixed URLs, MSI or MSIX installers | HTTP conditional request (ETag) |
| **web_scrape** | Download page | Vendors without APIs | Same version as last run (and the file agreed) |

> **Note:** For configuration examples and field documentation for each
> strategy, see [Recipe Reference](recipe-reference.md).

### Decision guide

```mermaid
flowchart TD
    Start{JSON API for<br/>version/download?}
    Start -->|Yes| JSON[api_json<br/>Version from the API]
    Start -->|No| GitHub{Published via<br/>GitHub releases?}
    GitHub -->|Yes| GHRelease[api_github<br/>Version from the release tag]
    GitHub -->|No| DirectURL{Fixed/stable<br/>download URL?}
    DirectURL -->|Yes| Static[url_download<br/>Asks the server via ETag]
    DirectURL -->|No| Scrape[web_scrape<br/>Scrape vendor page for link]
```

## Recipe basics

A recipe is a YAML file that says how to discover, download, and package one
application: a discovery strategy, PSADT scripts and variables, and optional
Intune settings.
Every field is documented in the [Recipe Reference](recipe-reference.md);
worked examples for each strategy are in [Common Tasks](common-tasks.md).

## State management & downloads

NAPT keeps files in two places:

- **The downloads folder** (`downloads/<app_id>/<version>/`) - The installers
  themselves.
  Disposable: deleting it costs one full re-download per app, unless the
  vendor no longer serves a pending release's installer (see
  [Automate NAPT with GitHub Actions](common-tasks.md#automate-napt-with-github-actions)
  for why the installer cache steps matter).
  Safe to gitignore.
- **Deployment state** (`state/deployment/<app_id>.json`) - The authoritative
  per-app record of what NAPT has published to Intune (`published`) and what
  is awaiting publication (`pending`).
  Not regenerable.
  Written deterministically (fixed reading-order keys, no write-time
  timestamps), so unchanged state produces byte-identical files and clean
  diffs.
  Commit these files to version control if you want an auditable record or a
  PR-based review workflow.

### Skipping downloads

`napt discover` avoids downloading an installer it already has, which matters
most for CI/CD running frequent scheduled checks.
The downloads folder is the only thing it consults, so restoring that folder
between runs (for example with `actions/cache`) is all a pipeline needs to do.

How the check works depends on the discovery strategy:

```mermaid
flowchart TD
    Start([napt discover]) --> Strategy{Strategy Type?}

    Strategy -->|Version-First<br/>api_github, api_json, web_scrape| CheckVersion[Check Version via API/Page]
    Strategy -->|File-First<br/>url_download| HaveFile{Same URL, and file<br/>still on disk?}

    CheckVersion --> SameVersion{Same version and<br/>link as last run?}
    SameVersion -->|Yes, and it matched<br/>the file's version| Skip1([Skip download<br/>Use that file])
    SameVersion -->|Same version, but the<br/>file disagreed or the<br/>link changed| CheckETag
    SameVersion -->|No| Download1[Download File]

    HaveFile -->|Yes| CheckETag[Conditional request<br/>with saved ETag]
    HaveFile -->|No| Download2[Download File]
    CheckETag --> ETagResponse{Server<br/>Response?}
    ETagResponse -->|304 Not Modified| Skip2([Skip download<br/>Use that file])
    ETagResponse -->|200 OK Changed| Download2

    Download1 --> ReadVersion[Read version<br/>MSI/MSIX: from the file<br/>EXE: reported]
    Download2 --> ReadVersion
    ReadVersion --> Pending[Record pending release]
    Skip1 --> Pending
    Skip2 --> Pending
    Pending --> Ready([Ready for napt build])
```

Every download writes `downloads/<app_id>/.download.json`, which records what
that run resolved: the URL, the version the strategy reported, the server's
`ETag` and `Last-Modified`, and the installer's own version, filename, and
hash.
The file is a hint, not a record: if it is missing or unreadable, NAPT
downloads the full file and writes a new one.

**Version-first strategies** (api_github, api_json, web_scrape) learn a
version before downloading.
When it is the same version the last run reported, from the same link, and
the installer's own version agreed (see
[The installer's version is the version](#the-installers-version-is-the-version)),
the installer on disk is reused without a request.
The link is compared without its query string, where some vendor pages put
a token that changes on every visit.
A different link at the same version (a switched asset, a re-published
release) is checked with a conditional request instead, the way
`url_download` works.

**url_download** cannot know the version without the file, so it asks the
server whether the file changed.
The next run sends the recorded `ETag` (or `Last-Modified` when there is
none) back as a conditional request; a `304 Not Modified` answer reuses the
installer.
Some servers ignore conditional requests and answer `200` carrying the same
`ETag` they were sent (Zoom's download CDN does); NAPT treats that as not
modified too and closes the connection before reading the body.
The values are only sent while the URL is unchanged and that installer is
still on disk; a changed URL means a full download.

Before any reuse, the installer on disk is checked against the hash the
sidecar recorded; a file that no longer matches is downloaded again.
A download that reports the same version as a file already on disk but has
different bytes (a vendor re-releasing a version under one filename) takes
the filename, and the previous file is kept beside it with its hash in the
name, so a release built from it can still be rebuilt.

### The installer's version is the version

The version a page or API reports is only the trigger for a download.
Once the file is on disk, an MSI or MSIX installer reports its own version,
and that is what NAPT records: it names the download folder, becomes the
pending release, and later names the build and package folders, fills
`{{discovered_version}}`, and is the version the detection script compares
against on a device.
An EXE carries no readable version, so for it the reported version is used
as is.

When the two differ only in format (`4.41.106` against `4.41.106.0`),
discover notes it in its log and treats them as the same version, because a
device would too.

A real disagreement (the page says 2.1, the file is 2.0) means the vendor is
serving an older file than it advertises, or the recipe's `version_pattern`
captured the wrong value.
The recorded release is truthful either way: 2.0 is what gets recorded.
Discover also stops trusting the page's version as proof that nothing
changed, since it was already wrong about this file once.
Every run logs a warning naming both values and asks the server whether the
file changed, using the saved `ETag`; a `304 Not Modified` reuses the file, a
`200` fetches whatever the server now serves.
A server that sends no `ETag` or `Last-Modified` gets a full download each run
instead.
Once the page's version and the file's agree again, the request-free skip
returns.
If the warning never goes away, the recipe's `version_pattern` is the likely
cause.

**A version that goes down** (a vendor pulling a release) is handled like any
other change: the older version gets its own folder and its own download.
NAPT never relabels an installer it already has.

### Downgrades

NAPT treats a release as new when its installer differs from the published
one, whichever direction the version moved.
When a vendor replaces `2.0.0` with `1.9.0`, `napt discover` records `1.9.0`
as the pending release like any other, and nothing is published until you
approve it.

NAPT labels it:

- `napt discover` logs a warning that the pending release is lower than the
  published one.
- `napt status` marks the app `[DOWNGRADE]` (`"pending_is_downgrade": true`
  in JSON).
- The
  [reference discover workflow](common-tasks.md#workflow-1-discover-opens-publish-prs)
  reads that field and opens the PR as
  `Publish <Name> 1.9.0 (downgrade from 2.0.0)` with a warning at the top of
  the body.

The label is worked out each time from the two versions in deployment state;
it is not stored.

**Publishing a downgrade does not roll devices back** with the default
`intune.detection.exact_match: false`.
Detection and requirements scripts then treat "this version or higher" as
installed, so a device already on `2.0.0` reports the app as installed and is
left alone.
Only new installs receive `1.9.0`.
To move existing devices down, uninstall the newer version first.
With `exact_match: true`, detection tests for the exact version, so a device
on `2.0.0` reports `1.9.0` as not installed and a required install
assignment installs `1.9.0` over it.

**How versions are ordered:** NAPT uses the same comparison as the detection
script on the device, so the label means "devices on the published version
will not take this".
Each `.` or `-` separated part contributes its leading digits, and a part with
no leading digits counts as 0.
A prerelease tag is therefore not ranked (`1.0-rc1` equals `1.0`); capture
only the numeric version in the recipe's `version_pattern`.
A version must also start with a digit (see
[Discovery process](#discovery-process-napt-discover)).

### Deployment state

Each app gets its own file, `state/deployment/<app_id>.json`, so concurrent
changes to different apps never conflict and each file's diff is scoped to
one app.
Every file carries a `schemaVersion` (currently 1); NAPT refuses files
whose schemaVersion is missing or unsupported.
A file names its app once at the top with `app_id` (which must match the
filename; a copied or renamed file is rejected) and the recipe's display
`name` (refreshed on every save), then holds five sections:

- `published` - The release currently in Intune, with its SHA-256 hash and
  Intune app IDs.
  Null until the first upload.
  Publishing uploads the release without assigning it; `napt promote`
  deploys it through the rings afterwards.
- `install_assigned` - The release the install entry is currently assigned
  to (the result of a promotion plan's `assign` action).
- `pending` - The discovered release awaiting publication (version, download
  URL, SHA-256 hash).
  A single slot: a newer discovery replaces an unpublished candidate (newest
  wins), and discovering the already-published release clears it.
  Identity is the SHA-256 hash, so a vendor re-release of the same version
  with a different binary counts as new.
- `rings` - Which version currently holds each deployment ring, with the
  timestamp it entered (written by `napt promote apply`).
- `retained` - Displaced versions kept in Intune for rollback per
  `deployment.retain_versions` (written by `napt promote apply`).

Keys follow reading order (lifecycle order at the top level, `version`
first and hashes last inside blocks) because these files are what a
publish PR diff shows its reviewer.

`napt discover --stateless` neither reads nor writes deployment state, so no
pending release is recorded (useful for one-off checks); installers already
in the downloads folder are still reused.

### Promotion plan files

`napt promote plan` evaluates ring eligibility as a pure function of
deployment state, configuration, and the clock, and writes the result as
one file per app: `state/plans/<app-id>.json`.
A plan file names its app once at the top and lists actions of two
types, one per Intune entry: `promote` moves a release one ring forward
(`from_ring: null` marks a first rollout into the first ring), and
`assign` points new installs at the release.
Every action opens with a plain-English `summary` and carries the
details behind it (the entry touched, the version it displaces, bake
timestamps) so the file diff reads on its own in review:

```json
{
  "schemaVersion": 1,
  "app_id": "google-chrome",
  "name": "Google Chrome",
  "actions": [
    {
      "summary": "Promote 140.0.7339.128 from pilot to production, displacing 139.0.7258.155; it has held pilot since 2026-07-14 (threshold: 2 days).",
      "type": "promote",
      "entry": "update",
      "version": "140.0.7339.128",
      "displaces": "139.0.7258.155",
      "from_ring": "pilot",
      "from_ring_entered_at": "2026-07-14T07:12:03+00:00",
      "promote_after_days": 2,
      "ring": "production",
      "groups": ["Production Devices"],
      "sha256": "6ff02fd8a4..."
    }
  ]
}
```

An app's plan file exists exactly when that app has eligible actions: a
plan run that finds nothing for an app removes its stale plan file.
Each file's git status is therefore the per-app CI signal that a
promotion review is needed; there are no special exit codes (`napt` exits
0 on success, 1 on error, and 2 on a usage error).
Plan output is deterministic, so re-running plan against unchanged state
produces byte-identical files.
`napt promote apply` executes each plan as an allowlist (entries that no
longer validate against current state are skipped, never improvised) and
removes each file after its app applies fully.
Given one recipe, it consumes only that app's plan file.
A plan file that is corrupt, carries an action that no longer has the shape
shown above, or has a name that disagrees with its `app_id` is rejected:
that app is reported as failed, its file is kept, and the other apps apply.
A reshaped or corrupt file's message says to re-run `napt promote plan`; a
name mismatch says to fix whichever of the two is wrong.
A `--plan-file` path that does not exist stops the run before anything is
applied, since that file was named on the command line.
To hold one app's promotions during review, delete its plan file; the
other apps' plans are unaffected, and the next plan run re-proposes
whatever is still eligible.

## Configuration layers

NAPT layers configuration so you don't repeat settings across recipes.
All defaults live in code; configuration files are optional layers on top.

### How configuration works

```
Code defaults (always complete)     <- baseline, ships with napt
    |
defaults/org.yaml                   <- organization defaults (optional; nearest
    |                                  one found walking up from the recipe)
defaults/vendors/<Vendor>.yaml      <- vendor defaults (optional)
    |
parent recipe                       <- named by the recipe's parent field (optional)
    |
recipe.yaml                         <- the app itself, wins over everything
```

- Missing fields always fall back to code defaults.
- Any setting can be set at any layer: org, vendor, parent, or recipe, except
  `secrets`, which is honored from `defaults/org.yaml` only (see
  [Secrets configuration](recipe-reference.md#secrets-configuration)).
- Dicts merge key by key; lists and scalars replace the value beneath them,
  so a recipe that sets `deployment.rings` replaces the whole list.

### The configuration layers

1. **Organization defaults** (`defaults/org.yaml`) - Base settings for all
   apps.
   Optional; only needed if you want to customize settings organization-wide.
   Contains PSADT, Intune, deployment, directory, and secrets settings.
   NAPT finds the `defaults/` folder by walking up from the recipe's folder
   to the nearest `defaults/org.yaml`.

2. **Vendor defaults** (`defaults/vendors/<Vendor>.yaml`) - Vendor-specific
   settings.
   Optional; the vendor is the name of the recipe's parent directory.
   Loaded only when `defaults/org.yaml` exists (it may contain just
   `apiVersion: napt/v1`); without it, vendor files are silently ignored.

3. **Parent recipe** (the `parent` field) - Another recipe merged beneath this
   one: a local parent such as `recipe-bases/chromium-family.yaml`, or the
   pinned copy that `napt upstream add` writes (see
   [Upstream recipes](#upstream-recipes)).
   A recipe that declares `parent` is an override, whichever kind of
   parent it names.
   Optional; lets several recipes share a base without repeating it.
   A parent cannot declare its own parent.
   The parent lives outside `recipes/` (for example in `recipe-bases/`), and
   each child sets its own `name` and `id` and replaces the app's plain
   recipe; see
   [Share a local base recipe between apps](common-tasks.md#share-a-local-base-recipe-between-apps).
   See [parent](recipe-reference.md#parent) for the field and the file naming
   convention.

4. **Recipe configuration** (`recipes/<Vendor>/<app>.yaml`) - App-specific
   settings.
   Always required; defines the specific app and wins over every other layer.

### Example

```yaml
# defaults/org.yaml
apiVersion: napt/v1
psadt:
  release: "latest"
  app_vars:
    AppVendor: "Unknown"
```

```yaml
# defaults/vendors/Google.yaml
psadt:
  app_vars:
    AppVendor: "Google LLC"
```

```yaml
# recipes/Google/chrome.yaml
apiVersion: napt/v1
name: "Google Chrome"
id: "google-chrome"
discovery:
  strategy: url_download
  url: "https://dl.google.com/..."
psadt:
  release: "4.1.7"   # overrides org default of "latest" for this recipe only
# AppVendor will be "Google LLC" (from vendor defaults)
```

### Directory flag defaults

All directory flags follow the same pattern: CLI flag overrides config;
config overrides the built-in default.

Each command reads from the previous command's output directory and writes
to its own:

| Command | Flag | Purpose | Config key | Built-in default |
|---------|------|---------|-----------|-----------------|
| `napt discover` | `--output-dir` | Where to save downloaded installers | `directories.discover` | `downloads` |
| `napt discover` | `--state-dir` | Per-app deployment state (`<dir>/deployment/`) | `directories.state` | `state` |
| `napt build` | `--state-dir` | Where to read the release to build (`<dir>/deployment/`) | `directories.state` | `state` |
| `napt package` | `--state-dir` | Where to read the release to package (`<dir>/deployment/`) | `directories.state` | `state` |
| `napt upload` | `--state-dir` | Where to read the release to upload (`<dir>/deployment/`) | `directories.state` | `state` |
| `napt promote` | `--state-dir` | Deployment state and plan files | `directories.state` | `state` |
| `napt status` | `--state-dir` | Deployment state to summarize | `directories.state` | `state` |
| `napt build` | `--downloads-dir` | Where to find the installer | `directories.discover` | `downloads` |
| `napt build` | `--output-dir` | Where to save builds | `directories.build` | `builds` |
| `napt package` | `--builds-dir` | Where to find the build | `directories.build` | `builds` |
| `napt package` | `--output-dir` | Where to save packages | `directories.package` | `packages` |
| `napt upload` | `--packages-dir` | Where to find the package | `directories.package` | `packages` |

`napt status` has no recipe of its own, so it reads `directories.state` from
the first recipe under `recipes/` (or the file or directory you pass it).

Input and output share a config key across adjacent commands:
`discover --output-dir` and `build --downloads-dir` both read from
`directories.discover`, so the output of one is automatically
the input of the next without extra configuration.

Two directories have no CLI flag: `directories.icons` (default `icons`)
holds app icons written by `napt build` and read by `napt upload` (see
[App icons](#app-icons)), and `directories.cache` (default `cache`) holds
the downloaded PSADT releases and `IntuneWinAppUtil.exe` versions.

To change the defaults org-wide, add to `defaults/org.yaml`:

```yaml
directories:
  discover: "artifacts/downloads"  # used by both discover and build
  build: "artifacts/builds"        # used by both build and package
  package: "artifacts/packages"
  icons: "artifacts/icons"         # written by build, read by upload
  state: "deployment-state"        # read by every command that touches state
```

```bash
# Uses config default (or built-in if not configured)
napt discover recipes/Google/chrome.yaml

# Overrides for this run only
napt discover recipes/Google/chrome.yaml --output-dir /tmp/downloads
napt build recipes/Google/chrome.yaml --downloads-dir /tmp/downloads
```

To pin the `IntuneWinAppUtil.exe` release `napt package` uses, see
[`intunewin.release`](recipe-reference.md#intunewinapputil-configuration).

## Upstream recipes

`napt upstream` imports recipes from any git repository, pins each one as
a byte-identical copy, and lets you customize it through an override
without editing the pinned copy.
NAPT never commits, pushes, or opens pull requests; it writes files, and
your pipeline reviews them.

### How an import works

```bash
napt upstream add https://github.com/someorg/napt-recipes.git \
    --path recipes/Google/chrome.yaml
```

1. NAPT fetches the file from the repository's default branch (or `--ref`)
   with the `git` binary, so any host git can reach works and
   authentication is whatever git already has.
2. The file lands byte-identical as the pinned copy under
   `upstream/github.com/someorg/napt-recipes/recipes/Google/chrome.yaml`.
   The directory is the host plus the repository path, so two repositories
   that ship the same recipe path never collide.
3. NAPT writes `recipes/Google/chrome.override.yaml`: a short recipe whose
   `parent` is the pinned copy and which carries the recipe's `name` and
   `id`.
   This is the file every command runs, and the only one you edit.
4. `upstream.yaml` at the project root records the repository URL and ref,
   and for each pinned copy the commit it was taken from, its git blob id,
   and its sha256.
   Each recipe has its own pin, so recipes from one repository can be
   updated one at a time.
   NAPT writes the file; do not edit it by hand.

A directory import (`--path recipes`) takes every `.yaml` and `.yml`
beneath it; `--exclude` globs, matched relative to that directory, leave
files out.
Each override mirrors the part of the upstream path after its last
`recipes/` segment, so `recipes/Google/chrome.yaml` always lands at
`recipes/Google/chrome.override.yaml` however it was selected.
A repository with no `recipes/` folder needs `--dest` to say where the
overrides go.
Nothing is written until every selected recipe has passed validation as the
configuration its override will produce, so one bad recipe aborts the
import with the project untouched.

Re-running a directory import picks up what the publisher added since:
recipes already listed in `upstream.yaml` are skipped and keep their own
pins, only new ones are written, and when nothing is new the lockfile is
untouched and the command reports "Nothing new to import."
Naming a tracked recipe directly is an error that points at
`napt upstream update`, which is what refreshes an existing pinned copy.

### What the override controls

The override wins over the pinned copy on every key, the way a recipe
wins over its parent.
Set a different installer URL, a longer `max_run_time_minutes`, or your own
detection there; the pinned copy stays identical to the upstream recipe
so updates diff cleanly.

Two things come from the override alone:

- **Identity.** `add` copies the upstream recipe's `name` and `id` into
  the override (`--id` picks a different id).
  The pinned copy cannot change them later, so an upstream edit can never
  move your deployment state or Intune apps.
  `add` warns when the id is already used in the project; see
  [id](recipe-reference.md#id) for the convention.
- **Tenant policy.** An upstream recipe may set only app-owned keys:
  `discovery`, the PSADT install and uninstall blocks and app variables,
  Intune detection and descriptive fields.
  Everything else (`deployment`, `directories`, `intune.build_types`,
  `logo_path`, and so on) is dropped before the merge, so `defaults/org.yaml`
  keeps winning without the override restating it.
  Every load prints one `[CONFIG] Ignoring from parent ...` line naming the
  dropped keys, and `add` warns once per recipe.
  The full list is in
  [Shareable recipes](recipe-reference.md#shareable-recipes).

### Trust

`upstream` is a reserved directory name.
Every time a parent under it is loaded, NAPT checks the file against its
`upstream.yaml` entry: an edited pinned copy, one copied in by hand, or a
missing lockfile fails `napt validate` and every other command.
Move local changes into the override instead.
A pinned copy is never run directly; commands point at the override.

The check detects drift, not tampering by someone who can edit both files
in one pull request.
Review changes under `upstream/` and to `upstream.yaml` like any other
recipe change: install blocks are PowerShell that runs on your endpoints.
A CODEOWNERS rule on `upstream/**` and `upstream.yaml` gives those diffs a
named reviewer.

### Checking for and taking upstream changes

```bash
napt upstream check
napt upstream update recipes/Google/chrome.override.yaml
```

`check` asks each repository in `upstream.yaml` for the tip of its ref.
When the tip equals every pinned copy's commit, nothing is fetched and only
the local hashes are verified; otherwise the ref is fetched trees-only once
and each recipe's recorded blob id is compared to the one at its path now.
Each recipe reports one status:

| Status | Meaning | What `update` does |
|--------|---------|--------------------|
| `unchanged` | Same content upstream | Nothing |
| `changed` | Upstream edited the recipe | Rewrites the pinned copy and records its new commit, blob id, and sha256 |
| `missing` | The path is gone upstream | Nothing; git cannot tell a rename from a delete, so you decide |
| `modified-locally` | The pinned copy differs from its lockfile entry | Leaves it and exits 1, unless `--force` overwrites it from upstream |

`update` with no path refreshes every changed recipe; with overrides or
pinned copies as arguments it refreshes those alone, and every other entry
keeps its pin.
A commit elsewhere in the repository is not a change: a recipe's pin
advances only when its own content did.
The override is never touched, so your customizations survive every
update, and the diff you commit is the upstream recipe diff plus one
lockfile entry.
`--format json` prints one object per recipe with the old and new commit
and blob ids for a PR body.
`check` exits 0 when it completed; `--exit-code` makes it exit 1 when
anything is `changed` or `missing`, like `git diff --exit-code`.

Review an update PR as you would any recipe change (see
[Trust](#trust)).
[Workflow 5](common-tasks.md#workflow-5-upstream-update-opens-one-pr-per-changed-recipe)
runs this on a schedule and opens one pull request per changed recipe.

### Removing an import

```bash
napt upstream remove recipes/Google/chrome.override.yaml
```

Deletes the pinned copy and its lockfile entry, the repository's entry
and emptied directories once nothing of it remains, and `upstream.yaml`
itself once no repository remains.
The override is yours, so it stays with its `parent` now dangling; inline
the recipe there or pass `--delete-override`.
Either the override or the pinned copy's path identifies the recipe.

### Credentials for private repositories

NAPT passes your environment to git and adds nothing of its own.
A public repository needs nothing.
A private HTTPS repository needs a credential helper or URL rewrite that
git finds from any directory, because NAPT fetches into a temporary
directory, not your checkout.
On a GitHub-hosted runner, `gh auth setup-git` with a token in `GH_TOKEN`
registers one; the environment form of a URL rewrite needs no file:

```bash
GIT_CONFIG_COUNT=1
GIT_CONFIG_KEY_0=url.https://x-access-token:${TOKEN}@github.com/.insteadOf
GIT_CONFIG_VALUE_0=https://github.com/
```

A private SSH repository needs a deploy key and a pre-trusted host key;
NAPT runs ssh in batch mode, so an untrusted host fails instead of
prompting.
Prompts are disabled everywhere, so a missing credential fails at once
rather than hanging a job.

## Cross-platform support

**NAPT is a Windows tool** for Microsoft Intune packaging.
Develop on any platform, package on Windows.

### Platform compatibility matrix

| Platform | Discover & Download | Build | Package |
|----------|---------------------|-------|---------|
| **Windows** | Yes | Yes | Yes |
| **Linux** | Yes | Yes | No (Windows only) |
| **macOS** | Yes | Yes | No (Windows only) |

### Why Windows for packaging?

The `napt package` command uses Microsoft's
[IntuneWinAppUtil.exe](https://github.com/microsoft/Microsoft-Win32-Content-Prep-Tool),
which is a Windows-only .NET application.

### Mixed platform workflow

To develop on Linux or macOS and package on Windows:

```bash
# On Linux/macOS: Discovery and build
napt discover recipes/Google/chrome.yaml
napt build recipes/Google/chrome.yaml

# Transfer build directory to Windows (e.g., via shared storage)
# On Windows: Package
napt package recipes/Google/chrome.yaml
```

## Best practices

### Recipe organization

Organize recipes by vendor: `recipes/<Vendor>/<app>.yaml`.
NAPT detects the vendor from the recipe's parent directory name and loads
`defaults/vendors/<Vendor>.yaml` if it exists, provided `defaults/org.yaml`
exists too (see [The configuration layers](#the-configuration-layers)).

### Scripting

Commands exit 0 on success, 1 on error, and 2 on a usage error:

```bash
if napt discover recipes/Google/chrome.yaml; then
    napt build recipes/Google/chrome.yaml
fi
```

## Troubleshooting

For discovery failures (unknown strategy, version extraction, rate limits,
network errors, corrupted state) and MSI extraction on Linux/macOS, see
[Troubleshoot discovery failures](common-tasks.md#troubleshoot-discovery-failures).



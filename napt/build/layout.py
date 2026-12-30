# Copyright 2025 Roger Cibrian
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The build folder and what goes into it.

Stages ``builds/<id>/<version>/packagefiles/`` beside its final name and
swaps it in once the build is complete, copies the PSADT template and the
installer into it, applies the brand pack, and writes generated files with
a failure reported by path.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import shutil
from typing import Any

from napt.exceptions import ConfigError, PackagingError
from napt.files import replace_directory
from napt.logging import get_global_logger
from napt.paths import is_safe_path_component


def write_build_file(path: Path, text: str, encoding: str) -> None:
    """Writes a generated build file, reporting a refused write by path.

    Args:
        path: Where to write.
        text: The file's content.
        encoding: Text encoding; generated scripts use
            ``PS_SCRIPT_ENCODING``.

    Raises:
        PackagingError: If the file cannot be written.
    """
    try:
        path.write_text(text, encoding=encoding)
    except OSError as err:
        raise PackagingError(f"Cannot write {path}: {err}") from err


@contextmanager
def build_version_directory(
    base_dir: Path, app_id: str, version: str
) -> Iterator[Path]:
    """Stages ``{base_dir}/{app_id}/{version}/`` and swaps it in on success.

    Yields the ``packagefiles/`` folder of a staging directory beside the
    version directory. The PSADT files packaged into the .intunewin go
    there; detection scripts and the manifest are written as its siblings
    so they stay out of the package. When the block finishes, an earlier
    build of the version is moved aside, the staged one takes its name,
    and the earlier one is deleted, so the version directory never holds
    a half-written or half-deleted build. An error in the block, or an
    earlier build that cannot be moved aside, leaves the earlier build as
    it was and removes the staged one.

    Args:
        base_dir: Base builds directory.
        app_id: Application ID.
        version: Application version.

    Yields:
        The staging ``packagefiles/`` directory to build into.

    Raises:
        PackagingError: If the version cannot be used as a folder name, the
            staging directory cannot be created, or the earlier build cannot
            be moved aside because a file under it is in use.
    """
    logger = get_global_logger()
    # The earlier build is deleted at the end, so whatever names it must
    # never be allowed to point that delete somewhere else.
    if not is_safe_path_component(version):
        raise PackagingError(
            f"Version {version!a} for {app_id} cannot be used as a folder name. "
            "Versions may contain only letters, digits, '.', '-', '_', and '+'."
        )
    version_dir = base_dir / app_id / version
    had_earlier_build = version_dir.exists()
    with replace_directory(version_dir) as staging:
        packagefiles_dir = staging / "packagefiles"
        packagefiles_dir.mkdir()
        logger.verbose("BUILD", f"Staging the build in: {staging}")
        yield packagefiles_dir
    if had_earlier_build:
        logger.info("BUILD", f"Replaced the earlier build of {version}")
    logger.verbose("BUILD", f"Build directory: {version_dir / 'packagefiles'}")


def copy_psadt_template(psadt_cache_dir: Path, build_dir: Path) -> None:
    """Copies the PSADT template from the cache into the build unmodified.

    Copies the entire v4 template structure: PSAppDeployToolkit/ (module),
    Invoke-AppDeployToolkit.exe, Invoke-AppDeployToolkit.ps1 (the template,
    overwritten by the generated script), Assets/, Config/, Strings/,
    Files/, SupportFiles/, and PSAppDeployToolkit.Extensions/.

    Args:
        psadt_cache_dir: Path to cached PSADT version directory (root
            of Template_v4 extraction).
        build_dir: Build directory (packagefiles subdirectory) where PSADT
            should be copied.

    Raises:
        PackagingError: If PSADT cache directory or required files don't
            exist, or the copy fails.
    """
    logger = get_global_logger()
    if not psadt_cache_dir.exists():
        raise PackagingError(f"PSADT cache directory not found: {psadt_cache_dir}")

    logger.verbose("BUILD", f"Copying PSADT template from cache: {psadt_cache_dir}")

    try:
        for item in psadt_cache_dir.iterdir():
            dest = build_dir / item.name
            if item.is_dir():
                shutil.copytree(item, dest)
                logger.verbose("BUILD", f"  Copied directory: {item.name}/")
            else:
                shutil.copy2(item, dest)
                logger.verbose("BUILD", f"  Copied file: {item.name}")
    except OSError as err:
        raise PackagingError(
            f"Cannot copy the PSADT template into {build_dir}: {err}"
        ) from err

    logger.verbose("BUILD", "[OK] PSADT template copied")


def copy_installer(installer_file: Path, build_dir: Path) -> None:
    """Copies the installer to the build's Files/ directory.

    Args:
        installer_file: Path to the installer file.
        build_dir: Build directory (packagefiles subdirectory).

    Raises:
        PackagingError: If the copy fails.
    """
    logger = get_global_logger()
    files_dir = build_dir / "Files"
    dest = files_dir / installer_file.name

    logger.verbose("BUILD", f"Copying installer: {installer_file.name}")

    try:
        shutil.copy2(installer_file, dest)
    except OSError as err:
        raise PackagingError(
            f"Cannot copy installer {installer_file.name} to {files_dir}: {err}"
        ) from err

    logger.verbose("BUILD", "[OK] Installer copied to Files/")


def apply_branding(config: dict[str, Any], build_dir: Path) -> None:
    """Replaces PSADT's default assets with the configured brand pack.

    Each mapping copies the first file matching its ``source`` glob to its
    ``target`` under the build, keeping the source file's extension. A
    mapping whose glob matches nothing leaves the default asset in place.

    Args:
        config: Merged configuration with brand_pack settings.
        build_dir: Build directory (packagefiles subdirectory) containing
            PSAppDeployToolkit/.

    Raises:
        ConfigError: If the configured ``brand_pack.path`` does not exist.
        PackagingError: If a brand asset cannot be copied.
    """
    logger = get_global_logger()
    brand_pack = config["psadt"]["brand_pack"]

    if not brand_pack["path"]:
        logger.verbose("BUILD", "No brand pack configured, using PSADT defaults")
        return

    brand_path = Path(brand_pack["path"])
    if not brand_path.is_dir():
        raise ConfigError(
            f"psadt.brand_pack.path {brand_path} does not exist. Fix the path "
            "or remove the brand pack to build with PSADT's default assets."
        )

    logger.verbose("BUILD", f"Applying branding from: {brand_path}")

    for mapping in brand_pack["mappings"]:
        source_pattern = mapping["source"]
        source_files = list(brand_path.glob(source_pattern))
        if not source_files:
            logger.verbose("BUILD", f"No files match pattern: {source_pattern}")
            continue

        # The target is written without an extension; the source's is kept.
        source_file = source_files[0]
        target = build_dir / mapping["target"]
        target_with_ext = Path(str(target) + source_file.suffix)

        try:
            target_with_ext.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, target_with_ext)
        except OSError as err:
            raise PackagingError(
                f"Cannot copy brand asset {source_file.name} to "
                f"{target_with_ext}: {err}"
            ) from err
        logger.verbose("BUILD", f"  {source_file.name} -> {target_with_ext.name}")

    logger.verbose("BUILD", "[OK] Branding applied")

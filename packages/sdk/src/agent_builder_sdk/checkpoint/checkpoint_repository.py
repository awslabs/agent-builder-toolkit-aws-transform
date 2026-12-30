# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Checkpoint repository for agent state/memory/conversation persistence.
"""

import contextlib
import errno
import json
import logging
import os
import shutil
import tempfile
import time
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Optional

from agent_builder_sdk.agent_state.agent_state import IAgentState
from agent_builder_sdk.agentic_framework.api_model import CategoryType
from agent_builder_sdk.agentic_framework.artifact_store import ArtifactStore
from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.agentic_framework.common import calculate_digest
from agent_builder_sdk.env_var import (
    MAX_ALLOWED_CHECKPOINTS,
    get_agent_context_from_env,
    get_max_checkpoints,
)
from agent_builder_sdk.server.server_models import AgentRuntimeContext
from agent_builder_types.type_defs import ArtifactTypeDef

logger = logging.getLogger(__name__)

# Absolute bound on pagination; 100 pages x 100 per page is a generous ceiling.
_MAX_LIST_CHECKPOINT_PAGES = 100

# ListArtifacts accepts maxResults from 1 to 100.
_MAX_LIST_PAGE_SIZE = 100

# Multi-checkpoint artifacts carry their write time (ns) in the label, so checkpoints
# that share an artifactCreatedTimestamp still order by recency.
_CHECKPOINT_LABEL_PREFIX = "checkpoint-time-ns-"

# Restore stages inside the destination under this prefix, so every rename stays on one
# filesystem. Entries with the prefix are never moved or placed by a restore or zipped into a
# checkpoint.
_RESTORE_WORK_PREFIX = ".checkpoint-restore-"

# Rename failures (cross-device, permission, mount point) that fall back to extracting
# over the existing files.
_IN_PLACE_RESTORE_ERRNOS = {errno.EXDEV, errno.EACCES, errno.EPERM, errno.EBUSY}

# A directory that accepts no new entry.
_NO_NEW_ENTRY_ERRNOS = {errno.EACCES, errno.EPERM, errno.EROFS}


def _raise_unless_removed(error: OSError) -> None:
    """os.walk error hook: skip a directory that was removed or replaced, raise other errors."""
    if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
        raise error


def _members_to_restore(zip_file: zipfile.ZipFile) -> dict[tuple[str, ...], zipfile.ZipInfo]:
    """ZIP entries by path parts, cleaned as ZipFile.extract does, without restore work dirs."""
    members = {}
    for info in zip_file.infolist():
        parts = tuple(part for part in info.filename.split("/") if part not in ("", ".", ".."))
        if parts and not any(part.startswith(_RESTORE_WORK_PREFIX) for part in parts):
            members[parts] = info
    return members


def _overwrite(path: Path, data: bytes) -> None:
    """Write over a file; its blocks are kept, so its old content still fits if this fails."""
    with open(path, "r+b") as file:
        file.write(data)
        file.truncate()


class CheckpointRepository:
    """Manages agent checkpointing operations."""

    def __init__(
        self,
        workspace_id: str,
        job_id: str,
        agent_instance_id: str,
        checkpoint_location: Optional[str] = None,
        client=None,
        auto_check_state_object: Optional[bool] = False,
        max_checkpoints: Optional[int] = None,
    ):
        """Initialize CheckpointRepository."""
        self.workspace_id = workspace_id
        self.job_id = job_id
        self.agent_instance_id = agent_instance_id
        self.checkpoint_location = checkpoint_location or self._get_default_location()
        self.auto_check_state_object = auto_check_state_object
        if max_checkpoints is not None and max_checkpoints > MAX_ALLOWED_CHECKPOINTS:
            logger.warning(
                f"max_checkpoints={max_checkpoints} exceeds the maximum of "
                f"{MAX_ALLOWED_CHECKPOINTS}; clamping to {MAX_ALLOWED_CHECKPOINTS}"
            )
            max_checkpoints = MAX_ALLOWED_CHECKPOINTS
        self.max_checkpoints = max_checkpoints
        # Opt-in: retain up to N checkpoints instead of overwriting a single one.
        self.multi_checkpoint_enabled = max_checkpoints is not None and max_checkpoints > 1
        # Only set True after restore_if_available() observes remote state (restored
        # or confirmed empty). Stays False if the list/download fails — e.g. when
        # the auth-credential update races startup restore — so CheckpointManager
        # can refuse to overwrite remote state with a possibly-empty local copy.
        self._restore_verified = False
        self.artifact_store = ArtifactStore(
            workspace_id=workspace_id,
            job_id=job_id,
            agent_instance_id=agent_instance_id,
            client=client,
        )

    @property
    def is_restore_verified(self) -> bool:
        """Whether a restore has been verified (successful restore or confirmed empty)."""
        return self._restore_verified

    def _get_default_location(self) -> str:
        """Get default checkpoint location."""
        return "/tmp/agent_state"

    def _copy_state_to_location(
        self, state: IAgentState, location: Optional[str] = None
    ) -> Optional[str]:
        """
        Serializes IAgentState object to bytes and writes to specified location.

        Args:
            state: The agent state object to serialize
            location: File path to write to. If None, generates default path.

        Returns:
            The file path if successful, None otherwise.
        """
        try:
            source_path = location or self.checkpoint_location
            logger.info(f"Copying files to location : {source_path}")

            # Convert to JSON bytes
            state_dict = state.to_dict()
            json_bytes = json.dumps(state_dict, indent=2).encode("utf-8")

            with open(source_path, "wb") as f:
                f.write(json_bytes)

            return source_path

        except Exception as e:
            print(f"Error copying state to location: {e}")
            return None

    def create_checkpoint(
        self, location: Optional[str] = None, agent_state: Optional[IAgentState] = None
    ) -> Optional[str]:
        """Create new checkpoint - only when none exists."""
        try:
            if self.auto_check_state_object:
                assert agent_state is not None
                self._copy_state_to_location(agent_state, location)
            source_path = location or self.checkpoint_location
            logger.info(f"Creating checkpoint from {source_path}")

            # Create ZIP from source path
            zip_content = self._create_zip_from_path(source_path)
            if zip_content is None:
                logger.info("No files to checkpoint, skipping artifact creation")
                return None

            # Calculate digest
            digest = calculate_digest(zip_content)

            # Wall clock: a backwards clock step between two checkpoints that share a
            # created timestamp could misorder them.
            label = None
            if self.multi_checkpoint_enabled:
                label = f"{_CHECKPOINT_LABEL_PREFIX}{time.time_ns()}"

            # Upload checkpoint with artifact_type
            artifact_id = self.artifact_store.upload_artifact(
                content=zip_content,
                digest=digest,
                category_type="STATE",
                file_type="ZIP",
                label=label,
            )
            if artifact_id:
                logger.info(f"Checkpoint created with artifactId: {artifact_id}")
                return artifact_id
            else:
                logger.warning("Checkpoint creation failed")
                return None
        except Exception:
            logger.exception(f"Failed to create checkpoint from {source_path}")
            raise

    def update_checkpoint(
        self, existing_checkpoint: ArtifactTypeDef | None = None, location: Optional[str] = None
    ) -> bool:
        """Update existing checkpoint - override current one."""
        try:
            source_path = location or self.checkpoint_location
            logger.info(f"Updating checkpoint from {source_path}")

            # Get existing checkpoint if not provided
            if existing_checkpoint is None:
                checkpoints = self.list_checkpoint(limit=1)
                if not checkpoints:
                    logger.warning("No existing checkpoint to update")
                    return False
                existing_checkpoint = checkpoints[0]

            existing_artifact_id = existing_checkpoint["artifactId"]

            # Create ZIP from source path
            zip_content = self._create_zip_from_path(source_path)
            if zip_content is None:
                logger.info("No files to checkpoint, skipping update")
                return False

            # Calculate digest
            digest = calculate_digest(zip_content)

            # Update checkpoint with existing artifact_id
            response = self.artifact_store.upload_artifact(
                content=zip_content, digest=digest, artifact_id=existing_artifact_id
            )

            success = response is not None
            logger.info(f"Checkpoint update {'succeeded' if success else 'failed'}")
            return success

        except Exception:
            logger.exception(f"Failed to update checkpoint from {source_path}")
            raise

    def retrieve_checkpoint(self, destination_path: str, artifact_id: Optional[str] = None) -> None:
        """Download and extract checkpoint."""
        try:
            logger.info(f"Retrieving checkpoint to {destination_path}")

            if artifact_id is None:
                newest = self._newest_checkpoint()
                if newest is None:
                    logger.info("No checkpoint available to retrieve")
                    return
                artifact_id = newest["artifactId"]

            # Download to temporary file
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=True) as temp_file:
                temp_zip_path = temp_file.name
                self.artifact_store.download_artifact(artifact_id, temp_zip_path)
                self._extract_zip_to_path(temp_zip_path, destination_path)

            logger.info(f"Checkpoint retrieved to {destination_path}")

        except Exception:
            logger.exception(f"Failed to retrieve checkpoint to {destination_path}")
            raise

    def _checkpoint_recency_key(self, artifact: ArtifactTypeDef) -> tuple:
        # Created timestamp first; checkpoints sharing it order by the write stamp in
        # their label (multi mode), then artifactId so the order is total.
        created = artifact.get("artifactCreatedTimestamp")
        timestamp = created.timestamp() if created is not None else float("-inf")
        label = artifact.get("artifactLabel") or ""
        stamp = label.removeprefix(_CHECKPOINT_LABEL_PREFIX)
        written_ns = (
            int(stamp) if label.startswith(_CHECKPOINT_LABEL_PREFIX) and stamp.isdecimal() else -1
        )
        return (timestamp, written_ns, artifact.get("artifactId", ""))

    def _select_checkpoint(self, checkpoints: list[ArtifactTypeDef]) -> ArtifactTypeDef:
        return max(checkpoints, key=self._checkpoint_recency_key)

    def _newest_checkpoint(self) -> Optional[ArtifactTypeDef]:
        """The checkpoint a restore uses, or None when there is none."""
        if self.multi_checkpoint_enabled:
            # Checkpoints written close together can share a created timestamp and come
            # back in either order, so rank the retained window instead of one item.
            checkpoints = self.list_restorable_checkpoints()
        else:
            checkpoints = self.list_checkpoint(limit=1)
        return checkpoints[0] if checkpoints else None

    def save_multi_checkpoint(self) -> bool:
        """Append a new checkpoint rather than overwriting the previous one."""
        # No per-artifact delete API; checkpoints beyond max_checkpoints stop being
        # surfaced by list_restorable_checkpoints and remain until their artifactExpiryTimestamp.
        artifact_id = self.create_checkpoint()
        return artifact_id is not None

    def list_restorable_checkpoints(self) -> list[ArtifactTypeDef]:
        """Newest checkpoints first, capped at max_checkpoints.

        Checkpoints that share a created timestamp are ordered by the write time
        recorded in their label, then by artifactId.
        """
        checkpoints = self.list_checkpoint(limit=self.max_checkpoints)
        checkpoints.sort(key=self._checkpoint_recency_key, reverse=True)
        return checkpoints

    def restore_checkpoint(self, artifact_id: str, destination_path: Optional[str] = None) -> None:
        """Restore a specific past checkpoint by artifact id.

        Replaces the files only; it does not rebuild a running agent, queue or response store.
        If the directory is read-only or an entry in it cannot be moved, the checkpoint is
        extracted over the existing files and files that are not in it remain. If one of
        them cannot be written, it raises and changes none.
        """
        restorable = {c["artifactId"] for c in self.list_restorable_checkpoints()}
        if artifact_id not in restorable:
            raise ValueError(f"{artifact_id} is not a restorable checkpoint for this agent")
        self.retrieve_checkpoint(destination_path or self.checkpoint_location, artifact_id)
        self._restore_verified = True

    def list_checkpoint(self, limit: Optional[int] = None) -> list[ArtifactTypeDef]:
        """STATE checkpoint artifacts for this agent, newest first.

        A page may hold fewer items than requested even when more exist, so this
        keeps paging until limit is met or there is no nextToken. Each page asks for
        at most 100 items, so a larger limit takes more than one request.
        """
        try:
            page_size = None if limit is None else min(limit, _MAX_LIST_PAGE_SIZE)
            artifacts: list[ArtifactTypeDef] = []
            next_token: Optional[str] = None
            for _ in range(_MAX_LIST_CHECKPOINT_PAGES):
                response = self.artifact_store.list_artifacts(
                    self.agent_instance_id,
                    CategoryType.STATE,
                    next_token=next_token,
                    max_results=page_size,
                )
                artifacts.extend(response.get("artifacts", []))
                next_token = response.get("nextToken")
                if limit is not None and len(artifacts) >= limit:
                    artifacts = artifacts[:limit]
                    break
                if not next_token:
                    break
            else:
                logger.error(
                    "list_checkpoint hit page cap %d with more pages remaining; the newest "
                    "checkpoint may be missing",
                    _MAX_LIST_CHECKPOINT_PAGES,
                )
            logger.info(f"Found {len(artifacts)} checkpoint artifacts")
            return artifacts
        except Exception:
            logger.exception(f"Failed to list checkpoints for agent {self.agent_instance_id}")
            raise

    def _create_zip_from_path(self, source_path: str) -> bytes | None:
        """Create ZIP content from source path. Returns None if no files to checkpoint."""
        source = Path(source_path)

        # Check if path exists and has content
        if not source.exists():
            logger.warning(f"Source path does not exist, skipping checkpoint: {source_path}")
            return None

        if source.is_file():
            # Single file exists
            wall_start = time.perf_counter()
            cpu_start = time.thread_time()
            input_bytes = source.stat().st_size
            zip_buffer = BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
                zip_file.write(source, source.name)
            zip_content = zip_buffer.getvalue()
            size_kb = len(zip_content) / 1024
            logger.info(
                f"Created checkpoint ZIP from file: {size_kb:.2f} KB "
                f"(input: {input_bytes / 1024:.2f} KB, 1 file, "
                f"wall: {time.perf_counter() - wall_start:.3f}s, "
                f"cpu: {time.thread_time() - cpu_start:.3f}s)"
            )
            return zip_content

        elif source.is_dir():
            wall_start = time.perf_counter()
            cpu_start = time.thread_time()

            # Single walk: collect files + empty dirs and compute input size. Writers keep
            # running during a checkpoint, so a file or directory can vanish (e.g. a temp
            # file renamed into place) before it is read; such entries are skipped, not
            # fatal (Path.rglob raises for a removed directory on Python 3.11). Any other
            # listing error is fatal: a ZIP without that subtree would delete it on restore.
            files: list[Path] = []
            empty_dirs: list[Path] = []
            input_bytes = 0
            skipped = 0
            for root, dirs, names in os.walk(source, onerror=_raise_unless_removed):
                dirs[:] = [d for d in dirs if not d.startswith(_RESTORE_WORK_PREFIX)]
                names = [n for n in names if not n.startswith(_RESTORE_WORK_PREFIX)]
                for file_path in (Path(root, name) for name in dirs + names):
                    try:
                        if file_path.is_file():
                            input_bytes += file_path.stat().st_size
                            files.append(file_path)
                        elif file_path.is_dir() and not any(file_path.iterdir()):
                            # Only add empty directories (non-empty ones are implicitly
                            # created by their files).
                            empty_dirs.append(file_path)
                    except (FileNotFoundError, NotADirectoryError):
                        skipped += 1

            if not files:
                logger.warning(
                    f"Directory exists but contains no files, skipping checkpoint: {source_path}"
                )
                return None

            # Directory has files, create zip
            zip_buffer = BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
                for file_path in files:
                    try:
                        zip_file.write(file_path, file_path.relative_to(source))
                    except (FileNotFoundError, NotADirectoryError):
                        skipped += 1
                # Read from the zip: a file replaced by a directory is stored as a directory.
                written = sum(not entry.is_dir() for entry in zip_file.infolist())
                for dir_path in empty_dirs:
                    zip_file.writestr(str(dir_path.relative_to(source)) + "/", "")
            if not written:
                # Restoring an empty zip would clear the folder, so keep the last checkpoint.
                logger.warning(
                    f"All {len(files)} files were gone before they were zipped, "
                    f"skipping checkpoint: {source_path}"
                )
                return None
            zip_content = zip_buffer.getvalue()
            size_kb = len(zip_content) / 1024
            logger.info(
                f"Created checkpoint ZIP from directory: {size_kb:.2f} KB "
                f"(input: {input_bytes / 1024:.2f} KB, {written} files, {skipped} skipped, "
                f"wall: {time.perf_counter() - wall_start:.3f}s, "
                f"cpu: {time.thread_time() - cpu_start:.3f}s)"
            )
            return zip_content

        else:
            logger.warning(
                f"Source path is neither file nor directory, skipping checkpoint: {source_path}"
            )
            return None

    def _extract_zip_to_path(self, zip_file_path: str, destination_path: str) -> None:
        """Extract ZIP into destination, replacing its contents so it matches the checkpoint.

        Existing entries move to a backup and the extracted ones move in. If a move
        fails, the entries already moved are put back. If the destination is read-only
        or entries can't be renamed at all (cross-device, permission, mount point), the
        ZIP is extracted over the existing files instead, which leaves files absent from
        the checkpoint in place (see ``_extract_over_existing``).

        Entries that cannot be put back stay in a backup directory inside the destination.
        The next restore that completes the swap removes it; one that fails or extracts
        in place does not. If the process is killed during the swap, the next
        ``restore_if_available`` puts the entries back first. Restores into one destination
        must not run concurrently. An entry that a writer recreates during a failed swap is
        removed by the put-back.
        """
        destination = Path(destination_path)
        destination.mkdir(parents=True, exist_ok=True)
        work_dir: Optional[Path] = None
        scratch: list[Path] = []
        backed_up: list[str] = []
        placed: list[str] = []
        try:
            # Raises on a read-only destination; its subdirectories may still be writable.
            work_dir = Path(tempfile.mkdtemp(dir=destination, prefix=_RESTORE_WORK_PREFIX))
            staged = work_dir / "staged"
            backup = work_dir / "backup"
            staged.mkdir()
            backup.mkdir()
            with zipfile.ZipFile(zip_file_path, "r") as zip_file:
                zip_file.extractall(staged, _members_to_restore(zip_file).values())
            for entry in list(destination.iterdir()):
                if entry.name.startswith(_RESTORE_WORK_PREFIX):
                    scratch.append(entry)
                else:
                    os.replace(entry, backup / entry.name)
                    backed_up.append(entry.name)
            # os.replace raises on a non-empty name collision instead of nesting into it
            for entry in list(staged.iterdir()):
                os.replace(entry, destination / entry.name)
                placed.append(entry.name)
        except Exception as e:
            if work_dir is not None:
                backup = work_dir / "backup"
                if not self._undo_restore_swap(destination, backup, backed_up, placed):
                    # Only the backup holds files that exist nowhere else.
                    self._remove_restore_work_dir(work_dir / "staged")
                    logger.error(
                        f"Restore failed and could not put back all files; kept in {backup}"
                    )
                    raise
                self._remove_restore_work_dir(work_dir)
            if not (isinstance(e, OSError) and e.errno in _IN_PLACE_RESTORE_ERRNOS):
                raise
            logger.warning(f"Cannot swap {destination} ({e}); extracting over existing files")
            self._extract_over_existing(zip_file_path, destination)
            return
        # The swap replaced every entry, so this work dir and the backups kept by earlier
        # failed restores hold only superseded files. Rename this backup first: a kill during
        # the removal must not look like an interrupted swap.
        os.replace(backup, work_dir / "superseded")
        for path in scratch:
            self._remove_restore_work_dir(path)

    def _extract_over_existing(self, zip_file_path: str, destination: Path) -> None:
        """Replace the files that differ from the checkpoint; other files stay.

        Every changed file is staged in a work dir beside it before the first live file
        changes, so a damaged ZIP, a full disk or a target that cannot be written raises with
        all live files unchanged. A symlink is replaced, never followed. A file in a directory
        that accepts no new entry is overwritten; if that fails, its old content is written back.
        """
        work_dirs: dict[Path, Path] = {}  # live directory -> the work dir in it
        moves: dict[Path, bool] = {}  # live path -> whether it can be overwritten instead
        overwrites: dict[Path, tuple[bytes, bytes]] = {}  # live path -> (new, old)
        undo: list[tuple[Path, bytes]] = []
        try:
            with zipfile.ZipFile(zip_file_path, "r") as zip_file:
                for parts, info in _members_to_restore(zip_file).items():
                    data = b"" if info.is_dir() else zip_file.read(info)
                    # Stop at the first path that is not a real directory: a missing one and a
                    # symlink are staged with everything below them.
                    live, rest = destination / parts[0], parts[1:]
                    while rest and live.is_dir() and not live.is_symlink():
                        live, rest = live / rest[0], rest[1:]
                    old: Optional[bytes] = None
                    overwritable = False
                    if live.exists() and not live.is_symlink():
                        if live.is_dir():
                            if info.is_dir():
                                continue
                            raise IsADirectoryError(
                                errno.EISDIR, os.strerror(errno.EISDIR), str(live)
                            )
                        if rest or info.is_dir():
                            raise NotADirectoryError(
                                errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(live)
                            )
                        if live.is_file():
                            with contextlib.suppress(PermissionError):
                                old = live.read_bytes()
                            if old == data:
                                continue
                            try:
                                open(live, "r+b").close()
                                overwritable = True
                            except OSError as e:
                                # A read-only mount or an immutable file: a rename fails too.
                                if e.errno in (errno.EROFS, errno.EPERM):
                                    raise
                    try:
                        if live.parent not in work_dirs:
                            work_dirs[live.parent] = Path(
                                tempfile.mkdtemp(dir=live.parent, prefix=_RESTORE_WORK_PREFIX)
                            )
                    except OSError as e:
                        if old is None or not overwritable or e.errno not in _NO_NEW_ENTRY_ERRNOS:
                            raise
                        overwrites[live] = (data, old)
                        continue
                    staged = work_dirs[live.parent].joinpath(live.name, *rest)
                    if info.is_dir():
                        staged.mkdir(parents=True, exist_ok=True)
                    else:
                        staged.parent.mkdir(parents=True, exist_ok=True)
                        staged.write_bytes(data)
                        if live.is_file() and not live.is_symlink():
                            shutil.copymode(live, staged)
                    moves[live] = overwritable

            for live, (data, old) in overwrites.items():
                undo.append((live, old))
                _overwrite(live, data)
            # Paths that only a rename can replace go first, while a failure changes the least.
            for live in sorted(moves, key=lambda path: moves[path]):
                staged = work_dirs[live.parent] / live.name
                if live.is_symlink() and staged.is_dir():
                    live.unlink()  # a directory cannot be renamed over a symlink
                try:
                    os.replace(staged, live)
                except OSError as e:
                    # For example a mounted file: it can be written but not renamed over.
                    if not moves[live] or e.errno not in _IN_PLACE_RESTORE_ERRNOS:
                        raise
                    undo.append((live, live.read_bytes()))
                    _overwrite(live, staged.read_bytes())
        except Exception:
            for live, old in undo:
                try:
                    _overwrite(live, old)
                except OSError as e:
                    logger.error(f"Could not write back the old content of {live}: {e}")
            raise
        finally:
            for work_dir in work_dirs.values():
                self._remove_restore_work_dir(work_dir)

    def _undo_interrupted_restore(self) -> None:
        """Put back the files of a restore whose process was killed during the swap.

        Only such a restore leaves both ``staged`` and ``backup`` in its work dir. Entries
        that it added and that did not exist before stay. If an entry cannot be put back, the
        backup is kept but later starts leave it alone: the agent may write newer files.
        """
        destination = Path(self.checkpoint_location)
        for staged in list(destination.glob(f"{_RESTORE_WORK_PREFIX}*/staged")):
            backup = staged.with_name("backup")
            if not backup.is_dir():
                continue
            logger.warning(f"Putting back the files of an interrupted restore from {backup}")
            names = [entry.name for entry in backup.iterdir()]
            if self._undo_restore_swap(destination, backup, names, []):
                self._remove_restore_work_dir(staged.parent)
            else:
                self._remove_restore_work_dir(staged)
                logger.error(f"Could not put back all files; kept in {backup}")

    def _remove_restore_work_dir(self, path: Path) -> None:
        """Remove a restore work dir; log a warning with the cause if any of it remains.

        A backed-up tree can hold directories without write permission, so a failed
        removal is retried once after every directory under ``path`` is set to mode 0700.
        """
        try:
            shutil.rmtree(path)
        except OSError:
            # Top-down: each directory is made listable before os.walk descends into it.
            # A chmod that fails surfaces as the error of the second removal.
            for root, dirs, _ in os.walk(path):
                for name in dirs:
                    subdir = os.path.join(root, name)
                    if not os.path.islink(subdir):
                        with contextlib.suppress(OSError):
                            os.chmod(subdir, 0o700)
            try:
                shutil.rmtree(path)
            except OSError as e:
                logger.warning(f"Could not remove restore work directory {path}: {e}")

    def _undo_restore_swap(
        self, destination: Path, backup: Path, backed_up: list[str], placed: list[str]
    ) -> bool:
        """Clear the placed and backed-up names, then move the backed-up entries back.

        A backed-up name can exist again when a writer recreated it during the swap; it
        is removed so the put-back cannot fail on a non-empty directory. Returns True if
        every removal and every move worked.
        """
        ok = True
        for name in dict.fromkeys(placed + backed_up):
            path = destination / name
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError as e:
                logger.error(f"Could not remove {path} to undo the restore: {e}")
                ok = False
        for name in backed_up:
            try:
                os.replace(backup / name, destination / name)
            except OSError as e:
                logger.error(f"Could not put back {name} from {backup}: {e}")
                ok = False
        return ok

    def restore_if_available(self) -> bool:
        """Restore checkpoint if available, return True if restored."""
        try:
            # Before the list call: if that fails, the agent runs on the files that are here.
            self._undo_interrupted_restore()
            newest = self._newest_checkpoint()
            if newest:
                self.retrieve_checkpoint(self.checkpoint_location, artifact_id=newest["artifactId"])
                self._restore_verified = True
                logger.info(f"Checkpoint restored to {self.checkpoint_location}")
                return True
            else:
                self._restore_verified = True
                logger.info("No checkpoint available to restore")
                return False
        except Exception:
            logger.warning("Failed to restore checkpoint:", exc_info=True)
            return False


def create_checkpoint_repository(
    checkpoint_location: Optional[str], context: Optional[AgentRuntimeContext] = None
) -> CheckpointRepository:
    """Create CheckpointRepository from environment variables."""
    if context is None:
        # TODO: remove this tweak when we remove get_agent_context_from_env()
        # Convert AgenticApiRequestContext to AgentRuntimeContext
        env_context = get_agent_context_from_env()
        context = AgentRuntimeContext(
            workspace_id=env_context.workspace_id,
            job_id=env_context.job_id,
            agent_instance_id=env_context.agent_instance_id,
            initial_auth_token=env_context.authorization_token,
        )

    client = get_agentic_api_client()

    return CheckpointRepository(
        workspace_id=context.workspace_id,
        job_id=context.job_id,
        agent_instance_id=context.agent_instance_id,
        checkpoint_location=checkpoint_location,
        client=client,
        max_checkpoints=get_max_checkpoints(),
    )

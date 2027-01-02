# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Checkpoint management for agent state/memory/conversation persistence.
"""

import asyncio
import logging
import threading
from typing import Optional

from agent_builder_sdk.checkpoint.checkpoint_repository import CheckpointRepository
from agent_builder_sdk.checkpoint.checkpoint_triggers import (
    CheckpointTrigger,
    ConversationTurnTrigger,
)

logger = logging.getLogger(__name__)

# Attempts made for one requested checkpoint. Bounded, so a checkpoint that cannot succeed
# (for example, restore never verified) is not retried on every background tick.
REQUEST_ATTEMPTS = 3


class CheckpointManager:
    """Manages checkpoint operations based on triggers."""

    def __init__(self, checkpoint_repository: CheckpointRepository, trigger: CheckpointTrigger):
        self.checkpoint_repository = checkpoint_repository
        self.trigger = trigger
        # Tracks whether we've already retried restore after an unverified startup,
        # so a persistently failing restore doesn't retry on every checkpoint tick.
        self._late_restore_attempted = False
        # Serializes checkpoint execution across threads. attempt_checkpoint()
        # now runs on a worker thread (asyncio.to_thread) while force_checkpoint()
        # can run from other callers (for example at shutdown); without this lock both could
        # observe an empty list_checkpoint() and each create_checkpoint(), yielding
        # duplicate checkpoint artifacts.
        self._checkpoint_lock = threading.Lock()
        # Attempts left for a requested checkpoint. Guarded by its own lock, which is never
        # held during checkpoint I/O, so a request does not wait behind a running upload.
        self._requested_attempts = 0
        self._request_lock = threading.Lock()

    def request_checkpoint(self) -> None:
        """Make the next ``attempt_checkpoint`` take a checkpoint whatever the trigger says.

        Only records the request: it does no I/O and is safe to call from the event loop or any
        thread. An attempt that fails is repeated by the following ``attempt_checkpoint`` calls,
        ``REQUEST_ATTEMPTS`` attempts in all.
        """
        with self._request_lock:
            self._requested_attempts = REQUEST_ATTEMPTS

    def _keep_failed_request(self, requested: int) -> None:
        """Leave a failed request the attempts it has left; a newer request keeps its own."""
        with self._request_lock:
            self._requested_attempts = max(self._requested_attempts, requested - 1)

    def _execute_checkpoint(self) -> bool:
        """Execute checkpoint creation/update logic."""
        with self._checkpoint_lock:
            return self._execute_checkpoint_locked()

    def _execute_checkpoint_locked(self) -> bool:
        """Execute checkpoint creation/update logic. Caller must hold the lock."""
        # Guard against overwriting remote state when startup restore never succeeded.
        # During container startup the initial restore can race the auth-credential
        # update and fail; without this guard the next checkpoint would clobber the
        # existing good remote checkpoint with empty local state. We retry restore
        # once here, and refuse to write if it still hasn't been verified.
        if not self.checkpoint_repository.is_restore_verified:
            if not self._late_restore_attempted:
                self._late_restore_attempted = True
                try:
                    self.checkpoint_repository.restore_if_available()
                except Exception:
                    logger.warning("Late restore attempt failed:", exc_info=True)
                if not self.checkpoint_repository.is_restore_verified:
                    logger.warning(
                        "Skipping checkpoint: restore never verified, "
                        "refusing to overwrite remote state"
                    )
                    return False
            else:
                logger.warning(
                    "Skipping checkpoint: restore never verified and "
                    "late restore already attempted"
                )
                return False

        if self.checkpoint_repository.multi_checkpoint_enabled:
            return self.checkpoint_repository.save_multi_checkpoint()

        checkpoints = self.checkpoint_repository.list_checkpoint(limit=1)
        if checkpoints:
            success = self.checkpoint_repository.update_checkpoint(
                existing_checkpoint=self.checkpoint_repository._select_checkpoint(checkpoints)
            )
        else:
            artifact_id = self.checkpoint_repository.create_checkpoint()
            success = artifact_id is not None
        return success

    def attempt_checkpoint(self) -> bool:
        """Attempt to create a checkpoint if trigger conditions are met or one was requested."""
        # Taken before the attempt: a request made while it runs is for a later state.
        with self._request_lock:
            requested, self._requested_attempts = self._requested_attempts, 0

        if requested or self.trigger.should_checkpoint():
            try:
                success = self._execute_checkpoint()

                # Reset trigger regardless of success/failure since attempt was made
                self.trigger.reset()

                if success:
                    logger.info("Checkpoint completed successfully")
                else:
                    logger.info("Checkpoint attempt completed but failed")
                    self._keep_failed_request(requested)

                return success

            except Exception:
                logger.warning("Checkpointing error:", exc_info=True)
                self._keep_failed_request(requested)
                return False

        return False

    def force_checkpoint(self) -> bool:
        """Force a checkpoint creation bypassing trigger conditions."""
        try:
            success = self._execute_checkpoint()

            if success:
                logger.info("Force checkpoint completed successfully")
            else:
                logger.error("Force checkpoint failed")

            return success

        except Exception:
            logger.warning("Force checkpoint error:", exc_info=True)
            return False

    def restore_checkpoint(self, artifact_id: str) -> bool:
        """Roll back to a specific checkpoint, serialized against background checkpointing.

        Replaces the files only; it does not rebuild a running agent, queue or response store.
        Replaced files that this checkpoint does not hold are kept in a ``.checkpoint-kept-*``
        folder.
        If the directory is read-only or an entry in it cannot be moved, only the changed files
        are replaced and files that are not in the checkpoint remain; the return value is
        still True. If one of them cannot be replaced, it is False and all live files stay.
        """
        with self._checkpoint_lock:
            try:
                self.checkpoint_repository.restore_checkpoint(artifact_id)
                logger.info(f"Rolled back to checkpoint {artifact_id}")
                return True
            except Exception:
                logger.warning("Checkpoint rollback failed:", exc_info=True)
                return False


class BackgroundCheckpointer:
    """Background checkpointing with runtime configuration."""

    def __init__(self, manager: CheckpointManager, check_interval: int = 60):
        self.manager = manager
        self.check_interval = check_interval
        self.enabled = False
        self.task: Optional[asyncio.Task] = None

    def enable(self) -> None:
        """Enable background checkpointing."""
        if not self.enabled:
            self.enabled = True
            self.task = asyncio.create_task(self._background_loop())
            logger.info("Background checkpointing enabled")

    def disable(self) -> None:
        """Disable background checkpointing."""
        if self.enabled:
            self.enabled = False
            if self.task and not self.task.done():
                self.task.cancel()
                logger.info("Background checkpointing task cancelled")
            logger.info("Background checkpointing disabled")

    async def shutdown(self) -> None:
        """Graceful shutdown without final checkpoint."""
        if self.enabled:
            logger.info("Shutting down background checkpointer...")

            # Disable background processing
            self.disable()

            # Wait for task to complete in 10 seconds
            if self.task and not self.task.done():
                try:
                    await asyncio.wait_for(self.task, timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning("Background checkpointer shutdown timed out")
                except asyncio.CancelledError:
                    pass

    async def _background_loop(self) -> None:
        """Background checkpoint loop."""
        while self.enabled:
            try:
                # Run off the event loop: the ZIP and upload are blocking (#74).
                await asyncio.to_thread(self.manager.attempt_checkpoint)
                # sleep 30s
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.warning("Background checkpoint error:", exc_info=True)

    def increment_conversation_turn(self) -> None:
        """Increment conversation turn if using ConversationTurnTrigger."""

        if isinstance(self.manager.trigger, ConversationTurnTrigger):
            self.manager.trigger.increment_turn()

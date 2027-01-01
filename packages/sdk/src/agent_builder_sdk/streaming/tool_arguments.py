# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What the user sees of a tool call's arguments, on the live stream and in the stored copy."""

import copy
import json
import logging
from typing import Any, Mapping, Optional

from agent_builder_sdk.streaming.config import StreamingConfig

logger = logging.getLogger(__name__)


def has_argument_policy(tool_name: str, cfg: StreamingConfig) -> bool:
    """True when ``shown_arguments`` decides what the user sees of this tool's arguments."""
    return cfg.tool_argument_sanitizer is not None or tool_name in cfg.argument_hidden_tools


def shown_arguments(tool_name: str, arguments: Any, cfg: StreamingConfig) -> Optional[str]:
    """The JSON text to show for one complete call, or None to show only the tool's name.

    ``arguments`` is JSON text (on the stream) or a dict (in the stored message).
    """
    if tool_name in cfg.argument_hidden_tools or not arguments:
        return None
    try:
        # A copy: the dict is the input that the tool is about to run with.
        parsed = json.loads(arguments) if isinstance(arguments, str) else copy.deepcopy(arguments)
        shown = cfg.tool_argument_sanitizer(tool_name, parsed) if parsed else {}
        if not isinstance(shown, Mapping):
            raise TypeError("tool_argument_sanitizer must return a mapping")
        return json.dumps(dict(shown), ensure_ascii=False, sort_keys=True) if shown else None
    except Exception as error:
        # The type only: the message can hold the arguments.
        logger.error("Hiding the arguments of tool %s: %s", tool_name, type(error).__name__)
        return None

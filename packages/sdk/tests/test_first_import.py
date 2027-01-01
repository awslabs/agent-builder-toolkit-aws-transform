# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every SDK module must work as the first SDK import of a process."""

import json
import subprocess
import sys
from pathlib import Path

import agent_builder_sdk

# Dropping only the SDK modules between imports keeps the third-party packages loaded, so one
# child process can check all modules in seconds.
CHECK = """
import importlib, json, sys

failed = {}
for name in json.loads(sys.argv[1]):
    for loaded in [m for m in sys.modules if m.split(".")[0] == "agent_builder_sdk"]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except Exception as e:
        failed[name] = repr(e)
print(json.dumps(failed))
"""


def _sdk_modules() -> list[str]:
    root = Path(agent_builder_sdk.__file__).parent
    paths = (path.relative_to(root.parent).with_suffix("") for path in root.rglob("*.py"))
    return sorted(".".join(path.parts).removesuffix(".__init__") for path in paths)


def test_every_module_can_be_the_first_import():
    modules = _sdk_modules()
    assert "agent_builder_sdk.task" in modules

    result = subprocess.run(
        [sys.executable, "-c", CHECK, json.dumps(modules)], capture_output=True, text=True
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == {}


def test_send_message_output_is_still_importable_from_common_types():
    from agent_builder_sdk.custom_types import common_types, response_types

    assert common_types.SendMessageOutput is response_types.SendMessageOutput
    assert not hasattr(common_types, "NoSuchName")

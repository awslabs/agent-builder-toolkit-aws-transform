#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Generate type stubs for the TransformAgenticService from its service-2.json model.

Usage:
    python scripts/generate_stubs.py [--model PATH_TO_SERVICE_2_JSON] [--validate]

Requirements:
    pip install mypy-boto3-builder==7.26.1 boto3==1.42.95 botocore==1.42.95 \
        black==26.12.0 isort==9.0.2
    (another version writes different stubs)

What it does:
    1. Copies the service model into a temp dir that botocore searches first
    2. Runs mypy-boto3-builder to generate type stubs
    3. Copies generated stubs into src/agent_builder_types/

Flags:
    --model     Path to service-2.json (default: the model bundled with packages/sdk)
    --validate  Only validate that current stubs match what would be generated (exit 1 if different)
"""

import argparse
import atexit
import difflib
import json
import os
import shutil
import site
import subprocess
import sys
import tempfile
from pathlib import Path

SERVICE_NAME = "transformagenticservice"
API_VERSION = "2018-05-10"
PACKAGE_MODULE = "agent_builder_types"
DEFAULT_MODEL = os.path.join(
    os.path.dirname(__file__), "..", "..", "sdk", "src", "agent_builder_sdk",
    "botocore_models", SERVICE_NAME, API_VERSION, "service-2.json"
)

# Files to copy from generated output to our package
STUB_FILES = [
    "__init__.py",
    "__init__.pyi",
    "client.py",
    "client.pyi",
    "literals.py",
    "literals.pyi",
    "paginator.py",
    "paginator.pyi",
    "type_defs.py",
    "type_defs.pyi",
]


# The SDK bundles no paginators-1.json. This input keeps the paginator types that the
# package already exports, so that importing them does not start to fail.
PAGINATED_OPERATIONS = {
    "ListAgentInstances": "agentInstanceSummaries",
    "ListArtifacts": "artifacts",
    "ListHitlTasks": "hitlTasks",
    "ListJobPlanSteps": "steps",
}


def write_model(model_path: Path, data_dir: Path) -> None:
    """Write the service model and its paginators in botocore's data dir layout."""
    target = data_dir / SERVICE_NAME / API_VERSION
    target.mkdir(parents=True)
    shutil.copy2(model_path, target / "service-2.json")
    pagination = {
        operation: {
            "input_token": "nextToken",
            "output_token": "nextToken",
            "limit_key": "maxResults",
            "result_key": result_key,
        }
        for operation, result_key in PAGINATED_OPERATIONS.items()
    }
    (target / "paginators-1.json").write_text(json.dumps({"pagination": pagination}))


def generate(model_path: Path) -> Path:
    """Run mypy-boto3-builder and return path to generated module dir."""
    output_dir = Path(tempfile.mkdtemp(prefix="types-gen-"))
    atexit.register(shutil.rmtree, output_dir, ignore_errors=True)
    data_dir = output_dir / "botocore-data"
    write_model(model_path, data_dir)

    # Find mypy_boto3_builder — prefer the installed command, fall back to python -m
    builder_cmd = shutil.which("mypy_boto3_builder")
    if builder_cmd:
        cmd = [builder_cmd]
    else:
        cmd = [sys.executable, "-m", "mypy_boto3_builder"]

    # The stubs list every service botocore finds, so an empty HOME keeps the models in
    # the caller's ~/.aws/models out of them. The caller's AWS settings go too, since a
    # profile cannot be found there. PYTHONUSERBASE still finds a `pip install --user`.
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env |= {
        "AWS_DATA_PATH": str(data_dir),
        "HOME": str(output_dir),
        "PYTHONUSERBASE": site.getuserbase(),
    }
    result = subprocess.run(
        cmd + [
            str(output_dir),
            "--product",
            "boto3-services",
            "-s",
            SERVICE_NAME,
            "--no-smart-version",
            "-b",
            "1.0.0",
        ],
        capture_output=True,
        text=True,
        env=env,
    )

    if result.returncode != 0:
        print(f"mypy-boto3-builder failed:\n{result.stderr}", file=sys.stderr)
        sys.exit(1)

    generated_module = (
        output_dir
        / f"mypy_boto3_{SERVICE_NAME}_package"
        / f"mypy_boto3_{SERVICE_NAME}"
    )

    if not generated_module.exists():
        print(
            f"Expected output not found: {generated_module}", file=sys.stderr
        )
        sys.exit(1)

    return generated_module


COPYRIGHT_HEADER = """\
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""


def rewrite_imports(content: str) -> str:
    """Rewrite generated import paths to match our package structure."""
    content = content.replace(
        f"mypy_boto3_{SERVICE_NAME}", PACKAGE_MODULE
    )
    # Add copyright header if not present
    if not content.startswith("# Copyright"):
        content = COPYRIGHT_HEADER + content
    return content


def copy_stubs(generated_module: Path, target_dir: Path) -> None:
    """Copy and rewrite generated stubs into the package source."""
    for filename in STUB_FILES:
        src = generated_module / filename
        dst = target_dir / filename
        if src.exists():
            content = src.read_text()
            content = rewrite_imports(content)
            dst.write_text(content)
            print(f"  Updated: {filename}")
        else:
            print(f"  Skipped (not generated): {filename}")


def validate_stubs(generated_module: Path, target_dir: Path) -> bool:
    """Compare generated stubs against current stubs. Returns True if matching."""
    all_match = True
    for filename in STUB_FILES:
        src = generated_module / filename
        dst = target_dir / filename
        if not src.exists():
            continue
        if not dst.exists():
            print(f"  MISSING: {filename}")
            all_match = False
            continue

        generated_content = rewrite_imports(src.read_text())
        current_content = dst.read_text()

        if generated_content != current_content:
            print(f"  DIFFERS: {filename}")
            diff = difflib.unified_diff(
                current_content.splitlines(keepends=True),
                generated_content.splitlines(keepends=True),
                fromfile=f"current/{filename}",
                tofile=f"generated/{filename}",
                n=3,
            )
            # Show first 30 lines of diff
            for i, line in enumerate(diff):
                if i >= 30:
                    print("    ... (truncated)")
                    break
                print(f"    {line}", end="")
            all_match = False
        else:
            print(f"  OK: {filename}")

    return all_match


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        type=Path,
        default=Path(DEFAULT_MODEL),
        help=f"Path to service-2.json (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Only validate current stubs match generated output",
    )
    args = parser.parse_args()

    if not args.model.exists():
        print(f"Service model not found: {args.model}", file=sys.stderr)
        sys.exit(1)

    # Verify service name in model
    with open(args.model) as f:
        model = json.load(f)
    endpoint_prefix = model["metadata"].get("endpointPrefix", "")
    if endpoint_prefix != SERVICE_NAME:
        print(
            f"Warning: model endpointPrefix is '{endpoint_prefix}', "
            f"expected '{SERVICE_NAME}'",
            file=sys.stderr,
        )

    print(f"Service: {model['metadata']['serviceFullName']}")
    print(f"Operations: {len(model['operations'])}, Shapes: {len(model['shapes'])}")
    print()

    # Generate
    print("Generating stubs...")
    generated_module = generate(args.model)

    # Target directory
    package_root = Path(__file__).parent.parent
    target_dir = package_root / "src" / PACKAGE_MODULE

    if args.validate:
        print("\nValidating against current stubs:")
        if validate_stubs(generated_module, target_dir):
            print("\nAll stubs match.")
            sys.exit(0)
        else:
            print("\nStubs are out of date. Run without --validate to regenerate.")
            sys.exit(1)
    else:
        print(f"\nCopying stubs to {target_dir}:")
        copy_stubs(generated_module, target_dir)
        print("\nDone. Review changes with: git diff")


if __name__ == "__main__":
    main()

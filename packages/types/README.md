# Agent Builder Types

Type annotations (PEP 561 stubs) for the [boto3](https://pypi.org/project/boto3/) client of the AWS Transform Agentic service.

Install this alongside `boto3` and your type checker (mypy, pyright, Pylance) and IDE will give you full autocomplete and type checking on calls to the AWS Transform Agentic service client — method signatures, request/response shapes, and paginators.

## Installation

```bash
pip install agent-builder-types-aws-transform
```

## Usage

Annotate the client. `boto3.client()` itself returns an untyped client, so the type checker and the IDE need the annotation:

```python
import boto3

from agent_builder_types import TransformAgenticServiceClient
from agent_builder_types.type_defs import GetAgentInstanceResponseTypeDef

client: TransformAgenticServiceClient = boto3.client("transformagenticservice")
response: GetAgentInstanceResponseTypeDef = client.get_agent_instance(...)
```

boto3 does not include the service model; `agent-builder-sdk-aws-transform` does. Its `get_agentic_api_client()` (in `agent_builder_sdk.agentic_framework.client_factory`) loads the model and returns a client that already has this type.

## Regenerating stubs

If the service model (`service-2.json`) is updated, regenerate stubs:

```bash
pip install mypy-boto3-builder==7.26.1 boto3==1.42.95 botocore==1.42.95 black==26.12.0 isort==9.0.2
python scripts/generate_stubs.py
```

Validate that current stubs match the model (useful in CI):

```bash
python scripts/generate_stubs.py --validate
```

## Requirements

- Python 3.11+
- `boto3 >= 1.28`

## License

Apache-2.0. See [LICENSE](LICENSE.txt) and [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt).

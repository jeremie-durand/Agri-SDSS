"""Write the pygeoapi OpenAPI document named by PYGEOAPI_OPENAPI at start-up."""

import os
import sys
import traceback
from pathlib import Path

import yaml
from pygeoapi.openapi import get_oas

try:
    sys.path.insert(0, "/app")

    # Load configuration manually
    with Path(os.environ["PYGEOAPI_CONFIG"]).open("r") as f:
        config = yaml.safe_load(f)

    # Generate OpenAPI specification
    oas = get_oas(config)
    openapi_path = Path(os.environ["PYGEOAPI_OPENAPI"])
    with openapi_path.open("w") as f:
        yaml.dump(oas, f, default_flow_style=False, sort_keys=False)

    print("OpenAPI document generated successfully")
    print(f"File size: {openapi_path.stat().st_size} bytes")

except Exception as e:  # noqa: BLE001 - CLI: prints the traceback and exits 1
    print(f"Error generating OpenAPI: {e}")
    traceback.print_exc()
    sys.exit(1)

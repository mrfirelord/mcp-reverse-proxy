"""Configuration read from environment variables.

Everything the app needs to know at runtime lives here. Keeping it in one place
means each app instance is configured purely from its environment — no config
files baked into the image — which is what we want for a stateless,
multi-machine deployment.
"""

import os

# --- Database -------------------------------------------------------------

# Connection string for MongoDB / AWS DocumentDB.
MONGODB_URI = os.environ.get("MONGODB_URI", "mongodb://localhost:27017")

# Logical database that holds our two collections.
DB_NAME = os.environ.get("DB_NAME", "mcp_forwarder")

# Path to the Amazon RDS CA bundle. Required for AWS DocumentDB (TLS), unset for
# a local MongoDB. When set, we enable TLS on the client.
DOCDB_CA_PATH = os.environ.get("DOCDB_CA_PATH") or None

# --- Rate limiting --------------------------------------------------------

# Applied per alias when a registration does not specify its own limit.
DEFAULT_RATE_REQUESTS = int(os.environ.get("DEFAULT_RATE_REQUESTS", "100"))
DEFAULT_RATE_WINDOW_SECONDS = int(os.environ.get("DEFAULT_RATE_WINDOW_SECONDS", "60"))

# --- Forwarding -----------------------------------------------------------

# Timeout (seconds) for the outbound request to a backend MCP server.
FORWARD_TIMEOUT_SECONDS = float(os.environ.get("FORWARD_TIMEOUT_SECONDS", "60"))

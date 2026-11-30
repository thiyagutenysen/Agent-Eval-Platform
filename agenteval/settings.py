# Agent-Eval-Platform settings
# every setting here can be changed with an environment variable of the same name
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# folders
ROOT = Path(__file__).resolve().parent.parent

# a .env file in the repo fills in anything the environment doesn't already set
load_dotenv(ROOT / ".env")
AGENTS_DIR = Path(os.getenv("AGENTS_DIR", ROOT / "agents"))
SCENARIOS_DIR = Path(os.getenv("SCENARIOS_DIR", ROOT / "scenarios"))
CASSETTES_DIR = Path(os.getenv("CASSETTES_DIR", ROOT / "cassettes"))
RESULTS_DIR = Path(os.getenv("RESULTS_DIR", ROOT / "results"))
REPORTS_DIR = Path(os.getenv("REPORTS_DIR", ROOT / "reports"))
PRICES_FILE = Path(os.getenv("PRICES_FILE", ROOT / "prices.yaml"))
LOG_FILE = Path(os.getenv("LOG_FILE", ROOT / "logs" / "history.log"))

# postgres, one database holds the eval results and a schema per scenario run
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://agenteval:agenteval@localhost:5432/agenteval"
)
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "4"))

# the fake shop api that the agent's tools call
STORE_URL = os.getenv("STORE_URL", "http://127.0.0.1:8001")

# how long a tool waits for the store before giving up
TOOL_TIMEOUT_S = float(os.getenv("TOOL_TIMEOUT_S", "3"))

# how many scenarios run at the same time
CONCURRENCY = int(os.getenv("CONCURRENCY", "4"))

# keep the run_xxx schemas after a run, handy when a scenario fails and you want to look
KEEP_RUN_SCHEMAS = os.getenv("KEEP_RUN_SCHEMAS", "0") == "1"


def setup_logging():
    # same log format i always use, file for history and console for the person running it
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s:%(levelname)s:%(name)s:%(message)s",
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    # these two are very chatty at info level
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

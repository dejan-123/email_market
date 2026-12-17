"""Run the full unittest suite against a local pgserver PostgreSQL instance."""
import os
import subprocess
import sys

import pgserver

srv = pgserver.get_server(os.path.join(os.getcwd(), "data", "pgtest"))
uri = srv.get_uri()
print("postgres:", uri)
env = dict(os.environ)
env["DATABASE_URL"] = uri
result = subprocess.run(
    [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
    env=env,
    capture_output=True,
    text=True,
)
print(result.stdout[-3000:] if result.stdout else "")
print(result.stderr[-5000:] if result.stderr else "")
print("exit:", result.returncode)

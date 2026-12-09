"""Apply pending migrations: python -m harbor.db (reads HARBOR_DATABASE_URL)."""

import os

from harbor.db import migrate

if __name__ == "__main__":
    applied = migrate(os.environ["HARBOR_DATABASE_URL"])
    print("applied: " + (", ".join(applied) if applied else "nothing pending"))

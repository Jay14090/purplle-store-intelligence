"""
One-shot DB initialization script.
Run inside the pipeline or API container to create tables.
"""
import sys
sys.path.insert(0, "/app")

from shared.database import initialize_schema, health_summary, DEFAULT_DB_PATH


if __name__ == "__main__":
    print(f"Initializing schema at {DEFAULT_DB_PATH}...")
    initialize_schema(DEFAULT_DB_PATH)
    print("Schema initialized.")
    print()
    print("Health summary:")
    summary = health_summary(DEFAULT_DB_PATH)
    for k, v in summary.items():
        print(f"  {k}: {v}")
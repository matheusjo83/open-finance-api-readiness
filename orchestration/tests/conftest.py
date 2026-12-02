"""Airflow configured for the tests before it is imported: its home in a temporary folder (a
SQLite file it never needs: the DAGs are read from the bag, not the database), no examples; the
repository as OFAR_ROOT, where the DAGs read the SparkApplications."""

import os
import tempfile
from pathlib import Path

os.environ.setdefault("AIRFLOW_HOME", tempfile.mkdtemp(prefix="ofar-airflow-"))
os.environ.setdefault("AIRFLOW__CORE__LOAD_EXAMPLES", "False")
os.environ.setdefault("OFAR_ROOT", str(Path(__file__).parents[2]))

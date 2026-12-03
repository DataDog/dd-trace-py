"""Apply the Python-only prototype to the installed release wheel in an isolated environment."""

import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import shutil
import sysconfig


ROOT = Path(__file__).resolve().parents[2]
if version("ddtrace") != "4.18.0rc1":
    raise RuntimeError("the prototype requires the ddtrace 4.18.0rc1 wheel")
DESTINATION = Path(sysconfig.get_paths()["purelib"])
FILES = ["ddtrace/internal/opentelemetry/adaptive_sampling.py"]
records = []
for name in FILES:
    data = (ROOT / name).read_bytes()
    destination = DESTINATION / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / name, destination)
    records.append({"path": name, "sha256": hashlib.sha256(data).hexdigest()})
print(json.dumps(records, indent=2))

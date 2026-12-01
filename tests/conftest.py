import os
import sys
import tempfile
from pathlib import Path

# Isolated data dir and no real keys, before any backend module is imported.
_tmp = tempfile.mkdtemp(prefix="vox-test-")
# Every run builds dozens of sites (with three.js bundles); remove them when the run ends.
import atexit, shutil  # noqa: E401
atexit.register(shutil.rmtree, _tmp, True)
os.environ["DATA_DIR"] = str(Path(_tmp) / "projects")
os.environ["SESSION_SECRET"] = "test-session-secret"
os.environ["TOOL_SECRET"] = "test-tool-secret"
os.environ["SPLIT_BUILD"] = "0"  # tests script the coding harness; tests/test_split.py covers the parallel builder
os.environ["SITE_3D"] = "auto"  # tests choose 3D explicitly; tests/test_harness.py covers the "always" default
for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "PEXELS_API_KEY"):
    os.environ[key] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

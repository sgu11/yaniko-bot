"""Load the bundled plugin for a source checkout."""
from pathlib import Path as _Path

_source = _Path(__file__).resolve().parents[2] / "config/yaniko/bundled-plugins/cpa-x-search/__init__.py"
exec(compile(_source.read_bytes(), str(_source), "exec"))
del _Path, _source

import json
from . import paths

DEFAULTS = {
    "classifier": {"model": "gpt-6-luna", "effort": "low", "timeout_seconds": 90, "enabled": True},
    "prompt_logging": True,
    "retention_days": 90,
    "exclude_paths": [],
}


def path():
    return paths.data_dir() / "config.json"


def load():
    result = json.loads(json.dumps(DEFAULTS))
    if path().exists():
        for key, value in json.loads(path().read_text(encoding="utf-8")).items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key].update(value)
            else:
                result[key] = value
    return result


def save(data):
    tmp = path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    paths.private(tmp)
    tmp.replace(path())

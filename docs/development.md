# Development

[Back to the README](../README.md)

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python scripts/dev_seed.py      # a small fake library in ./dev
SCENESHELF_CONFIG=dev/config .venv/bin/python -m sceneshelf
.venv/bin/python -m pytest
```

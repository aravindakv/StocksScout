# Step 1: Tools and the empty project

**Goal:** all tools answer, and Python finds your empty project.

**More about it:** `docs/02-install-tools.md`, `docs/01-architecture.md`

## Install

Follow sections 1 to 3 of `docs/02-install-tools.md` in the finished project: Docker, Python 3.13 and Kite CLI. Do not sign in to Kite yet; that comes in step 12.

## Create

```bash
mkdir -p ~/projects/my-scout && cd ~/projects/my-scout
mkdir -p scout/{common,marketdata,screener,agents,claude,gateway/static,orders,collector,desk/static} scout_sdk plugins/{strategies,fields}
mkdir -p db/migrations deploy/{nginx,prometheus} scripts data tests/{unit,integration,contract,e2e,load}
touch scout/__init__.py scout/{common,marketdata,screener,agents,claude,gateway,orders,collector,desk}/__init__.py
touch scout_sdk/__init__.py scripts/__init__.py
git init
```

**`pyproject.toml`**

```toml
[project]
name = "stock-scout"
version = "0.1.0"
description = "Multi-agent stock screener for NSE equities on top of Kite CLI"
requires-python = ">=3.13"
# Everything here is needed by every service. Service-specific packages are extras,
# so the screener image does not carry the LLM libraries.
dependencies = [
  "fastapi>=0.168,<1",
  "uvicorn>=0.58,<1",
  "pydantic>=2.14,<3",
  "pydantic-settings>=2.16,<3",
  "httpx>=0.29,<1",
  "structlog>=26.1,<27",
  "prometheus-client>=0.27,<1",
]

[project.optional-dependencies]
marketdata = ["psycopg[binary,pool]>=3.3,<4", "pandas>=3.1,<4", "numpy>=2.5,<3"]
screener   = ["psycopg[binary,pool]>=3.3,<4", "pyyaml>=6.0,<7", "pandas>=3.1,<4", "numpy>=2.5,<3"]
agents     = ["psycopg[binary,pool]>=3.3,<4", "redis>=8.2,<9", "langgraph>=1.3,<2", "langchain>=1.7,<2", "langchain-openai>=1.8,<2", "langchain-anthropic>=1.9,<2"]
gateway    = ["psycopg[binary,pool]>=3.3,<4", "redis>=8.2,<9", "pyjwt>=2.15,<3"]
orders     = ["psycopg[binary,pool]>=3.3,<4"]
migrate    = ["psycopg[binary,pool]>=3.3,<4"]
collector  = ["pandas>=3.1,<4", "numpy>=2.5,<3", "openpyxl>=3.1,<4", "defusedxml>=0.7,<1"]
dev        = ["pytest>=9.2", "pytest-asyncio>=1.5", "pytest-cov>=7.1", "hypothesis>=6.178", "respx>=0.23", "fakeredis>=2.42", "locust>=2.48", "ruff>=0.17", "mypy>=2.5", "types-pyyaml", "types-openpyxl", "types-defusedxml"]

[build-system]
requires = ["setuptools>=80"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
include = ["scout", "scout.*", "scout_sdk"]

[tool.setuptools.package-data]
"scout.gateway" = ["static/*"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
testpaths = ["tests"]
markers = [
  "integration: needs Postgres, see docker-compose.test.yml",
  "e2e: needs the running system with demo data",
]
addopts = "-m 'not integration and not e2e'"

[tool.ruff]
line-length = 110
target-version = "py313"
[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "S", "ASYNC"]
ignore = ["S101"]
[tool.ruff.lint.pycodestyle]
max-line-length = 125 # the formatter aims at 110; this is the hard limit
[tool.ruff.lint.flake8-bugbear]
extend-immutable-calls = ["fastapi.Depends", "fastapi.Query", "fastapi.Header"]
[tool.ruff.lint.per-file-ignores]
"tests/*" = ["S", "E501"]
"scripts/*" = ["E501"]
"scripts/autoscale.py" = ["E501", "S603", "S607"] # fixed arguments, no shell
"scout_sdk/sample.py" = ["S311"]
```


**`.gitignore`**

```text
.env
.venv/
__pycache__/
.pytest_cache/
.ruff_cache/
.mypy_cache/
.hypothesis/
.coverage
build/
*.egg-info/
backups/
```


Each service has its own list of packages, so that later each container holds only what it needs. Now install all of them on your computer:

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[marketdata,screener,agents,gateway,orders,collector,dev]"
```

## Test this step

```bash test
.venv/bin/python -c "import sys, scout, scout_sdk, fastapi, pandas, langgraph, psycopg; assert sys.version_info >= (3, 13); print('project and packages found')"
```

Expected: `project and packages found`.

## Try it by hand

```bash
docker run --rm hello-world
docker compose version       # 2.30 or later
kite --version
```

## If it fails

| You see                         | Do this                                                                                                              |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `No module named 'scout'`       | You are not in the project folder, or `scout/__init__.py` is missing. Repeat the `touch` lines and the `pip install` |
| `permission denied` from Docker | Sign out and in again after `usermod`                                                                                |
| `python3.13: command not found` | Section 2 of guide 02                                                                                                |

## Done

```bash
git add . && git commit -m "Step 1: project"
```

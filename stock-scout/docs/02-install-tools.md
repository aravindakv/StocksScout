# 02 Install the tools

These steps are for Ubuntu 22.04 or later. You need about 8 GB of memory and 10 GB of free disk space.

Use a computer that belongs to you. Your trading session will be on it, and an employer may be able to read or restrict a managed one.

## 1. Docker Engine

Docker Engine is free, and includes the `docker compose` command. Follow the official steps for Ubuntu: <https://docs.docker.com/engine/install/ubuntu/>. Then let your user run it:

```bash
sudo usermod -aG docker "$USER"
newgrp docker                       # or sign out and in again
docker run --rm hello-world
docker compose version              # needs 2.30 or later
```

Members of the `docker` group can become root, so add only yourself.

On macOS or Windows, Docker Desktop works too. It is free for personal use; larger companies need a licence.

## 2. Python 3.13

Services run in containers with their own Python. You need Python on the host for the collector and the tests.

```bash
sudo add-apt-repository ppa:deadsnakes/ppa    # Ubuntu's own version may be older
sudo apt update
sudo apt install -y python3.13 python3.13-venv unzip jq
python3.13 --version
```

## 3. Kite CLI

```bash
curl -fsSL https://raw.githubusercontent.com/zerodha/kite-cli/main/scripts/install.sh -o install-kite.sh
less install-kite.sh                # look before you run it
sh install-kite.sh
kite --version
```

The script downloads the program for your system and compares its checksum. Project page: <https://github.com/zerodha/kite-cli>.

If the shell answers `kite: command not found`, add the folder and open a new terminal:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
```

Do not sign in yet. Guide 05 covers that.

## 4. The project

```bash
mkdir -p ~/projects && cd ~/projects
unzip ~/Downloads/stock-scout.zip
cd stock-scout
python3.13 -m venv .venv
.venv/bin/pip install -e ".[marketdata,screener,agents,gateway,orders,collector,dev]"
git init && git add . && git commit -m "Stock Scout"
```

To build it yourself instead, follow [the build guide](build-guide/00-READ-ME-FIRST.md).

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


Each service has its own list of extra packages. The gateway image therefore does not contain the language-model libraries, which makes it smaller and leaves less to attack.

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
old-files/
data/downloads/
data/trades/
```


## 5. Language model (optional)

Skip this at first. Everything works without a model, with simpler answers. When you want one, guide 18 shows how to use your Claude subscription, or an API key instead.

If you use an API key, set a monthly limit for it at the provider. That is a second barrier, next to the daily budget in guide 08. Put the key into `.env` and nowhere else.

## Checkpoint

```bash
docker compose version && python3.13 --version && kite --version
.venv/bin/python -m pytest -q
```

With the unpacked zip, the tests end with a line like `468 passed, 28 skipped, 93 deselected`, after one to two minutes. The skipped ones need the real `kite` and `claude` commands (guides 05 and 18).

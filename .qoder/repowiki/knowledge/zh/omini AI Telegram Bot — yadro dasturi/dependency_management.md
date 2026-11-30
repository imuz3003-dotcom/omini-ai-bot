## 1. 使用的系统/方法

本项目是纯 Python Telegram Bot，使用 `pip` 的 `requirements.txt` 作为唯一的依赖声明文件。没有发现 `pyproject.toml`、`Pipfile`、`setup.py`、`poetry.lock`、`Pipfile.lock` 或任何 vendoring 目录（如 `vendor/`）。也没有私有 PyPI 源、`PIP_INDEX_URL`、`PIP_TRUSTED_HOST` 等环境变量配置。

## 2. 关键文件

- `requirements.txt` — 全部运行时依赖集中在此，仅 5 个包。
- `.gitignore` — 仓库根目录存在，但未包含 `*.egg-info`、`__pycache__/`、`.venv/` 等常见 Python 缓存/虚拟环境忽略规则（从文件名推断其内容可能较简单；具体以实际文件为准）。
- `bot.py` / `botcore.py` — 通过标准 `import` 引入上述依赖，无动态安装逻辑。

## 3. 架构与约定

依赖清单采用**宽松上限版本约束**（`>=X.Y.Z`），即只规定最低版本，不限制最大版本。例如：

| 包 | 约束 | 说明 |
|---|---:|---|
| `aiogram` | `>=3.31.0` | Telegram Bot 框架 |
| `google-genai` | `>=2.31.0` | Google Gemini SDK |
| `python-dotenv` | `>=1.2.3` | `.env` 加载 |
| `aiohttp` | `>=3.9.0` | 异步 HTTP 客户端（被 aiogram 间接依赖） |
| `gTTS` | `>=2.5.1` | 文本转语音 |

这意味着每次 `pip install -r requirements.txt` 都可能拉取不同的大版本，行为不可复现。

部署侧通过 `render.yaml` 将项目托管到 Render，但未见其中对 pip 安装参数（如 `--no-deps`、`--constraint`）做额外约束，因此部署构建也遵循 `requirements.txt` 默认行为。

## 4. 约定与约束

- **单一来源**：所有第三方依赖统一在 `requirements.txt` 中声明，未见其他位置的依赖声明。
- **无锁定文件**：未生成或未提交 `requirements.lock` / `Pipfile.lock` / `poetry.lock`，导致安装结果随时间漂移。
- **无版本上限**：所有条目使用 `>=`，不锁死最大版本——这是观察到的约束模式，而非文档化规则。
- **无私有源/认证**：未发现 `pip.conf`、`setup.cfg`、`~/.netrc` 或 CI 中的私有 PyPI 凭据配置。
- **无 vendoring**：没有 `vendor/` 目录，也没有通过 `pip download --no-binary --dest vendor` 之类的离线打包流程。
- **无自动更新机制**：未发现 Dependabot、Renovate、Snyk 等自动化依赖升级配置文件。

这些是代码库中实际存在的状态；由于缺少锁定文件和 CI 校验步骤，它们目前只是约定而非强制约束。
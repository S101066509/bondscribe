# BondScribe 1.0

BondScribe 是外國債券產品說明書生成 AI 系統。React 網站提供公開檢索與 `/admin` 管理介面；FastAPI、排程 worker、文件生成與 RAG 使用同一個應用映像，PostgreSQL + pgvector 保存資料、索引與工作狀態。

## Docker 啟動

需求：Docker Desktop 或 Docker Engine，並支援 Docker Compose v2。

```bash
./scripts/start.sh
```

第一次執行會從 `.env.example` 建立私有 `.dev/.env`，產生本機密碼與 token，接著建置映像並啟動服務。產生的登入資料保存在 `.dev/access.txt`。設定與使用者資料不會進入 Git 或 Docker build context。

啟動完成後：

- 公開網站與管理登入：<http://127.0.0.1:3000/>、<http://127.0.0.1:3000/admin>
- API 文件：<http://127.0.0.1:8010/docs>
- PostgreSQL：主機 loopback `127.0.0.1:15473`；應用容器走 Compose 內部網路

網站與 API 預設只對本機開放。不要把 port 改成公開網路綁定，除非已另外完成 HTTPS、網域與組織登入設定。

## 需要先準備的下載

本案使用本機 AI，不呼叫雲端 AI API。

- **Ollama 與生成模型：使用者自行安裝/下載。** 在主機安裝並啟動 [Ollama](https://docs.ollama.com/quickstart)，再下載範例設定使用的模型：

  ```bash
  ollama pull gemma4:26b
  ollama list
  ```

  Ollama 需在執行 BondScribe 的主機上保持運作。若 `.dev/.env` 的 `LLM_MODEL` 改成其他模型，也要先用 Ollama 下載相同名稱。Ollama 與生成模型權重不包含在 GitHub 專案或 BondScribe 映像中。
  若容器無法連到主機 Ollama，請參考[官方服務網路設定](https://docs.ollama.com/faq)，並限制模型服務只能由可信任的本機網路連線。
- **E5 向量模型：不需手動下載。** Docker 第一次啟動時會依設定自動下載固定版本的 `multilingual-e5-small`，存到 `.dev/models/huggingface`；後續重用快取。首次啟動需要能連上 Hugging Face。若下載中斷，修復網路後再次執行 `./scripts/start.sh`。
- **Docker 基礎映像與程式依賴：由 Docker 自動下載/建置。** 第一次建置需要網路；已快取的映像及依賴會重用。

預設使用本機 Ollama。若要改用雲端 AI 相容服務，手動修改 `.dev/.env` 的 `LLM_PROVIDER`、`DOCKER_LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`，並將 `LLM_REQUIRE_LOCAL=false`；OpenAI 使用 `LLM_PROVIDER=openai`，其他 OpenAI-compatible 服務使用 `LLM_PROVIDER=openai_compatible`。雲端 endpoint 必須使用 HTTPS。重啟 app 後才會套用。使用雲端服務時，當次必要的問題與證據會傳送至該服務。

## 部署

1. 先完成上方 Ollama/model 準備。
2. 在專案根目錄執行：

   ```bash
   ./scripts/start.sh
   ```

   腳本會從 `.env.example` 建立私有 `.dev/.env`、產生本機登入資料、建置 Docker 映像，並啟動 PostgreSQL、API、worker 與網站。這個部署設定只使用主機上的本機 Ollama，不會設定雲端 AI 服務。
3. 登入資料在 `.dev/access.txt`。網站、管理介面與 API 文件網址見上方「Docker 啟動」。

## 常用操作

```bash
docker compose --env-file .dev/.env ps
docker compose --env-file .dev/.env logs -f app
docker compose --env-file .dev/.env down
```

`down` 會停止容器，不會刪除資料。PostgreSQL、原始文件、產生報告及模型快取以主機 bind mount 保存在 `.dev/`；要保留資料時不要刪除 `.dev/`。

## 專案內容

- `frontend/`：React/Vite 公開網站與管理介面
- `src/bond_agent/`：FastAPI、排程/工作者、文件生成、權限、主資料及 RAG
- `alembic/`：資料庫 schema migrations
- `fixtures/demo/`：可公開的合成展示資料
- `Dockerfile`、`compose.yaml`：一鍵建置與本機啟動
- `.env.example`：不含密鑰的設定欄位範例

版本依根目錄 `VERSION` 固定為 `1.0`。預覽圖、報告 HTML、展示影片、本機模型與開發產物移至 `.dev/tmp/github-upload-hold/`，不屬於應用原始碼。

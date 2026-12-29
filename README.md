# Twiggy Genie · FastAPI and PostgreSQL

Twiggy Genie is a food-ordering simulator with a browser chat, a FastAPI commerce API, and nine authenticated MCP tools. The project uses the original browser interface and catalogue of 120 restaurants and 3,000 dishes across six Indian cities. Order fulfillment is simulated. This edition starts with a fresh PostgreSQL database.

## Run on your Mac

Unzip the project and open Terminal in the `twiggy-genie-postgresql` folder. Install Python 3.12 and start Docker Desktop. The commands below run PostgreSQL in Docker and the FastAPI backend in your Python virtual environment, so you can edit and study the Python code directly.

```bash
docker compose up -d --wait db
cp .env.example .env
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m alembic upgrade head
python -m twiggy.main
```

Open [Twiggy Genie](http://localhost:3000). Use **Sign in → Create account** to create an account saved in PostgreSQL. Try “Order something spicy under ₹300 within 30 minutes, vegetarian, no peanuts.” You can also browse menus, add a dish, review its total, and confirm checkout. The built-in intent parser works without a model API key. Voice input depends on browser support and microphone permission.

If you prefer Docker for both services, run `docker compose up --build` from the project folder. This starts PostgreSQL, applies the Alembic schema, and starts the web app. Both commands use the same local PostgreSQL volume. Use one of the two app startup methods at a time because they both listen on port 3000.

For an existing PostgreSQL server, create a new, empty database and set `DATABASE_URL` in your local `.env` to its connection URL. The local Compose credentials in `.env.example` are for development.

## How it fits together

| Component | File | What it does |
| --- | --- | --- |
| Browser | `public/` | Renders the chat, cart, tool activity, checkout, and live order status |
| FastAPI and Uvicorn | `twiggy/main.py` | Serves the browser, REST routes, and server-sent events |
| Pydantic | `twiggy/schemas.py` | Validates API and MCP inputs and defines their data structures |
| PostgreSQL and SQLAlchemy Core | `twiggy/database.py`, `twiggy/store.py` | Define tables and persist accounts, sessions, carts, orders, and chat state through the psycopg driver |
| Alembic | `alembic.ini`, `migrations/` | Creates and versions the PostgreSQL schema |
| Commerce | `twiggy/commerce.py`, `twiggy/catalogue.py` | Enforces availability, diet, allergens, ETA, spending limits, and checkout approvals |
| MCP | `twiggy/mcp_api.py` | Publishes the same commerce operations to Genie and external MCP clients |
| Genie | `twiggy/genie.py`, `twiggy/intent.py`, `twiggy/llm_genie.py` | Interprets messages, calls tools, and manages previews and approval |

The browser sends a message to FastAPI. Genie calls the authenticated MCP tools, and each tool uses the same commerce rules as the REST API. FastAPI streams the tool activity, updated cart, and reply back to the browser.

## Enable the optional AI provider

In `.env`, set `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL` for an OpenAI-compatible tool-calling provider. Model credentials stay on the server. Set `LLM_FALLBACK_MODELS` to a comma-separated list in priority order. A timeout or HTTP 429, 502, 503, or 504 can trigger failover before a cart or order mutation has succeeded. If either the key or model is absent, Genie uses the built-in catalogue and intent parser. Restart the server after updating the file.

## REST and MCP

| REST route | Purpose |
| --- | --- |
| `GET /api/health` | Health and dataset counts |
| `POST /api/auth/signup`, `POST /api/auth/login`, `POST /api/auth/logout` | Account sessions |
| `POST /api/demo/token`, `POST /api/eval/token` | Demo and evaluator sessions |
| `GET /api/me`, `PUT /api/me` | Read and update preferences |
| `GET /api/restaurants`, `GET /api/restaurants/{id}/menu` | Search and filter the catalogue |
| `GET /api/cart`, `POST /api/cart/items` | Read and edit the cart |
| `POST /api/orders/preview`, `POST /api/orders` | Preview and place orders |
| `GET /api/orders`, `GET /api/orders/latest`, `GET /api/orders/{id}` | Order history and status |
| `POST /api/orders/{id}/cancel`, `GET /api/orders/{id}/events` | Cancel and follow an order |
| `POST /api/chat`, `POST /api/chat/reset` | Stream a chat turn or reset an empty-cart conversation |

FastAPI publishes the REST schema at [openapi.json](http://localhost:3000/openapi.json). Account-specific routes and the MCP endpoint use a Twiggy bearer token. The following command creates a local evaluator token.

```bash
curl -fsS http://localhost:3000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":500}'
```

In a Streamable HTTP MCP client, use `http://localhost:3000/mcp` and send `Authorization: Bearer <token>`. Try `get_menu` with `{"restaurant_id":"R001"}`. The other tools are `search_restaurants`, `view_cart`, `add_to_cart`, `preview_order`, `place_order`, `track_order`, `list_orders`, and `cancel_order`. Show the preview before placing. Orders over ₹2,000 require a second explicit approval with the new confirmation ID. A cart edit or three minutes of expiry invalidates the previous confirmation.

## Verify locally

Use a local PostgreSQL database and set `TEST_DATABASE_URL` to its connection URL. The test role needs permission to create schemas. The commands create and clean up isolated schemas.

```bash
export TEST_DATABASE_URL='postgresql+psycopg://twiggy:twiggy_local@127.0.0.1:5432/twiggy'
python -m unittest discover -s tests -v
python -m twiggy.evaluate --output EVAL_RESULTS.json
```

The included evaluation completed **35 of 40 seed cases**, matching the Node version, with **zero recorded constraint violations**. The five incomplete cases ask for dishes absent from eligible open menus in Pune, Delhi, Mumbai, or Hyderabad. The evaluator can also target a running service with `--base-url https://your-domain.example`.

## Deploy the backend

Set `DATABASE_URL` to the URL of a new PostgreSQL database managed by your hosting provider. Preserve any TLS settings included in that URL. Build the app with the included Dockerfile, run `python -m alembic upgrade head` as a release or pre-deploy command, then start the container. Configure `/api/health` as the health check. Set `APP_ORIGIN` to the exact public HTTPS origin and `TRUST_PROXY_HOPS` to the number of trusted reverse proxies in front of Uvicorn. For account-only access, set `ENABLE_DEMO=false` and `ENABLE_EVAL_TOKENS=false`. PostgreSQL holds the persistent data. The app listens on `PORT` or defaults to 3000.

## Study the project

Start with [INTERVIEW-GUIDE.md](INTERVIEW-GUIDE.md) for a file-by-file reading order, a checkout walkthrough, and interview questions. [ARCHITECTURE.md](ARCHITECTURE.md) diagrams the browser, MCP, and database boundaries.

**Resume bullet**

> Built a FastAPI food-ordering application with PostgreSQL, nine authenticated MCP tools, server-sent events for live updates, and transaction-safe checkout with row-level locking.

The catalogue and photo credits are in [data/README.md](data/README.md) and [the original photo listing](https://unsplash.com/photos/a-bowl-of-curry-rice-and-pita-bread-LxkWpGMEwlM).

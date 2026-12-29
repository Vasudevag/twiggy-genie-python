# How to read and explain Twiggy Genie

## Start with one order

Create an account and order one Mysore Masala Dosa from Chaat Hub 1. Open **Tool activity** to see which tools Genie used. Look at the cart total, confirm the order, and watch the status change. Then follow that same request through the code.

| Read in this order | What to look for |
| --- | --- |
| `public/app.js` | The browser sends the message to `/api/chat` and handles streamed events such as `tool`, `cart`, `preview`, and `done`. |
| `twiggy/main.py` | FastAPI authenticates the bearer token, starts the chat turn, and sends its events back over the open HTTP response. |
| `twiggy/genie.py` | Genie decides when to search, add a dish, or show the preview. It records the pending confirmation ID before asking for approval. |
| `twiggy/mcp_api.py` | The MCP server publishes typed tools. Both REST and MCP route to the same commerce methods. |
| `twiggy/commerce.py` | Read `preview()` and `place()` together. They enforce the budget, cart revision, expiration, and required approval stage. |
| `twiggy/database.py` and `twiggy/store.py` | Review the table definitions, PostgreSQL connection pool, account sessions, and transaction boundaries. |
| `migrations/versions/0001_create_twiggy_tables_for_postgresql.py` | See how Alembic initializes an empty PostgreSQL database. |
| `tests/test_twiggy.py` | Find the tests for duplicate checkout, a second approval, account authentication, tracking, and model fallback. |

## Trace the checkout

1. Genie looks up a dish through MCP. Commerce checks the city and catalogue, then applies the account’s diet, excluded allergens, spending limit, and delivery limit.
2. Adding a dish changes the cart revision. A preview creates a short-lived confirmation ID tied to the user and revision.
3. When the user says **Yes**, the commerce service locks that user’s cart row in PostgreSQL. It checks that the confirmation is still valid and that the cart still satisfies the rules.
4. When the total is above ₹2,000, the first approval issues a new ID for the second approval.
5. Placement saves a snapshot of the order, clears the cart, and invalidates the confirmation in one transaction. If any of these writes fail, PostgreSQL rolls them back together.
6. The tracking endpoint uses the saved placement time to calculate the current status. The browser receives updates as server-sent events. Fulfillment is simulated using timed stages.

## Questions to practice

**Why PostgreSQL?**  
I use it for persistent account and order data and for transactions that protect checkout. Locking one cart row lets requests for different users continue while competing checkouts for the same cart wait.

**What do SQLAlchemy, psycopg, and Alembic each do?**  
SQLAlchemy Core builds queries and manages database connections and transactions. Psycopg is the PostgreSQL driver. Alembic creates and versions the table definitions.

**Why use MCP when the application already has a REST API?**  
REST serves the application’s browser and ordinary HTTP clients. MCP exposes the same operations as discoverable, typed tools for Genie and external MCP clients. They share the same commerce logic, so an allergy rule or budget check applies through either interface.

**How does the AI know whether it can place an order?**  
The optional model can search, suggest, and help edit a cart through tools. The application controls order placement and only submits the current confirmation after an explicit approval.

**How did you verify it?**  
Describe the PostgreSQL checkout test with two simultaneous submissions. Explain how the tests generated their own schemas, and how the 40 supplied prompts evaluated catalogue matching and constraint handling.

## A short introduction for an interview

> I built Twiggy Genie using FastAPI and PostgreSQL. A user can ask for food in chat, review a cart, and track a simulated order. The browser receives live updates through server-sent events, and Genie uses authenticated MCP tools backed by the same rules as the REST API. I used PostgreSQL row locking and transactions to keep checkout consistent when confirmation requests arrive at the same time.

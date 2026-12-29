# Twiggy Genie architecture

```mermaid
flowchart LR
    Browser["Browser chat"] -->|REST and SSE| Genie["FastAPI and Genie"]
    Genie -->|Streamable HTTP| MCP["Twiggy MCP"]
    Client["External MCP client"] -->|Bearer token| MCP
    Genie -->|REST handlers| Commerce["Commerce"]
    MCP --> Commerce
    Commerce --> Storage["PostgreSQL and seed catalogue"]
```

The browser sends a bearer-authenticated message to `/api/chat`. Genie opens a Python MCP client over in-process ASGI HTTP to the same stateless `/mcp` route external clients use. Tools validate their arguments with Pydantic and call the commerce service. FastAPI streams the cart, tool events, checkout preview, and message as server-sent events. A separate stream publishes changes to an owned order’s status.

The built-in intent parser covers catalogue names, speech spellings, quantities, price limits, allergies, and common English and Hinglish requests. With an API key and model set, Genie sends context and MCP schemas to a model provider. It validates the response, keeps a bounded history, and limits the number of model rounds. The application retains control of order placement and checks the user’s approvals. Provider fallbacks occur only before a successful mutation.

The catalogue excludes restaurant descriptions from API and model output. Search and cart operations respect the user’s diet and allergen exclusions. An unknown allergen category blocks a match because the seed cannot verify it. The cart is limited to one restaurant and uses the lower of the account and order spending limits. ETA is food preparation time plus a travel estimate from the delivery coordinates or city centre.

## Checkout

```mermaid
stateDiagram-v2
    [*] --> Preview
    Preview --> Placed: Approve up to ₹2,000
    Preview --> SecondApproval: Approve above ₹2,000
    SecondApproval --> Placed: Approve again
    Preview --> Invalidated: Cart edit or expiry
    SecondApproval --> Invalidated: Cart edit or expiry
```

The confirmation ID is tied to the owner and cart revision. The commerce service locks the user’s cart row with PostgreSQL before reading the confirmation. It checks ownership, expiry, the cart revision, cart rules, and the approval stage within that transaction. For a high total, the first approval issues a new ID. Placement stores an immutable order snapshot, clears the cart, and invalidates confirmation IDs in the same transaction. A concurrent placement waits for the first transaction and sees the consumed confirmation after it commits. The database also stores the chat state and account sessions.

The simulator derives the order’s status from its stored placement time in 12-second steps. Cancellation is available only before the preparation stage. Timestamp-based tracking works across application restarts.

## Database schema and application startup

Alembic creates the PostgreSQL tables and indexes before the app starts. SQLAlchemy Core builds parameterized statements and manages connections and transactions, and psycopg communicates with PostgreSQL. Profiles, order snapshots, and conversation state use JSONB. IDs, ownership, cart quantities, confirmation stages, and timestamps use relational columns. The YAML configuration starts the app and PostgreSQL as separate services for local development.

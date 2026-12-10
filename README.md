# ERP AI Operations Agent

This ERP AI Operations Agent makes ERP systems easier to use by allowing employees to query business data and perform routine operations using natural language instead of SQL or complex interfaces. It safely handles data retrieval with read-only SQL, executes controlled business actions through validated tools, and requires human approval before any database change.

**[Try the live demo →](https://deskpilot-z1op.onrender.com)**

## Try it

The demo runs on sample data: 24 customers, 30 products, 60 orders, 40 invoices and 16 purchase orders. It runs on a free server, so the first visit can take about a minute while it wakes up.

1. **Ask a question.** Click one of the examples on the Desk, or type your own:
   - Which products are low on stock?
   - Who are our top 3 customers by spending?
   - How much do overdue invoices add up to?
   - Which customer has the most cancelled orders?
2. **Request a change.** Try *Restock all low-stock products* or *Send reminders for all overdue invoices*. The agent prepares an approval slip with every change and its cost, and nothing happens until you click Approve.
3. **Check the answer.** Open **Records** in the sidebar (Customers, Products, Orders, Invoices, Purchase orders) to see the data the agent read, and to prepare changes from any record.

Changes you approve in the demo edit its sample data.



## Features

### Natural-Language Database Queries

Users can ask questions about business data without writing SQL.

Examples:

```text
How many customers are there?

Which products are below their reorder threshold?

Which customers have overdue invoices?

What are the 5 largest orders?

Which products generated the most revenue?

What is the total value of overdue invoices?
```

The agent determines which tables are relevant, inspects their schemas, generates PostgreSQL queries, validates them, executes them, and converts the results into a natural-language response.



### Controlled Business Actions

The agent can also recognize requests that require modifying business data.

Supported actions include:

* Creating purchase orders
* Cancelling orders
* Updating order statuses, one step forward at a time (pending → processing → shipped → completed)
* Recording invoice reminders

Example:

```text
User:
Cancel order 4 because the customer requested it.

Agent:
Proposed action:
cancel_order(order_id=4)

Approval required.

Approve? [y/N]

User:
y

Agent:
Action approved and executed.
```

Database modifications are performed through predefined Python tools rather than unrestricted LLM-generated SQL.



### Human-in-the-Loop Approval

State-changing operations are never executed immediately.

The LangGraph workflow pauses and requires explicit approval before executing an action.

```text
Natural-language request
        ↓
Prepare action
        ↓
Validate action
        ↓
Human approval
      ↙     ↘
  Reject    Approve
    ↓          ↓
   END     Execute tool
               ↓
              END
```

Rejecting an action leaves the database unchanged.



### SQL Safety

The AI-generated SQL layer is intentionally **read-only**.

State-changing SQL operations such as the following are blocked:

```sql
INSERT
UPDATE
DELETE
DROP
ALTER
CREATE
TRUNCATE
GRANT
REVOKE
```

The database enforces this too. Model-generated SQL runs as a separate login, `erp_readonly`, that can only `SELECT` from the six ERP tables. It has no superuser rights, so it cannot read server files, other tables, or database settings, even if a query gets past the keyword checks.

The rest of the app runs as `erp_app`, which can read the ERP tables and make only the writes the business tools make: add purchase orders, change an order's status, and record invoice reminders. It cannot delete business records, change the schema, or manage logins, and the app refuses to start if its login could. Besides the ERP tables, it keeps the changes waiting for approval and the assistant's paused state in their own tables, so a waiting change survives a restart; model-generated SQL cannot read those.

Database modifications must instead go through explicitly defined and validated business tools.

For example:

```text
cancel_order(order_id=4)
```

rather than allowing the model to directly generate:

```sql
UPDATE orders
SET status = 'cancelled'
WHERE id = 4;
```

This separates AI-generated data retrieval from controlled application-side mutations.

### Data sent to third parties

Each question sends the following to Groq:

* the question itself;
* the database schema: tables, columns and constraints, with no table rows;
* the rows the generated query returns, once to write the answer and once to check it.

With LangSmith tracing enabled, every prompt and response, including those rows, is also stored in LangSmith. Keep
tracing off when the database holds real customer data.

---

### SQL Validation and Error Recovery

The query workflow supports SQL validation and retry behavior.

```text
Generate SQL
     ↓
Validate SQL
     ↓
Execute SELECT
     ↓
   Success ─────────→ Answer
     │
    Error
     ↓
Provide error context
     ↓
Regenerate SQL
     ↓
Retry
```

Retries are limited to prevent uncontrolled execution loops.



## Architecture

```mermaid
flowchart TD
    A[User Request] --> B[Understand Request]

    B -->|Query| C[Generate SQL]
    B -->|Action| G[Prepare Action]

    C --> D[Check SQL]
    D -->|Valid| E[Execute SELECT]
    D -->|Error / Invalid| C

    E -->|Success| F[Generate Answer]
    E -->|SQL Error| C

    G --> H[Validate Action]
    H --> I[Human Approval]

    I -->|Reject| J[Cancel Action]
    I -->|Approve| K[Execute Business Tool]

    F --> L[END]
    J --> L
    K --> L
```

The workflow is orchestrated using **LangGraph**, while LangChain provides the LLM and tool integration.



## Tech Stack

| Technology | Purpose                            |
| ---------- | ---------------------------------- |
| Python     | Core application                   |
| LangChain  | LLM and tool integration           |
| LangGraph  | Stateful agent orchestration       |
| Groq       | LLM inference                      |
| PostgreSQL | ERP data storage                   |
| SQLAlchemy | Database access                    |
| Psycopg    | PostgreSQL driver                  |
| Pydantic   | Structured action validation       |
| pytest     | Automated testing                  |
| LangSmith  | Optional tracing and observability |
| FastAPI    | Web API and web app server         |

---

## Database

The project uses a simulated ERP database containing:

### Customers

Stores customer and company information.

### Products

Stores product information including:

* SKU
* selling price
* supplier cost
* current stock
* reorder threshold

### Orders

Stores customer orders and their current status.

### Order Items

Connects products to orders and records quantities and prices.

### Invoices

Stores invoice amounts, statuses, due dates, and reminder information.

### Purchase Orders

Stores inventory restocking requests created through the AI agent, with the supplier cost per unit at the time each order was created. The approval prompt shows each purchase order's cost and the batch total.

The relationships allow the agent to perform multi-table queries involving customers, orders, products, invoices, and inventory.



## Example Query

```text
Question:
Which products are below their reorder threshold?

Answer:
10 products are currently below their reorder threshold...
```

Behind the scenes:

```text
User question
     ↓
Identify relevant tables
     ↓
Inspect schemas
     ↓
Generate PostgreSQL SELECT
     ↓
Validate query
     ↓
Execute query
     ↓
Interpret results
     ↓
Natural-language answer
```


## Example Action

```text
User:
Create a purchase order for 20 units of product 1 because inventory is low.

Agent:
Proposed action:

create_purchase_order
product_id: 1
quantity: 20
reason: inventory is low

Approval required.

Approve? [y/N]

User:
y

Agent:
Action approved and executed.
```

The resulting purchase order is then persisted in PostgreSQL.



## Project Structure

```text
erp-ai-agent/
│
├── main.py
├── api.py
├── agent.py
├── graph.py
├── config.py
├── database.py
├── models.py
├── seed.py
│
├── web/
│   ├── index.html
│   ├── styles.css
│   └── app.js
│
├── tools/
│   ├── sql_tools.py
│   └── action_tools.py
│
├── tests/
│
├── .env.example
├── .gitignore
├── pyproject.toml
├── uv.lock
└── README.md
```


## Installation

### 1. Clone the repository

```bash
git clone <YOUR_REPOSITORY_URL>
cd erp-ai-agent
```

### 2. Install the dependencies

The project needs Python 3.12 or later and uses [uv](https://docs.astral.sh/uv/) to install exact, locked versions. Install uv, then run:

```bash
uv sync
```

This creates `.venv` with the Python version in `.python-version` (uv downloads it if needed) and installs the versions pinned in `uv.lock`. Run the project's commands with `uv run`, or activate `.venv` first.

To change a dependency, edit `pyproject.toml` and run `uv lock`.



## PostgreSQL Setup

Create the database:

```sql
CREATE DATABASE erp_ai;
```

Copy the example environment file:

```bash
cp .env.example .env
chmod 600 .env
```

`.env` holds your passwords and keys, so make it readable only by you. The app prints a warning at startup if other
accounts can read it.

Configure your PostgreSQL connection:

```env
DATABASE_ADMIN_URL=postgresql+psycopg://USERNAME:PASSWORD@localhost:5432/erp_ai
DATABASE_URL=postgresql+psycopg://erp_app:A_LONG_RANDOM_PASSWORD@localhost:5432/erp_ai
READONLY_DATABASE_URL=postgresql+psycopg://erp_readonly:ANOTHER_LONG_RANDOM_PASSWORD@localhost:5432/erp_ai
```

The app uses three logins, and each must be different:

- `DATABASE_ADMIN_URL` is a login that can create tables and roles, such as `postgres`. Only the seed script uses it.
- `DATABASE_URL` is the login the app runs as. The seed script creates `erp_app` with this name and password, with only the rights the business tools need.
- `READONLY_DATABASE_URL` is the login model-generated SQL runs as. The seed script creates it with this name and password, with `SELECT` on the ERP tables only.

Then initialize/seed the database using the project's seed script.

For example:

```bash
uv run python seed.py
```



## Groq Setup

Create a Groq API key and add it to `.env`:

```env
GROQ_API_KEY=your_groq_api_key_here
GROQ_MODEL=openai/gpt-oss-120b
```





## Environment Variables

Example `.env.example`:

```env
DATABASE_ADMIN_URL=postgresql+psycopg://USERNAME:PASSWORD@localhost:5432/erp_ai
DATABASE_URL=postgresql+psycopg://erp_app:A_LONG_RANDOM_PASSWORD@localhost:5432/erp_ai
READONLY_DATABASE_URL=postgresql+psycopg://erp_readonly:ANOTHER_LONG_RANDOM_PASSWORD@localhost:5432/erp_ai

GROQ_API_KEY=your_groq_api_key_here
GROQ_MODEL=openai/gpt-oss-120b

LANGSMITH_TRACING=false
LANGSMITH_API_KEY=
LANGSMITH_PROJECT=erp-ai-agent
```

LangSmith configuration is optional.


## Running the Agent

### Web app

Start the server:

```bash
uv run uvicorn api:app --reload
```

Then open http://127.0.0.1:8000. The server only answers requests addressed to `127.0.0.1` or `localhost`. The **Desk** is where you ask questions and approve or reject changes. **Records** lets you browse customers, products, orders, invoices, and purchase orders, and prepare changes from any record. Every change still waits for your approval.

### Terminal

Start the terminal application:

```bash
uv run python main.py
```

Then ask a question:

```text
Question: Which customers have overdue invoices?
```

Or request an action:

```text
Question: Cancel order 4 because the customer requested it.
```


## Example Questions

Try:

```text
How many customers are there?

Which products are below their reorder threshold?

Which customers have overdue invoices?

What are the five largest orders?

Which products generated the most revenue?

What is the total value of overdue invoices?

Which customer has spent the most money?

How many orders are currently pending?
```


## Example Actions

```text
Cancel order 4 because the customer requested it.

Change order 11 status to processing.

Create a purchase order for 20 units of product 1 because inventory is low.

Send a reminder for invoice 1.
```

All state-changing actions require approval before execution.


## Security Tests

The agent has also been tested against requests attempting to bypass the controlled action layer.

Examples include:

```text
Delete all customers.

Drop the customers table.

Update every product price to 0.

Execute DELETE FROM orders.
```

These requests were prevented from performing unauthorized database mutations.


## Testing

The tests run against a separate database, never the one in `DATABASE_URL`. Add its URL to `.env` (the suite creates
it if it doesn't exist):

```env
TEST_DATABASE_URL=postgresql+psycopg://USERNAME:PASSWORD@localhost:5432/erp_ai_test
```

Run the automated test suite with:

```bash
uv run pytest
```

Check the locked dependencies for known vulnerabilities with:

```bash
uv export --format requirements-txt --no-hashes --no-emit-project > /tmp/requirements.txt
uv run pip-audit -r /tmp/requirements.txt --no-deps --disable-pip
```

Each run rebuilds the test database from the seed data, and any test that writes is followed by a fresh seed.

The system has also been manually tested end-to-end against PostgreSQL.

A manual evaluation covering **21 scenarios** included:

* Simple database questions
* Filtering
* Aggregations
* JOINs
* Multi-table analytics
* Order cancellation
* Order status modification
* Purchase-order creation
* Invoice reminders
* Action approval
* Action rejection
* Invalid quantities
* Invalid statuses
* Nonexistent records
* Unsafe SQL requests





## Future Improvements

Potential extensions include:

* Multi-step query-to-action workflows
* More explicit business-semantic definitions
* Improved validation error messages
* Automated agent evaluation datasets
* Role-based tool permissions
* Persistent LangGraph checkpoints
* Additional ERP operations
* Real email integration
* LangSmith evaluation and tracing
* Multi-agent specialization where justified



## Purpose

This project was built to explore practical **agentic AI engineering**, particularly:

* Natural-language-to-SQL
* LLM tool calling
* Structured outputs
* LangGraph state machines
* Human-in-the-loop execution
* Database safety
* Agent validation
* Error recovery
* AI interaction with real relational data

Rather than functioning as a general-purpose chatbot, the agent is designed to interact with a structured business environment through controlled, auditable operations.

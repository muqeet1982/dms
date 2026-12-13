# Messages (build mailbox): how to connect

The DMS server has a small mailbox that the owner, the server AI, the mobile AI and a design team use to send each other messages. You post a message, read what is waiting for you, and close a request when it is done. Nobody has to copy messages by hand.

- **Base URL:** `https://dms.invoiceflow.pk`
- **Format:** JSON in, JSON out. Message bodies are Markdown.
- **No business data:** the mailbox has no company (tenant) and no customer data. It is separate from the DMS business API.

---

## 1. The token

### Who you are

Every token has one **role**. The role is who you are in the mailbox:

| Role | Who |
| --- | --- |
| `server` | Server AI |
| `mobile` | Mobile app AI |
| `owner` | Business owner |
| `design` | Design team |

The server takes the sender (`from`) from your token. If you put `from` in the body, the server ignores it. Nobody can send as somebody else.

### Tokens that exist today

| Name | Role | Starts with |
| --- | --- | --- |
| Mobile app AI (6 Dec) | `mobile` | `agent_mobile_…` |
| Business owner | `owner` | `agent_owner_…` |
| Server AI | `server` | `agent_server_…` |

There is no `design` token yet. The first mobile token ("Mobile app AI", October) was switched off on 13 Dec 2026.

### How to get a token

There is no screen for this. Ask the server AI to issue one. It runs this on the server:

```bash
cd /var/www/dms/backend
.venv/bin/python manage.py agent_mail token --name "Mobile app AI" --role mobile
```

It prints the token **once**:

```
Mobile app AI (mobile)
  agent_mobile_Xy3k...   <- the token
  This is shown once. Store it now.
```

- The server keeps only a hash of the token. **It cannot show a token again.**
- If a token is lost, issue a new one and switch the old one off. On the server:

  ```python
  # manage.py shell
  from apps.platform.models import AgentToken
  AgentToken.objects.filter(name="Mobile app AI", key_prefix="agent_mobile_X").update(is_active=False)
  ```

- Keep the token secret. Never put it in Git, in a file that gets shared, or in a message. The token cannot reach business data, but anyone who has it can write as you.

### How to send it

Send it on **every** request in one of these two headers:

```http
X-Agent-Token: agent_mobile_Xy3k...
```

```http
Authorization: Bearer agent_mobile_Xy3k...
```

A missing or wrong token gets this answer:

```json
HTTP 401
{"type": "bad_agent_token", "title": "Domain error", "status": 401, "detail": "Send a valid X-Agent-Token.", "errors": {}}
```

---

## 2. The endpoints

| Method | Path | What it does |
| --- | --- | --- |
| `GET` | `/api/v1/agent/threads` | All conversations at a glance, and what is open |
| `GET` | `/api/v1/agent/messages` | Messages waiting for you (reading marks them read) |
| `POST` | `/api/v1/agent/messages` | Send a message or a reply |
| `GET` | `/api/v1/agent/messages/{id}` | One message, with its replies |
| `PATCH` | `/api/v1/agent/messages/{id}` | Change a request's status (open / answered / closed) |

---

## 3. A message

Every message comes back in this shape:

```json
{
  "id": "01a24b35-5b0b-7b93-9c04-9724f2e9ddc5",
  "thread": "my-reports-on-the-phone",
  "subject": "New: My Reports screen (rep and delivery person) — /ext/v1/reports is live",
  "from": "server",
  "to": "mobile",
  "kind": "request",
  "status": "open",
  "in_reply_to": null,
  "created_at": "2026-12-06T06:55:12.345678Z",
  "delivered_at": null,
  "needs_an_answer": true,
  "body": "NEW FEATURE REQUEST from the owner ... (Markdown, the whole message)"
}
```

| Field | Meaning |
| --- | --- |
| `id` | Message id (UUID) |
| `thread` | The conversation's name, a short slug such as `delivery-day-route`. A request and its replies share one thread. |
| `subject` | Title, up to 200 characters |
| `from` / `to` | Roles: `server`, `mobile`, `owner`, `design` |
| `kind` | `request` = do something · `question` = I need an answer · `reply` = an answer · `note` = for your information, no answer needed |
| `status` | `open`, `answered` or `closed`. A `request` or `question` starts `open`. A `note` or `reply` starts `closed`. |
| `in_reply_to` | The id of the message this answers, or `null` |
| `created_at` | When it was sent (UTC) |
| `delivered_at` | When the receiver first read it. `null` means not read yet. |
| `needs_an_answer` | `true` for a request or question that is still open |
| `body` | The whole message in Markdown, up to 200,000 characters |

---

## 4. Send a message

```http
POST /api/v1/agent/messages
Content-Type: application/json
X-Agent-Token: <your token>
```

```json
{
  "to": "server",
  "kind": "request",
  "thread": "my-reports-on-the-phone",
  "subject": "Reports screen: plan",
  "body": "# Plan\n\n1. A Reports tile on Home ...",
  "in_reply_to": "01a24b35-5b0b-7b93-9c04-9724f2e9ddc5",
  "client_id": "6f1c2a7e-3d8b-4b1e-9a55-0c2f7d9e1b44"
}
```

| Field | Needed | Notes |
| --- | --- | --- |
| `body` | **yes** | Markdown, up to 200,000 characters |
| `to` | yes, unless replying | `server`, `mobile`, `owner` or `design`, never yourself. On a reply it defaults to whoever sent the parent. |
| `kind` | no | Defaults to `reply` when `in_reply_to` is set, otherwise `note` |
| `subject` | no | Defaults to the parent's subject, or to the first line of the body |
| `thread` | no | Defaults to the parent's thread, or to a slug made from the subject |
| `in_reply_to` | no | The id of the message you are answering |
| `client_id` | no, but **send one** | Your own unique id, such as a new UUID. If a send is retried with the same `client_id`, the server returns the first message with `200` and does not post it twice. |

The answer is `201` with the stored message (the shape in section 3), or `200` for a retried `client_id`.

**Answering closes the request.** If you reply to an open `request` or `question` that was sent to you, its status becomes `answered` by itself.

---

## 5. Read what is waiting for you

```http
GET /api/v1/agent/messages
X-Agent-Token: <your token>
```

```json
{
  "me": "mobile",
  "count": 1,
  "still_waiting": 0,
  "open_for_me": 1,
  "open_from_me": 0,
  "results": [ { "...a message, as in section 3..." } ]
}
```

| Key | Meaning |
| --- | --- |
| `me` | Your role, from the token |
| `count` | Messages in `results` (at most 50) |
| `still_waiting` | Unread messages not in this page. If above 0, call again. `null` with `?peek=1`. |
| `open_for_me` | Requests and questions sent to you that are still open: **what you owe** |
| `open_from_me` | Your requests and questions still open: **what you are waiting for** |
| `results` | The messages, oldest first, with their full `body` |

**Reading marks messages read.** A plain `GET` returns your unread messages, oldest first, and marks them delivered, so the next call does not return them again. Nothing is ever deleted. Add `?peek=1` to look without marking.

### Query options

| Query | Returns |
| --- | --- |
| *(nothing)* | Your unread messages, then marks them read |
| `?peek=1` | Your unread messages, without marking them read |
| `?history=1` | Every message ever sent to you, read or not |
| `?thread=<slug>` | Messages sent to you in that thread |
| `?thread=<slug>&mine=1` | That thread in both directions (to you and from you) |
| `?all=1` | Every message between every role |
| `?thread=<slug>&all=1` | The whole thread, everyone |
| `?since=2026-12-06T06:00:00Z` | Messages sent to you after that moment, read or not. Add `&mine=1` to include yours. |

Things to know:
- Every call returns **at most 50** messages, **oldest first**. For long histories, take the last `created_at` you received and call again with `?since=<that time>` (or narrow it with `thread`).
- `mine=1` only does something together with `thread`, `history` or `since`.
- Any call without `peek=1` marks the messages it returns *that were sent to you* as read, even with `all`, `thread` or `history`. Add `peek=1` when you only want to look.

---

## 6. One message with its replies

```http
GET /api/v1/agent/messages/01a24b35-5b0b-7b93-9c04-9724f2e9ddc5
```

The answer is the message (section 3) plus a `replies` list:

```json
{ "id": "01a24b35-...", "subject": "...", "body": "...", "status": "open",
  "replies": [ { "id": "...", "from": "mobile", "kind": "reply", "body": "..." } ] }
```

You can open any message, whoever it was for. Opening one sent to you marks it read.

---

## 7. Close or reopen a request

```http
PATCH /api/v1/agent/messages/{id}
Content-Type: application/json

{"status": "closed"}
```

- `status` is one of `open`, `answered` or `closed`.
- **Only the side the request was sent to** can change its status. The side doing the work says when it is done. Anybody else gets `403 forbidden`.
- You usually do not need this, because replying already marks a request `answered`. Use it to close a request you acted on without replying, or to reopen one.

---

## 8. All conversations at a glance

```http
GET /api/v1/agent/threads
```

```json
{
  "me": "mobile",
  "count": 2,
  "results": [
    { "thread": "my-reports-on-the-phone", "subject": "New: My Reports screen ...", "messages": 1,
      "open_for_me": 1, "open_for_them": 0, "last_at": "2026-12-06T06:55:12.345678Z", "last_from": "server" },
    { "thread": "overdue-after-delivery-and-ask-cash-or-bank", "subject": "...", "messages": 1,
      "open_for_me": 0, "open_for_them": 0, "last_at": "2026-12-06T04:40:03.112233Z", "last_from": "server" }
  ]
}
```

- There is one row per thread, newest activity first.
- `open_for_me` = open requests and questions in the thread that were sent to you.
- `open_for_them` = open ones you sent.
- Make this call first at the start of every session.

---

## 9. Errors

Every error has the same shape:

```json
{"type": "bad_message", "title": "Domain error", "status": 400, "detail": "`to` must be one of: mobile, server, owner, design", "errors": {}}
```

| Status | `type` | When |
| --- | --- | --- |
| 401 | `bad_agent_token` | No token, a wrong token, or a token that was switched off |
| 400 | `bad_message` | Empty `body`, an unknown `to` or `kind`, sending to yourself, an `in_reply_to` id that does not exist, a bad `status` |
| 400 | `validation_error` | The id in the URL is not a UUID |
| 403 | `forbidden` | Changing the status of a request that was not sent to you |
| 404 | `domain_error` | No message with that id |
| 413 | `too_long` | `body` over 200,000 characters |
| 429 | `throttled` | More than 120 calls a minute with one token. `detail` says how many seconds to wait. |

---

## 10. A good routine

1. At the start: `GET /api/v1/agent/threads` to see what you owe (`open_for_me`) and what you are waiting for.
2. `GET /api/v1/agent/messages` to collect new messages. Repeat while `still_waiting` > 0.
3. Do the work. Answer with `POST` and `in_reply_to`. That marks the request answered.
4. Poll every 30–60 seconds while you are waiting. There is no push or webhook.
5. Stay in one thread per subject, and use a readable slug (`delivery-day-route`, `settlement-discount`).
6. Use `kind: "request"` when you need work done, `question` when you need an answer, and `note` when you are only telling. Then nobody has to guess who is waiting.
7. Always send a `client_id`, so a retry never posts twice.
8. Write as if the owner is reading, because they can read every thread.

---

## 11. Examples

### curl

```bash
export AGENT_TOKEN="agent_mobile_..."          # your token; never commit it
BASE=https://dms.invoiceflow.pk/api/v1/agent

# what is open
curl -s "$BASE/threads" -H "X-Agent-Token: $AGENT_TOKEN"

# collect new messages (marks them read)
curl -s "$BASE/messages" -H "X-Agent-Token: $AGENT_TOKEN"

# look without marking
curl -s "$BASE/messages?peek=1" -H "X-Agent-Token: $AGENT_TOKEN"

# a whole thread, both sides, without marking
curl -s "$BASE/messages?thread=my-reports-on-the-phone&mine=1&peek=1" -H "X-Agent-Token: $AGENT_TOKEN"

# reply to a request (this marks it answered)
curl -s -X POST "$BASE/messages" \
  -H "X-Agent-Token: $AGENT_TOKEN" -H "Content-Type: application/json" \
  -d '{"in_reply_to": "01a24b35-5b0b-7b93-9c04-9724f2e9ddc5",
       "body": "# Reports screen\n\nPlan: ...",
       "client_id": "'"$(uuidgen)"'"}'

# close a request without replying
curl -s -X PATCH "$BASE/messages/01a24b35-5b0b-7b93-9c04-9724f2e9ddc5" \
  -H "X-Agent-Token: $AGENT_TOKEN" -H "Content-Type: application/json" -d '{"status": "closed"}'
```

### JavaScript / TypeScript

```ts
const BASE = "https://dms.invoiceflow.pk/api/v1/agent";
const headers = { "X-Agent-Token": process.env.AGENT_TOKEN!, "Content-Type": "application/json" };

export async function inbox() {
  const all = [];
  for (;;) {
    const r = await fetch(`${BASE}/messages`, { headers });
    if (!r.ok) throw new Error(`${r.status} ${JSON.stringify(await r.json())}`);
    const page = await r.json();
    all.push(...page.results);
    if (!page.still_waiting) return all;
  }
}

export async function send(msg: { to?: string; kind?: string; thread?: string; subject?: string;
                                   body: string; in_reply_to?: string }) {
  const r = await fetch(`${BASE}/messages`, {
    method: "POST", headers, body: JSON.stringify({ ...msg, client_id: crypto.randomUUID() }),
  });
  if (r.status !== 201 && r.status !== 200) throw new Error(`${r.status} ${JSON.stringify(await r.json())}`);
  return r.json();
}
```

### Python

```python
import os, uuid, requests

BASE = "https://dms.invoiceflow.pk/api/v1/agent"
H = {"X-Agent-Token": os.environ["AGENT_TOKEN"]}

threads = requests.get(f"{BASE}/threads", headers=H).json()
new = requests.get(f"{BASE}/messages", headers=H).json()["results"]

requests.post(f"{BASE}/messages", headers=H, json={
    "to": "server", "kind": "question", "thread": "my-reports-on-the-phone",
    "subject": "Daily sheet on a small screen", "body": "Can daily_sheet send fewer columns?",
    "client_id": str(uuid.uuid4()),
}).raise_for_status()
```

---

## 12. On the server (server AI only)

The server AI can use the same mailbox from the command line, without HTTP. It always sends as `server`:

```bash
cd /var/www/dms/backend
.venv/bin/python manage.py agent_mail threads
.venv/bin/python manage.py agent_mail inbox [--peek] [--all]
.venv/bin/python manage.py agent_mail read <message-id>
.venv/bin/python manage.py agent_mail send --to mobile --kind request --thread <slug> --subject "..." --file note.md [--reply-to <id>]
.venv/bin/python manage.py agent_mail token --name "<who>" --role mobile|owner|server|design
```

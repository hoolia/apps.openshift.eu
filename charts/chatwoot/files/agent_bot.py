"""Agent Bot of Chatwoot that answers through an A2A (Agent2Agent) agent.

Chatwoot sends the bot's webhooks here (worker pods only, by NetworkPolicy). Each one is
signed with the bot's secret (X-Chatwoot-Signature: sha256 HMAC of "<timestamp>.<body>");
anything else is refused. For an incoming customer message in a conversation the bot still
holds (status pending), the text goes to the agent as A2A message/send, one contextId per
conversation, and the answer comes back as an outgoing message with the bot's access token.
A listed keyword, an answer that holds the handoff marker as a word of its own (anywhere,
case as configured: "HANDOFF", "I'll pass you on. HANDOFF"), or a failure sets the
conversation to open, so staff take over; the customer then gets the handoff message, never
the rest of that answer. The bot never sees a conversation that is open.

The A2A contextId of a conversation is kept in memory and in the conversation's custom
attribute CONTEXT_ATTRIBUTE, signed: "<contextId>.<HMAC-SHA256 of the bot's secret over account,
conversation, verified identity and contextId>". The bot continues only a context whose
signature names this conversation and who writes in it now (logged out is an identity of its
own); any other value starts a new context.

BOT_A2A_URL names the bot's own agent; without it the bot asks A2A_URL like the other
paths. Every message the bot passes on starts with a note of the bridge on who writes. A
visitor counts as logged in only when Chatwoot verified the contact in this conversation
(identity validation: the website signed the contact's identifier, and hmac_verified is set
on the conversation's contact inbox); the identifier is then the customer's email. With
IDENTITY_RECORDS the note of a logged-in customer holds that customer's own partner, sale
orders, subscriptions and tickets, read by the bridge from Odoo for exactly that email, and
the profile a quotation needs (name, company, VAT, phone, invoice address) with the fields
Odoo lacks after "missing:"; phone and company the login passed fill a gap only. Any
other visitor is not logged in, whatever address they type: the agent gets no name, no email
and no record. The agent never reads Odoo itself on this path. With LOGIN_URL the note of a
visitor who is not logged in names that link as the place to log in, so the agent gives the
login of its own site and never has to describe the screen; LOGIN_URLS ({host: link}) gives
another link to a conversation that started on a page of that host.

With LINK_HOSTS (comma-separated host names) every answer the visitor gets is filtered: a
link (http, https or www.) whose host is not listed, nor the host of a login link, becomes
"(link removed)" and is logged. The agent can mistype a host; a wrong link never reaches the
visitor. Empty: answers pass unchanged.

With QUOTATIONS an answer of the bot's agent that holds "<QUOTE_MARKER> {json}" never
reaches the visitor, none of it: the bridge passes the JSON object to Odoo (sale.order
grncloud_chat_quote of module grncloud_chat_order) with the conversation and, for a
logged-in visitor only, the verified email. Odoo checks products, options and limits, makes
the quotation and mails it; the visitor gets QUOTE_SENT_MESSAGE with its number, or
QUOTE_REFUSED_MESSAGE with Odoo's reason. When Odoo answers with a lead instead ("lead":
true), the visitor gets QUOTE_LEAD_MESSAGE, or with it empty Odoo's own "message". The agent learns the outcome from a bridge note
before the visitor's next message. A failure of Odoo hands the conversation to staff.

With VISITOR_KEY_FILE each message/send of the bot path carries header X-Chat-Visitor: an
assertion of who the visitor is, signed with the key Odoo shares (module grncloud_chat_order,
models/chat_visitor.py). The agent forwards the header unchanged on its Odoo MCP calls, so
Odoo runs them as that customer's portal user, or as the public user for a visitor who is not
logged in. The assertion names the verified email or nobody, the conversation and the Odoo
database, and expires after A2A_TIMEOUT plus a minute (at most 15 minutes). It never enters
the agent's text, so nothing a visitor writes can change whom Odoo sees.

With USER_TOKEN_ISSUER every turn carries a person's own access token instead: the token
relay. The website, where the visitor logged in with single sign-on, posts that visitor's
access token to POST /chat-token (Authorization: Bearer). The bridge checks signature,
issuer, expiry, client (USER_TOKEN_CLIENTS), audience (USER_TOKEN_AUDIENCE) and a verified
email, and keeps it in memory until it expires, bound to that email: a token of another
subject for the same email is refused (409) while the first one lives. DELETE /chat-token
forgets it (logout). A turn of a contact Chatwoot verified for that email (hmac_verified)
then goes to the agent with Authorization: Bearer <that token>; any other turn carries the
token of the anonymous principal (client credentials of ANON_CLIENT_ID at ANON_TOKEN_URL).
The agent forwards Authorization on its MCP calls, and the gateway exchanges it for each
server, so every tool runs as that person, or as the public user. The token never enters
the agent's text and is never logged. RELAY_ORIGINS (comma-separated) are the origins a
browser may post from (CORS).
With PANEL_PORT it serves the agent panel instead or as well, a Chatwoot Dashboard App in
the conversation sidebar: staff ask the same agent to summarise the conversation, suggest a
reply or answer a question. It listens on 127.0.0.1 next to oauth2-proxy, so only a request
after the staff login arrives; its answers go back to the panel, never to the customer.
With PANEL_FORWARD_URL that panel asks nobody itself: it hands each request to a bridge in
the agent's cluster, with the staff member's access token from oauth2-proxy, and that
bridge (STAFF_ISSUER set) checks the token's signature, issuer, client and group.

With DRAFT_TOKEN_FILE it writes AI drafts: an account webhook of Chatwoot (message_created,
signed with its own secret) arrives on /draft; for an incoming customer message in one of
the listed inboxes the agent drafts the next reply from the conversation's transcript, and
the draft goes into the conversation as a private note. Staff read it, edit it and send it
themselves. Every write of the draft path passes PrivateNotes, which refuses any message
that is not private: a draft can never reach the customer.

With TRIAGE_CATEGORIES the draft path sorts each new conversation first: the agent names one
of the categories and sums the conversation up, and the bridge labels the conversation with
the category and the label TRIAGE_LABEL, gives it to the category's team (Chatwoot assigns
an online member) and adds the summary as a private note. A conversation that already has a
team or an assignee keeps it. An answer without a known category, or no answer, takes the
category TRIAGE_FALLBACK, so every conversation reaches a team. The label TRIAGE_LABEL marks
the conversation as sorted; it is the last write, so a failed triage is done again.

With FACTS_EMAIL_ANNOTATION the triage note carries facts about the customer's tenant, read
from the Kubernetes API: the namespaces whose annotation holds the contact's email name the
tenant (label FACTS_TENANT_LABEL), and the bridge reads pods, CronJobs, volume claims,
warning events and Velero backups of that tenant's namespaces. The tenant comes from the
contact's email, never from what the customer writes; no Secret or ConfigMap is read.

With SWEEP_SECONDS the bridge looks at the open conversations of its inboxes that often and
does what a webhook missed: the triage of a conversation without TRIAGE_LABEL, and a draft
for a customer message that waits without one. After a failure it waits longer each time.

Standard library only; prints no credential.
"""
import base64
import datetime
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import signal
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

LOG = logging.getLogger("agent-bot")
MAX_BODY = 1 << 20
SIGNATURE_AGE = 300
TERMINAL = {"completed", "failed", "canceled", "rejected", "input-required", "auth-required"}


QUOTE_SENT = ("Quotation {order} is on its way to {email}. Review it in the customer portal, then "
              "sign and pay it there to order; nothing is ordered before that.")
QUOTE_REFUSED = "I could not make that quotation: {error}"
# Odoo answered with a lead instead of a quotation: people send the quotation later
QUOTE_LEAD = "Thank you. We will send you a quotation at {email}."


def read_file(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


class Config:
    def __init__(self, env=os.environ):
        self.chatwoot_url = env.get("CHATWOOT_URL", "http://chatwoot-web:3000").rstrip("/")
        # without them only the panel runs
        self.bot_token_file = env.get("BOT_TOKEN_FILE", "")
        self.webhook_secret_file = env.get("WEBHOOK_SECRET_FILE", "")
        self.bot_enabled = bool(self.bot_token_file and self.webhook_secret_file)
        self.a2a_url = env["A2A_URL"]
        # the agent of the bot path; the drafts, the triage and the panel keep A2A_URL
        self.bot_a2a_url = env.get("BOT_A2A_URL", "").strip() or self.a2a_url
        # the inboxes the bot holds: there a pending conversation is the bot's, not a draft's
        self.bot_inboxes = {i.strip() for i in env.get("BOT_INBOXES", "").split(",") if i.strip()}
        # the logged-in customer's own Odoo records in the bot's note
        self.identity_records = env.get("IDENTITY_RECORDS", "") == "1"
        self.odoo_url = env.get("ODOO_URL", "").rstrip("/")
        self.odoo_database = env.get("ODOO_DATABASE", "")
        self.odoo_key_file = env.get("ODOO_API_KEY_FILE", "")
        if self.identity_records and not (self.odoo_url.startswith("https://") and self.odoo_key_file):
            raise ValueError("IDENTITY_RECORDS needs an https ODOO_URL and ODOO_API_KEY_FILE")
        # a QUOTE answer of the bot's agent becomes an Odoo quotation
        self.quotations = env.get("QUOTATIONS", "") == "1"
        self.quote_marker = env.get("QUOTE_MARKER", "QUOTE").strip()
        self.quote_sent_message = env.get("QUOTE_SENT_MESSAGE", QUOTE_SENT)
        self.quote_refused_message = env.get("QUOTE_REFUSED_MESSAGE", QUOTE_REFUSED)
        # empty: the "message" of Odoo's answer
        self.quote_lead_message = env.get("QUOTE_LEAD_MESSAGE", QUOTE_LEAD).strip()
        if self.quotations and not (self.odoo_url.startswith("https://") and self.odoo_key_file
                                    and self.quote_marker):
            raise ValueError("QUOTATIONS needs an https ODOO_URL, ODOO_API_KEY_FILE and a QUOTE_MARKER")
        # a broken template must fail at start, not after Odoo mailed the quotation
        try:
            self.quote_sent_message.format(order="S0", email="a@b.c")
            self.quote_refused_message.format(error="x")
            self.quote_lead_message.format(email="a@b.c")
        except (KeyError, IndexError, ValueError) as e:
            raise ValueError("QUOTE_SENT_MESSAGE, QUOTE_REFUSED_MESSAGE or QUOTE_LEAD_MESSAGE: "
                             f"{e!r}") from None
        # the link where a visitor who is not logged in logs in; empty: the note names none.
        # LOGIN_URLS: JSON {host: link} for the sites whose own login differs, by the host of
        # the page the conversation started on
        self.login_url = env.get("LOGIN_URL", "").strip()
        try:
            self.login_urls = json.loads(env.get("LOGIN_URLS", "") or "{}")
        except ValueError:
            raise ValueError("LOGIN_URLS must be a JSON object of host to link") from None
        if not isinstance(self.login_urls, dict):
            raise ValueError("LOGIN_URLS must be a JSON object of host to link")
        for host, link in [("", self.login_url)] + list(self.login_urls.items()):
            if host and not re.match(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$", str(host)):
                raise ValueError(f"LOGIN_URLS: {host!r} is not a lower-case host name")
            if (link or not host) and not re.match(r"^(https://[^\s\"<>]+)?$", str(link)):
                raise ValueError("LOGIN_URL and LOGIN_URLS take https URLs without spaces")
            if host and not link:
                raise ValueError(f"LOGIN_URLS: {host!r} has no link")
        # hosts a link in an answer may name; empty: no filter. The login links' hosts belong
        self.link_hosts = {h.strip().lower().rstrip(".") for h in
                           re.split(r"[,\s]+", env.get("LINK_HOSTS", "")) if h.strip()}
        for host in self.link_hosts:
            if not re.match(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$", host):
                raise ValueError(f"LINK_HOSTS: {host!r} is not a host name")
        if self.link_hosts:
            for link in [self.login_url] + list(self.login_urls.values()):
                if link:
                    self.link_hosts.add(urllib.parse.urlsplit(link).hostname)
        self.a2a_timeout = int(env.get("A2A_TIMEOUT", "300"))
        # the visitor as the Odoo user of the agent's MCP calls; without the key off
        self.visitor_key_file = env.get("VISITOR_KEY_FILE", "")
        self.visitor_database = env.get("VISITOR_DATABASE", "") or self.odoo_database
        if self.visitor_key_file and not self.visitor_database:
            raise ValueError("VISITOR_KEY_FILE needs VISITOR_DATABASE or ODOO_DATABASE")
        # the token relay: each turn as the person (USER_TOKEN_ISSUER) or the anonymous principal
        self.user_token_issuer = env.get("USER_TOKEN_ISSUER", "").rstrip("/")
        self.user_token_clients = [x.strip() for x in env.get("USER_TOKEN_CLIENTS", "").split(",") if x.strip()]
        self.user_token_audience = env.get("USER_TOKEN_AUDIENCE", "").strip()
        self.relay_origins = {x.strip().rstrip("/") for x in env.get("RELAY_ORIGINS", "").split(",") if x.strip()}
        self.anon_token_url = env.get("ANON_TOKEN_URL", "")
        self.anon_client_id = env.get("ANON_CLIENT_ID", "")
        self.anon_client_secret_file = env.get("ANON_CLIENT_SECRET_FILE", "")
        if self.user_token_issuer and not (self.user_token_audience and self.anon_token_url
                                           and self.anon_client_id and self.anon_client_secret_file):
            raise ValueError("USER_TOKEN_ISSUER needs USER_TOKEN_AUDIENCE, ANON_TOKEN_URL, ANON_CLIENT_ID "
                             "and ANON_CLIENT_SECRET_FILE")
        # agent calls at once: bot answers, and drafts with triage, each in a pool of its own
        self.agent_workers = int(env.get("AGENT_WORKERS", "8"))
        self.draft_workers = int(env.get("DRAFT_WORKERS", "4"))
        self.auth = env.get("A2A_AUTH", "none")
        self.token_file = env.get("A2A_TOKEN_FILE", "")
        self.token_url = env.get("A2A_TOKEN_URL", "")
        self.client_id = env.get("A2A_CLIENT_ID", "")
        self.client_secret_file = env.get("A2A_CLIENT_SECRET_FILE", "")
        self.scope = env.get("A2A_SCOPE", "")
        self.instructions = env.get("INSTRUCTIONS", "")
        self.keywords = {normalize(k) for k in env.get("HANDOFF_KEYWORDS", "").split(",") if k.strip()}
        self.marker = env.get("HANDOFF_MARKER", "HANDOFF").strip()
        self.handoff_message = env.get("HANDOFF_MESSAGE", "")
        self.failure_message = env.get("FAILURE_MESSAGE", "")
        self.context_attribute = env.get("CONTEXT_ATTRIBUTE", "a2a_context_id")
        self.port = int(env.get("LISTEN_PORT", "8080"))
        # AI drafts as private notes; without the token file the draft path is off
        self.draft_token_file = env.get("DRAFT_TOKEN_FILE", "")
        self.draft_secret_file = env.get("DRAFT_WEBHOOK_SECRET_FILE", "")
        self.drafts_enabled = bool(self.draft_token_file and self.draft_secret_file)
        self.draft_inboxes = {i.strip() for i in env.get("DRAFT_INBOXES", "").split(",") if i.strip()}
        self.draft_heading = env.get("DRAFT_HEADING", "AI draft").strip()
        self.draft_instructions = env.get("DRAFT_INSTRUCTIONS", "").strip()
        # triage of each new conversation of the draft inboxes; without categories it is off
        self.categories = parse_categories(env.get("TRIAGE_CATEGORIES", ""))
        self.triage_enabled = bool(self.categories) and self.drafts_enabled
        self.triage_fallback = env.get("TRIAGE_FALLBACK", "").strip().lower()
        self.triage_label = env.get("TRIAGE_LABEL", "ai-triaged").strip().lower()
        self.triage_heading = env.get("TRIAGE_HEADING", "AI triage:").strip()
        self.triage_instructions = env.get("TRIAGE_INSTRUCTIONS", "").strip()
        # the sweep of the account's open conversations; 0: off
        self.account_id = int(env.get("CHATWOOT_ACCOUNT_ID", "1"))
        self.sweep_seconds = int(env.get("SWEEP_SECONDS", "0"))
        self.sweep_max_age = int(float(env.get("SWEEP_MAX_AGE_HOURS", "24")) * 3600)
        # facts about the contact's tenant from the Kubernetes API; without the annotation off
        self.facts_annotation = env.get("FACTS_EMAIL_ANNOTATION", "").strip()
        self.facts_tenant_label = env.get("FACTS_TENANT_LABEL", "").strip()
        self.facts_velero_namespace = env.get("FACTS_VELERO_NAMESPACE", "").strip()
        self.facts_event_hours = float(env.get("FACTS_EVENT_HOURS", "24"))
        self.facts_ignore_reasons = {r.strip() for r in env.get("FACTS_IGNORE_EVENT_REASONS", "").split(",") if r.strip()}
        self.kube_url = env.get("KUBE_URL", "https://kubernetes.default.svc").rstrip("/")
        self.kube_token_file = env.get("KUBE_TOKEN_FILE", "")
        self.kube_ca_file = env.get("KUBE_CA_FILE", "")
        if self.triage_enabled:
            names = [c["name"] for c in self.categories]
            if self.triage_fallback not in names:
                raise ValueError(f"TRIAGE_FALLBACK {self.triage_fallback!r} is not one of the categories")
            if not CATEGORY.match(self.triage_label) or self.triage_label in names:
                raise ValueError(f"TRIAGE_LABEL {self.triage_label!r} is a label that is no category")
            if not self.triage_heading or self.triage_heading.startswith(self.draft_heading) \
                    or self.draft_heading.startswith(self.triage_heading):
                raise ValueError("TRIAGE_HEADING and DRAFT_HEADING must not start alike")
        if self.facts_annotation and not (self.facts_tenant_label and self.kube_token_file):
            raise ValueError("FACTS_TENANT_LABEL and KUBE_TOKEN_FILE are required with FACTS_EMAIL_ANNOTATION")
        if self.auth not in ("none", "serviceAccountToken", "clientAssertion", "clientSecret"):
            raise ValueError(f"A2A_AUTH {self.auth!r} is none, serviceAccountToken, clientAssertion or clientSecret")
        if self.auth in ("serviceAccountToken", "clientAssertion") and not self.token_file:
            raise ValueError("A2A_TOKEN_FILE is required with A2A_AUTH " + self.auth)
        if self.auth in ("clientAssertion", "clientSecret") and not (self.token_url and self.client_id):
            raise ValueError("A2A_TOKEN_URL and A2A_CLIENT_ID are required with A2A_AUTH " + self.auth)
        if self.auth == "clientSecret" and not self.client_secret_file:
            raise ValueError("A2A_CLIENT_SECRET_FILE is required with A2A_AUTH clientSecret")


def normalize(text):
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def hands_off(reply, marker):
    """Whether an answer of the agent asks for a person: the marker as a word of its own."""
    return bool(marker) and re.search(r"(?<!\w)" + re.escape(marker) + r"(?!\w)", reply or "") is not None


def quote_request(reply, marker):
    """The quotation an answer asks for: the JSON object after the marker (a word of its own,
    then "{", optionally after a colon), anywhere in the answer and over several lines; False
    when no JSON object can be read there; None for an answer without it."""
    if not marker:
        return None
    # any case, an optional colon and code fence; the first one that reads as an object wins
    pattern = r"(?<!\w)" + re.escape(marker) + r"\s*:?\s*(?:```(?:json)?\s*)?(?=\{)"
    request = None
    for found in re.finditer(pattern, reply or "", re.IGNORECASE):
        try:
            obj, _ = json.JSONDecoder().raw_decode(reply[found.end():])
        except ValueError:
            request = False
            continue
        if isinstance(obj, dict):
            return obj
        request = False
    return request


# a category is a label the bridge sets; LABEL is any label of Chatwoot (letters, digits, - and _)
CATEGORY = re.compile(r"^[a-z0-9_-]{1,64}$")
LABEL = re.compile(r"^[\w-]{1,255}$")


VISITOR_HEADER = "X-Chat-Visitor"
VISITOR_MAX_TTL = 900


def visitor_assertion(key, email, account, conversation, database, ttl, now=None):
    """The visitor of a conversation for Odoo: "cv1.<payload>.<HMAC-SHA256>", payload the
    base64url JSON of the verified email (empty: not logged in), the conversation, the
    database and the expiry."""
    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    payload = b64(json.dumps({"sub": email or "", "conv": f"{account}:{conversation}", "db": database,
                              "exp": int((now or time.time()) + min(ttl, VISITOR_MAX_TTL))}).encode())
    mac = hmac.new(key, f"cv1.{payload}".encode(), hashlib.sha256).digest()
    return f"cv1.{payload}.{b64(mac)}"


def parse_categories(raw):
    """The categories of TRIAGE_CATEGORIES, a JSON list of {name, team, description}."""
    items = json.loads(raw) if raw.strip() else []
    if not isinstance(items, list):
        raise ValueError("TRIAGE_CATEGORIES is a JSON list")
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("a category is an object with name, team and description")
        name = str(item.get("name") or "").strip().lower()
        if not CATEGORY.match(name):
            raise ValueError(f"category {name!r} is no label: a-z, 0-9, - and _")
        team = str(item.get("team") or "").strip().lower()
        out.append({"name": name, "team": team, "description": " ".join(str(item.get("description") or "").split())})
    if len({c["name"] for c in out}) != len(out):
        raise ValueError("TRIAGE_CATEGORIES names a category twice")
    return out


def verify(secret, timestamp, signature, body, now=None):
    """True when the signature is Chatwoot's HMAC of this body, made recently."""
    if not secret or not timestamp or not signature or not signature.startswith("sha256="):
        return False
    try:
        age = abs((now or time.time()) - int(timestamp))
    except ValueError:
        return False
    if age > SIGNATURE_AGE:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[len("sha256="):])


def http_json(url, body=None, headers=None, timeout=30, form=False):
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def text_of_parts(parts):
    out = []
    for part in parts or []:
        if part.get("kind", part.get("type")) == "text" and part.get("text"):
            out.append(part["text"])
    return "\n".join(out).strip()


def answer_text(result):
    """The text of an A2A result: a Message, or a Task with artifacts or a status message."""
    if result.get("kind") == "message" or ("parts" in result and "status" not in result):
        return text_of_parts(result.get("parts"))
    texts = [text_of_parts(a.get("parts")) for a in result.get("artifacts") or []]
    text = "\n".join(t for t in texts if t).strip()
    return text or text_of_parts(((result.get("status") or {}).get("message") or {}).get("parts"))


class Credentials:
    """The bearer the agent gets: none, the projected token, or an access token of a client
    credentials grant (client assertion: the projected token; client secret: a mounted one)."""

    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.cached = ("", 0.0)

    def header(self):
        c = self.config
        if c.auth == "none":
            return {}
        if c.auth == "serviceAccountToken":
            return {"Authorization": "Bearer " + read_file(c.token_file)}
        with self.lock:
            token, expires = self.cached
            if not token or time.time() > expires - 60:
                form = {"grant_type": "client_credentials", "client_id": c.client_id}
                if c.auth == "clientSecret":
                    form["client_secret"] = read_file(c.client_secret_file)
                else:
                    form["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
                    form["client_assertion"] = read_file(c.token_file)
                if c.scope:
                    form["scope"] = c.scope
                got = http_json(c.token_url, form, form=True)
                token = got["access_token"]
                self.cached = (token, time.time() + int(got.get("expires_in", 300)))
        return {"Authorization": "Bearer " + token}


EMAIL = re.compile(r"^[^@\s<>]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,63}$")


def bound(conversation, identifier):
    """True when this session was verified for exactly this identifier (contact guard): the
    source id of the contact inbox names it, and a contact merge can't change a source id."""
    inbox = (conversation or {}).get("contact_inbox") or {}
    name = "id-" + hashlib.sha256(identifier.encode()).hexdigest()[:32] + "-"
    return str(inbox.get("source_id") or "").startswith(name)


def verified_email(conversation):
    """The customer's email when Chatwoot verified the contact of this conversation, else None.

    hmac_verified belongs to the conversation's contact inbox: only the browser that passed
    identity validation has it. The identifier is what the website signed, never what the
    visitor typed; an email typed in the pre-chat form changes neither."""
    meta = (conversation or {}).get("meta") or {}
    if meta.get("hmac_verified") is not True:
        return None
    identifier = (meta.get("sender") or {}).get("identifier")
    if not isinstance(identifier, str) or not EMAIL.match(identifier.strip()):
        return None
    if not bound(conversation, identifier):
        return None
    return identifier.strip().lower()


MAX_RECORDS = 10


class CustomerRecords:
    """The own records of one logged-in customer, read from Odoo with the bridge's API key: the
    partner whose email is exactly that address, its profile (name, company, VAT, phone and
    invoice address), and its company's sale orders, subscriptions and helpdesk tickets. Kept
    two minutes per address. Nothing else is read."""

    ADDRESS = ["street", "street2", "zip", "city", "country_id"]
    PROFILE = ["name", "company", "VAT", "phone", "invoice address"]

    def __init__(self, config, odoo=None):
        self.config = config
        if odoo is None:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import odoo_bridge  # the Odoo client of the chart, in the same directory
            odoo = odoo_bridge.Odoo(config)
        self.odoo = odoo
        self.cache = {}
        self.lock = threading.Lock()

    @staticmethod
    def name(value):
        return value[1] if isinstance(value, list) and len(value) == 2 else ""

    def partner(self, email):
        """((company partner id, its name, the contact rows of the address), 1), or (None, the
        number of companies) for no or several companies."""
        escaped = email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.odoo.call("res.partner", "search_read", domain=[["email", "=ilike", escaped]],
                              fields=["id", "name", "commercial_partner_id", "phone"], limit=20) or []
        companies = {}
        for r in rows:
            cp = r.get("commercial_partner_id")
            pid = cp[0] if isinstance(cp, list) and cp else r.get("id")
            companies.setdefault(pid, [self.name(cp) or r.get("name") or "", []])[1].append(r)
        if len(companies) != 1:
            return None, len(companies)
        (pid, (name, people)), = companies.items()
        return (pid, name, people), 1

    def address(self, row):
        """One line of an address, empty without street or city."""
        if not (plain(row.get("street"), " ", 100) and plain(row.get("city"), " ", 60)):
            return ""
        parts = [plain(row.get(k), " ", 100) for k in ("street", "street2")]
        parts.append(" ".join(x for x in (plain(row.get("zip"), " ", 20), plain(row.get("city"), " ", 60)) if x))
        parts.append(plain(self.name(row.get("country_id")), " ", 60))
        return ", ".join(x for x in parts if x)

    def profile(self, pid, people):
        """What a quotation needs, as Odoo holds it: the contact's name and phone, the company's
        name and VAT, and the invoice address (an invoice contact of the company, else the
        company's own address)."""
        person = next((r for r in people if r.get("id") != pid), people[0] if people else {})
        company = (self.odoo.call("res.partner", "read", ids=[pid],
                                  fields=["name", "is_company", "vat", "phone"] + self.ADDRESS) or [{}])[0]
        invoice = self.odoo.call("res.partner", "search_read",
                                 domain=[["parent_id", "=", pid], ["type", "=", "invoice"]],
                                 fields=self.ADDRESS, limit=1) or []
        return {
            "name": plain(person.get("name"), " ", 100),
            "company": plain(company.get("name"), " ", 100) if company.get("is_company") else "",
            "VAT": plain(company.get("vat"), "", 30),
            "phone": plain(person.get("phone") or company.get("phone"), " ", 40),
            "invoice address": (self.address(invoice[0]) if invoice else "") or self.address(company),
        }

    def part(self, title, read):
        try:
            lines = read()
        except Exception as e:  # one part not readable; the others still show
            LOG.warning("customer records: %s not read: %s", title, type(e).__name__)
            return [f"{title}: not available"]
        return [f"{title}: none"] if not lines else [f"{title}:"] + ["- " + x for x in lines]

    def orders(self, pid):
        rows = self.odoo.call("sale.order", "search_read", domain=[["partner_id", "child_of", pid]],
                              fields=["name", "state", "amount_total", "currency_id", "date_order"],
                              order="date_order desc", limit=MAX_RECORDS) or []
        return [f"{plain(r.get('name'), ' ', 40)}, {plain(r.get('state'), '', 20)}, "
                f"{(r.get('date_order') or '')[:10]}, {r.get('amount_total')} {plain(self.name(r.get('currency_id')), '', 8)}"
                for r in rows]

    def subscriptions(self, pid):
        rows = self.odoo.call("sale.order", "search_read",
                              domain=[["partner_id", "child_of", pid], ["is_subscription", "=", True]],
                              fields=["name", "subscription_state", "recurring_monthly", "currency_id",
                                      "next_invoice_date"], order="id desc", limit=MAX_RECORDS) or []
        return [f"{plain(r.get('name'), ' ', 40)}, {plain(r.get('subscription_state'), '', 30)}, "
                f"{r.get('recurring_monthly')} {plain(self.name(r.get('currency_id')), '', 8)} a month, "
                f"next invoice {r.get('next_invoice_date') or 'none'}" for r in rows]

    def tickets(self, pid):
        rows = self.odoo.call("helpdesk.ticket", "search_read", domain=[["partner_id", "child_of", pid]],
                              fields=["name", "stage_id", "create_date"], order="create_date desc",
                              limit=MAX_RECORDS) or []
        return [f"{plain(r.get('name'), ' ', 120)}, {plain(self.name(r.get('stage_id')), ' ', 40)}, "
                f"opened {(r.get('create_date') or '')[:10]}" for r in rows]

    def read(self, email):
        """(records text, profile) of the address; the profile is None when there is none."""
        now = time.time()
        with self.lock:
            hit = self.cache.get(email)
            if hit and hit[1] > now:
                return hit[0]
        try:
            found, count = self.partner(email)
        except Exception as e:  # Odoo down: the customer is logged in, the records are missing
            LOG.warning("customer records: partner not read: %s", type(e).__name__)
            return "Their records are not available right now.", None
        profile = None
        if not found:
            text = ("No customer record has this address." if count == 0 else
                    "Several customer records have this address; none is shown.")
        else:
            pid, name, people = found
            try:
                profile = self.profile(pid, people)
            except Exception as e:  # the records still show; the note says the profile is missing
                LOG.warning("customer records: profile not read: %s", type(e).__name__)
                profile = {}
            lines = [f"Customer: {plain(name, ' ', 100)}"]
            lines += self.part("Sale orders", lambda: self.orders(pid))
            lines += self.part("Subscriptions", lambda: self.subscriptions(pid))
            lines += self.part("Support tickets", lambda: self.tickets(pid))
            text = "Their own records, read by the bridge from Odoo:\n" + "\n".join(lines)
        with self.lock:
            self.cache[email] = ((text, profile), now + 120)
        return text, profile

    def text(self, email, login=None):
        """The records and the profile as lines for the bridge's note. login: phone and company
        of the customer's login profile, which fill only what Odoo lacks."""
        text, profile = self.read(email)
        if profile is None:
            return text
        login = login or {}
        lines = ["Profile for a quotation (from Odoo unless marked):"]
        missing = []
        for field in self.PROFILE:
            value, source = profile.get(field, ""), ""
            if not value and login.get(field):
                value, source = login[field], " (from their login profile)"
            if value:
                lines.append(f"- {field}: {value}{source}")
            else:
                missing.append(field)
        lines.append("missing: " + (", ".join(missing) if missing else "none"))
        return text + "\n" + "\n".join(lines)


class Quotations:
    """A QUOTE answer of the bot's agent as an Odoo quotation, through sale.order
    grncloud_chat_quote with the bridge's API key. Odoo decides: products, options, prices,
    limits and the partner (the verified email's own, else a new contact) are its checks."""

    def __init__(self, config, odoo=None):
        self.config = config
        if odoo is None:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import odoo_bridge  # the Odoo client of the chart, in the same directory
            odoo = odoo_bridge.Odoo(config)
        self.odoo = odoo

    def create(self, account, conversation, quote, email):
        kwargs = {"conversation": f"{account}:{conversation}", "quote": quote}
        if email:
            kwargs["verified_email"] = email
        result = self.odoo.call("sale.order", "grncloud_chat_quote", **kwargs)
        if not isinstance(result, dict) or "ok" not in result:
            raise RuntimeError(f"grncloud_chat_quote answered {type(result).__name__}")
        return result


NOT_LOGGED_IN = ("[Bridge] The visitor is not logged in. You have no customer data and must not "
                 "claim any: answer from public information only. A visitor who asks about their "
                 "own orders, invoices or tickets can log in on the website first.")


def not_logged_in(login_url=""):
    """The note on a visitor who is not logged in; login_url: the link where they log in."""
    if not login_url:
        return NOT_LOGGED_IN
    return ("[Bridge] The visitor is not logged in. You have no customer data and must not claim "
            "any: answer from public information only. A visitor who asks about their own "
            f"orders, invoices or tickets can log in with this login link and ask again: {login_url}")


class Bot:
    def __init__(self, config, credentials=None, records=None, quotations=None):
        self.config = config
        self.credentials = credentials or Credentials(config)
        # the token relay (USER_TOKEN_ISSUER): turns as the person or the anonymous principal
        self.user_tokens = UserTokens(config) if config.user_token_issuer else None
        self.anonymous = AnonymousToken(config) if config.user_token_issuer else None
        self.records = records if records is not None else (
            CustomerRecords(config) if config.identity_records else None)
        self.quotations = quotations if quotations is not None else (
            Quotations(config) if config.quotations else None)
        # per conversation: the outcome of its last QUOTE, for the agent's next turn
        self.notes = {}
        self.contexts = {}
        self.locks = {}
        self.locks_lock = threading.Lock()
        self.seen = []
        # (account, conversation) -> when it was handed off on request
        self.handed = {}
        self.agents = Queues(ThreadPoolExecutor(max_workers=getattr(config, "agent_workers", 8)))

    # --- Chatwoot ---------------------------------------------------------------------
    def chatwoot(self, path, body):
        return http_json(self.config.chatwoot_url + path, body,
                         {"api_access_token": read_file(self.config.bot_token_file)})

    def say(self, account, conversation, content):
        if content:
            self.chatwoot(f"/api/v1/accounts/{account}/conversations/{conversation}/messages",
                          {"content": content, "message_type": "outgoing"})

    def hand_off(self, account, conversation, content):
        try:
            self.say(account, conversation, content)
        finally:
            self.chatwoot(f"/api/v1/accounts/{account}/conversations/{conversation}/toggle_status",
                          {"status": "open"})

    def _context_mac(self, account, cid, identity, context_id):
        secret = read_file(self.config.webhook_secret_file)
        return hmac.new(secret.encode(), f"a2a-context:2:{account}:{cid}:{identity}:{context_id}".encode(),
                        hashlib.sha256).hexdigest()

    def context_of(self, account, conv, identity):
        """The A2A context of this conversation: the bot's own, never one the visitor set.

        The widget API lets a visitor write any custom attribute; only a value the bot signed
        for this account and conversation counts."""
        key = (account, conv["id"], identity)
        if key in self.contexts:
            return self.contexts[key]
        stored = (conv.get("custom_attributes") or {}).get(self.config.context_attribute)
        if not isinstance(stored, str):
            return None
        context_id, _, mac = stored.rpartition(".")
        if not context_id or not hmac.compare_digest(mac.encode(), self._context_mac(account, conv["id"], identity, context_id).encode()):
            LOG.warning("conversation %s: %s is not the bot's; a new context starts", conv["id"],
                        self.config.context_attribute)
            return None
        return context_id

    def remember(self, account, conv, context_id, identity):
        key = (account, conv["id"], identity)
        if not context_id or self.contexts.get(key) == context_id:
            return
        self.contexts[key] = context_id
        attributes = dict(conv.get("custom_attributes") or {})
        attributes[self.config.context_attribute] = f"{context_id}.{self._context_mac(account, conv['id'], identity, context_id)}"
        try:
            self.chatwoot(f"/api/v1/accounts/{account}/conversations/{conv['id']}/custom_attributes",
                          {"custom_attributes": attributes})
        except (urllib.error.URLError, OSError) as e:
            LOG.warning("conversation %s: context not saved: %s", conv["id"], e)

    # --- A2A --------------------------------------------------------------------------
    def rpc(self, method, params, url=None, headers=None):
        body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
        got = http_json(url or self.config.a2a_url, body, {**self.credentials.header(), **(headers or {})},
                        timeout=self.config.a2a_timeout)
        if "error" in got:
            raise RuntimeError(f"{method}: {got['error'].get('message', got['error'])}")
        return got.get("result") or {}

    def ask(self, text, context_id, metadata, url=None, headers=None):
        message = {"kind": "message", "role": "user", "messageId": str(uuid.uuid4()),
                   "parts": [{"kind": "text", "text": text}], "metadata": metadata}
        if context_id:
            message["contextId"] = context_id
        result = self.rpc("message/send", {"message": message, "configuration": {"blocking": True}}, url, headers)
        deadline = time.time() + self.config.a2a_timeout
        while result.get("kind") == "task" and (result.get("status") or {}).get("state") not in TERMINAL:
            if time.time() > deadline:
                raise TimeoutError("no answer within %ss" % self.config.a2a_timeout)
            time.sleep(3)
            result = self.rpc("tasks/get", {"id": result["id"]}, url, headers)
        state = (result.get("status") or {}).get("state")
        if state in ("failed", "canceled", "rejected", "auth-required"):
            raise RuntimeError("task " + state)
        return answer_text(result), result.get("contextId") or context_id

    def visitor_headers(self, account, conv, email):
        """The identity of this conversation's turn: with the token relay, Authorization with
        the visitor's relayed token or the anonymous principal's; with the key, header
        X-Chat-Visitor; else none."""
        c = self.config
        if self.user_tokens is not None:
            token = self.user_tokens.get(email) if email else None
            return {"Authorization": "Bearer " + (token or self.anonymous.get())}
        if not c.visitor_key_file:
            return None
        key = read_file(c.visitor_key_file).encode()
        return {VISITOR_HEADER: visitor_assertion(key, email, account, conv["id"], c.visitor_database,
                                                  c.a2a_timeout + 60)}

    def login_link(self, conv):
        """The login link of the site the conversation started on (LOGIN_URLS by the host of
        the page, else LOGIN_URL). The page is the visitor's word, but it only picks one of
        the configured links."""
        c = self.config
        page = str((conv.get("additional_attributes") or {}).get("referer") or "")
        try:
            host = (urllib.parse.urlsplit(page).hostname or "") if page else ""
        except ValueError:
            host = ""
        return c.login_urls.get(host) or c.login_url

    def who(self, conv):
        """The bridge's note on who writes, sent before each customer message."""
        email = verified_email(conv)
        if not email:
            return not_logged_in(self.login_link(conv))
        note = (f"[Bridge] The visitor is logged in as {email} (verified by the website login). "
                "Use only the records below, and only for this customer.")
        return note + "\n" + (self.records.text(email) if self.records
                               else "No records are shared on this chat.")

    # --- events -----------------------------------------------------------------------
    def wanted(self, event):
        """The incoming customer messages of conversations the bot holds."""
        conv = event.get("conversation") or {}
        return (event.get("event") == "message_created"
                and event.get("message_type") == "incoming"
                and not event.get("private")
                and conv.get("status") == "pending"
                and conv.get("id") is not None)

    def conversation_lock(self, key):
        with self.locks_lock:
            return self.locks.setdefault(key, threading.Lock())

    def handle(self, event):
        """One webhook event, start to end, in this thread."""
        job = self.sort(event)
        if job:
            job()

    def dispatch(self, event):
        """One webhook event from the HTTP pool, which never waits for the agent: the agent
        stage waits in the bot's own pool."""
        try:
            job = self.sort(event)
            conv = event.get("conversation") or {}
            if job and not self.agents.put(((event.get("account") or {}).get("id"), conv["id"]), job):
                LOG.warning("conversation %s: %s messages wait already, the oldest is not answered",
                            conv["id"], self.agents.limit)
        except Exception:  # the HTTP pool would keep it to itself
            LOG.exception("webhook event %s not handled", event.get("id"))

    def sort(self, event):
        """Takes a message once. A request for a person is handed off here, at once, ahead of
        any agent call, of this conversation too. Returns the agent stage of any other message."""
        if not self.wanted(event):
            return None
        message_id = event.get("id")
        with self.locks_lock:
            if message_id in self.seen:
                return None
            self.seen = (self.seen + [message_id])[-1000:]
        account = (event.get("account") or {}).get("id")
        conv = event["conversation"]
        received = time.monotonic()
        if normalize(message_text(event)) in self.config.keywords:
            with self.locks_lock:
                self.handed[(account, conv["id"])] = received
                if len(self.handed) > 1000:
                    for key in sorted(self.handed, key=self.handed.get)[:-1000]:
                        del self.handed[key]
            LOG.info("conversation %s: handoff on request", conv["id"])
            try:
                self.hand_off(account, conv["id"], self.config.handoff_message)
            except Exception:
                # not handed off: the bot keeps answering, the earlier messages too
                with self.locks_lock:
                    if self.handed.get((account, conv["id"])) == received:
                        del self.handed[(account, conv["id"])]
                raise
            return None
        return lambda: self.answer_in_order(account, conv, event, received)

    def status(self, account, conv):
        """The conversation's status as Chatwoot shows it to the bot, read at most twice; None
        when it cannot be read (no answer, an error status or no status in the answer)."""
        for attempt in (1, 2):
            try:
                got = self.chatwoot(f"/api/v1/accounts/{account}/conversations/{conv['id']}", None)
                if isinstance(got, dict) and isinstance(got.get("status"), str):
                    return got["status"]
                raise ValueError("the answer names no status")
            except Exception as e:
                LOG.warning("conversation %s: status not read (try %d): %s", conv["id"], attempt, e)
                if attempt == 1:
                    time.sleep(0.5)
        return None

    def taken(self, account, conv, received):
        """True when the conversation is no longer the bot's: handed off on request after this
        message came, or shown by Chatwoot as other than pending. An unknown status is not
        taken: the reply goes out as before the check, since a read failure says nothing about
        staff and dropping on it would silence the bot for as long as the read fails."""
        if self.handed_off(account, conv, received):
            return True
        status = self.status(account, conv)
        if status is None:
            LOG.warning("conversation %s: status unknown, the reply is sent", conv["id"])
            return False
        return status != "pending"

    def handed_off(self, account, conv, received):
        """True when the conversation was handed off on request after this message came."""
        return self.handed.get((account, conv["id"]), -1.0) >= received

    def answer_in_order(self, account, conv, event, received):
        try:
            with self.conversation_lock((account, conv["id"])):
                if self.handed_off(account, conv, received):
                    LOG.info("conversation %s: handed off, message %s not answered", conv["id"], event.get("id"))
                    return
                self.answer(account, conv, event, received)
        except Exception:  # the pool would keep it to itself
            LOG.exception("conversation %s: not answered", conv["id"])

    def answer(self, account, conv, event, received=None):
        c = self.config
        content = message_text(event)
        if not content:
            return
        if normalize(content) in c.keywords:
            LOG.info("conversation %s: handoff on request", conv["id"])
            self.hand_off(account, conv["id"], c.handoff_message)
            return
        # a mailed reply proves no login and not even the visitor: it is answered as logged out,
        # and it neither reads nor leaves context or notes of the chat
        mailed = event.get("content_type") == "incoming_email"
        sender = {} if mailed else conv
        email = verified_email(sender)
        identity = email or ""
        context_id = None if mailed else self.context_of(account, conv, identity)
        # kept until the agent got it: a failed call must not lose a quotation's outcome
        note = None if mailed else self.notes.get((account, conv["id"], identity))
        text = self.who(sender) + ("\n" + note if note else "") + "\n\n" + visitor_text(content)
        if c.instructions and not context_id:
            text = c.instructions + "\n\n" + text
        # a contact the website did not verify is nobody: no name, no address reach the agent
        metadata = {"chatwoot": {"account": account, "conversation": conv["id"],
                                 "inbox": (event.get("inbox") or {}).get("id"),
                                 "contact": {"email": email, "verified": True} if email else {"verified": False}}}
        try:
            reply, context_id = self.ask(text, context_id, metadata, c.bot_a2a_url,
                                         self.visitor_headers(account, conv, email))
        except Exception as e:  # any failure goes to staff
            LOG.warning("conversation %s: agent failed: %s", conv["id"], e)
            if received is not None and self.taken(account, conv, received):
                return  # staff have it already: by request, with the handoff message, or by hand
            self.hand_off(account, conv["id"], c.failure_message)
            return
        if note:
            self.notes.pop((account, conv["id"], identity), None)
        if not mailed:
            self.remember(account, conv, context_id, identity)
        if received is not None and self.taken(account, conv, received):
            # staff have it now: the visitor gets neither this reply nor what it asked for, and
            # the agent learns it at its next turn
            LOG.info("conversation %s: no longer the bot's, its reply is dropped", conv["id"])
            if not mailed:
                self.notes[(account, conv["id"], identity)] = DROPPED
            return
        request = quote_request(reply, c.quote_marker) if self.quotations else None
        if request is not None:
            # the whole answer stays with the bridge; a HANDOFF in it still hands off
            if self.quote(account, conv, request, email, noted=not mailed) and hands_off(reply, c.marker):
                self.hand_off(account, conv["id"], c.handoff_message)
            return
        if not reply or hands_off(reply, c.marker):
            LOG.info("conversation %s: handoff by the agent", conv["id"])
            self.hand_off(account, conv["id"], c.handoff_message)
            return
        reply, removed = filter_links(reply, c.link_hosts)
        if removed:
            LOG.warning("conversation %s: link removed from the answer, host %s", conv["id"],
                        ", ".join(sorted(set(removed))))
        self.say(account, conv["id"], reply)
        LOG.info("conversation %s: answered", conv["id"])


    def quote(self, account, conv, request, email, noted=True):
        """A quotation request of the agent: the quotation in Odoo, the outcome to the visitor
        and, at the next message, to the agent. The answer itself never reaches the visitor.
        False when the conversation went to staff."""
        c, key, m = self.config, (account, conv["id"], email or ""), self.config.quote_marker
        notes = self.notes if noted else {}
        if request is False:
            result = {"ok": False, "error": "the request was not one JSON object"}
        else:
            try:
                result = self.quotations.create(account, conv["id"], request, email)
                if result.get("ok") and not (result.get("order") and result.get("email")):
                    raise RuntimeError("grncloud_chat_quote named no order or email")
                if result.get("ok") and not isinstance(result.get("lead", False), bool):
                    # taken for a quotation, a lead would tell the visitor to sign and pay
                    raise RuntimeError("grncloud_chat_quote answered a lead that is no boolean")
            except Exception as e:  # Odoo down, slow or the module missing: staff take over
                LOG.warning("conversation %s: quotation failed: %s", conv["id"], e)
                notes[key] = (f"[Bridge] Your {m} failed in the system; a quotation may or may "
                                   "not exist. Staff took over; do not send it again.")
                self.hand_off(account, conv["id"], c.failure_message)
                return False
        if result.get("ok") and result.get("lead") is True:
            # no quotation yet: Odoo made a lead, and people send the quotation
            ref, to = str(result["order"]), str(result["email"])
            LOG.info("conversation %s: lead %s for a quotation", conv["id"], ref)
            notes[key] = (f"[Bridge] Your {m} made lead {ref}, not a quotation: the sales "
                               f"team sends a quotation to {to}. Do not send the same {m} again.")
            said = result.get("message")
            said = said.strip()[:500] if isinstance(said, str) else ""
            text = (c.quote_lead_message.format(email=to) if c.quote_lead_message
                    else said or QUOTE_LEAD.format(email=to))
            self.say(account, conv["id"], text)
            return True
        if result.get("ok"):
            order, to = str(result["order"]), str(result["email"])
            LOG.info("conversation %s: quotation %s sent", conv["id"], order)
            notes[key] = (f"[Bridge] Your {m} made quotation {order}; it is mailed to {to}. "
                               f"Do not send the same {m} again.")
            self.say(account, conv["id"], c.quote_sent_message.format(order=order, email=to))
            return True
        error = str(result.get("error") or "unknown reason")[:500]
        LOG.info("conversation %s: quotation refused: %s", conv["id"], error)
        notes[key] = (f"[Bridge] Your {m} was refused: {error}. Nothing was made. Fix what "
                           f"was refused with the visitor before you send {m} again.")
        self.say(account, conv["id"], c.quote_refused_message.format(error=error))
        return True


PANEL_PROMPTS = {
    "summarize": "Summarise this customer conversation for the staff member who handles it: "
                 "the customer's question, what was answered, and what is still open. Be brief.",
    "suggest": "Write the next reply to the customer in this conversation, in the customer's "
               "language. Return the reply text only; a staff member edits and sends it.",
    "ask": "Answer the staff member's question about this customer conversation.",
    # the Odoo side panel's summary
    "brief": "Summarise this customer conversation for staff in at most three short lines: "
             "what the customer wants, what was done, what is still open. No greeting, no advice.",
}
MAX_TRANSCRIPT = 20000


QUEUE_PER_CONVERSATION = 10
DROPPED = ("[Bridge] Your last reply was not delivered: staff took over the conversation. "
           "No quotation was made.")


class Queues:
    """One FIFO queue per conversation on a shared pool: at most one worker per conversation,
    which takes one message and then goes to the back of the pool's queue, so one busy
    conversation never holds more than one worker and never runs ahead of the others."""

    def __init__(self, pool, limit=QUEUE_PER_CONVERSATION):
        self.pool, self.limit = pool, limit
        self.lock = threading.Lock()
        self.waiting = {}  # key -> list of jobs; a key is present while a worker owns it

    def put(self, key, job):
        """Queues the job; False when the conversation already had its limit of waiting
        messages and the oldest of them was dropped for it: the newest is always kept."""
        with self.lock:
            jobs = self.waiting.get(key)
            if jobs is None:
                self.waiting[key] = [job]
                try:
                    self.pool.submit(self.run, key)
                except Exception:
                    # no worker owns the key: without this the conversation waits for ever
                    del self.waiting[key]
                    raise
                return True
            jobs.append(job)
            if len(jobs) > self.limit:
                del jobs[0]
                return False
            return True

    def run(self, key):
        with self.lock:
            job = self.waiting[key].pop(0)
        try:
            job()
        except Exception:  # the pool would keep it to itself
            LOG.exception("conversation %s: not done", key[1])
        finally:
            with self.lock:
                if self.waiting[key]:
                    try:
                        self.pool.submit(self.run, key)
                    except Exception:  # its waiting messages are lost; the next one starts afresh
                        LOG.exception("conversation %s: %d waiting messages dropped", key[1],
                                      len(self.waiting[key]))
                        del self.waiting[key]
                else:
                    del self.waiting[key]


def message_text(event):
    """A customer message as the bot reads it: the text, then the names of its attachments."""
    content = (event.get("content") or "").strip()
    names = [a.get("data_url", "").rsplit("/", 1)[-1] for a in event.get("attachments") or []]
    if names:
        content = (content + "\n" if content else "") + "[attachments: " + ", ".join(names) + "]"
    return content


# a link in an answer: [label](target) in Markdown, or a bare http(s):// or www. address
MD_LINK = re.compile(r"\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
BARE_LINK = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\[\]\"'`]+")
REMOVED = "(link removed)"


def link_host(url):
    """The lower-case host of a link, or "" when it has none or is no URL."""
    target = url if re.match(r"(?i)^[a-z][a-z0-9+.-]*:", url) else "https://" + url
    try:
        return (urllib.parse.urlsplit(target).hostname or "").rstrip(".")
    except ValueError:
        return ""


def filter_links(text, hosts):
    """The answer with every link whose host is not in hosts replaced by REMOVED, and the
    hosts removed. A Markdown link keeps its label. Only web links count: mailto and the
    like pass. Empty hosts: the text unchanged."""
    if not hosts:
        return text, []
    removed = []

    def allowed(url):
        if not re.match(r"(?i)^(https?://|www\.)", url):
            return True
        host = link_host(url)
        if host in hosts:
            return True
        removed.append(host or url[:60])
        return False

    def markdown(m):
        label, url = m.group(1), m.group(2)
        if allowed(url):
            return m.group(0)
        label = BARE_LINK.sub(REMOVED, label).strip()
        return f"{label} {REMOVED}".strip() if label and label != REMOVED else REMOVED

    def bare(m):
        url = m.group(0)
        trail = ""
        while url and url[-1] in ".,;:!?":
            url, trail = url[:-1], url[-1] + trail
        return m.group(0) if allowed(url) else REMOVED + trail

    out = []
    last = 0
    for m in MD_LINK.finditer(text):  # Markdown links first: their targets are not bare text
        out.append(BARE_LINK.sub(bare, text[last:m.start()]))
        out.append(markdown(m))
        last = m.end()
    out.append(BARE_LINK.sub(bare, text[last:]))
    return "".join(out), removed


def visitor_text(content):
    """A visitor's message for the agent: labelled, its further lines indented, so it starts no
    line of the bridge's own."""
    return "visitor message: " + "\n  ".join(content.splitlines())


def transcript(conversation, website=False):
    """The chat of a conversation as plain lines, newest last, at most MAX_TRANSCRIPT characters.
    In a website chat every message is labelled and its further lines are indented, so no
    message starts a line of its own."""
    lines = []
    for m in conversation.get("messages") or []:
        content = (m.get("content") or "").strip()
        if not content or m.get("message_type") not in (0, 1, "incoming", "outgoing"):
            continue
        who = "customer" if m.get("message_type") in (0, "incoming") else "staff"
        if m.get("private"):
            who = "private note"
        if website:
            who = "visitor message" if who == "customer" else who
            content = "\n  ".join(content.splitlines())
        lines.append(f"{who}: {content}")
    text = "\n".join(lines)
    if website and len(text) > MAX_TRANSCRIPT:
        return "  ..." + text[-MAX_TRANSCRIPT:]
    return text[-MAX_TRANSCRIPT:]


def panel_request(bot, body, email):
    """The answer of the agent to one panel action; never sent to the customer."""
    action = body.get("action")
    if action not in PANEL_PROMPTS:
        raise ValueError("action is summarize, brief, suggest or ask")
    conversation = body.get("conversation") or {}
    question = (body.get("question") or "").strip()[:4000]
    if action == "ask" and not question:
        raise ValueError("question is empty")
    text = PANEL_PROMPTS[action]
    if question:
        text += "\n\nQuestion: " + question
    text += "\n\nConversation:\n" + (transcript(conversation) or "(no messages)")
    metadata = {"chatwoot": {"panel": action, "conversation": conversation.get("id"), "staff": email}}
    reply, _ = bot.ask(text, None, metadata)
    return reply


class PrivateNotes:
    """The only writer of the draft and triage paths: private notes, the labels of a
    conversation and its team. It refuses anything else: no message the customer sees, no
    status, no person as assignee."""

    def __init__(self, base_url, token_file):
        self.base_url = base_url
        self.token_file = token_file

    def get(self, path):
        return http_json(self.base_url + path, None, {"api_access_token": read_file(self.token_file)})

    def send(self, path, body):
        return http_json(self.base_url + path, body, {"api_access_token": read_file(self.token_file)})

    def post(self, path, body):
        if not path.endswith("/messages") or body.get("private") is not True:
            raise PermissionError("the draft path writes private notes only")
        return self.send(path, body)

    def label(self, path, labels):
        """Sets the conversation's whole label list: Chatwoot replaces it."""
        if not path.endswith("/labels") or not isinstance(labels, list) \
                or not all(isinstance(x, str) and LABEL.match(x) for x in labels):
            raise PermissionError("the triage path sets a list of labels only")
        return self.send(path, {"labels": labels})

    def team(self, path, team_id):
        if not path.endswith("/assignments") or type(team_id) is not int or team_id <= 0:
            raise PermissionError("the triage path assigns a team only")
        return self.send(path, {"team_id": team_id})


def plain(value, joiner, limit):
    """Text as one plain line: no control or format characters, no angle brackets, capped."""
    text = value if isinstance(value, str) else ""
    text = "".join(" " if unicodedata.category(ch).startswith(("C", "Z")) else ch for ch in text)
    return joiner.join(text.replace("<", " ").replace(">", " ").split())[:limit]


def clean_contact(sender):
    """Name and email of the message's sender as plain one-line text: no control or format
    characters, no angle brackets, capped. The sender is whatever the customer's mail says."""
    sender = sender if isinstance(sender, dict) else {}
    contact = {"name": plain(sender.get("name"), " ", 100), "email": plain(sender.get("email"), "", 254)}
    return {k: v for k, v in contact.items() if v}


def website_visitor(conversation, newest):
    """(website chat?, the verified email or None). The pre-chat form takes any name and address,
    so there only the login says who wrote, and a mailed reply is no login. A conversation that
    names no channel counts as a website chat."""
    meta = conversation.get("meta") or {}
    channel = meta.get("channel") or conversation.get("channel")
    if channel and channel != "Channel::WebWidget":
        return False, None
    if (newest or {}).get("content_type") == "incoming_email":
        return True, None
    proof = dict(conversation)
    if not proof.get("contact_inbox"):
        # the agent API names the session only inside the conversation's newest message
        last = (conversation.get("messages") or [{}])[-1]
        proof["contact_inbox"] = (last.get("conversation") or {}).get("contact_inbox") or {}
    return True, verified_email(proof)


def website_lines(email):
    """The Customer line and the login status of a website chat: only a login names a customer."""
    if email:
        return f"Customer: {email}\nLogin: the visitor is logged in as {email}."
    return ("Login: the visitor is not logged in. Any name, address or account in the conversation "
            "is unverified.")


def contact_line(contact):
    """'Customer: name <email>' of a cleaned contact, or empty."""
    name, email = contact.get("name", ""), contact.get("email", "")
    if not (name or email):
        return ""
    return "Customer: " + (f"{name} <{email}>" if name and email else name or email)


DRAFT_PROMPT = ("Write the next reply of the team to the customer in this conversation, in the "
                "customer's language. Return the reply text only; a staff member checks, edits and "
                "sends it.")


def waiting(messages):
    """True when the newest message between customer and staff is the customer's: a template of
    Chatwoot itself, such as the widget's question for an email address, answers nobody."""
    public = [m for m in messages if not m.get("private")
              and m.get("message_type") in (0, 1, "incoming", "outgoing")]
    return bool(public) and public[-1].get("message_type") in (0, "incoming")


class Drafts:
    """Drafts the next reply to a customer message as a private note, for staff to send; with
    triage on, sorts each new conversation first."""

    def __init__(self, bot, notes=None, facts=None):
        self.bot = bot
        c = bot.config
        self.config = c
        self.notes = notes or PrivateNotes(c.chatwoot_url, c.draft_token_file)
        self.locks = {}
        self.locks_lock = threading.Lock()
        self.seen = []
        # conversation -> (failures, not before): the sweep waits longer after each failure
        self.retry = {}
        self.triage = Triage(self, facts) if c.triage_enabled else None
        self.facts = facts
        self.workers = Queues(ThreadPoolExecutor(max_workers=getattr(c, "draft_workers", 4)))

    def wanted(self, event):
        """Incoming customer messages of the listed inboxes."""
        conv = event.get("conversation") or {}
        inbox = (event.get("inbox") or {}).get("name") or ""
        inboxes = self.config.draft_inboxes
        # a pending conversation of an inbox the bot holds is the bot's: drafts start after
        # the handoff, and the sweep catches the message that asked for it
        bots = self.config.bot_inboxes
        held = conv.get("status") == "pending" and ("*" in bots or inbox in bots)
        return (event.get("event") == "message_created"
                and event.get("message_type") == "incoming"
                and not event.get("private")
                and conv.get("id") is not None
                and not held
                and ("*" in inboxes or inbox in inboxes))

    def lock(self, key):
        with self.locks_lock:
            return self.locks.setdefault(key, threading.Lock())

    def handle(self, event):
        """One webhook event, start to end, in this thread."""
        if self.take(event):
            self.draft_in_order(event)

    def dispatch(self, event):
        """One webhook event from the HTTP pool: the draft waits for the agent in the drafts'
        own pool, never in the HTTP pool or the bot's."""
        try:
            if self.take(event):
                key = ((event.get("account") or {}).get("id"), event["conversation"]["id"])
                if not self.workers.put(key, lambda: self.draft_in_order(event)):
                    LOG.warning("conversation %s: %s drafts wait already, the oldest is dropped", key[1],
                                self.workers.limit)
        except Exception:  # the HTTP pool would keep it to itself
            LOG.exception("draft event %s not handled", event.get("id"))

    def take(self, event):
        """True for a wanted message, once."""
        if not self.wanted(event):
            return False
        message_id = event.get("id")
        with self.locks_lock:
            if message_id in self.seen:
                return False
            self.seen = (self.seen + [message_id])[-1000:]
        return True

    def draft_in_order(self, event):
        message_id = event.get("id")
        account = (event.get("account") or {}).get("id")
        conv = event["conversation"]["id"]
        with self.lock((account, conv)):
            try:
                if self.process(account, conv, message_id, event.get("sender")):
                    self.retry.pop((account, conv), None)
            except Exception as e:  # the sweep tries again
                LOG.warning("conversation %s: not done: %s", conv, e)

    def unfinished(self, conv):
        """A conversation of Chatwoot's list without the triage label, or whose newest message
        is the customer's: the sweep looks at it."""
        if self.triage and self.config.triage_label not in (conv.get("labels") or []):
            return True
        last = conv.get("last_non_activity_message") or {}
        # after a template the customer may still wait: process() reads the messages
        return last.get("message_type") in (0, 3, "incoming", "template") and not last.get("private")

    def sweep(self, account, conv):
        """The sweep's turn on one conversation: skipped while a webhook works on it, and for a
        while after a failure (1, 2, 4 ... minutes, at most an hour)."""
        lock = self.lock((account, conv))
        if not lock.acquire(blocking=False):
            return
        try:
            failures, until = self.retry.get((account, conv), (0, 0.0))
            if time.time() < until:
                return
            try:
                done = self.process(account, conv)
            except Exception as e:  # tried again after the pause
                LOG.warning("conversation %s: sweep failed: %s", conv, e)
                done = False
            if done:
                self.retry.pop((account, conv), None)
            else:
                self.retry[(account, conv)] = (failures + 1, time.time() + min(60 * 2 ** failures, 3600))
        finally:
            lock.release()

    def drafted(self, messages, newest):
        """True when a draft follows the customer's newest message."""
        heading = self.config.draft_heading
        return any(m.get("private") and (m.get("content") or "").startswith(heading)
                   and isinstance(m.get("id"), int) and m["id"] > newest for m in messages)

    def process(self, account, conv, message_id=None, sender=None):
        """The triage of a conversation without the triage label, then a draft for the newest
        customer message unless it has one. message_id is the webhook's message, drafted only
        while it is the newest; without it (the sweep) a draft is written only while the
        customer waits. False when the agent failed."""
        base = f"/api/v1/accounts/{int(account)}/conversations/{int(conv)}"
        messages = self.notes.get(base + "/messages").get("payload") or []
        incoming = [m.get("id") for m in messages if m.get("message_type") in (0, "incoming") and not m.get("private")]
        newest = incoming[-1] if incoming else None
        # a customer who writes again gets one draft, for the newest message
        if message_id is not None and newest != message_id:
            LOG.info("conversation %s: newer message than %s, no draft", conv, message_id)
            return True
        # the sweep leaves a conversation alone once staff answered the customer
        if newest is None or (message_id is None and not waiting(messages)):
            return True
        wanted = not self.drafted(messages, newest)
        done = True
        conversation = self.notes.get(base)
        website, email = website_visitor(conversation, next(m for m in messages if m.get("id") == newest))
        sort = bool(self.triage and self.triage.needed(conversation))
        if not (wanted or sort):
            return done
        # a website chat gets the facts of its verified address directly, never from a note
        facts = None
        if website:
            facts = self.facts.collect(email, verified=True) if self.facts and email else ""
        if sort:
            contact = {"email": email} if website and email else {} if website else \
                clean_contact(sender or (conversation.get("meta") or {}).get("sender"))
            done = self.triage.run(account, conv, conversation, messages, contact, website, facts)
            # the draft reads the triage note, with the tenant facts (website: the facts above)
            messages = None
        if not wanted:
            return done
        return self.draft(account, conv, newest, sender, messages, website, email, facts) and done

    def draft(self, account, conv, message_id, sender=None, messages=None, website=False, verified=None, facts=None):
        """Writes the draft; False when the agent failed."""
        path = f"/api/v1/accounts/{int(account)}/conversations/{int(conv)}/messages"
        if messages is None:
            messages = self.notes.get(path).get("payload") or []
        incoming = [m.get("id") for m in messages if m.get("message_type") in (0, "incoming") and not m.get("private")]
        if incoming and incoming[-1] != message_id:
            LOG.info("conversation %s: newer message than %s, no draft", conv, message_id)
            return True
        heading = self.config.draft_heading
        earlier = [m for m in messages if not (m.get("private") and (m.get("content") or "").startswith(heading))]
        if website:
            # a note may come from a time the visitor was logged out or someone else
            earlier = [m for m in earlier if not m.get("private")]
            contact = {"email": verified} if verified else {}
            customer = website_lines(verified) + ("\n\n" + facts if facts else "")
        else:
            # the sender lets the agent look the customer up (Chatwoot's contact, from the mail sender)
            contact = clean_contact(sender)
            customer = contact_line(contact)
        text = (self.config.draft_instructions or DRAFT_PROMPT) + \
            ("\n\n" + customer if customer else "") + "\n\nConversation:\n" + \
            (transcript({"messages": earlier}, website) or "(no messages)")
        metadata = {"chatwoot": {"draft": True, "account": account, "conversation": conv,
                                 "contact": contact}}
        try:
            reply, _ = self.bot.ask(text, None, metadata)
        except Exception as e:  # staff answer without a draft
            LOG.warning("conversation %s: no draft, agent failed: %s", conv, e)
            return False
        if not reply.strip():
            LOG.info("conversation %s: agent drafted nothing", conv)
            return True
        self.notes.post(path, {"content": heading + "\n\n" + reply.strip(),
                               "message_type": "outgoing", "private": True})
        LOG.info("conversation %s: draft written", conv)
        return True


TRIAGE_PROMPT = ("Sort this customer conversation for the team. Answer with exactly these two lines "
                 "and nothing else:\nCATEGORY: <one name of the list below>\nSUMMARY: <one or two "
                 "sentences in English for the staff member who takes over: what the customer asks or "
                 "reports, and what is still open>")
MAX_SUMMARY = 600


def parse_triage(answer, names):
    """The category and summary in the agent's answer; the category is None when the answer
    names none of names."""
    category, summary, next_summary = None, "", False
    for line in (answer or "").splitlines():
        line = line.replace("*", "").replace("`", "").strip()
        if next_summary and line:
            summary, next_summary = plain(line, " ", MAX_SUMMARY), False
            continue
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if not sep:
            continue
        if key == "category" and category is None:
            word = re.match(r"\s*([\w-]+)", value)
            if word and word.group(1).lower() in names:
                category = word.group(1).lower()
        elif key == "summary" and not summary:
            summary = plain(value, " ", MAX_SUMMARY)
            next_summary = not summary
    return category, summary


class Triage:
    """Sorts a new conversation: a category label, the category's team and a private note with
    a summary and the tenant facts. The triage label is set last: it marks the work done."""

    def __init__(self, drafts, facts=None):
        self.bot = drafts.bot
        self.config = drafts.config
        self.notes = drafts.notes
        self.facts = facts

    def needed(self, conversation):
        return self.config.triage_label not in (conversation.get("labels") or [])

    def ask(self, account, conv, messages, contact, facts, website=False):
        """(category or None, summary, failure) of the agent's answer."""
        c = self.config
        own = (c.draft_heading, c.triage_heading)
        earlier = [m for m in messages if not (m.get("private") and (m.get("content") or "").startswith(own))]
        if website:
            earlier = [m for m in earlier if not m.get("private")]
        kinds = "\n".join("- " + k["name"] + (": " + k["description"] if k["description"] else "") for k in c.categories)
        customer = website_lines(contact.get("email")) if website else contact_line(contact)
        text = (c.triage_instructions or TRIAGE_PROMPT) + "\n\nCategories:\n" + kinds + \
            ("\n\n" + customer if customer else "") + ("\n\n" + facts if facts else "") + \
            "\n\nConversation:\n" + (transcript({"messages": earlier}, website) or "(no messages)")
        metadata = {"chatwoot": {"triage": True, "account": account, "conversation": conv, "contact": contact}}
        try:
            answer, _ = self.bot.ask(text, None, metadata)
        except Exception as e:  # the fallback team takes it
            LOG.warning("conversation %s: no triage, agent failed: %s", conv, e)
            return None, "", "the agent did not answer"
        category, summary = parse_triage(answer, [k["name"] for k in c.categories])
        return category, summary, "" if category else "the agent named no category"

    def route(self, account, conv, conversation, team):
        """Gives the conversation to the team; a team or assignee it already has stays."""
        if not team:
            return "no team"
        meta = conversation.get("meta") or {}
        if meta.get("team"):
            return "team kept: " + plain((meta["team"] or {}).get("name"), " ", 60)
        if meta.get("assignee"):
            return "assignee kept"
        teams = self.notes.get(f"/api/v1/accounts/{int(account)}/teams")
        teams = teams if isinstance(teams, list) else teams.get("payload") or []
        ids = [t.get("id") for t in teams if isinstance(t, dict) and str(t.get("name", "")).lower() == team]
        if not ids or type(ids[0]) is not int:
            return f"no team {team} in Chatwoot"
        try:
            self.notes.team(f"/api/v1/accounts/{int(account)}/conversations/{int(conv)}/assignments", ids[0])
        except urllib.error.HTTPError as e:
            LOG.warning("conversation %s: team %s not set: %s", conv, team, e)
            return f"team {team} not set (HTTP {e.code})"
        return f"to team {team}"

    def run(self, account, conv, conversation, messages, contact, website=False, facts=None):
        """facts: those of a website chat, collected by the caller; None collects them here."""
        c = self.config
        if facts is None:
            facts = self.facts.collect(contact.get("email")) if self.facts else ""
        category, summary, failure = self.ask(account, conv, messages, contact, facts, website)
        category = category or c.triage_fallback
        kind = next(k for k in c.categories if k["name"] == category)
        route = self.route(account, conv, conversation, kind["team"])
        base = f"/api/v1/accounts/{int(account)}/conversations/{int(conv)}"
        head = f"{c.triage_heading} {category}" + (f" (fallback: {failure})" if failure else "") + ", " + route
        self.notes.post(base + "/messages", {
            "content": head + "\nSummary: " + (summary or "none") + ("\n\n" + facts if facts else ""),
            "message_type": "outgoing", "private": True})
        # Chatwoot replaces the whole list: read it again just before, so a label removed while
        # the agent ran is not added back in the draft user's name
        fresh = self.notes.get(base) or {}
        labels = [x for x in fresh.get("labels") or [] if isinstance(x, str) and LABEL.match(x)]
        labels += [x for x in (category, c.triage_label) if x not in labels]
        self.notes.label(base + "/labels", labels)
        LOG.info("conversation %s: triaged as %s, %s", conv, category, route)
        return not failure.startswith("the agent did not")


MAX_FACTS = 4000
FACT_NAMESPACES = 8
# one namespace's line, so the cap of MAX_FACTS keeps them all
MAX_NAMESPACE_FACTS = 400


def parse_time(value):
    """Seconds since the epoch of an RFC 3339 time, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ago(then, now):
    seconds = max(0, now - then)
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


def more(items, limit):
    """The first limit items joined, and how many are left out."""
    return ", ".join(items[:limit]) + (f" and {len(items) - limit} more" if len(items) > limit else "")


class TenantFacts:
    """Facts about the tenant of a contact's email, from the Kubernetes API of this cluster. The
    tenant comes from the contact's email alone, never from what the customer writes; no Secret
    and no ConfigMap is read."""

    def __init__(self, config, get=None):
        self.config = config
        self.get = get or self.kube
        self.cache = ([], 0.0)
        self.lock = threading.Lock()

    def kube(self, path):
        c = self.config
        context = ssl.create_default_context(cafile=c.kube_ca_file or None)
        req = urllib.request.Request(c.kube_url + path, headers={
            "Accept": "application/json", "Authorization": "Bearer " + read_file(c.kube_token_file)})
        with urllib.request.urlopen(req, timeout=10, context=context) as resp:
            return json.loads(resp.read())

    def namespaces(self):
        """Every namespace of the cluster, read at most every 5 minutes."""
        with self.lock:
            items, fetched = self.cache
            if time.time() - fetched > 300:
                items = self.get("/api/v1/namespaces").get("items") or []
                self.cache = (items, time.time())
            return items

    def tenants(self, email):
        """{tenant: its namespaces} of the namespaces whose annotation names this email."""
        c = self.config
        items = self.namespaces()
        found = {}
        for ns in items:
            meta = ns.get("metadata") or {}
            owners = str((meta.get("annotations") or {}).get(c.facts_annotation) or "")
            tenant = (meta.get("labels") or {}).get(c.facts_tenant_label)
            if tenant and email in {o.strip().lower() for o in owners.split(",")}:
                found[tenant] = []
        for ns in items:
            meta = ns.get("metadata") or {}
            tenant = (meta.get("labels") or {}).get(c.facts_tenant_label)
            if tenant in found:
                found[tenant].append(meta.get("name") or "")
        return {t: sorted(n) for t, n in found.items()}

    def collect(self, email, verified=False):
        """The facts as text for the triage note and the draft, or empty without an email."""
        email = (email or "").strip().lower()
        if "@" not in email:
            return ""
        how = "the visitor is logged in with this address" if verified else "the sender's address is not verified"
        head = f"Tenant facts for {email} (read from the cluster by the bridge; {how}):"
        try:
            tenants = self.tenants(email)
        except Exception as e:  # facts help the triage, they never stop it
            LOG.warning("tenant facts: namespaces not read: %s", e)
            return head + "\nnot available: the cluster did not answer"
        if not tenants:
            return head + "\nno tenant has this email"
        if len(tenants) > 1:
            return head + "\nthe email belongs to several tenants, nothing read: " + more(sorted(tenants), 10)
        (tenant, names), = tenants.items()
        now = time.time()
        lines = [head, f"tenant {plain(tenant, '', 63)}, namespaces " + more(names, 20)]
        # backups first: the cap cuts from the end
        lines += self.backups(names, now)
        for ns in names[:FACT_NAMESPACES]:
            parts = []
            for read in (self.pods, self.cronjobs, self.claims, self.events):
                try:
                    parts += read(ns, now)
                except Exception as e:  # one part not readable, for example without the right to list it
                    LOG.info("tenant facts: %s of %s not read: %s", read.__name__, ns, e)
                    parts.append(read.__name__ + " not readable")
            line = f"- {ns}: " + "; ".join(parts)
            lines.append(line if len(line) <= MAX_NAMESPACE_FACTS else line[:MAX_NAMESPACE_FACTS - 4] + " ...")
        if len(names) > FACT_NAMESPACES:
            lines.append(f"- {len(names) - FACT_NAMESPACES} more namespaces not read")
        return "\n".join(lines)[:MAX_FACTS]

    def pods(self, ns, now):
        items = self.get(f"/api/v1/namespaces/{urllib.parse.quote(ns)}/pods").get("items") or []
        live = [p for p in items if (p.get("status") or {}).get("phase") != "Succeeded"]
        bad = []
        for p in live:
            status = p.get("status") or {}
            containers = status.get("containerStatuses") or []
            if status.get("phase") == "Running" and containers and all(x.get("ready") for x in containers):
                continue
            states = [x.get("state") or {} for x in containers]
            reasons = [(s.get("waiting") or {}).get("reason") or (s.get("terminated") or {}).get("reason") for s in states]
            reason = next((r for r in reasons if r), status.get("reason") or status.get("phase") or "unknown")
            restarts = sum(int(x.get("restartCount") or 0) for x in containers)
            name = plain((p.get("metadata") or {}).get("name"), "", 80)
            bad.append(f"{name} {plain(reason, ' ', 40)}" + (f" ({restarts} restarts)" if restarts else ""))
        out = [f"{len(live) - len(bad)} of {len(live)} pods ready"]
        if bad:
            out.append("not ready: " + more(bad, 5))
        return out

    def cronjobs(self, ns, now):
        items = self.get(f"/apis/batch/v1/namespaces/{urllib.parse.quote(ns)}/cronjobs").get("items") or []
        out = []
        for j in items[:5]:
            spec, status = j.get("spec") or {}, j.get("status") or {}
            last = parse_time(status.get("lastSuccessfulTime"))
            out.append(f"CronJob {plain((j.get('metadata') or {}).get('name'), '', 80)} "
                       f"({plain(spec.get('schedule'), ' ', 40)})" + (" suspended," if spec.get("suspend") else "")
                       + (f" last success {ago(last, now)}" if last else " no success yet"))
        if len(items) > 5:
            out.append(f"{len(items) - 5} more CronJobs")
        return out

    def claims(self, ns, now):
        items = self.get(f"/api/v1/namespaces/{urllib.parse.quote(ns)}/persistentvolumeclaims").get("items") or []
        unbound = [f"{plain((c.get('metadata') or {}).get('name'), '', 80)} {plain((c.get('status') or {}).get('phase'), '', 20)}"
                   for c in items if (c.get("status") or {}).get("phase") != "Bound"]
        return ["volume claims not bound: " + more(unbound, 5)] if unbound else []

    def events(self, ns, now):
        path = f"/api/v1/namespaces/{urllib.parse.quote(ns)}/events?fieldSelector=" + urllib.parse.quote("type=Warning")
        # the same warning about the same object counts once, with its newest time
        seen = {}
        for e in self.get(path).get("items") or []:
            if e.get("reason") in self.config.facts_ignore_reasons:
                continue
            when = parse_time(e.get("lastTimestamp")) or parse_time(e.get("eventTime")) \
                or parse_time((e.get("metadata") or {}).get("creationTimestamp"))
            if not when or now - when > self.config.facts_event_hours * 3600:
                continue
            obj = e.get("involvedObject") or {}
            text = (f"warning {plain(e.get('reason'), ' ', 40)} {plain(obj.get('kind'), '', 30)}/"
                    f"{plain(obj.get('name'), '', 80)}: {plain(e.get('message'), ' ', 160)}")
            last, count = seen.get(text, (0, 0))
            seen[text] = (max(last, when), count + int(e.get("count") or 1))
        recent = sorted(seen.items(), key=lambda x: -x[1][0])
        out = [f"{text} ({count}x, {ago(when, now)})" for text, (when, count) in recent[:4]]
        if len(recent) > 4:
            out.append(f"{len(recent) - 4} more warnings")
        return out

    def backups(self, names, now):
        """The Velero schedules that cover the tenant's namespaces, with their newest backup."""
        velero = self.config.facts_velero_namespace
        if not velero:
            return []
        base = f"/apis/velero.io/v1/namespaces/{urllib.parse.quote(velero)}"
        try:
            schedules = self.get(base + "/schedules").get("items") or []
        except Exception as e:  # no Velero, or no right to read it
            LOG.info("tenant facts: backup schedules not read: %s", e)
            return ["- backups not readable"]
        lines = []
        for s in schedules:
            spec = s.get("spec") or {}
            covered = set((spec.get("template") or {}).get("includedNamespaces") or []) & set(names)
            if not covered:
                continue
            name = (s.get("metadata") or {}).get("name") or ""
            line = f"- backup schedule {plain(name, '', 80)} ({plain(spec.get('schedule'), ' ', 40)})" \
                + (" paused" if spec.get("paused") else "")
            try:
                got = self.get(base + "/backups?labelSelector=" + urllib.parse.quote("velero.io/schedule-name=" + name))
                runs = [(parse_time((b.get("metadata") or {}).get("creationTimestamp")) or 0, b) for b in got.get("items") or []]
            except Exception as e:  # the schedule still shows
                LOG.info("tenant facts: backups of %s not read: %s", name, e)
                runs = None
            if runs is None:
                line += ": backups not readable"
            elif not runs:
                line += ": no backup yet"
            else:
                created, newest = max(runs, key=lambda r: r[0])
                status = newest.get("status") or {}
                done = parse_time(status.get("completionTimestamp")) or created
                line += f": newest backup {plain(status.get('phase') or 'unknown', '', 30)}, {ago(done, now)}"
            lines.append(line)
            if len(lines) == 8:
                break
        return lines or ["- no backup schedule covers these namespaces"]


class Sweeper:
    """Looks at the open conversations of the draft inboxes every SWEEP_SECONDS and does what a
    webhook missed: a restart, a lost delivery, an agent that was down."""

    def __init__(self, drafts):
        self.drafts = drafts
        self.config = drafts.config
        self.notes = drafts.notes

    def run_once(self):
        c = self.config
        account = c.account_id
        inboxes = self.notes.get(f"/api/v1/accounts/{account}/inboxes").get("payload") or []
        wanted = {i.get("id") for i in inboxes if "*" in c.draft_inboxes or i.get("name") in c.draft_inboxes}
        # updated_within lists every open conversation changed since then, unpaged
        got = self.notes.get(f"/api/v1/accounts/{account}/conversations?status=open&updated_within={c.sweep_max_age}")
        now = time.time()
        for conv in (got.get("data") or {}).get("payload") or []:
            if conv.get("inbox_id") in wanted and isinstance(conv.get("id"), int) \
                    and now - (conv.get("last_activity_at") or 0) <= c.sweep_max_age and self.drafts.unfinished(conv):
                self.drafts.sweep(account, conv["id"])

    def loop(self):
        while True:
            time.sleep(self.config.sweep_seconds)
            try:
                self.run_once()
            except Exception as e:  # the thread must live on for the next round
                LOG.warning("sweep failed: %s", e)


def b64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# DER prefix of a SHA-256 DigestInfo (PKCS#1 v1.5 signatures)
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def rsa_verify(n, e, message, signature):
    """RS256 (RSASSA-PKCS1-v1_5 with SHA-256) with the standard library alone."""
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    digest = SHA256_PREFIX + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(digest) - 3) + b"\x00" + digest
    return hmac.compare_digest(em, expected)


class StaffTokens:
    """Checks a staff member's OIDC access token: signature, issuer, expiry, client, group."""

    def __init__(self, issuer, clients, groups, groups_claim="groups", fetch=None):
        self.issuer = issuer.rstrip("/")
        self.clients = {c for c in clients if c}
        self.groups = {g for g in groups if g}
        self.groups_claim = groups_claim
        self.fetch = fetch or (lambda url: http_json(url, timeout=10))
        self.keys = {}
        self.fetched = 0.0
        self.lock = threading.Lock()

    def key(self, kid):
        with self.lock:
            age = time.time() - self.fetched
            # every 10 minutes, and for an unknown key at most every 30 seconds
            if not self.fetched or age > 600 or (kid not in self.keys and age > 30):
                jwks_uri = self.fetch(self.issuer + "/.well-known/openid-configuration")["jwks_uri"]
                self.keys = {k["kid"]: k for k in self.fetch(jwks_uri).get("keys", [])
                             if k.get("kty") == "RSA" and k.get("use", "sig") == "sig"}
                self.fetched = time.time()
            return self.keys.get(kid)

    def check(self, token, now=None):
        """The claims of a valid token; ValueError otherwise."""
        try:
            head64, body64, sig64 = token.split(".")
            head, claims = json.loads(b64url(head64)), json.loads(b64url(body64))
        except (ValueError, TypeError):
            raise ValueError("not a JWT")
        if head.get("alg") != "RS256":
            raise ValueError("algorithm is not RS256")
        jwk = self.key(head.get("kid"))
        if not jwk or not rsa_verify(int.from_bytes(b64url(jwk["n"]), "big"), int.from_bytes(b64url(jwk["e"]), "big"),
                                     (head64 + "." + body64).encode(), b64url(sig64)):
            raise ValueError("bad signature")
        now = now or time.time()
        if claims.get("iss") != self.issuer:
            raise ValueError("other issuer")
        if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - 60:
            raise ValueError("expired")
        if self.clients and claims.get("azp") not in self.clients:
            raise ValueError("other client")
        groups = claims.get(self.groups_claim) or []
        if self.groups and not self.groups & {str(g).lstrip("/") for g in groups}:
            raise ValueError("not in an allowed group")
        return claims


class UserTokens:
    """The relayed access tokens of logged-in visitors, by verified email, in memory until
    they expire. One email holds one subject at a time."""

    def __init__(self, config, checker=None, now=time.time):
        self.audience = config.user_token_audience
        self.checker = checker or StaffTokens(config.user_token_issuer, config.user_token_clients, [])
        self.now = now
        self.tokens = {}
        self.lock = threading.Lock()

    def put(self, token):
        """Keeps a valid token; ValueError for an invalid one, KeyError for a token of another
        subject while the email's token lives. Returns the email."""
        claims = self.checker.check(token)
        aud = claims.get("aud")
        if self.audience not in (aud if isinstance(aud, list) else [aud]):
            raise ValueError("other audience")
        email = str(claims.get("email") or "").strip().lower()
        if claims.get("email_verified") is not True or not EMAIL.match(email):
            raise ValueError("no verified email")
        with self.lock:
            self.expire()
            held = self.tokens.get(email)
            if held and held[0] != claims["sub"]:
                raise KeyError(email)
            self.tokens[email] = (claims["sub"], token, float(claims["exp"]))
        return email

    def forget(self, token):
        claims = self.checker.check(token)
        email = str(claims.get("email") or "").strip().lower()
        with self.lock:
            if self.tokens.get(email, ("",))[0] == claims.get("sub"):
                self.tokens.pop(email, None)

    def get(self, email):
        """The live token of a verified email, or None."""
        with self.lock:
            held = self.tokens.get(email or "")
            if held and held[2] > self.now() + 15:
                return held[1]
        return None

    def expire(self):
        now = self.now()
        for email in [e for e, held in self.tokens.items() if held[2] <= now]:
            self.tokens.pop(email, None)


class AnonymousToken:
    """The access token of the anonymous principal (client credentials), renewed before it
    expires."""

    def __init__(self, config, fetch=None):
        self.config = config
        self.fetch = fetch or (lambda url, form: http_json(url, form, form=True, timeout=10))
        self.lock = threading.Lock()
        self.cached = ("", 0.0)

    def get(self):
        c = self.config
        with self.lock:
            token, expires = self.cached
            if not token or time.time() > expires - 60:
                got = self.fetch(c.anon_token_url, {"grant_type": "client_credentials",
                                                    "client_id": c.anon_client_id,
                                                    "client_secret": read_file(c.anon_client_secret_file)})
                token = got["access_token"]
                self.cached = (token, time.time() + int(got.get("expires_in", 300)))
            return token


def forward_panel(url, body, token):
    """Hands a panel request to a bridge elsewhere, with the staff member's own token."""
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=330) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def make_panel_handler(bot, page, forward_url=""):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, body=b"", content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "frame-ancestors 'self'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                return self.send(200)
            if self.path.split("?")[0] in ("/agent-panel", "/agent-panel/"):
                return self.send(200, page, "text/html; charset=utf-8")
            self.send(404)

        def do_POST(self):
            if self.path != "/agent-panel/api":
                return self.send(404)
            # oauth2-proxy sets it after the staff login; only the gate reaches this port
            email = self.headers.get("X-Forwarded-Email", "")
            if not email:
                return self.send(401)
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("X-Forwarded-Host", self.headers.get("Host")):
                return self.send(403)
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self.send(413 if length > MAX_BODY else 400)
            if forward_url:
                # the bridge next to the agent checks the staff member's token itself
                token = self.headers.get("X-Forwarded-Access-Token", "")
                if not token:
                    return self.send(401)
                try:
                    status, out = forward_panel(forward_url, self.rfile.read(length), token)
                except (urllib.error.URLError, OSError) as e:
                    LOG.warning("panel %s: bridge unreachable: %s", email, e)
                    return self.send(502, json.dumps({"error": "the agent did not answer"}).encode())
                return self.send(status, out)
            try:
                body = json.loads(self.rfile.read(length))
                reply = panel_request(bot, body, email)
            except ValueError as e:
                return self.send(400, json.dumps({"error": str(e)}).encode())
            except Exception as e:  # the agent failed
                LOG.warning("panel %s: agent failed: %s", email, e)
                return self.send(502, json.dumps({"error": "the agent did not answer"}).encode())
            LOG.info("panel %s: %s", email, body.get("action"))
            self.send(200, json.dumps({"text": reply}).encode())

    return Handler


def make_handler(bot, pool, staff=None, drafts=None):
    """Webhooks of the bot and, with drafts, of the draft path; with staff (StaffTokens) also
    panel requests from elsewhere."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", headers=None):
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            if body:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200 if self.path == "/healthz" else 404)

        def panel(self, raw):
            auth = self.headers.get("Authorization", "")
            try:
                claims = staff.check(auth[len("Bearer "):] if auth.startswith("Bearer ") else "")
            except ValueError as e:
                LOG.warning("panel refused: %s", e)
                return self.reply(401)
            email = claims.get("email") or claims.get("preferred_username") or claims.get("sub", "")
            try:
                body = json.loads(raw)
                text = panel_request(bot, body, email)
            except ValueError as e:
                return self.reply(400, json.dumps({"error": str(e)}).encode())
            except Exception as e:  # the agent failed
                LOG.warning("panel %s: agent failed: %s", email, e)
                return self.reply(502, json.dumps({"error": "the agent did not answer"}).encode())
            LOG.info("panel %s: %s", email, body.get("action"))
            self.reply(200, json.dumps({"text": text}).encode())

        def relay_cors(self):
            """CORS headers for an allowed origin of the token relay; None for any other."""
            origin = (self.headers.get("Origin") or "").rstrip("/")
            if not origin:
                return {}
            if origin not in bot.config.relay_origins:
                return None
            return {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
                    "Access-Control-Allow-Methods": "POST, DELETE",
                    "Access-Control-Allow-Headers": "Authorization", "Access-Control-Max-Age": "600"}

        def chat_token(self, method):
            """POST: keep the bearer token of a logged-in visitor; DELETE: forget it."""
            cors = self.relay_cors()
            if cors is None:
                return self.reply(403)
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                return self.reply(401, headers=cors)
            try:
                if method == "DELETE":
                    bot.user_tokens.forget(auth[7:].strip())
                else:
                    email = bot.user_tokens.put(auth[7:].strip())
                    LOG.info("token relay: token kept for a verified visitor (%s)",
                             hashlib.sha256(email.encode()).hexdigest()[:12])
            except KeyError:
                LOG.warning("token relay refused: another subject holds this email")
                return self.reply(409, headers=cors)
            except (ValueError, OSError, urllib.error.URLError) as e:
                LOG.warning("token relay refused: %s", e)
                return self.reply(401, headers=cors)
            self.reply(204, headers=cors)

        def do_OPTIONS(self):
            if self.path != "/chat-token" or bot.user_tokens is None:
                return self.reply(404)
            cors = self.relay_cors()
            self.reply(204 if cors else 403, headers=cors or {})

        def do_DELETE(self):
            if self.path != "/chat-token" or bot.user_tokens is None:
                return self.reply(404)
            self.chat_token("DELETE")

        def do_POST(self):
            if self.path == "/chat-token" and bot.user_tokens is not None:
                return self.chat_token("POST")
            served = {"/webhook": bot.config.bot_enabled, "/agent-panel/api": staff is not None,
                      "/draft": drafts is not None}
            if not served.get(self.path):
                return self.reply(404)
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self.reply(413 if length > MAX_BODY else 400)
            body = self.rfile.read(length)
            if self.path == "/agent-panel/api":
                return self.panel(body)
            # each webhook has its own secret: the bot's cannot sign a draft request
            secret_file = bot.config.draft_secret_file if self.path == "/draft" else bot.config.webhook_secret_file
            if not verify(read_file(secret_file), self.headers.get("X-Chatwoot-Timestamp"),
                          self.headers.get("X-Chatwoot-Signature"), body):
                LOG.warning("%s refused: bad signature", self.path)
                return self.reply(401)
            try:
                event = json.loads(body)
            except ValueError:
                return self.reply(400)
            # Chatwoot waits a few seconds only: answer at once, work afterwards. dispatch() only
            # sorts and hands off: no agent call waits in this pool
            pool.submit(drafts.dispatch if self.path == "/draft" else bot.dispatch, event)
            self.reply(200)

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # as process 1 Python ignores SIGTERM: stop at once when the pod stops
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    env = os.environ
    forward_url = env.get("PANEL_FORWARD_URL", "")
    # forwarding the panel only: no agent of its own
    bot = None if forward_url and not env.get("A2A_URL") else Bot(Config())
    if env.get("PANEL_PORT"):
        with open(env["PANEL_PAGE"], "rb") as f:
            page = f.read()
        # 127.0.0.1: next to oauth2-proxy in its pod, so only a logged-in request arrives
        panel = http.server.ThreadingHTTPServer((env.get("PANEL_HOST", "127.0.0.1"), int(env["PANEL_PORT"])),
                                                make_panel_handler(bot, page, forward_url))
        threading.Thread(target=panel.serve_forever, daemon=True).start()
        LOG.info("agent panel listening on %s%s", env["PANEL_PORT"], " for " + forward_url if forward_url else "")
    staff = None
    if env.get("STAFF_ISSUER"):
        staff = StaffTokens(env["STAFF_ISSUER"], env.get("STAFF_CLIENTS", "").split(","),
                            env.get("STAFF_GROUPS", "").split(","), env.get("STAFF_GROUPS_CLAIM", "groups"))
    facts = TenantFacts(bot.config) if bot and bot.config.facts_annotation else None
    drafts = Drafts(bot, facts=facts) if bot and bot.config.drafts_enabled else None
    sweep = bool(drafts and bot.config.sweep_seconds > 0)
    if sweep:
        threading.Thread(target=Sweeper(drafts).loop, daemon=True).start()
    if bot and (bot.config.bot_enabled or staff or drafts):
        pool = ThreadPoolExecutor(max_workers=8)
        server = http.server.ThreadingHTTPServer(("0.0.0.0", bot.config.port), make_handler(bot, pool, staff, drafts))
        LOG.info("agent bridge listening on %s, agent %s, auth %s, bot %s (agent %s, customer records %s), "
                 "panel %s, drafts %s, triage %s, facts %s, sweep %s", bot.config.port, bot.config.a2a_url,
                 bot.config.auth, bot.config.bot_enabled, bot.config.bot_a2a_url, bot.records is not None,
                 staff is not None, drafts is not None, bool(drafts and drafts.triage), facts is not None, sweep)
        server.serve_forever()
    else:
        threading.Event().wait()


if __name__ == "__main__":
    main()

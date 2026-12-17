"""
Self-contained tests for modules/mail/module.py: message parsing (html -> text, plain/html
preference), IMAP response parsing, gmail and generic IMAP search building, draft
replies (threading headers, quoting, \\Draft flag in the drafts folder), the AI tools,
templates, and per-user isolation of connected accounts (no seeding of a new user's
accounts from the global file, passwords never returned to the WebUI).

Uses a fake `core` and a scripted fake IMAP server, so no network or app bootstrap.

Run:  venv\\Scripts\\python tests\\test_mail_module.py
"""
import asyncio
import contextvars
import datetime
import importlib.util
import imaplib
import json
import re
import os
import shutil
import sys
import tempfile
import types
import unittest
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

DATA_DIR = {"path": None}
LOGS = []

# ---- fake core ----------------------------------------------------------------
core = types.ModuleType("core")
core.current_user = contextvars.ContextVar("current_user", default=None)
core.log = lambda category, msg: LOGS.append((category, msg))
core.detail_error = lambda e: f"{type(e).__name__}: {e}"


def _get_data_path(subpath=None, user=None):
    user = core.current_user.get() if user is None else user
    base = os.path.join(DATA_DIR["path"], user) if user else DATA_DIR["path"]
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, subpath) if subpath else base


core.get_data_path = _get_data_path


class FakeStorageDict(dict):
    def __init__(self, name, type, path=None):
        super().__init__()
        self.path = os.path.join(path, f"{name}.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.update(json.load(f))

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(dict(self), f)


core.storage = types.SimpleNamespace(StorageDict=FakeStorageDict)


class FakeConfig:
    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeModuleBase:
    settings = {}

    def __init__(self):
        self.config = FakeConfig({})

    def log(self, category, message):
        LOGS.append((category, message))

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    def user_storage(self, name, storage_type, cache, storage_cls):
        if not hasattr(self, "_user_storage_caches"):
            self._user_storage_caches = []
        if cache not in self._user_storage_caches:
            self._user_storage_caches.append(cache)
        user = core.current_user.get()
        if user not in cache:
            cache[user] = storage_cls(name, storage_type, path=core.get_data_path())
        return cache[user]

    async def on_user_deleted(self, username):
        for cache in getattr(self, "_user_storage_caches", []):
            cache.pop(username, None)


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    """stand-in for core.module.tool (@core.module.tool marks AI tools)"""
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


core.module = types.SimpleNamespace(Module=FakeModuleBase, tool=_tool)
sys.modules["core"] = core

_spec = importlib.util.spec_from_file_location("ol_mail_under_test", os.path.join(ROOT, "modules", "mail", "module.py"))
mail = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mail)


# ---- fake IMAP server ---------------------------------------------------------
def make_message(subject, sender="Sam <sam@example.com>", plain=None, html=None, message_id=None,
                 reply_to=None, references=None, date="Tue, 01 Dec 2026 09:30:00 +0000"):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "me@gmail.com"
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id or f"<{abs(hash(subject))}@example.com>"
    if reply_to:
        msg["Reply-To"] = reply_to
    if references:
        msg["References"] = references
    if plain is not None:
        msg.set_content(plain)
        if html is not None:
            msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html")
    return msg.as_bytes()


class FakeServer:
    """state shared by every connection to one fake mailbox"""

    def __init__(self, password="apppassword", gmail=True):
        self.password = password
        self.access_token = None  # the google token XOAUTH2 accepts
        self.gmail = gmail
        all_mail = "[Gmail]/All Mail" if gmail else "INBOX"
        self.folders = [
            (b'(\\HasNoChildren) "/" "INBOX"', "INBOX"),
            (b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"', "[Gmail]/All Mail"),
            (b'(\\Drafts \\HasNoChildren) "/" "[Gmail]/Drafts"', "[Gmail]/Drafts"),
        ] if gmail else [
            (b'(\\HasNoChildren) "/" INBOX', "INBOX"),
            (b'(\\Drafts \\HasNoChildren) "." "Drafts"', "Drafts"),
        ]
        # folder -> {uid: (flags, labels, raw)}
        self.messages = {all_mail: {}}
        self.search_result = None  # uids to answer SEARCH with; None = every uid in the folder
        self.searches = []  # (folder, args, literal)
        self.appended = []  # (mailbox, flags, raw)
        self.selected = []
        self.logins = []

    def add(self, folder, uid, raw, flags=(), labels=()):
        self.messages.setdefault(folder, {})[str(uid)] = (list(flags), list(labels), raw)


class FakeImap:
    def __init__(self, server):
        self.server = server
        self.literal = None
        self.folder = None

    def login(self, user, password):
        self.server.logins.append(user)
        if password != self.server.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        return "OK", [b"logged in"]

    def authenticate(self, mechanism, authobject):
        # XOAUTH2: "user=<address>\x01auth=Bearer <token>\x01\x01"
        assert mechanism == "XOAUTH2"
        fields = dict(part.split("=", 1) for part in authobject(b"").decode().split("\x01") if part)
        self.server.logins.append(fields["user"])
        if fields.get("auth") != f"Bearer {self.server.access_token}":
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
        return "OK", [b"authenticated"]

    def logout(self):
        return "BYE", []

    def list(self):
        return "OK", [line for line, _ in self.server.folders]

    def select(self, mailbox, readonly=False):
        name = mail.imap_unquote(mailbox)
        if name not in [n for _, n in self.server.folders]:
            return "NO", [b"no such folder"]
        self.folder = name
        self.server.selected.append(name)
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            literal, self.literal = self.literal, None
            self.server.searches.append((self.folder, args, literal))
            uids = self.server.search_result
            if uids is None:
                uids = list(self.server.messages.get(self.folder, {}))
            return "OK", [" ".join(str(u) for u in uids).encode()]
        if command == "FETCH":
            uids, spec = args
            data = []
            folder = self.server.messages.get(self.folder, {})
            for seq, uid in enumerate(uids.split(","), 1):
                if uid not in folder:
                    continue
                flags, labels, raw = folder[uid]
                meta = f"{seq} (UID {uid} FLAGS ({' '.join(flags)})"
                if "X-GM-LABELS" in spec:
                    meta += " X-GM-LABELS (" + " ".join(f'"{lbl}"' if " " in lbl else lbl for lbl in labels) + ")"
                meta += f" BODY[]<0> {{{len(raw)}}}"
                data += [(meta.encode(), raw), b")"]
            return "OK", data
        raise AssertionError(f"unexpected UID {command}")

    def append(self, mailbox, flags, date_time, message):
        self.server.appended.append((mail.imap_unquote(mailbox), flags, message))
        return "OK", [b"APPEND completed"]


SERVERS = {}


def fake_connect(host, port):
    if host not in SERVERS:
        raise OSError("connection refused")
    return FakeImap(SERVERS[host])


def run(coro):
    return asyncio.run(coro)


# ---- pure helpers -------------------------------------------------------------
class TextTests(unittest.TestCase):
    def test_html_to_text_drops_scripts_and_breaks_blocks(self):
        text = mail.html_to_text(
            "<html><head><style>p{color:red}</style><title>t</title></head><body>"
            "<p>Hello&nbsp;there</p><script>alert(1)</script><ul><li>one</li><li>two</li></ul></body></html>")
        self.assertEqual(text, "Hello there\n\n- one\n\n- two")

    def test_message_text_prefers_plain(self):
        msg = mail.parse_message(make_message("s", plain="plain body", html="<p>html body</p>"))
        self.assertEqual(mail.message_text(msg), "plain body")

    def test_message_text_falls_back_to_html(self):
        msg = mail.parse_message(make_message("s", html="<div>only <b>html</b></div>"))
        self.assertEqual(mail.message_text(msg), "only html")

    def test_message_text_survives_unknown_charset(self):
        raw = (b"From: a@b.c\r\nSubject: x\r\nContent-Type: text/plain; charset=x-made-up\r\n\r\nhello\r\n")
        self.assertEqual(mail.message_text(mail.parse_message(raw)), "hello")

    def test_truncated_multipart_still_reads(self):
        raw = make_message("s", plain="the start of the email", html="<p>x</p>")
        msg = mail.parse_message(raw[: raw.index(b"the start") + 40])
        self.assertIn("the start of the email", mail.message_text(msg))

    def test_quote_reply(self):
        quoted = mail.quote_reply("line one\n\nline two", "Sam", "2026-12-01 09:30")
        self.assertEqual(quoted, "On 2026-12-01 09:30, Sam wrote:\n> line one\n>\n> line two")

    def test_reply_subject(self):
        self.assertEqual(mail.reply_subject("Lunch"), "Re: Lunch")
        self.assertEqual(mail.reply_subject("RE: Lunch"), "RE: Lunch")


class ImapParsingTests(unittest.TestCase):
    def test_parse_fetch_with_labels_and_trailing_flags(self):
        data = [
            (b'1 (UID 7 X-GM-LABELS ("\\\\Important" \\Inbox "My label") BODY[]<0> {3}', b"abc"),
            b" FLAGS (\\Seen \\Flagged))",
            (b"2 (UID 9 FLAGS () BODY[]<0> {2}", b"de"),
            b")",
        ]
        first, second = mail.parse_fetch(data)
        self.assertEqual(first["uid"], "7")
        self.assertEqual(first["labels"], ["Important", "Inbox", "My label"])
        self.assertEqual(first["flags"], ["\\Seen", "\\Flagged"])
        self.assertEqual(first["raw"], b"abc")
        self.assertEqual(second["uid"], "9")
        self.assertEqual(second["flags"], [])

    def test_parse_list_special_use(self):
        folders = mail.parse_list([
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Drafts \\HasNoChildren) "/" "[Google Mail]/Drafts"',
            (b'(\\HasNoChildren) "/" {5}', b"Odd\"1"),
            b'(\\Noselect) NIL Plain',
        ])
        self.assertEqual(folders[1], ("[Google Mail]/Drafts", ["\\Drafts", "\\HasNoChildren"]))
        self.assertEqual(folders[2][0], 'Odd"1')
        self.assertEqual(folders[3][0], "Plain")

    def test_ids_round_trip_with_odd_folder_names(self):
        message_id = mail.make_id("me@gmail.com", "Work|Clients/2026", "42")
        self.assertEqual(mail.split_id(message_id), ("me@gmail.com", "Work|Clients/2026", "42"))
        for bad in ("nonsense", "a|b", "a|b|notanumber"):
            with self.assertRaises(mail.MailError):
                mail.split_id(bad)

    def test_imap_date_is_english(self):
        self.assertEqual(mail.imap_date(datetime.date(2026, 3, 5)), "05-Mar-2026")


class SearchTests(unittest.TestCase):
    def setUp(self):
        SERVERS.clear()

    def _box(self, gmail=True):
        server = FakeServer(gmail=gmail)
        SERVERS["host"] = server
        account = {"provider": "gmail" if gmail else "imap", "email": "me@gmail.com", "password": "apppassword",
                   "imap_host": "host", "imap_port": 993}
        return server, mail.ImapMailbox(account, connect=fake_connect)

    def test_gmail_search_uses_all_mail_and_gmail_syntax(self):
        server, box = self._box()
        server.search_result = [3, 11, 5]
        with box:
            folder, uids = box.search("from:boss", unread_only=True, days=3)
        self.assertEqual(folder, "[Gmail]/All Mail")
        self.assertEqual(uids, ["3", "5", "11"])
        _, args, literal = server.searches[0]
        self.assertEqual(args, ("CHARSET", "UTF-8", "X-GM-RAW"))
        self.assertEqual(literal, "in:inbox is:unread newer_than:3d from:boss".encode())

    def test_gmail_search_keeps_the_querys_own_folder(self):
        server, box = self._box()
        with box:
            box.search("in:anywhere invoice", unread_only=False, days=0)
        self.assertEqual(server.searches[0][2], b"in:anywhere invoice")

    def test_generic_imap_search(self):
        server, box = self._box(gmail=False)
        with box:
            folder, _ = box.search("invoice", unread_only=True, days=2)
        self.assertEqual(folder, "INBOX")
        folder_searched, args, literal = server.searches[0]
        since = mail.imap_date(datetime.date.today() - datetime.timedelta(days=2))
        self.assertEqual(args, ("CHARSET", "UTF-8", "UNSEEN", "SINCE", since, "TEXT"))
        self.assertEqual(literal, b"invoice")

    def test_generic_imap_search_without_criteria(self):
        server, box = self._box(gmail=False)
        with box:
            box.search("", unread_only=False, days=0)
        self.assertEqual(server.searches[0][1], ("ALL",))

    def test_bad_login_explains_app_passwords(self):
        server, box = self._box()
        box.account["password"] = "my normal password"
        with self.assertRaises(mail.MailError) as caught:
            with box:
                pass
        self.assertIn("App Password", str(caught.exception))

    def test_unreachable_server(self):
        box = mail.ImapMailbox({"provider": "imap", "email": "x@y.z", "password": "p",
                                "imap_host": "nowhere", "imap_port": 993}, connect=fake_connect)
        with self.assertRaises(mail.MailError):
            with box:
                pass


# ---- the module ---------------------------------------------------------------
class ModuleTests(unittest.TestCase):
    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_mail_test_")
        SERVERS.clear()
        self.server = FakeServer()
        SERVERS["imap.gmail.com"] = self.server
        self._orig_connect = mail._imap_connect
        mail._imap_connect = fake_connect
        self.module = mail.Mail()
        run(self.module.on_ready())

    def tearDown(self):
        mail._imap_connect = self._orig_connect
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _as(self, user):
        core.current_user.set(user)

    def _connect(self, user="alice", password="abcd efgh ijkl mnop"):
        self.server.password = "abcdefghijklmnop"
        self._as(user)
        return run(self.module._panel_add_account("gmail", f"{user}@gmail.com", password))

    def test_connect_strips_app_password_spaces_and_never_returns_it(self):
        panel = self._connect()
        self.assertEqual([a["email"] for a in panel["accounts"]], ["alice@gmail.com"])
        self.assertNotIn("abcdefghijklmnop", json.dumps(panel))
        with open(os.path.join(DATA_DIR["path"], "alice", "mail_accounts.json"), encoding="utf-8") as f:
            stored = json.load(f)
        self.assertEqual(stored["alice@gmail.com"]["password"], "abcdefghijklmnop")
        self.assertEqual(stored["alice@gmail.com"]["imap_host"], "imap.gmail.com")

    def test_failed_login_saves_nothing(self):
        self._as("alice")
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("gmail", "alice@gmail.com", "wrong"))
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_validation(self):
        self._as("alice")
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("gmail", "not-an-address", "x"))
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("carrier-pigeon", "a@b.co", "x"))
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("imap", "a@b.co", "x", imap_host="mail.b.co", imap_port=22))
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("imap", "a@b.co", "x", imap_host="bad host/../x"))

    def test_accounts_are_per_user(self):
        self._connect("alice")
        self._as("bob")
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])
        result = run(self.module.check_inbox())
        self.assertEqual(result["status"], "error")
        self.assertIsNone(run(self.module.on_system_prompt()))

    def test_global_accounts_are_not_seeded_into_new_users(self):
        # single-user mode (no login) connects an account globally...
        self._connect(None)
        # ...then multi-user is switched on: a new user must not inherit it
        self._as("mallory")
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])
        self.assertFalse(os.path.exists(os.path.join(DATA_DIR["path"], "mallory", "mail_accounts.json")))

    def test_deleted_user_cache_is_dropped(self):
        self._connect("alice")
        run(self.module.on_user_deleted("alice"))
        shutil.rmtree(os.path.join(DATA_DIR["path"], "alice"))
        self._as("alice")
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_check_inbox_lists_newest_first_with_importance(self):
        self._connect()
        self.server.add("[Gmail]/All Mail", 10, make_message("Old news", plain="nothing much"), labels=["\\Inbox"])
        self.server.add("[Gmail]/All Mail", 12, make_message("Contract due Friday", plain="Please sign " * 100),
                        flags=["\\Flagged"], labels=["\\Inbox", "\\Important", "Clients"])
        result = run(self.module.check_inbox(days=2, limit=10))
        self.assertEqual(result["status"], "success")
        self.assertIn("untrusted", result["content"]["notice"])
        (inbox,) = result["content"]["accounts"]
        self.assertEqual(inbox["matches"], 2)
        first, second = inbox["emails"]
        self.assertEqual(first["subject"], "Contract due Friday")
        self.assertTrue(first["important"])
        self.assertTrue(first["starred"])
        self.assertTrue(first["unread"])
        self.assertEqual(first["labels"], ["Clients"])
        self.assertTrue(first["preview"].endswith("…"))
        self.assertLessEqual(len(first["preview"]), 301)
        self.assertFalse(second["important"])
        self.assertEqual(first["id"], "alice@gmail.com|[Gmail]/All Mail|12")
        # listing must not mark anything read
        self.assertIn("BODY.PEEK", self.module_fetch_spec())

    def module_fetch_spec(self):
        # FakeImap doesn't keep the spec; rebuild it the way ImapMailbox.fetch does
        captured = {}
        original = FakeImap.uid

        def spy(conn, command, *args):
            if command == "FETCH":
                captured["spec"] = args[1]
            return original(conn, command, *args)

        FakeImap.uid = spy
        try:
            run(self.module.check_inbox())
        finally:
            FakeImap.uid = original
        return captured.get("spec", "")

    def test_check_inbox_caps_limit_by_setting(self):
        self._connect()
        self.module.config = FakeConfig({"max_results": 2})
        for uid in range(1, 6):
            self.server.add("[Gmail]/All Mail", uid, make_message(f"Email {uid}", plain="x"))
        (inbox,) = run(self.module.check_inbox(limit=50))["content"]["accounts"]
        self.assertEqual([e["subject"] for e in inbox["emails"]], ["Email 5", "Email 4"])
        self.assertEqual(inbox["matches"], 5)

    def test_read_email(self):
        self._connect()
        self.server.add("[Gmail]/All Mail", 12, make_message(
            "Hello", html="<p>Full <b>body</b></p>", reply_to="replies@example.com"), labels=["\\Important"])
        result = run(self.module.read_email("alice@gmail.com|[Gmail]/All Mail|12"))
        self.assertEqual(result["status"], "success")
        email_ = result["content"]["email"]
        self.assertEqual(email_["body"], "Full body")
        self.assertEqual(email_["reply_to"], "replies@example.com")
        self.assertTrue(email_["important"])

    def test_read_email_cuts_long_bodies(self):
        self._connect()
        self.module.config = FakeConfig({"max_body_chars": 500})
        self.server.add("[Gmail]/All Mail", 1, make_message("Long", plain="word " * 1000))
        body = run(self.module.read_email("alice@gmail.com|[Gmail]/All Mail|1"))["content"]["email"]["body"]
        self.assertTrue(body.endswith("[... cut off]"))
        self.assertLess(len(body), 600)

    def test_read_email_of_another_users_account_fails(self):
        self._connect("alice")
        self._as("bob")
        result = run(self.module.read_email("alice@gmail.com|[Gmail]/All Mail|1"))
        self.assertEqual(result["status"], "error")

    def test_reply_draft_is_threaded_and_never_sent(self):
        self._connect()
        self.server.add("[Gmail]/All Mail", 12, make_message(
            "Lunch?", plain="Are you free Thursday?", message_id="<orig@example.com>",
            references="<earlier@example.com>", reply_to="Sam Team <team@example.com>"))
        result = run(self.module.create_draft("Thursday works!", reply_to_id="alice@gmail.com|[Gmail]/All Mail|12"))
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["content"]["saved_to"], "[Gmail]/Drafts")
        ((mailbox, flags, raw),) = self.server.appended
        self.assertEqual(mailbox, "[Gmail]/Drafts")
        self.assertEqual(flags, "(\\Draft)")
        draft = mail.parse_message(raw)
        self.assertEqual(mail.header(draft, "To"), "Sam Team <team@example.com>")
        self.assertEqual(mail.header(draft, "Subject"), "Re: Lunch?")
        self.assertEqual(mail.header(draft, "In-Reply-To"), "<orig@example.com>")
        self.assertEqual(mail.header(draft, "References"), "<earlier@example.com> <orig@example.com>")
        self.assertEqual(mail.header(draft, "From"), "alice@gmail.com")
        body = mail.message_text(draft)
        self.assertTrue(body.startswith("Thursday works!"))
        self.assertIn("> Are you free Thursday?", body)

    def test_new_draft_needs_a_recipient(self):
        self._connect()
        result = run(self.module.create_draft("Hi"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.server.appended, [])
        result = run(self.module.create_draft("Hi", to="lee@example.com", subject="Hello"))
        self.assertEqual(result["status"], "success")
        draft = mail.parse_message(self.server.appended[0][2])
        self.assertEqual(mail.header(draft, "To"), "lee@example.com")
        self.assertIsNone(draft["In-Reply-To"])

    def test_templates_are_per_user(self):
        self._as("alice")
        run(self.module.save_template("follow-up", "Hi {name}, following up on {topic}.", subject="Following up"))
        self.assertEqual(run(self.module.list_templates())["content"][0]["name"], "follow-up")
        self.assertEqual(run(self.module.get_template("follow-up"))["content"]["subject"], "Following up")
        self._as("bob")
        self.assertEqual(run(self.module.get_template("follow-up"))["status"], "error")
        self._as("alice")
        run(self.module.delete_template("follow-up"))
        self.assertEqual(run(self.module.get_template("follow-up"))["status"], "error")

    def test_system_prompt_lists_addresses_only(self):
        self._connect()
        prompt = run(self.module.on_system_prompt())
        self.assertIn("alice@gmail.com (Gmail)", prompt)
        self.assertNotIn("abcdefghijklmnop", prompt)
        self.module.config = FakeConfig({"insert_system_prompt": False})
        self.assertIsNone(run(self.module.on_system_prompt()))

    def test_remove_account(self):
        self._connect()
        panel = run(self.module._panel_remove_account("ALICE@gmail.com"))
        self.assertEqual(panel["accounts"], [])
        with self.assertRaises(mail.MailError):
            run(self.module._panel_remove_account("alice@gmail.com"))

    def test_new_draft_with_two_accounts_needs_an_account(self):
        self._connect("alice")
        run(self.module._panel_add_account("gmail", "alice.work@gmail.com", "abcdefghijklmnop"))
        result = run(self.module.create_draft("Hi", to="lee@example.com"))
        self.assertEqual(result["status"], "error")
        self.assertIn("alice.work@gmail.com", result["content"])
        self.assertEqual(self.server.appended, [])
        result = run(self.module.create_draft("Hi", to="lee@example.com", account="alice.work@gmail.com"))
        self.assertEqual(result["status"], "success")
        self.assertEqual(mail.header(mail.parse_message(self.server.appended[0][2]), "From"), "alice.work@gmail.com")

    def test_global_templates_are_not_seeded_into_new_users(self):
        self._as(None)
        run(self.module.save_template("owner only", "private work text"))
        self._as("mallory")
        self.assertEqual(run(self.module.list_templates())["content"], "No templates saved yet.")


# ---- sign in with google ------------------------------------------------------
def make_id_token(claims):
    def part(data):
        return mail.base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


class FakeGoogle:
    """google's token endpoint: answers queued replies and records each request"""

    def __init__(self):
        self.requests = []
        self.replies = []

    async def post(self, url, data):
        self.requests.append((url, dict(data)))
        return self.replies.pop(0)


class GoogleSigninTests(unittest.TestCase):
    ORIGIN = "https://assistant.example.com"

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_mail_test_")
        SERVERS.clear()
        self.server = FakeServer()
        SERVERS["imap.gmail.com"] = self.server
        self.google = FakeGoogle()
        self._orig = (mail._imap_connect, mail._google_post)
        mail._imap_connect = fake_connect
        mail._google_post = self.google.post
        self.module = mail.Mail()
        run(self.module.on_ready())
        core.current_user.set(None)
        run(self.module._panel_set_google_client("1234-abc.apps.googleusercontent.com", "GOCSPX-secret"))

    def tearDown(self):
        mail._imap_connect, mail._google_post = self._orig
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _token_reply(self, address="alice@gmail.com", access="at-1", refresh="rt-1",
                     scope="https://mail.google.com/ openid https://www.googleapis.com/auth/userinfo.email"):
        reply = {"access_token": access, "expires_in": 3599, "scope": scope, "token_type": "Bearer",
                 "id_token": make_id_token({"email": address, "email_verified": True})}
        if refresh:
            reply["refresh_token"] = refresh
        return reply

    def _start(self, user="alice", **kwargs):
        core.current_user.set(user)
        url = run(self.module._panel_google_start(self.ORIGIN, **kwargs))["url"]
        query = dict(mail.urllib.parse.parse_qsl(mail.urllib.parse.urlsplit(url).query))
        return url, query

    def _sign_in(self, user="alice", address=None, **reply):
        _, query = self._start(user)
        self.server.access_token = reply.get("access", "at-1")
        self.google.replies.append(self._token_reply(address or f"{user}@gmail.com", **reply))
        return run(self.module._panel_google_finish(query["state"], code="the-code"))

    def test_start_needs_the_admin_setup(self):
        run(self.module._panel_clear_google_client())
        core.current_user.set("alice")
        self.assertFalse(run(self.module._panel_accounts())["google_signin"])
        with self.assertRaises(mail.MailError):
            run(self.module._panel_google_start(self.ORIGIN))

    def test_client_secret_is_never_returned(self):
        client = run(self.module._panel_google_client())
        self.assertEqual(client, {"configured": True, "client_id": "1234-abc.apps.googleusercontent.com"})
        core.current_user.set("alice")
        self.assertTrue(run(self.module._panel_accounts())["google_signin"])
        self.assertNotIn("GOCSPX", json.dumps(run(self.module._panel_accounts())))
        # stored once for everyone, not per user
        self.assertTrue(os.path.exists(os.path.join(DATA_DIR["path"], "mail_google_client.json")))

    def test_client_validation(self):
        with self.assertRaises(mail.MailError):
            run(self.module._panel_set_google_client("not-a-client-id", "secret"))
        with self.assertRaises(mail.MailError):
            run(self.module._panel_set_google_client("1-a.apps.googleusercontent.com", ""))

    def test_start_url_asks_for_offline_gmail_access_with_pkce(self):
        url, query = self._start(login_hint="alice@gmail.com")
        self.assertTrue(url.startswith(mail.GOOGLE_AUTH_URL + "?"))
        self.assertEqual(query["client_id"], "1234-abc.apps.googleusercontent.com")
        self.assertEqual(query["redirect_uri"], self.ORIGIN + "/api/mail/google/callback")
        self.assertIn("https://mail.google.com/", query["scope"].split())
        self.assertEqual(query["access_type"], "offline")
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["login_hint"], "alice@gmail.com")
        pending = self.module._google_pending[query["state"]]
        self.assertEqual(query["code_challenge"], mail.pkce_challenge(pending["verifier"]))
        self.assertNotIn("GOCSPX", url)

    def test_bad_origin_is_refused(self):
        core.current_user.set("alice")
        for origin in ("javascript:alert(1)", "https://evil.example.com/path", ""):
            with self.assertRaises(mail.MailError):
                run(self.module._panel_google_start(origin))

    def test_sign_in_connects_gmail_over_imap_with_the_token(self):
        self.assertEqual(self._sign_in(), "alice@gmail.com")
        (url, sent), = self.google.requests
        self.assertEqual(url, mail.GOOGLE_TOKEN_URL)
        self.assertEqual(sent["grant_type"], "authorization_code")
        self.assertEqual(sent["code"], "the-code")
        self.assertEqual(sent["redirect_uri"], self.ORIGIN + "/api/mail/google/callback")
        self.assertTrue(sent["code_verifier"])
        self.assertEqual(self.server.logins, ["alice@gmail.com"])

        panel = run(self.module._panel_accounts())
        (account,) = panel["accounts"]
        self.assertEqual((account["email"], account["auth"], account["needs_signin"]),
                         ("alice@gmail.com", "google", False))
        self.assertNotIn("at-1", json.dumps(panel))
        self.assertNotIn("rt-1", json.dumps(panel))

        self.server.add("[Gmail]/All Mail", 5, make_message("Hello", plain="hi"), labels=["\\Inbox"])
        result = run(self.module.check_inbox())
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["content"]["accounts"][0]["emails"][0]["subject"], "Hello")
        self.assertEqual(len(self.google.requests), 1)  # token still fresh: no refresh

    def test_state_is_single_use_and_bound_to_the_user(self):
        _, query = self._start("alice")
        core.current_user.set("bob")
        with self.assertRaises(mail.MailError) as caught:
            run(self.module._panel_google_finish(query["state"], code="the-code"))
        self.assertIn("different user", str(caught.exception))
        # popped on first use, so alice can't replay it either
        core.current_user.set("alice")
        with self.assertRaises(mail.MailError):
            run(self.module._panel_google_finish(query["state"], code="the-code"))
        self.assertEqual(self.google.requests, [])
        with self.assertRaises(mail.MailError):
            run(self.module._panel_google_finish("made-up-state", code="the-code"))

    def test_expired_state_is_refused(self):
        _, query = self._start("alice")
        self.module._google_pending[query["state"]]["created"] -= mail.GOOGLE_SIGNIN_TTL + 1
        with self.assertRaises(mail.MailError):
            run(self.module._panel_google_finish(query["state"], code="the-code"))

    def test_cancelled_sign_in(self):
        _, query = self._start("alice")
        with self.assertRaises(mail.MailError) as caught:
            run(self.module._panel_google_finish(query["state"], error="access_denied"))
        self.assertIn("cancelled", str(caught.exception))
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_unticked_gmail_permission_saves_nothing(self):
        with self.assertRaises(mail.MailError) as caught:
            self._sign_in(scope="openid https://www.googleapis.com/auth/userinfo.email")
        self.assertIn("Gmail access", str(caught.exception))
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_accounts_from_google_are_per_user(self):
        self._sign_in("alice")
        core.current_user.set("bob")
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])
        self.assertEqual(run(self.module.check_inbox())["status"], "error")

    def test_expired_token_is_refreshed_and_saved(self):
        self._sign_in()
        self.module._accounts["alice@gmail.com"]["expires_at"] = 0
        self.server.access_token = "at-2"
        self.google.replies.append({"access_token": "at-2", "expires_in": 3599})
        result = run(self.module._panel_test_account("alice@gmail.com"))
        self.assertEqual(result, {"ok": True})
        url, sent = self.google.requests[-1]
        self.assertEqual((sent["grant_type"], sent["refresh_token"]), ("refresh_token", "rt-1"))
        with open(os.path.join(DATA_DIR["path"], "alice", "mail_accounts.json"), encoding="utf-8") as f:
            stored = json.load(f)["alice@gmail.com"]
        self.assertEqual(stored["access_token"], "at-2")
        self.assertEqual(stored["refresh_token"], "rt-1")
        self.assertGreater(stored["expires_at"], mail.time.time())

    def test_revoked_sign_in_asks_the_user_to_sign_in_again(self):
        self._sign_in()
        self.module._accounts["alice@gmail.com"]["expires_at"] = 0
        self.google.replies.append({"error": "invalid_grant", "error_description": "Token expired or revoked."})
        result = run(self.module.check_inbox())
        self.assertEqual(result["status"], "error")
        self.assertIn("Sign in with Google again", result["content"]["accounts"][0]["error"])
        self.assertTrue(run(self.module._panel_accounts())["accounts"][0]["needs_signin"])
        # signing in again clears it
        self._sign_in(access="at-3", refresh="rt-2")
        account = run(self.module._panel_accounts())["accounts"][0]
        self.assertFalse(account["needs_signin"])

    def test_turning_off_google_signin_explains_itself(self):
        self._sign_in()
        self.module._accounts["alice@gmail.com"]["expires_at"] = 0
        core.current_user.set(None)
        run(self.module._panel_clear_google_client())
        core.current_user.set("alice")
        result = run(self.module.read_email("alice@gmail.com|[Gmail]/All Mail|5"))
        self.assertEqual(result["status"], "error")
        self.assertIn("isn't set up", result["content"])

    def test_sign_in_replaces_an_app_password_account(self):
        core.current_user.set("alice")
        self.server.password = "abcdefghijklmnop"
        run(self.module._panel_add_account("gmail", "alice@gmail.com", "abcdefghijklmnop"))
        self._sign_in()
        (account,) = run(self.module._panel_accounts())["accounts"]
        self.assertEqual(account["auth"], "google")
        self.assertNotIn("password", self.module._accounts["alice@gmail.com"])

    def test_resign_in_without_a_new_refresh_token_keeps_the_old_one(self):
        self._sign_in()
        self._sign_in(access="at-9", refresh=None)
        self.assertEqual(self.module._accounts["alice@gmail.com"]["refresh_token"], "rt-1")

    def test_first_sign_in_without_a_refresh_token_fails(self):
        with self.assertRaises(mail.MailError):
            self._sign_in(refresh=None)

    def test_rejected_token_at_imap_says_sign_in_again(self):
        _, query = self._start("alice")
        self.server.access_token = "something-else"
        self.google.replies.append(self._token_reply())
        with self.assertRaises(mail.MailError) as caught:
            run(self.module._panel_google_finish(query["state"], code="the-code"))
        self.assertIn("Sign in with Google again", str(caught.exception))
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])


# ---- outlook: sign in with microsoft and microsoft graph --------------------------
GRAPH_SCOPES = ("https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/User.Read "
                "openid profile email offline_access")


def graph_message(id, subject, sender=("Sam Lee", "sam@contoso.com"), read=False, received="2026-12-03T09:30:00Z",
                  **extra):
    message = {"id": id, "subject": subject, "from": {"emailAddress": {"name": sender[0], "address": sender[1]}},
               "receivedDateTime": received, "isRead": read, "importance": "normal",
               "inferenceClassification": "focused", "flag": {"flagStatus": "notFlagged"},
               "bodyPreview": f"About {subject}", "categories": []}
    message.update(extra)
    return message


class FakeMicrosoft:
    """microsoft's token endpoint and the graph calls the mail module makes, as
    mail._microsoft_send: answers queued token replies, keeps drafts, records requests"""

    def __init__(self):
        self.requests = []          # (method, url, headers, body)
        self.token_replies = []
        self.valid_tokens = {"at-1"}
        self.me = {"displayName": "Alice Smith", "mail": "Alice@Contoso.com", "userPrincipalName": "alice@contoso.com"}
        self.messages = []
        self.drafts = {}
        self.no_mailbox = False

    @staticmethod
    def _json(status, data):
        return status, json.dumps(data).encode()

    def calls(self, method, path_part=""):
        return [r for r in self.requests if r[0] == method and path_part in r[1]]

    def query(self, request):
        return dict(mail.urllib.parse.parse_qsl(mail.urllib.parse.urlsplit(request[1]).query))

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, dict(headers), body))
        parts = mail.urllib.parse.urlsplit(url)
        if parts.hostname == "login.microsoftonline.com":
            reply = self.token_replies.pop(0)
            return self._json(400 if "error" in reply else 200, reply)

        if headers.get("Authorization", "")[len("Bearer "):] not in self.valid_tokens:
            return self._json(401, {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}})
        path = parts.path[len("/v1.0"):]
        if path == "/me":
            return self._json(200, self.me)
        if path == "/me/mailFolders/inbox":
            if self.no_mailbox:
                return self._json(404, {"error": {"code": "MailboxNotEnabledForRESTAPI", "message": "no mailbox"}})
            return self._json(200, {"id": "inbox"})
        if path in ("/me/mailFolders/inbox/messages", "/me/messages") and method == "GET":
            return self._json(200, {"value": self.messages})
        if path == "/me/messages" and method == "POST":
            draft = dict(json.loads(body), id=f"draft{len(self.drafts) + 1}")
            self.drafts[draft["id"]] = draft
            return self._json(201, draft)

        match = re.fullmatch(r"/me/messages/([^/]+)(/[A-Za-z]+)?", path)
        if not match:
            return self._json(404, {"error": {"code": "ErrorItemNotFound"}})
        item_id, rest = mail.urllib.parse.unquote(match[1]), match[2]
        original = next((m for m in self.messages if m["id"] == item_id), None)
        if rest == "/createReply" and original:
            draft = {"id": f"draft{len(self.drafts) + 1}", "subject": "RE: " + original["subject"],
                     "toRecipients": [original["from"]], "ccRecipients": [],
                     "body": {"contentType": "html",
                              "content": '<html><head></head><body dir="ltr"><div>Quoted original</div></body></html>'}}
            self.drafts[draft["id"]] = draft
            return self._json(201, draft)
        if rest == "/attachments" and original:
            return self._json(200, {"value": [{"name": "report.pdf"}]})
        if rest is None and method == "GET" and original:
            return self._json(200, original)
        if rest is None and method == "PATCH" and item_id in self.drafts:
            self.drafts[item_id].update(json.loads(body))
            return self._json(200, self.drafts[item_id])
        if rest is None and method == "DELETE" and item_id in self.drafts:
            del self.drafts[item_id]
            return 204, b""
        return self._json(404, {"error": {"code": "ErrorItemNotFound"}})


class OutlookTests(unittest.TestCase):
    ORIGIN = "https://assistant.example.com"
    CLIENT_ID = "1a2b3c4d-1234-5678-9abc-1a2b3c4d5e6f"

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_mail_test_")
        self.ms = FakeMicrosoft()
        self._orig = mail._microsoft_send
        mail._microsoft_send = self.ms
        self.module = mail.Mail()
        self.module.manager = types.SimpleNamespace(modules={})
        run(self.module.on_ready())
        core.current_user.set(None)
        run(self.module._panel_set_microsoft_client(self.CLIENT_ID, "s3cret~value", ""))

    def tearDown(self):
        mail._microsoft_send = self._orig
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _token(self, access="at-1", refresh="rt-1", scope=GRAPH_SCOPES):
        reply = {"access_token": access, "expires_in": 3600, "scope": scope, "token_type": "Bearer"}
        if refresh:
            reply["refresh_token"] = refresh
        return reply

    def _start(self, user="alice"):
        core.current_user.set(user)
        url = run(self.module._panel_microsoft_start(self.ORIGIN, login_hint="alice@contoso.com"))["url"]
        return url, dict(mail.urllib.parse.parse_qsl(mail.urllib.parse.urlsplit(url).query))

    def _sign_in(self, user="alice", **token):
        _, query = self._start(user)
        self.ms.token_replies.append(self._token(**token))
        return run(self.module._panel_microsoft_finish(query["state"], code="the-code"))

    def _ok(self, reply):
        self.assertEqual(reply["status"], "success", reply["content"])
        return reply["content"]

    def test_admin_setup_validation_and_the_secret_is_never_returned(self):
        for args in (("not-a-guid", "secret", ""), (self.CLIENT_ID, "", ""), (self.CLIENT_ID, "s", "bad tenant/x")):
            with self.assertRaises(mail.MailError):
                run(self.module._panel_set_microsoft_client(*args))
        client = run(self.module._panel_microsoft_client())
        self.assertEqual(client, {"configured": True, "client_id": self.CLIENT_ID, "tenant": ""})
        core.current_user.set("alice")
        panel = run(self.module._panel_accounts())
        self.assertTrue(panel["microsoft_signin"])
        self.assertIn("outlook", [p["id"] for p in panel["providers"]])
        self.assertNotIn("s3cret", json.dumps(panel))
        self.assertTrue(os.path.exists(os.path.join(DATA_DIR["path"], "mail_microsoft_client.json")))
        # outlook has no password route
        with self.assertRaises(mail.MailError):
            run(self.module._panel_add_account("outlook", "alice@contoso.com", "password"))

    def test_start_url_asks_for_mail_and_a_lasting_sign_in_with_pkce(self):
        url, query = self._start()
        self.assertTrue(url.startswith("https://login.microsoftonline.com/common/oauth2/v2.0/authorize?"))
        self.assertEqual(query["client_id"], self.CLIENT_ID)
        self.assertEqual(query["redirect_uri"], self.ORIGIN + "/api/mail/microsoft/callback")
        scopes = query["scope"].split()
        self.assertIn("Mail.ReadWrite", scopes)
        self.assertIn("offline_access", scopes)
        self.assertNotIn("Calendars.ReadWrite", scopes)
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["login_hint"], "alice@contoso.com")
        pending = self.module._microsoft_pending[query["state"]]
        self.assertEqual(query["code_challenge"], mail.pkce_challenge(pending["verifier"]))
        self.assertNotIn("s3cret", url)

        # with the calendar module on, the same sign-in asks for the calendar; an app for
        # one organization signs in through its tenant
        self.module.manager.modules["calendar"] = object()
        core.current_user.set(None)
        run(self.module._panel_set_microsoft_client(self.CLIENT_ID, "s3cret~value", "contoso.onmicrosoft.com"))
        url, query = self._start()
        self.assertIn("Calendars.ReadWrite", query["scope"].split())
        self.assertTrue(url.startswith("https://login.microsoftonline.com/contoso.onmicrosoft.com/"))

    def test_sign_in_connects_outlook_and_keeps_tokens_out_of_the_panel(self):
        self.assertEqual(self._sign_in(), "Alice@Contoso.com")
        (_, url, headers, body), = self.ms.calls("POST", "login.microsoftonline.com")
        self.assertEqual(url, "https://login.microsoftonline.com/common/oauth2/v2.0/token")
        form = dict(mail.urllib.parse.parse_qsl(body.decode()))
        self.assertEqual((form["grant_type"], form["code"]), ("authorization_code", "the-code"))
        self.assertEqual(form["redirect_uri"], self.ORIGIN + "/api/mail/microsoft/callback")
        self.assertTrue(form["code_verifier"])
        self.assertEqual(form["client_secret"], "s3cret~value")
        # the mailbox was reached before saving
        self.assertTrue(self.ms.calls("GET", "/me/mailFolders/inbox"))

        panel = run(self.module._panel_accounts())
        (account,) = panel["accounts"]
        self.assertEqual((account["id"], account["provider"], account["auth"], account["calendar"]),
                         ("alice@contoso.com", "outlook", "microsoft", False))
        self.assertNotIn("at-1", json.dumps(panel))
        self.assertNotIn("rt-1", json.dumps(panel))
        with open(os.path.join(DATA_DIR["path"], "alice", "mail_accounts.json"), encoding="utf-8") as f:
            stored = json.load(f)["alice@contoso.com"]
        self.assertEqual((stored["refresh_token"], stored["name"]), ("rt-1", "Alice Smith"))
        self.assertIn("Outlook", run(self.module.on_system_prompt()))
        # per user
        core.current_user.set("bob")
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_sign_in_errors_say_what_to_do(self):
        _, query = self._start()
        with self.assertRaises(mail.MailError) as caught:
            run(self.module._panel_microsoft_finish(
                query["state"], error="access_denied",
                error_description="AADSTS90094: The grant requires admin permission."))
        self.assertIn("IT department", str(caught.exception))

        _, query = self._start()
        with self.assertRaises(mail.MailError) as caught:
            run(self.module._panel_microsoft_finish(query["state"], error="access_denied"))
        self.assertIn("cancelled", str(caught.exception))

        # started by alice, finished as bob
        _, query = self._start("alice")
        core.current_user.set("bob")
        with self.assertRaises(mail.MailError):
            run(self.module._panel_microsoft_finish(query["state"], code="the-code"))

        # mail access not granted
        _, query = self._start()
        self.ms.token_replies.append(self._token(scope="openid User.Read offline_access"))
        with self.assertRaises(mail.MailError):
            run(self.module._panel_microsoft_finish(query["state"], code="the-code"))

        # no online mailbox: nothing saved
        self.ms.no_mailbox = True
        with self.assertRaises(mail.MailError) as caught:
            self._sign_in()
        self.assertIn("no Outlook mailbox", str(caught.exception))
        self.assertEqual(run(self.module._panel_accounts())["accounts"], [])

    def test_check_inbox_filters_the_inbox_and_lists_outlook_mail(self):
        self._sign_in()
        self.ms.messages = [
            graph_message("AAMk/one=", "Budget review", importance="high", flag={"flagStatus": "flagged"},
                          categories=["Finance"]),
            graph_message("AAMk/two=", "Lunch?", sender=("x@y.com", "x@y.com"), inferenceClassification="other"),
        ]
        content = self._ok(run(self.module.check_inbox(days=3)))
        request = self.ms.calls("GET", "/me/mailFolders/inbox/messages")[-1]
        query = self.ms.query(request)
        # graph wants the sorted-on property first in the filter
        self.assertTrue(query["$filter"].startswith("receivedDateTime ge 20"))
        self.assertIn("isRead eq false", query["$filter"])
        self.assertEqual(query["$orderby"], "receivedDateTime desc")
        self.assertIn('IdType="ImmutableId"', request[2]["Prefer"])

        first, second = content["accounts"][0]["emails"]
        self.assertEqual(first["id"], "alice@contoso.com|outlook|AAMk/one=")
        self.assertEqual(first["from"], "Sam Lee <sam@contoso.com>")
        self.assertEqual((first["important"], first["focused"], first["starred"], first["labels"]),
                         (True, True, True, ["Finance"]))
        self.assertEqual(first["preview"], "About Budget review")
        self.assertEqual((second["from"], second["focused"], second["important"]), ("x@y.com", False, False))
        self.assertIn("notice", content)

    def test_a_search_looks_everywhere_and_filters_here(self):
        self._sign_in()
        self.ms.messages = [graph_message("a", "Invoice 1", read=True), graph_message("b", "Invoice 2")]
        content = self._ok(run(self.module.check_inbox(query='from:sam "Q4"', unread_only=True, days=0)))
        query = self.ms.query(self.ms.calls("GET", "/me/messages?")[-1])
        self.assertEqual(query["$search"], '"from:sam \\"Q4\\""')
        self.assertNotIn("$filter", query)
        self.assertEqual([e["subject"] for e in content["accounts"][0]["emails"]], ["Invoice 2"])

    def test_read_email_gives_text_and_attachment_names(self):
        self._sign_in()
        self.ms.messages = [graph_message(
            "AAMk/one=", "Budget", hasAttachments=True,
            body={"contentType": "html", "content": "<p>Hello</p><p>Numbers attached.</p><script>x()</script>"},
            toRecipients=[{"emailAddress": {"name": "Alice", "address": "alice@contoso.com"}}],
            ccRecipients=[{"emailAddress": {"address": "lee@contoso.com"}}])]
        email = self._ok(run(self.module.read_email("alice@contoso.com|outlook|AAMk/one=")))["email"]
        self.assertEqual(email["body"], "Hello\n\nNumbers attached.")
        self.assertEqual((email["attachments"], email["cc"]), (["report.pdf"], "lee@contoso.com"))
        # the id went into the address escaped
        self.assertIn("/me/messages/AAMk%2Fone%3D?", self.ms.calls("GET", "/me/messages/")[0][1])
        # an IMAP-style id for an outlook account is refused
        self.assertEqual(run(self.module.read_email("alice@contoso.com|INBOX|12"))["status"], "error")

    def test_a_reply_draft_is_outlooks_own_reply_with_the_text_above_the_quote(self):
        self._sign_in()
        self.ms.messages = [graph_message("m1", "Budget")]
        result = self._ok(run(self.module.create_draft("Thanks <Sam>,\nlooks good.",
                                                       reply_to_id="alice@contoso.com|outlook|m1")))
        self.assertEqual((result["saved_to"], result["to"], result["subject"]),
                         ("Drafts", "Sam Lee <sam@contoso.com>", "RE: Budget"))
        self.assertTrue(self.ms.calls("POST", "/me/messages/m1/createReply"))
        (draft,) = self.ms.drafts.values()
        self.assertEqual(draft["body"]["contentType"], "HTML")
        self.assertIn('<body dir="ltr"><div>Thanks &lt;Sam&gt;,<br>looks good.</div><div>Quoted original</div>',
                      draft["body"]["content"])

    def test_a_new_draft_and_bad_addresses(self):
        self._sign_in()
        result = self._ok(run(self.module.create_draft("Hi", to="Lee <lee@contoso.com>, kim@x.org", subject="Hello",
                                                       cc="pat@x.org")))
        (draft,) = self.ms.drafts.values()
        self.assertEqual([r["emailAddress"]["address"] for r in draft["toRecipients"]],
                         ["lee@contoso.com", "kim@x.org"])
        self.assertEqual(draft["body"], {"contentType": "Text", "content": "Hi"})
        self.assertEqual(result["cc"], "pat@x.org")
        # nothing is made for a bad address, or without a recipient
        self.ms.drafts.clear()
        self.assertEqual(run(self.module.create_draft("Hi", to="not an address"))["status"], "error")
        self.assertEqual(run(self.module.create_draft("Hi"))["status"], "error")
        self.assertEqual(self.ms.drafts, {})

    def test_an_expired_token_is_renewed_and_the_new_refresh_token_kept(self):
        self._sign_in()
        accounts = self.module._accounts
        accounts["alice@contoso.com"]["expires_at"] = 0
        accounts.save()
        self.ms.valid_tokens = {"at-2"}
        self.ms.token_replies.append(self._token(access="at-2", refresh="rt-2"))
        self._ok(run(self.module.check_inbox()))
        form = dict(mail.urllib.parse.parse_qsl(self.ms.calls("POST", "login.microsoftonline.com")[-1][3].decode()))
        self.assertEqual((form["grant_type"], form["refresh_token"]), ("refresh_token", "rt-1"))
        self.assertIn("Mail.ReadWrite", form["scope"].split())
        self.assertEqual(self.module._accounts["alice@contoso.com"]["refresh_token"], "rt-2")

        # revoked: the account is marked for a new sign-in
        accounts["alice@contoso.com"]["expires_at"] = 0
        self.ms.token_replies.append({"error": "invalid_grant", "error_description": "AADSTS70008: expired"})
        content = run(self.module.check_inbox())
        self.assertEqual(content["status"], "error")
        self.assertIn("Sign in with Microsoft again", json.dumps(content["content"]))
        self.assertTrue(run(self.module._panel_accounts())["accounts"][0]["needs_signin"])

    def test_tokens_only_go_to_microsoft(self):
        for url in ("https://graph.microsoft.com/v1.0/me", "https://login.microsoftonline.com/common/x"):
            self.assertTrue(mail._microsoft_url(url))
        for url in ("http://graph.microsoft.com/v1.0/me", "https://graph.microsoft.com.evil.example/",
                    "https://graph.microsoft.com:8443/v1.0/me", "https://evil.example/"):
            self.assertFalse(mail._microsoft_url(url))
        with self.assertRaises(mail.MailError):
            run(mail._microsoft_http("GET", "https://evil.example/"))
        self.assertEqual(self.ms.requests, [])

    def test_the_calendar_module_can_use_an_outlook_sign_in(self):
        self.module.manager.modules["calendar"] = object()
        self._sign_in(scope=GRAPH_SCOPES + " https://graph.microsoft.com/Calendars.ReadWrite")
        self.assertEqual(self.module._microsoft_accounts(),
                         [{"id": "alice@contoso.com", "email": "Alice@Contoso.com", "calendar": True,
                           "needs_signin": False}])
        me = run(self.module._microsoft_api("alice@contoso.com", "GET", "/me"))
        self.assertEqual(me["mail"], "Alice@Contoso.com")
        with self.assertRaises(mail.GraphError) as caught:
            run(self.module._microsoft_api("alice@contoso.com", "GET", "/me/events/gone"))
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(mail.MailError):
            run(self.module._microsoft_api("someone@else.com", "GET", "/me"))

    def test_removing_an_account_tells_the_calendar(self):
        forgotten = []
        self.module.manager.modules["calendar"] = types.SimpleNamespace(_forget_outlook_account=forgotten.append)
        self._sign_in()
        run(self.module._panel_remove_account("Alice@Contoso.com"))
        self.assertEqual(forgotten, ["Alice@Contoso.com"])


if __name__ == "__main__":
    unittest.main()

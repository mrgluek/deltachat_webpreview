"""A counting fake of the Delta Chat RPC and the database, used by the load tests and tests/load_measure.py."""
import collections
import types

SELF_FP = "D58B5E6C55482F94F9F5B84B6FB9FE3AD2658082"


class FakeRpc:
    """Every call is counted by name. Chats: id 1..N are groups with `members` members."""

    def __init__(self, members=20, private_chats=()):
        self.calls = collections.Counter()
        self.members = members
        self.private_chats = set(private_chats)
        self.sent = []

    def total(self):
        return sum(self.calls.values())

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            self.calls[name] += 1
            return self._answer(name, args, kwargs)
        return call

    def _answer(self, name, args, kwargs):
        if name == "get_chat_contacts":
            chat_id = args[1]
            return [1] + list(range(10, 10 + (1 if chat_id in self.private_chats else self.members)))
        if name == "get_contact":
            cid = args[1]
            return types.SimpleNamespace(address=f"user{cid}@example.net", display_name=f"User {cid}", is_bot=False)
        if name == "get_contacts_by_ids":
            return {c: types.SimpleNamespace(address=f"user{c}@example.net", display_name=f"User {c}", is_bot=False) for c in args[1]}
        if name in ("get_basic_chat_info", "get_full_chat_by_id"):
            return {"chat_type": "Single" if args[1] in self.private_chats else "Group"}
        if name == "get_contact_encryption_info":
            return ("Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n%s\n\nBob:\n%040X\n\nRelays:\nbob@example.net"
                    % (SELF_FP, 0x1000 + args[1]))
        if name == "get_chat_securejoin_qr_code":
            return f"https://i.delta.chat/#{SELF_FP}&v=3&i=a&s=b"
        if name == "send_msg":
            self.sent.append(args)
            return 5000 + len(self.sent)
        return None


class FakeBot:
    def __init__(self, **kw):
        self.rpc = FakeRpc(**kw)
        self.logger = types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)


class Msg:
    def __init__(self, text, chat_id=1, from_id=100, msg_id=1):
        self.text = text
        self.chat_id = chat_id
        self.from_id = from_id
        self.id = msg_id
        self.is_info = False
        self.is_bot = False
        self.quote = None
        self.file = None


class Event:
    def __init__(self, msg, payload=""):
        self.msg = msg
        self.payload = payload

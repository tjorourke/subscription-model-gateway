"""Same-account finish notices from agent-launcher reach that account's Broker Router."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


class LauncherNotice(unittest.TestCase):
    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        self.broker = server.Broker(directory)
        for name in ("personal", "work"):
            self.broker.set_account(name, "token-" + name)

    def send(self, account, **extra):
        return self.broker.send(account, to_account=account, target_bot="dr-eggbot", subject="launcher job done: x",
                                body="job_id: alj-x", metadata={"kind": "launcher_notice"}, **extra)

    def test_routed_to_the_accounts_broker_router(self):
        for account in ("personal", "work"):
            self.broker.set_route(account, account, "broker-router", webhook_url="http://127.0.0.1:9/" + account,
                                  max_classification="public")
            job = self.send(account)
            with self.broker.db() as db:
                payload = json.loads(db.execute("SELECT payload FROM deliveries WHERE job_id=?",
                                                (job["job_id"],)).fetchone()["payload"])
            self.assertEqual((payload["from_account"], payload["to_account"], payload["target_bot"]),
                             (account, account, "dr-eggbot"))
            self.assertEqual(payload["data"]["metadata"]["kind"], "launcher_notice")

    def test_refused_without_a_route_or_above_the_cap(self):
        with self.assertRaises(server.BrokerError) as missing:
            self.send("personal")
        self.assertEqual(missing.exception.code, 403)
        self.broker.set_route("personal", "personal", "broker-router", max_classification="public")
        with self.assertRaises(server.BrokerError) as capped:
            self.send("personal", classification="internal")
        self.assertEqual(capped.exception.code, 403)


if __name__ == "__main__":
    unittest.main()

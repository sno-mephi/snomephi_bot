"""Simulate deployment failures without Docker, SSH, or production credentials."""

import unittest
from unittest.mock import patch

from ops import deploy


class Deployment(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.ready = self.enterContext(patch.object(deploy, "wait_ready"))
        self.head = self.enterContext(patch.object(deploy, "check_head"))
        self.enterContext(patch.object(deploy, "build", return_value="image"))
        self.enterContext(patch.object(deploy, "candidate", return_value="new"))
        self.labels: dict[str, str] = {}
        self.current = {
            "Id": "old",
            "Image": "old-image",
            "Config": {"Labels": self.labels},
            "State": {"Running": True},
        }
        self.enterContext(patch.object(deploy, "inspect_service", return_value=self.current))
        self.enterContext(patch.object(deploy, "docker", side_effect=self.docker))

    def docker(self, *args):
        self.events.append(args)
        if args[0] == "inspect":
            return "true" if "Running" in args[2] else "/sno-test-previous"
        return ""

    def test_repeat_delivery_checks_poll_without_restart(self):
        self.labels["org.opencontainers.image.revision"] = "revision"
        deploy.deploy("revision")
        self.ready.assert_called_once()
        self.assertEqual(self.events, [])

    def test_outdated_revision_never_stops_bot(self):
        self.head.side_effect = RuntimeError("newer push")
        with self.assertRaises(RuntimeError):
            deploy.deploy("outdated")
        self.assertEqual(self.events, [])

    def test_health_failure_restores_old_container(self):
        self.ready.side_effect = RuntimeError("no poll")
        with self.assertRaises(RuntimeError):
            deploy.deploy("revision")
        stopped = self.events.index(("stop", "old"))
        self.assertIn("backup", self.events[stopped + 1])
        self.assertLess(self.events.index(("stop", "new")), self.events.index(("start", "old")))
        self.assertIn(("rename", "old", "sno-test"), self.events)
        self.assertEqual(self.events[-1], ("rm", "new"))

    def test_success_keeps_previous_container_stopped(self):
        deploy.deploy("revision")
        self.assertIn(("rename", "old", "sno-test-previous"), self.events)
        self.assertIn(("start", "new"), self.events)
        self.ready.assert_called_once()
        self.assertNotIn(("start", "old"), self.events)
        self.assertEqual(self.events[-1], ("update", "--restart", "unless-stopped", "new"))

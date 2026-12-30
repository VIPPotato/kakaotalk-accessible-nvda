"""Regression for element reference cycles, without importing or invoking COM.

Finalizers record their actual thread. Deliberate main-thread collection must
not be required to release elements returned by the production tree reader.
"""

import gc
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest.mock import patch
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addon"))
from appModules._kakao.monitor import Monitor


class ApartmentLifetimeTests(unittest.TestCase):
	def check_lifetime(self, fail):
		finalizers = []
		refs = []
		creator = []
		errors = []

		class Element:
			CurrentControlType = 50000
			CurrentProcessId = 42
			CurrentIsEnabled = True
			CurrentIsOffscreen = False
			CurrentName = "Receive Call"
			CurrentHelpText = ""

			def GetRuntimeId(self):
				return (42, 10, 4, 100)

			def GetCurrentPattern(self, pid):
				return object()

			def __del__(self):
				finalizers.append(threading.get_ident())

		def child(element):
			if fail:
				raise RuntimeError("Controlled provider failure")
			return None

		def worker():
			creator.append(threading.get_ident())
			monitor = Monitor.__new__(Monitor)
			monitor.pid = 42
			monitor._labels = frozenset({("receive call", "reject call")})
			monitor._stop = threading.Event()
			monitor._walker = types.SimpleNamespace(
				GetFirstChildElement=child, GetNextSiblingElement=lambda el: None
			)
			element = Element()
			refs.append(weakref.ref(element))
			try:
				target, buttons = monitor._call_buttons(element, 10)
				del target, buttons
			except RuntimeError:
				if not fail:
					errors.append("unexpected provider failure")
			del element, monitor

		wasEnabled = gc.isenabled()
		gc.collect()
		gc.disable()
		try:
			thread = threading.Thread(target=worker)
			thread.start()
			thread.join(3)
			self.assertFalse(thread.is_alive())
			self.assertEqual(errors, [])
			self.assertEqual(len(refs), 1)
			self.assertIsNone(refs[0](), "UIA element retained after its creating worker exited")
			gc.collect()
			self.assertEqual(finalizers, creator)
		finally:
			gc.collect()
			if wasEnabled:
				gc.enable()

	def test_controls_release_in_creating_thread(self):
		self.check_lifetime(fail=False)

	def test_controls_release_after_provider_error(self):
		self.check_lifetime(fail=True)

	def test_worker_stops_when_its_app_module_is_gone(self):
		class Owner:
			def handle(self, snapshot):
				raise AssertionError("dead owner received callback")

		owner = Owner()
		with patch.object(threading.Thread, "start"):
			monitor = Monitor(42, owner.handle, None)
		del owner
		monitor._publish(None)
		self.assertTrue(monitor._stop.is_set())
		self.assertTrue(monitor._wake.is_set())


if __name__ == "__main__":
	unittest.main()

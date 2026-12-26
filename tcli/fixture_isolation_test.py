# Copyright 2026 Google Inc. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied. See the License for the specific language governing
# permissions and limitations under the License.
"""Check that fixtures restore shared state after unittest runs their cleanup."""

import contextlib
import threading
import unittest
from unittest import mock

from absl import flags
from absl.testing import flagsaver
from tcli import accessor_base
from tcli import command_response
from tcli import command_response_test
from tcli import end_to_end_test
from tcli import inventory_base
from tcli import inventory_base_test
from tcli import tcli_lib
from tcli import tcli_test


class FixtureIsolationTest(unittest.TestCase):

  def assertFixtureIsolated(self, case, attributes, flag_names=()):
    with contextlib.ExitStack() as stack:
      stack.enter_context(flagsaver.flagsaver())
      originals = []
      for module, name in attributes:
        original = getattr(module, name)
        originals.append((module, name, original))
        # Keep one failing fixture from contaminating later tests.
        stack.enter_context(mock.patch.object(module, name, original))
      flag_values = {name: flags.FLAGS[name].value for name in flag_names}

      result = unittest.TestSuite([case]).run(unittest.TestResult())
      self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
      for module, name, original in originals:
        self.assertIs(getattr(module, name), original, name)
      for name, value in flag_values.items():
        self.assertEqual(flags.FLAGS[name].value, value, name)

  def testCommandResponseFixture(self):
    self.assertFixtureIsolated(
        command_response_test.UnitTestCmdResponse('testSetCommandRow'),
        [(threading, 'Lock'), (threading, 'Event'), (command_response, 'tqdm')],
    )

  def testInventoryFixture(self):
    self.assertFixtureIsolated(
        inventory_base_test.InventoryBaseTest('testGetDevices'),
        [(inventory_base.Inventory, '_FetchDevices')],
    )

  def testTcliFixture(self):
    self.assertFixtureIsolated(
        tcli_test.UnitTestTCLI('testInlineOnly'),
        [(tcli_lib, 'accessor'), (tcli_lib, 'inventory'), (tcli_lib, 'FLAGS')],
        ('color', 'config_file', 'display', 'filter'),
    )

  def testEndToEndFixture(self):
    self.assertFixtureIsolated(
        end_to_end_test.UnitTestTCLIEndToEnd('testSendReceiveCommandNonInteractive'),
        [(accessor_base, 'SendRequests')],
        ('template_dir',),
    )


if __name__ == '__main__':
  unittest.main()

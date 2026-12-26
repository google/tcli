# Copyright 2019 Google Inc. All Rights Reserved.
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

"""Loads device inventory for use by TCLI.

Device inventory is potentially sourced from repositories such as:
  Flat files, databases or scraped from network configs.

This abstract data type defines the generic API for loading and querying devices
regardless of origin.

All calls to this library use the public methods here. Individual
implememtations override the corresponding private methods to provide
source specific support.
"""

import collections
import re
import threading
import typing

from absl import flags
from absl import logging
import tcli.command_parser as cp

# Global vars so flags.FLAGS has inventroy intelligence in the main program.

# Maximum number of devices that can be the recipient of a command.
# Can (and should) be overridden in the child module or the command line.
DEFAULT_MAXTARGETS = 50
# System default for what device targets to exclude from matching.
# Set this to avoid overly matching on devices that may rarely be an
# intentional target of commands (but you still want to be able to send
# commands to them as the exception rather than the rule).
DEFAULT_XTARGETS = ''
# System wide set of device attributes that a device may have.
# Populated by the child module that actually populates the inventory.
DEVICE_ATTRIBUTES = {}
# The single device entry in the inventory. Set in child module.
DEVICE = None

# Data format of response.
Response = collections.namedtuple(
    'CmdResponse', ['uid', 'device_name', 'command', 'data', 'error']
)

FLAGS = flags.FLAGS

flags.DEFINE_integer(
    'maxtargets',
    DEFAULT_MAXTARGETS,
    """
    High water mark to prevent accidentally making changes to large numbers of
    targets. A value of 0, removes the restriction.""",
)

flags.DEFINE_string(
    'targets',
    '',
    f"""
    Set target devices to receive commands (hostnames or IP addresses,
    comma separated, no spaces). If a target is prefixed with a '^' then it is
    treated as a regexp and implicitly ends with '.*$'. Regexp target list is
    expanded against devices. If command is appended with {cp.APPEND} then adds to
    current targets value."
    A target of '^' resets the list to 'none'.
    Shortname: 'T'.""",
    short_name='T',
)

flags.DEFINE_string(
    'xtargets',
    DEFAULT_XTARGETS,
    f"""
    Omit targets that match a string or regexp from this list.
    If command is appended with {cp.APPEND} then adds to current xtargets value.
    Shortname: 'X'.""",
    short_name='X',
)


class Error(Exception):
  """Base class for errors."""


class AuthError(Error):
  """Inventory Authentication error."""


class InventoryError(Error):
  """General Inventory error."""


class Attribute(object):
  """Object for device attributes to be used as cli commands for filtering."""

  def __init__(
      self,
      name: str,
      default_value: str = '',
      valid_values: list[str] | None = None,
      help_str: str = '',
      display_case='lower',
  ):
    self._default = default_value
    self.help_str = help_str
    self.name = name
    self.valid_values = valid_values if valid_values is not None else []
    self.display_case = display_case

  @property
  def default_value(self) -> str:
    return self._default


class CmdRequest(object):
  """Request object to be sent to the external device accessor service.

  The command request object created should satisfy the format required
  by the device manager that retrieves the command results.

  Each request object must be assigned a unique 'uid' attribute - unique
  within the context of all pending requests, and all requests that have not
  yet been rendered to the user. The device manager may generate this ID,
  otherwise we add it here. We have no way of determining if a result has
  been displayed (and the uid freed) so a monotomically increasing 32bit
  number would suffice.

  Some devices support multiple commandline modes or CLI interpretors
  e.g. router CLI and sub-system unix cli.

  Attributes:
    uid: Unique identifier for the request.
    target: Device to send command to.
    command: String single commandline to send to each device.
    mode: Commandline mode on device to submit the command to.
  """

  UID = 0  # Each request has an identifier.
  _uid_lock = threading.Lock()

  def __init__(self, target: str, command: str, mode: str = 'cli') -> None:
    with CmdRequest._uid_lock:
      CmdRequest.UID += 1
      self.uid = CmdRequest.UID
    self.target = target
    self.command = command
    self.mode = mode


class Inventory(object):
  """Base class for device inventory retrieval and command submission.

  To be subclassed and customised for the users environment.
  Source specific instantiations of the class should replace private methods.

  Attributes:
    batch: Bool indicating that the inventory is being used non-interactively.
    devices: A dict (keyed by string) of Device objects. Read-only.
    device_list: Array of device names satisfying the filters.
    source: String identifier of source of device inventory.
  """

  SOURCE = 'unknown'
  batch: bool = False

  def __init__(self, batch: bool = False) -> None:
    """Initialise thread safe access to data to support async calls."""

    self.batch: bool = batch
    self._getter_lock = threading.RLock()
    self._load_lock = threading.Lock()
    self._loaded = threading.Event()
    self._loaded.set()
    self._filters: dict[str, FilterMatch] = {}
    self._maxtargets: int = FLAGS.maxtargets

    # Filters and exclusions added by this library.
    # We always have "targets", which is matched against the device name.
    self._inclusions: dict[str, str] = {'targets': ''}
    self._exclusions: dict[str, str] = {'xtargets': ''}
    self._attributes: dict[str, Attribute] = {}
    # Filters and exclusions added by this library.
    logging.debug(
        'Device attributes globally defined: "%s".', DEVICE_ATTRIBUTES
    )

    # TODO(#35): Compare against reserved words and raise exception if a dup.
    for attr in DEVICE_ATTRIBUTES:
      # TODO(#36): Add support for filtering on flag values.
      if attr == 'flags':
        continue
      self._inclusions[attr] = ''
      self._exclusions['x' + attr] = ''
      self._attributes[attr] = DEVICE_ATTRIBUTES[attr]
      # Devices keyed on device name.
    # If we have already loaded devices e.g. copy, don't do it again.
    if not hasattr(self, '_devices'):
      self._devices = {}
      if not batch:
        # Load device inventory from external source.
        self.Load()
    # List of device names.
    self._device_list: list[str] | None = None

  def __copy__(self) -> 'Inventory':
    """Returns a shallow copy of the inventory with independent filters."""
    # The loader may replace _devices when it publishes the inventory. Wait
    # before copying so the copy retains the published mapping.
    self._loaded.wait()
    inv_copy = type(self).__new__(type(self))
    inv_copy.__dict__.update(self.__dict__)
    inv_copy._getter_lock = threading.RLock()
    inv_copy._inclusions = self._inclusions.copy()
    inv_copy._exclusions = self._exclusions.copy()
    inv_copy._filters = self._filters.copy()
    inv_copy._attributes = self._attributes.copy()
    inv_copy._device_list = (
        self._device_list[:] if self._device_list is not None else None
    )
    return inv_copy

  @property
  def attributes(self) -> dict[str, Attribute]:
    """Returns mapping of device attribute names to Attribute objects."""
    return self._attributes

  @property
  def devices(self) -> dict[str, typing.NamedTuple]:
    """Returns Devices from external store.

    Stores data in _devices in a dictionary of NamedTuples like:
    {'devicename1: Device(attribute1='value1',
                          attribute2='value2',
                          ... ),
     'devicename2: Device('attribute1='value3',
                          ... ),
     ...
    }

    Raises:
      InventoryError: If device inventory data failed to load or is empty.
    """
    with self._getter_lock:
      if self.batch and not self._devices:
        self.Load()
      # Wait for any pending device loading.
      self._loaded.wait()
      if not self._devices:
        raise InventoryError(
            'Device inventory data failed to load or no devices found.'
        )
      return self._devices

  @property
  def device_list(self) -> list[str]:
    """Returns a filtered list of Devices."""
    with self._getter_lock:
      self._loaded.wait()
      # Late binding, so if None then first build the list.
      if self._device_list is None:
        self._BuildDeviceList()
        if self._device_list is None:
          # If still None, then there was an error.
          raise InventoryError(
              'Device inventory data failed to load or no devices found.'
          )
      return self._device_list

  @property
  def inclusions(self) -> dict[str, str]:
    """Returns mapping of inclusion filter names to filter strings."""
    return self._inclusions

  @property
  def exclusions(self) -> dict[str, str]:
    """Returns mapping of exclusion filter names to filter strings."""
    return self._exclusions

  # pylint: disable=protected-access
  targets = property(lambda self: self._inclusions['targets'])

  def Load(self) -> None:
    """Loads Devices inventory from external store."""

    # Block additional requests until completed.
    self._load_lock.acquire()
    # Block reads of the devices until loaded.
    self._loaded.clear()
    # Collect result in a thread so it can complete in the background.
    # Threading here is helpful if device inventory is large.
    self._devices_thread = threading.Thread(
        name='Device loader', target=self._AsyncLoad, daemon=True
    )
    self._devices_thread.start()

  def RegisterCommands(self, cmd_register: cp.CommandParser) -> None:
    """Add module specific command support to TCLI."""

    # Register commands common to any inventory source.
    cmd_register.RegisterCommand(
        'targets',
        FLAGS['targets'].help,
        append=True,
        regexp=True,
        inline=True,
        short_name='T',
        default_value=FLAGS.targets,
        handler=self._CmdFilter,
    )
    cmd_register.RegisterCommand(
        'xtargets',
        FLAGS['xtargets'].help,
        append=True,
        regexp=True,
        inline=True,
        short_name='X',
        default_value=FLAGS.xtargets,
        handler=self._CmdFilter,
    )
    cmd_register.RegisterCommand(
        'maxtargets',
        FLAGS['maxtargets'].help,
        default_value=FLAGS.maxtargets,
        handler=self._CmdMaxTargets,
    )

    cmd_register.RegisterCommand(
        'attributes',
        f"""
    Filter targets based on an attribute of the device. First argument is
    attribute name, the second is the value. If a attribute value is prefixed
    with a '^' then it is treated as a regexp and implicitly ends with '.*$'.
    If command is appended with {cp.APPEND} then adds to current attribute value.
    A value of '^' resets the attribute filter to 'none'.
    Shortname: 'A'.""",
        short_name='A',
        max_args=2,
        append=True,
        regexp=True,
        inline=True,
        handler=self._AttributeFilter,
        completer=self._CmdFilterCompleter,
    )

    cmd_register.RegisterCommand(
        'xattributes',
        f"""
    Omit targets that have the attribute of the same name as the first
    argument that matches a string or regexp from second argument.
    If command is appended with {cp.APPEND} then adds to current xattributes value.
    Shortname: 'E'.""",
        short_name='E',
        max_args=2,
        append=True,
        regexp=True,
        inline=True,
        handler=self._AttributeFilter,
        completer=self._CmdFilterCompleter,
    )

    # Register commands specific to this inventory source.
    for attribute in self._attributes.values():
      if attribute.name in FLAGS:
        default_value = getattr(FLAGS, attribute.name)
      else:
        default_value = attribute.default_value
      cmd_register.RegisterCommand(
          attribute.name,
          attribute.help_str,
          default_value=default_value,
          append=True,
          inline=True,
          regexp=True,
          handler=self._CmdFilter,
      )
      cmd_register.RegisterCommand(
          'x' + attribute.name,
          attribute.help_str,
          default_value='',
          append=True,
          inline=True,
          regexp=True,
          handler=self._CmdFilter,
      )

  def SetFiltersFromDefaults(self, cmd_register: cp.CommandParser) -> None:
    """Set/Reset filters to default values."""

    for attr in self.inclusions:
      cmd_register.ExecWithDefault(attr)

    for attr in self.exclusions:
      cmd_register.ExecWithDefault(attr)

  def ShowEnv(self) -> str:
    """Show inventory attribute filter settings."""

    indent = ' ' * 2
    # Add headline to indicate this display section is from this module.
    display_string = ['Inventory:']
    display_string.append(f'{indent}Max Targets: {self._maxtargets}')
    # Sub section for Filters and Exclusions.
    display_string.append(f'{indent}Filters:')
    # Assumes that for every inclusion there is a corresponding exclusion.
    for incl, excl in zip(sorted(self._inclusions), sorted(self._exclusions)):
      # Create paired entries like 'Targets: ..., XTargets: ...'
      display_string.append(
          f'{indent*2}'
          + self._FormatLabelAndValue(incl, self._inclusions[incl])
          + ', '
          + self._FormatLabelAndValue(excl, self._exclusions[excl], caps=2)
      )

    return '\n'.join(display_string) + '\n'

  # Command handlers have identical arguments.
  def _CmdFilterCompleter(
      self, word_list: list[str], state: int
  ) -> list[str] | None:
    """Returns a command completion list for valid attribute completions."""

    # Only complete on a single word, the attribute name.
    if not word_list or len(word_list) > 1:
      return None

    # We are only interested in the first word.
    word = word_list[0]
    # Inter word gap, so show full list.
    if word == ' ':
      word = ''
    completer_list = []
    for attrib in self._attributes:
      if attrib.startswith(word):
        completer_list.append(attrib)
    completer_list.sort()

    if state < len(completer_list):
      return completer_list[state]
    else:
      return None

  def _AttributeFilter(
      self, command_name: str, args: list[str], append: bool = False
  ) -> str:
    """Updates or displays the inventory inclusions or exclusions (filters).

    Args:
      command_name: 'attributes' or 'xattributes'.
      args: list of positional args.
      append: bool indicating that filter args are to be appended.

    Returns:
      String to display.
    Raises:
      ValueError: If called on unknown attribute.
    """

    if command_name not in ('attributes', 'xattributes'):
      raise ValueError(f'Command "{command_name}" invalid.')

    # Display values of all device attribute filters.
    if not args:
      result = ''
      if command_name == 'attributes':
        attr_list = self._inclusions
      else:  # xattributes
        attr_list = self._exclusions
      for attr in attr_list:
        result += self._CmdFilter(attr, [], append)
      return result

    # Update attribute filter/s.
    if command_name == 'attributes':
      self._CmdFilter(args[0], args[1:], append)
    else:
      # 'xattributes' so add 'x' prefix to corresponding attribute.
      self._CmdFilter('x' + args[0], args[1:], append)
    return ''

  def _CmdFilter(
      self, command_name: str, args: list[str], append: bool = False
  ) -> str:
    """Updates or displays target device inventory filter.

    Args:
      command_name: Command entered by the user (minus slash prefix).
      args: list of positional args after the command.
      append: bool indicating that filters args are to be appended.

    Returns:
      String to display.
    Raises:
      ValueError: If called on unknown attribute.
    """

    if (
        command_name not in self._inclusions
        and command_name not in self._exclusions
    ):
      raise ValueError(f'Command "{command_name}" invalid.')

    # Filter may be inclusive, or exclusive.
    if command_name in self._inclusions:
      filters = self._inclusions
      caps = 1  # Capitalise the first character.
    else:
      filters = self._exclusions
      caps = 2  # Capitalise the two characters.

    # No args, so display current value/s.
    if not args:
      return self._FormatLabelAndValue(
          command_name, filters[command_name], caps=caps
      )

    filter_string = args[0]  # TODO: Raise exception is args >1 ?
    if filter_string in ('^', '^$'):
      filters[command_name] = ''
      self._filters.pop(command_name, None)
      if self.batch:
        self._devices = {}
        self._device_list = None
      else:
        # Clear device list to trigger re-application of filter.
        self._BuildDeviceList()
      return ''

    # Appending a new filter string to an existing filter.
    if append and filter_string and filters[command_name]:
      filter_string = ','.join([filters[command_name], filter_string])
    # TODO: Pass in ignorecase flag, add to class __ini__.
    _filter = FilterMatch(filter_string)
    if not self.ValidFilter(command_name, _filter.filters[0]):
      raise ValueError(
          f'Non-regexp filter entry "{_filter.filters[0]}" is not valid.'
      )

    self._filters[command_name] = _filter
    filters[command_name] = filter_string
    if self.batch:
      self._devices = {}
      self._device_list = None
    else:
      # Clear device list to trigger re-application of filter.
      self._BuildDeviceList()
    return ''

  def _CmdMaxTargets(
      self, command_name: str, args: list[str], append: bool = False
  ) -> str:
    """Updates or displays maxtargets filter.

    Args:
      command_name: str command name entered by user (minus slash prefix).
      args: list of positional args.
      append: bool indicating that command had a suffix to append data.

    Returns:
       String to display
    Raises:
      ValueError: If argument cannot be interpreted as a cardinal. Or is less
        than the current device list.
    """
    del append
    if not args:
      return self._FormatLabelAndValue(command_name, str(self._maxtargets))

    try:
      maxtargets = int(args[0])
      if maxtargets < 0:
        raise ValueError
    except ValueError as exc:
      raise ValueError(
          f"Max Targets is a non-cardinal value: '{args[0]}.'"
      ) from exc

    self._maxtargets = maxtargets
    return ''

  def _Flatten(
      self,
      container: list[typing.Any] | tuple[typing.Any, ...] | set[typing.Any],
  ) -> typing.Iterator[str]:
    """Flattens arbitrarily deeply nested lists."""

    for i in container:
      if isinstance(i, list) or isinstance(i, tuple):
        for j in self._Flatten(i):
          yield j
      else:
        yield i

  def ValidFilter(self, filter_name: str, literals: list[str]) -> bool:
    """Update inventory filter.

    Sets the new value for the filter string. Only called against valid
    filter/exclusion names.

    Args:
      filter_name: str filter or exclusion name.
      literals: list of literals in the filter.

    Raises:
      ValueError: If literal device name specified and device is unknown.
    Returns:
      Bool The filter string 'arg'.
    """

    # TODO(#37): Add support for regexp validation.
    if not literals:
      return True

    attribute = filter_name
    # Trim off the 'x' prefix for attribute name.
    if filter_name.startswith('x'):
      attribute = filter_name[1:]

    validate_list: list[typing.Any] | set[typing.Any] = []
    if attribute == 'targets':
      if self.batch:
        return True
      # Warn user if literal is unknown.
      validate_list = list(self.devices)
    elif attribute in self._attributes:
      if self._attributes[attribute].valid_values:
        validate_list = self._attributes[attribute].valid_values
      elif self.batch:
        return True
      else:
        # Without a specific list of valid values, check that at least one
        # device matches.
        # TODO: For filter responsiveness reasons we may drop this.
        validate_list = [
            getattr(dev, attribute, None) for dev in self.devices.values()
        ]
        validate_list = set(self._Flatten(validate_list))

    validate_list = [value.lower() for value in validate_list]

    # Confirm that static content matches a valid entry.
    unmatched_literals = set(literals).difference(set(validate_list))
    return False if unmatched_literals else True

  def _FormatLabelAndValue(self, label: str, value: str, caps: int = 1) -> str:
    """Returns string with titlecase label and corresponding value."""

    caps = min(caps, len(label))
    # Capitalise the prefix.
    label = label[:caps].upper() + label[caps:]
    return f'{label}: {value}'

  # TODO: If we flip the exclude/include logic, is this cleaner?
  def _FilterMatch(
      self,
      devicename: str,
      device_attrs: typing.NamedTuple,
      exclude: bool = False,
  ) -> bool:
    """Returns true if device matches the inclusion/exclusion filter."""

    active_filter = self._exclusions if exclude else self._inclusions
    prefix = 'x' if exclude else ''
    for attr in active_filter:
      # Blank filters are ignored.
      if not active_filter[attr]:
        continue

      # For xtargets we match on device name as the attributes value.
      if attr == prefix + 'targets':
        attr_value = devicename
      else:
        # Strip 'x' attribute prefix if an exclusion.
        stripped_attr = attr[1:] if exclude else attr
        attr_value = getattr(device_attrs, stripped_attr, None)
        # Devices without this attribute are ignored.
        if not attr_value:
          continue

      if attr not in self._filters:
        matched = False
      else:
        matched = self._filters[attr].Match(attr_value)
      # For exclusion, exclude as soon as one matches.
      if exclude:
        if matched:
          return True
      # For inclusion, don't include as soon as one doesn't match.
      else:
        if not matched:
          return False

    # If we get to here then match if an inclusion, or not if an exclusion.
    return not exclude

  def _BuildDeviceList(self) -> list[str]:
    """Parses device inventory against filters and builds a device list.

    Builds the device_list by matching each device against the filters and
    exclusions.

    Returns:
      Array of device names that passed the filters.
    Raises:
      ValueError: if size of device list exceeds max targets limit.
    """

    # Special case, treatment of the null case for 'targets' is the inverse.
    # In other words, a null 'targets' expression doesn't match any devices.
    if not self._inclusions['targets']:
      self._device_list = []
      return self._device_list

    d_list = []
    for devicename, d in self.devices.items():
      # Skip devices that match any non-blank exclusions.
      if self._FilterMatch(devicename, d, exclude=True):
        continue

      # Include devices that match all filters (blank is a match).
      if self._FilterMatch(devicename, d):
        d_list.append(devicename)

    # Raise error if number of matches exceeds the maximum set by user.
    if self._maxtargets and len(d_list) > self._maxtargets:
      raise ValueError(
          f'Target list exceeded Maximum targets limit of: {self._maxtargets}.'
      )

    # Cache the result.
    self._device_list = d_list
    logging.debug('Device List length: %s', len(self._device_list))
    return self._device_list

  def _AsyncLoad(self) -> None:
    """Wrapper for calling FetchDevices from within a thread."""

    try:
      self._FetchDevices()
      logging.debug('Fetching of devices completed.')
    finally:
      self._load_lock.release()
      # Let pending getters know the data is ready.
      self._loaded.set()

  def _FetchDevices(self) -> None | NotImplementedError:
    """Fetches Devices from external store."""
    raise NotImplementedError


class FilterMatch(object):
  """Object for filter string decomposition and matching against values."""

  def __init__(self, filter_string: str, ignorecase: bool = True) -> None:
    # Literal strings and compiled regexps keyed on attribute name.
    self._Set(filter_string, ignorecase)

  @property
  def filters(self) -> tuple[list[str], list[re.Pattern[str]]]:
    return (self._literals, self._compiled)

  def _Set(self, filter_string: str, ignore_case: bool) -> None:
    """Assigns values to filters.

    Store the literal values and compiled regular expressions in their
    respective dictionaries.

    Args:
      filter_string: str to use as the basis of the filters.
      ignore_case: bool to canonicalize to lowercase or ignore case in regexps.
    """

    # Split the string into literal and regexp elements.
    self._literals, self._compiled = self._DecomposeString(
        filter_string, ignore_case
    )

  def _DecomposeString(
      self, filter_string: str, ignore_case: bool
  ) -> tuple[list[str], list[re.Pattern[str]]]:
    """Returns a tuple of lists of compiled and literal strings for matching.

    Args:
      filter_string: str comma separated substrings to use for filtering.
      ignore_case: bool to cononalise to lowercase or regexp ignores case.

    Raises:
      ValueError if a substring is indicated as a regexp but is not valid.
    Returns:
      Tuple of lists to use in filtering operations.
    """

    literal_substrs, re_substrs = [], []
    # Note we accept only a subset of RFC 4180 and do not support enclosing
    # in double double quotes
    # https://www.ietf.org/rfc/rfc4180.txt
    for substring in filter_string.split(','):
      # Trim excess space from around a substring..
      substring = substring.strip()
      if substring:
        # regexp style matches always start with '^'.
        if substring.startswith('^'):
          # Add implicit '$' to regexp.
          if not substring.endswith('$'):
            substring += '$'
          try:
            if ignore_case:
              re_substrs.append(re.compile(substring, re.IGNORECASE))
            else:
              re_substrs.append(re.compile(substring))
          except re.error as exc:
            raise ValueError(
                f'The filter regexp "{substring}" is invalid.'
            ) from exc
        else:
          if ignore_case:
            # Canonalise to all lowercase.
            literal_substrs.append(substring.lower())
          else:
            literal_substrs.append(substring)

    return (literal_substrs, re_substrs)

  def Match(self, value: str | list[str] | list[list[str]]) -> bool:
    """Returns if a value matches the filter."""

    # If we have a list of attributes, recurse down to find match.
    # This might be the case if matching the presence of a Flag.
    if isinstance(value, list):
      for list_elem in value:
        if self.Match(list_elem):
          return True
      return False

    # Is there a literal for this value?
    if self._literals and value in self._literals:
      return True

    # Regular expressions are held separately as compiled expressions.
    if self._compiled:
      for regexp in self._compiled:
        if regexp.match(value):
          return True

    return False


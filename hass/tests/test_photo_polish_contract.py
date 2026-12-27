"""Run the photo fidelity contracts as their own Hass CI work unit."""
import unittest
from unittest import mock

from hass import photo_polish
from hass.tests.test_photo_polish import HAVE_PIL, NO_LABEL, _PhotoPolishContracts


@unittest.skipUnless(HAVE_PIL, "Pillow is not installed")
@mock.patch.object(photo_polish, "words", NO_LABEL)
class ContractTests(_PhotoPolishContracts, unittest.TestCase):
    """Collect the shared contract methods here, not in the fixture module."""

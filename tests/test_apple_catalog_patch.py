"""Patch on every NetBSD 4 model, against Apple's real firmware catalog.

Patch writes the catalog's newest build for the model with the boot hook.
Apple's catalog no longer changes, so this checks once, for each model, what
every patch will write: the newest build decrypts with a known key, runs the
NetBSD 4 kernel, has Apple's boot script, takes the boot hook within its gzip
member, and is recognized afterwards as that build with the boot hook.

It downloads each build (about 7 MB) into the firmware cache `tcapsule flash`
uses and recompresses each (about 15 s), so it runs only with
TCAPSULE_APPLE_CATALOG_TESTS=1.
"""
from __future__ import annotations

import os
import unittest

import pytest

from timecapsulesmb.core.config import AIRPORT_DEVICE_IDENTITIES
from timecapsulesmb.flash import analyze_bank, bank_image, bank_is_build_with_boot_hook
from timecapsulesmb.flash_payloads import choose_patch_build, hooked_payload

NETBSD4_SYAPS = [identity.syap for identity in AIRPORT_DEVICE_IDENTITIES if identity.compatibility_group.startswith("netbsd4")]
# What uname -r prints on every NetBSD 4 model.
NETBSD4_RELEASE = "4.0_STABLE"


@pytest.mark.real_network
@unittest.skipUnless(os.environ.get("TCAPSULE_APPLE_CATALOG_TESTS") == "1",
                     "set TCAPSULE_APPLE_CATALOG_TESTS=1 to download Apple's firmware for every NetBSD 4 model")
class AppleCatalogPatchTests(unittest.TestCase):
    def test_every_netbsd4_models_newest_build_takes_the_boot_hook(self) -> None:
        self.assertEqual(len(NETBSD4_SYAPS), 9)
        for syap in NETBSD4_SYAPS:
            with self.subTest(syap=syap):
                build = choose_patch_build(syap=syap, os_release=NETBSD4_RELEASE, firmware_template=None)
                payload = hooked_payload(build)
                bank, checksum = bank_image(payload.expected_prefix)
                analysis = analyze_bank(name="primary", device="/dev/rflash0.raw", data=bank, acp_checksum=checksum,
                                        os_release=NETBSD4_RELEASE)

                self.assertEqual(len(payload.expected_prefix), len(build.image))
                self.assertEqual(analysis.login.classification, "already_patched")
                self.assertTrue(analysis.kernel_identity_match, analysis.kernel_identity_detail)
                # A later patch finds nothing to write, and restore finds the build to put back.
                self.assertTrue(bank_is_build_with_boot_hook(analysis, build.image))
                print(f"syAP {syap}: {build.name}, {len(build.image)} bytes, key {payload.key_id}")

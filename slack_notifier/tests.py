import json
from unittest import mock

from astropy.time import Time, TimezoneInfo
from django.test import TestCase
from tom_dataproducts.models import PhotometryReducedDatum
from tom_targets.models import Target, TargetExtra

from slack_notifier.slack_filters import NearbyNuclearSlackFilter


def host(name, dist, offset):
    return {"ID": name, "Dist": dist, "Offset": offset, "Source": "GLADE+", "PCC": 0.01}


class NearbyNuclearSlackFilterTest(TestCase):
    def setUp(self):
        self.target = Target(name="AT2026ajoi", type="SIDEREAL", ra=151.5165875, dec=2.4358458)
        self.target._defer_vetting = True  # skip the real post-save vetting hook
        self.target.save()
        self.set_extras(hosts=[host("NGC 1", 342.4, 0.3)])
        self.now = Time.now().mjd
        self.add_photometry(self.now - 1, mag=20.0)  # a recent detection, so the target passes by default
        self.filter = NearbyNuclearSlackFilter(token="test-token")

    def set_extras(self, hosts=None, agn=None, gaia="None", ps1="None", asassn="None", classification=None):
        extras = {"Gaia Match": gaia, "PS1 Match": ps1, "ASASSN Match": asassn}
        if classification is not None:
            extras["Classification"] = classification
        if hosts is not None:
            extras["Host Galaxies"] = json.dumps(hosts)
        if agn is not None:
            extras["Associated AGN"] = json.dumps(agn)
        for key, value in extras.items():
            TargetExtra.objects.update_or_create(target=self.target, key=key, defaults={"value": value})

    def add_photometry(self, mjd, mag=None, limit=None, bandpass="lssty", source_name="OrcusGate"):
        PhotometryReducedDatum.objects.create(
            target=self.target,
            timestamp=Time(mjd, format="mjd").to_datetime(TimezoneInfo()),
            bandpass=bandpass,
            brightness=mag,
            limit=limit,
            source_name=source_name,
        )

    def test_message(self):
        self.add_photometry(self.now - 5, mag=19.5, bandpass="lssti")
        self.add_photometry(self.now - 0.5, mag=19.15)
        self.add_photometry(self.now - 0.1, limit=21.0)  # a later nondetection is not the latest detection

        msg = self.filter.filter_alert_stream(self.target)

        self.assertIn("AT2026ajoi", msg)
        self.assertIn("RA, Dec = 151.51659, +2.43585 (10:06:03.981 +02:26:09.04)", msg)
        self.assertIn('342 Mpc (NGC 1, 0.30" offset)', msg)
        self.assertIn(f"Latest detection: 19.15 mag in lssty (MJD {self.now - 0.5:.2f}, from OrcusGate)", msg)

    def test_no_detections(self):
        self.target.photometryreduceddatum_set.all().delete()
        self.assertIsNone(self.filter.filter_alert_stream(self.target))

    def test_old_detection(self):
        self.target.photometryreduceddatum_set.all().delete()
        self.add_photometry(self.now - 30, mag=19.5)
        self.assertIsNone(self.filter.filter_alert_stream(self.target))

    def test_recent_detection(self):
        self.target.photometryreduceddatum_set.all().delete()
        self.add_photometry(self.now - 30, mag=19.5)
        self.add_photometry(self.now - 2, mag=19.5)
        self.assertIsNotNone(self.filter.filter_alert_stream(self.target))

    def test_recent_limit_does_not_count(self):
        self.target.photometryreduceddatum_set.all().delete()
        self.add_photometry(self.now - 30, mag=19.5)
        self.add_photometry(self.now - 1, limit=21.0)
        self.assertIsNone(self.filter.filter_alert_stream(self.target))

    def test_lists_up_to_three_qualifying_hosts(self):
        self.set_extras(hosts=[
            host("far", 1500, 0.1),  # beyond 1 Gpc
            host("off-center", 100, 1.5),  # not nuclear
            host("unknown distance", None, 0.1),
            host("A", 10, 0.1), host("B", 20, 0.2), host("C", 1000, 1.0), host("D", 40, 0.4),
        ])
        msg = self.filter.filter_alert_stream(self.target)
        for name in ["(A,", "(B,", "(C,"]:
            self.assertIn(name, msg)
        for name in ["(D,", "far", "off-center", "unknown distance"]:
            self.assertNotIn(name, msg)

    def test_rejections(self):
        cases = {
            "no hosts": dict(hosts=[]),
            "no host extra": dict(hosts=None),
            "host too far": dict(hosts=[host("far", 1001, 0.1)]),
            "host not nuclear": dict(hosts=[host("offset", 100, 1.01)]),
            "AGN": dict(hosts=[host("NGC 1", 342.4, 0.3)], agn=[{"ID": "QSO 1"}]),
            "Gaia variable": dict(hosts=[host("NGC 1", 342.4, 0.3)], gaia="Gaia DR3 1"),
            "PS1 point source": dict(hosts=[host("NGC 1", 342.4, 0.3)], ps1="PS1 1"),
            "ASAS-SN variable": dict(hosts=[host("NGC 1", 342.4, 0.3)], asassn="ASASSN-V 1"),
            "classified SN Ia": dict(hosts=[host("NGC 1", 342.4, 0.3)], classification="SN Ia"),
            "classified SN IIn": dict(hosts=[host("NGC 1", 342.4, 0.3)], classification="SN IIn"),
            "classified SLSN-I": dict(hosts=[host("NGC 1", 342.4, 0.3)], classification="SLSN-I"),
        }
        for case, extras in cases.items():
            with self.subTest(case):
                TargetExtra.objects.filter(target=self.target).delete()
                self.set_extras(**extras)
                self.assertIsNone(self.filter.filter_alert_stream(self.target))

    def test_sn_name_is_rejected(self):
        for name in ["SN2026ajoi", "SN 2026ajoi"]:
            with self.subTest(name):
                self.target.name = name
                self.assertIsNone(self.filter.filter_alert_stream(self.target))

    def test_non_sn_classifications_pass(self):
        for classification in ["TDE", "Other", "Nova", "LRN", ""]:
            with self.subTest(classification):
                self.set_extras(hosts=[host("NGC 1", 342.4, 0.3)], classification=classification)
                self.assertIsNotNone(self.filter.filter_alert_stream(self.target))

    def test_empty_agn_list_is_not_an_agn(self):
        self.set_extras(hosts=[host("NGC 1", 342.4, 0.3)], agn=[])
        self.assertIsNotNone(self.filter.filter_alert_stream(self.target))

    @mock.patch.object(NearbyNuclearSlackFilter, "chat_postMessage")
    def test_sends_to_channel(self, mock_post):
        self.filter.send_slack_message(target=self.target)
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.kwargs["channel"], "nearby-nuclear-transient-alerts")

    @mock.patch.object(NearbyNuclearSlackFilter, "chat_postMessage")
    def test_does_not_send_when_rejected(self, mock_post):
        self.set_extras(hosts=[host("NGC 1", 342.4, 0.3)], ps1="PS1 1")
        self.filter.send_slack_message(target=self.target)
        mock_post.assert_not_called()

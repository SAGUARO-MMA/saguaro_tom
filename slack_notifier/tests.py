import json
from unittest import mock

from astropy.time import Time, TimezoneInfo
from django.test import TestCase
from tom_dataproducts.models import PhotometryReducedDatum
from tom_targets.models import Target, TargetExtra

from slack_notifier.slack_filters import NearbyNuclearSlackFilter


def host(name, dist, offset, source="GLADE+", z_type="spec-z", pcc=0.01):
    return {"ID": name, "Dist": dist, "Offset": offset, "Source": source, "z_type": z_type, "PCC": pcc}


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
        self.assertIn("Matched with NGC 1 (GLADE+) at 342 Mpc. The most probable host galaxies are (up to 3):\n", msg)
        self.assertIn('NGC 1 (GLADE+): 342 Mpc (spec-z), 0.30" offset, Pcc 0.010', msg)
        latest = Time(self.now - 0.5, format="mjd")
        self.assertIn(
            f"Latest detection: 19.15 mag in lssty on {latest.strftime('%Y-%m-%d %H:%M')} UTC "
            f"(MJD {latest.mjd:.2f}), 0.5 days ago, from OrcusGate",
            msg,
        )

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

    def test_lists_three_most_probable_hosts(self):
        # sorted by Pcc; the qualifying host (D) triggers the alert, but the top 3 are listed whatever they are
        self.set_extras(hosts=[
            host("far", 1500, 0.1, source="LS DR10 South", z_type="photo-z", pcc=0.001),
            host("off-center", 100, 1.5, pcc=0.002),
            host("unknown", None, 0.1, z_type="no dist.", pcc=0.003),
            host("D", 40, 0.4, pcc=0.004),
        ])
        msg = self.filter.filter_alert_stream(self.target)
        self.assertIn("Matched with D (GLADE+) at 40 Mpc.", msg)
        self.assertIn('far (LS DR10 South): 1500 Mpc (photo-z), 0.10" offset, Pcc 0.001', msg)
        self.assertIn('off-center (GLADE+): 100 Mpc (spec-z), 1.50" offset', msg)
        self.assertIn('unknown (GLADE+): unknown distance (no dist.), 0.10" offset', msg)
        self.assertNotIn("D (GLADE+):", msg)  # not in the list of the 3 most probable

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

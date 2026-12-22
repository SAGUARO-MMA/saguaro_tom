import json
import os
from unittest import mock

from astropy import units as u
from astropy.time import Time, TimezoneInfo
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from tom_dataproducts.models import PhotometryReducedDatum
from tom_dataservices.dataservices import QueryServiceError
from tom_dataservices.models import DataServiceQuery
from tom_targets.models import Target, TargetName

from django.template.loader import render_to_string

from custom_code.dataservices.orcus import OrcusDataService, OrcusForm
from custom_code.templatetags.target_extras import lsst_object_id

TEST_DATA = os.path.join(os.path.dirname(__file__), "test_data")

with open(os.path.join(TEST_DATA, "orcus_candidates.json")) as _f:
    ORCUS_RESPONSE = json.load(_f)
CANDIDATES = ORCUS_RESPONSE["data"]["candidates"]
SN2026AJOI = CANDIDATES[0]  # Orcus ID 171194030183415819, associated with ZTF26acisktj

TEST_DATA_SERVICES = {"OrcusGate": {"api_key": "test-token"}}

ORCUS_FILTERS = [
    {"id": 38, "name": "nearby_nuclear_transients"},
    {"id": 40, "name": "duplicated_name"},
    {"id": 41, "name": "duplicated_name"},
]

ORCUS_PHOTOMETRY = [
    {"mjd": 61355.329, "filter": "lsstu", "mag": 19.73, "magerr": 0.05, "limiting_mag": 22.1, "snr": 21.7,
     "instrument_name": "LSSTCam", "origin": "fp"},
    {"mjd": 61356.300, "filter": "lsstg", "mag": None, "magerr": None, "limiting_mag": 21.5, "snr": -0.8,
     "instrument_name": "LSSTCam", "origin": "fp"},
    {"mjd": 61357.334, "filter": "lssti", "mag": 19.09, "magerr": 0.01, "limiting_mag": 22.4, "snr": 108.6,
     "instrument_name": "LSSTCam", "origin": "fp"},
    # low-S/N forced photometry: Orcus Gate still returns a mag, but this is a non-detection
    {"mjd": 61358.310, "filter": "lsstr", "mag": 25.9, "magerr": 2.2, "limiting_mag": 24.1, "snr": 0.5,
     "instrument_name": "LSSTCam", "origin": "fp"},
    # alert photometry, which SAGUARO gets from ANTARES instead
    {"mjd": 61357.335, "filter": "lssti", "mag": 19.10, "magerr": 0.01, "limiting_mag": 22.4, "snr": 105.2,
     "instrument_name": "LSSTCam", "origin": None},
]


def mock_response(data, status="success"):
    resp = mock.Mock()
    resp.json.return_value = {"status": status, "data": data, "message": "something went wrong"}
    return resp


def fake_orcus_api(url, params=None, **kwargs):
    """Stand-in for requests.get against the Orcus Gate API"""
    if url.endswith("/api/filters"):
        return mock_response(ORCUS_FILTERS)
    if url.endswith("/api/candidates"):
        return mock_response(ORCUS_RESPONSE["data"])
    if url.endswith("/api/sources/171194030183415819/photometry"):
        return mock_response(ORCUS_PHOTOMETRY)
    if "/photometry" in url:
        return mock_response([])
    raise ValueError(f"unexpected URL {url}")


class LsstBrokerLinksTest(TestCase):
    def test_lsst_object_id(self):
        for name, expected in [
            ("171194030183415819", "171194030183415819"),
            ("LSST-P-DO-171194030183415819", "171194030183415819"),
            ("LSST-AP-DO-171194030183415819", "171194030183415819"),
            ("SN2026ajoi", None), ("ZTF26acisktj", None), ("2026aniz", None), ("ANT2026wld1yc1shnpj", None),
        ]:
            self.assertEqual(lsst_object_id(name), expected, name)

    def test_target_page_links(self):
        target = Target(name="170595944388100115", type="SIDEREAL", ra=1.0, dec=1.0)
        target._defer_vetting = True  # skip the real post-save vetting hook
        target.save()
        TargetName.objects.create(target=target, name="LSST-P-DO-170595944388100115")
        TargetName.objects.create(target=target, name="ZTF26acisktj")
        html = render_to_string("tom_targets/partials/target_data.html", {"target": target})
        # both LSST names link to the LSST brokers, and the ZTF name still links to the ZTF brokers
        self.assertEqual(html.count('href="https://orcusgate.org/source/170595944388100115"'), 2)
        self.assertEqual(html.count('href="https://lasair.lsst.ac.uk/objects/170595944388100115/"'), 2)
        self.assertEqual(html.count('href="https://lsst.fink-portal.org/170595944388100115"'), 2)
        self.assertIn('href="https://lasair-ztf.lsst.ac.uk/objects/ZTF26acisktj/"', html)


class OrcusFormTest(SimpleTestCase):
    def test_requires_a_start(self):
        form = OrcusForm({"data_service": "OrcusGate", "filter": "38"})
        self.assertFalse(form.is_valid())
        self.assertIn("Days Ago or a Start Date", str(form.errors))

    def test_bad_start_date(self):
        form = OrcusForm({"data_service": "OrcusGate", "filter": "38", "start_date": "yesterday-ish"})
        self.assertFalse(form.is_valid())
        self.assertIn("start_date", form.errors)

    def test_valid(self):
        for start in [{"days_ago": "1"}, {"start_date": "2026-12-20T06:00:00"}]:
            form = OrcusForm({"data_service": "OrcusGate", "filter": "nearby_nuclear_transients", **start})
            self.assertTrue(form.is_valid(), form.errors)


@override_settings(DATA_SERVICES=TEST_DATA_SERVICES)
@mock.patch("custom_code.dataservices.orcus.requests.get", side_effect=fake_orcus_api)
class OrcusQueryTest(SimpleTestCase):
    def test_filter_by_id_does_not_look_up_filters(self, mock_get):
        params = OrcusDataService().build_query_parameters({"filter": "38", "start_date": "2026-12-20"})
        self.assertEqual(params, {"filterIDs": "38", "startDate": "2026-12-20T00:00:00.000"})
        mock_get.assert_not_called()

    def test_filter_by_name_and_days_ago(self, mock_get):
        params = OrcusDataService().build_query_parameters(
            {"filter": "nearby_nuclear_transients, 39", "days_ago": 0.5}
        )
        self.assertEqual(params["filterIDs"], "38,39")
        start = Time(params["startDate"])
        self.assertAlmostEqual((Time.now() - start).to_value(u.day), 0.5, places=3)
        self.assertEqual(mock_get.call_args.kwargs["headers"], {"Authorization": "token test-token"})

    def test_unknown_or_ambiguous_filter_name(self, mock_get):
        for name, message in [("nope", "No Orcus Gate filter"), ("duplicated_name", "More than one")]:
            with self.assertRaisesRegex(QueryServiceError, message):
                OrcusDataService().build_query_parameters({"filter": name, "days_ago": 1})

    def test_query_pages_through_results(self, mock_get):
        page1 = dict(ORCUS_RESPONSE["data"], candidates=CANDIDATES[:5])
        page2 = dict(ORCUS_RESPONSE["data"], pageNumber=2, candidates=CANDIDATES[5:])
        mock_get.side_effect = [mock_response(page1), mock_response(page2)]

        candidates = OrcusDataService().query_service({"filterIDs": "38", "startDate": "2026-12-20"})

        self.assertEqual([c["id"] for c in candidates], [c["id"] for c in CANDIDATES])
        second = mock_get.call_args_list[1].kwargs["params"]
        self.assertEqual((second["pageNumber"], second["queryID"]), (2, ORCUS_RESPONSE["data"]["queryID"]))

    def test_error_status(self, mock_get):
        mock_get.side_effect = None
        mock_get.return_value = mock_response(None, status="error")
        with self.assertRaisesRegex(QueryServiceError, "something went wrong"):
            OrcusDataService().query_service({"filterIDs": "38", "startDate": "2026-12-20"})

    def test_query_targets(self, mock_get):
        results = OrcusDataService().query_targets({"filterIDs": "38", "startDate": "2026-12-20"})
        self.assertEqual(len(results), len(CANDIDATES))
        self.assertEqual(results[0], {
            "name": "SN2026ajoi",
            "ra": SN2026AJOI["ra"],
            "dec": SN2026AJOI["dec"],
            "orcus_id": "171194030183415819",
            "filters": ["nearby_nuclear_transients"],
            "aliases": ["171194030183415819", "ZTF26acisktj"],
        })
        no_tns = results[3]
        self.assertEqual(no_tns["name"], CANDIDATES[3]["id"])
        self.assertNotIn(no_tns["name"], no_tns["aliases"])


class OrcusPhotometryIngestTest(TestCase):
    def setUp(self):
        self.target = Target(name="AT2026abc", type="SIDEREAL", ra=1.0, dec=1.0)
        self.target._defer_vetting = True  # skip the real post-save vetting hook
        self.target.save()
        self.photometry = [
            {"mjd": 61000 + i / 100, "filter": "lssti", "mag": 19 + i / 1000, "magerr": 0.01, "snr": 100.,
             "instrument_name": "LSSTCam", "origin": "fp"}
            for i in range(1500)
        ]

    def test_bulk_insert(self):
        # a constant number of queries, not several per point, which made saving from the UI time out
        with self.assertNumQueries(3):  # existing points, then one insert per batch of 1000
            OrcusDataService().create_reduced_datums_from_query(self.target, self.photometry)
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=self.target).count(), 1500)

        with self.assertNumQueries(1):  # re-running only checks for existing points
            OrcusDataService().create_reduced_datums_from_query(self.target, self.photometry)
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=self.target).count(), 1500)

    def test_skips_point_stored_by_another_source(self):
        point = self.photometry[0]
        PhotometryReducedDatum.objects.create(
            target=self.target,
            timestamp=Time(point["mjd"], format="mjd").to_datetime(TimezoneInfo()),
            bandpass=point["filter"], instrument=point["instrument_name"], brightness=point["mag"],
            source_name="ANTARES",
        )
        OrcusDataService().create_reduced_datums_from_query(self.target, self.photometry[:10])
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=self.target).count(), 10)


@override_settings(DATA_SERVICES=TEST_DATA_SERVICES)
@mock.patch("custom_code.hooks.vet_or_post_error")  # the target_post_save hook
@mock.patch("custom_code.dataservices.orcus.requests.get", side_effect=fake_orcus_api)
class RunOrcusQueryTest(TestCase):
    def setUp(self):
        self.query = DataServiceQuery.objects.create(
            name="Orcus nuclear transients",
            data_service="OrcusGate",
            parameters={"data_service": "OrcusGate", "filter": "nearby_nuclear_transients", "days_ago": 1},
        )

    def run_query(self):
        call_command("rundataquery", self.query.id, stdout=open(os.devnull, "w"))

    def test_rundataquery_creates_targets(self, mock_get, mock_vet):
        self.run_query()

        self.assertEqual(Target.objects.count(), len(CANDIDATES))
        target = Target.objects.get(name="SN2026ajoi")
        self.assertEqual(
            set(target.aliases.values_list("name", flat=True)), {"171194030183415819", "ZTF26acisktj"}
        )
        # only the forced photometry is stored, labelled as such; the alert point is skipped
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=target).count(), 4)
        phot = PhotometryReducedDatum.objects.filter(target=target, source_name="OrcusGate FP")
        self.assertEqual(phot.count(), 4)
        self.assertEqual(
            set(phot.filter(brightness__isnull=False).values_list("bandpass", "brightness", "brightness_error")),
            {("lsstu", 19.73, 0.05), ("lssti", 19.09, 0.01)},
        )
        # the negative-flux point and the low-S/N point that still had a mag are both limits
        self.assertEqual(
            set(phot.filter(brightness__isnull=True).values_list("bandpass", "limit", "brightness_error")),
            {("lsstg", 21.5, None), ("lsstr", 24.1, None)},
        )
        # photometry is requested for both of the target's Orcus Gate object IDs
        phot_urls = {c.args[0] for c in mock_get.call_args_list}
        self.assertIn("https://orcusgate.org/api/sources/ZTF26acisktj/photometry", phot_urls)
        # each new target was vetted once by the post-save hook
        self.assertEqual(mock_vet.call_count, len(CANDIDATES))
        self.assertTrue(all(c.kwargs["created"] for c in mock_vet.call_args_list))

    def test_rerunning_does_not_duplicate(self, mock_get, mock_vet):
        self.run_query()
        self.run_query()

        self.assertEqual(Target.objects.count(), len(CANDIDATES))
        self.assertEqual(TargetName.objects.filter(target__name="SN2026ajoi").count(), 2)
        self.assertEqual(PhotometryReducedDatum.objects.count(), 4)

    def test_matches_existing_target_by_position(self, mock_get, mock_vet):
        existing = Target.objects.create(
            name="AT2026xyz", type="SIDEREAL", ra=SN2026AJOI["ra"] + 1e-4, dec=SN2026AJOI["dec"]
        )
        mock_vet.reset_mock()  # forget the vetting when it was created
        self.run_query()

        self.assertFalse(Target.objects.filter(name="SN2026ajoi").exists())
        self.assertEqual(set(existing.aliases.values_list("name", flat=True)),
                         {"SN2026ajoi", "171194030183415819", "ZTF26acisktj"})
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=existing).count(), 4)
        # the existing target is vetted as if new, once its Orcus Gate photometry is in
        existing_vets = [c for c in mock_vet.call_args_list if c.kwargs["target"].pk == existing.pk and c.kwargs["created"]]
        self.assertEqual(len(existing_vets), 1)

    def test_matches_existing_target_without_tns_name(self, mock_get, mock_vet):
        # e.g. AT2026qrg, which Orcus Gate returned as 313708285401235521 because it has no TNS name there
        candidate = dict(SN2026AJOI, tns_name=None)
        response = dict(ORCUS_RESPONSE["data"], candidates=[candidate], totalMatches=1)

        def fake_api(url, params=None, **kwargs):
            if url.endswith("/api/candidates"):
                return mock_response(response)
            return fake_orcus_api(url, params, **kwargs)

        mock_get.side_effect = fake_api
        existing = Target.objects.create(name="AT2026qrg", type="SIDEREAL", ra=candidate["ra"], dec=candidate["dec"])
        mock_vet.reset_mock()
        self.run_query()

        self.assertEqual(Target.objects.count(), 1)
        self.assertEqual(set(existing.aliases.values_list("name", flat=True)), {"171194030183415819", "ZTF26acisktj"})
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=existing).count(), 4)
        self.assertEqual([c.kwargs["created"] for c in mock_vet.call_args_list].count(True), 1)

        # later queries that return it again don't vet it again or add anything
        mock_vet.reset_mock()
        self.run_query()
        self.assertFalse(any(c.kwargs["created"] for c in mock_vet.call_args_list))
        self.assertEqual(existing.aliases.count(), 2)
        self.assertEqual(PhotometryReducedDatum.objects.filter(target=existing).count(), 4)

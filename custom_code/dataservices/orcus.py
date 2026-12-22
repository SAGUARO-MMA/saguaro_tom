"""
DataService for Orcus Gate, the SkyPortal frontend/API for the Babamul (BOOM) broker.

Queries the candidates that passed one or more Orcus Gate filters since a start date, creates
(or matches) a Target for each, and ingests its Orcus Gate forced photometry (only the forced
photometry, because SAGUARO gets the alert photometry from ANTARES; see
OrcusDataService.create_reduced_datums_from_query). Save a query in the TOM
with "Days ago" set and run it from cron with `./manage.py rundataquery <query_id>` to ingest
new candidates on a schedule.

Requires the following configuration in settings.py:

    DATA_SERVICES = {
        'OrcusGate': {
            'api_key': 'your Orcus Gate API token',
            'base_url': 'https://orcusgate.org',  # optional
        },
    }
"""
import logging
import re

import requests
from astropy import units as u
from astropy.time import Time, TimezoneInfo
from django import forms
from tom_dataproducts.models import PhotometryReducedDatum
from tom_dataservices.dataservices import DataService, NotConfiguredError, QueryServiceError
from tom_dataservices.forms import BaseQueryForm
from tom_targets.models import Target

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60
CONE_SEARCH_RADIUS_ARCSEC = 2.0
NUM_PER_PAGE = 500
DETECTION_THRESHOLD_SNR = 5.0  # as for Rubin and ZTF alerts
# only forced photometry is ingested; see create_reduced_datums_from_query for why
FORCED_PHOTOMETRY_ORIGIN = "fp"
FORCED_PHOTOMETRY_SOURCE_NAME = "OrcusGate FP"  # shown as e.g. "OrcusGate FP lsstr" in the light curve
# Orcus Gate object IDs are survey IDs: LSST diaObjectIds (all digits) and ZTF object names
ORCUS_OBJ_ID_PATTERN = re.compile(r"^(\d{12,20}|ZTF\d{2}[a-z]{7})$")


class OrcusForm(BaseQueryForm):
    filter = forms.CharField(
        label="Filter(s)",
        help_text='Orcus Gate filter name or ID, e.g. "nearby_nuclear_transients" or 38. '
                  "Separate multiple filters with commas.",
    )
    days_ago = forms.FloatField(
        required=False,
        min_value=0.0,
        label="Days Ago",
        help_text="Candidates that passed the filter within this many days of when the query runs. "
                  "Use this for queries run on a schedule.",
    )
    start_date = forms.CharField(
        required=False,
        label="Start Date (UTC)",
        help_text="Candidates that passed the filter after this date, e.g. 2026-12-20 or "
                  "2026-12-20T06:00:00. Ignored if Days Ago is set.",
    )

    def clean_start_date(self):
        start_date = self.cleaned_data.get("start_date")
        if start_date:
            try:
                Time(start_date)
            except ValueError:
                raise forms.ValidationError(f"Could not parse the date {start_date}")
        return start_date

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("days_ago") is None and not cleaned_data.get("start_date"):
            raise forms.ValidationError("Please provide either Days Ago or a Start Date.")
        return cleaned_data


class OrcusDataService(DataService):
    name = "OrcusGate"
    verbose_name = "Orcus Gate"
    info_url = "https://orcusgate.org"
    service_notes = "Candidates that passed your Orcus Gate filters on the Babamul (BOOM) alert broker."

    @classmethod
    def urls(cls, **kwargs) -> dict:
        urls = super().urls()
        urls["base_url"] = cls.get_configuration("base_url", "https://orcusgate.org").rstrip("/")
        urls["api_url"] = f"{urls['base_url']}/api"
        return urls

    @classmethod
    def get_form_class(cls):
        return OrcusForm

    def build_headers(self, *args, **kwargs):
        api_key = self.get_credentials()
        if not api_key:
            raise NotConfiguredError(f"No api_key is configured for the {self.name} DataService.")
        return {"Authorization": f"token {api_key}"}

    def _get(self, path, params=None):
        """GET an Orcus Gate (SkyPortal) API endpoint and return the contents of its data key"""
        url = f"{self.get_urls('api_url')}/{path}"
        try:
            response = requests.get(
                url,
                params=params,
                headers=self.build_headers(),
                timeout=self.get_configuration("timeout", DEFAULT_TIMEOUT),
            )
            response.raise_for_status()
            payload = response.json()
        except requests.exceptions.RequestException as e:
            raise QueryServiceError(f"Error querying Orcus Gate: {e}")
        except ValueError:
            raise QueryServiceError(f"Orcus Gate returned a response that could not be parsed as JSON: {url}")
        if payload.get("status") != "success":
            raise QueryServiceError(f"Orcus Gate request to {url} failed: {payload.get('message')}")
        return payload["data"]

    def get_filter_ids(self, filters):
        """Convert a comma-separated string of Orcus Gate filter names and/or IDs to a list of IDs"""
        filter_ids = []
        all_filters = None
        for name in (f.strip() for f in str(filters).split(",")):
            if not name:
                continue
            if name.isdigit():
                filter_ids.append(name)
                continue
            if all_filters is None:
                all_filters = self._get("filters")
            matches = [str(f["id"]) for f in all_filters if f["name"] == name]
            if len(matches) != 1:
                problem = "No" if not matches else f"More than one ({', '.join(matches)})"
                raise QueryServiceError(
                    f"{problem} Orcus Gate filter named {name}. Please use the filter ID instead."
                )
            filter_ids += matches
        return filter_ids

    def build_query_parameters(self, parameters, **kwargs):
        if parameters.get("days_ago") is not None:
            start = Time.now() - parameters["days_ago"] * u.day
        else:
            start = Time(parameters["start_date"])
        self.query_parameters = {
            "filterIDs": ",".join(self.get_filter_ids(parameters["filter"])),
            "startDate": start.utc.isot,
        }
        return self.query_parameters

    def query_service(self, query_parameters, **kwargs):
        """All candidates matching the query, paging through the results"""
        params = dict(query_parameters, numPerPage=NUM_PER_PAGE, pageNumber=1)
        candidates = []
        while True:
            data = self._get("candidates", params)
            candidates += data["candidates"]
            if not data["candidates"] or len(candidates) >= data["totalMatches"]:
                break
            params["pageNumber"] += 1
            params["queryID"] = data["queryID"]  # page through the same cached query
        self.query_results = candidates
        return candidates

    def query_targets(self, query_parameters, **kwargs):
        self.target_results = []
        for candidate in self.query_service(query_parameters):
            orcus_id = str(candidate["id"])
            name = (candidate.get("tns_name") or "").replace(" ", "") or orcus_id  # "SN 2026ajoi" -> "SN2026ajoi"
            aliases = [orcus_id] + [obj["obj_id"] for obj in candidate.get("associated_objs") or []]
            self.target_results.append({
                "name": name,
                "ra": candidate["ra"],
                "dec": candidate["dec"],
                "orcus_id": orcus_id,  # not "id", which the TOM uses for the result index
                "filters": [f["filter"] for f in candidate.get("found_by") or []],
                "aliases": [a for a in dict.fromkeys(aliases) if a != name],
            })
        return self.target_results

    def create_target_from_query(self, target_result, **kwargs):
        """Return the existing Target at this position or with this name, otherwise a new (unsaved) Target"""
        existing = (
            Target.matches.match_cone_search(target_result["ra"], target_result["dec"], CONE_SEARCH_RADIUS_ARCSEC).first()
            or Target.matches.match_name(target_result["name"]).first()
        )
        if existing is not None:
            logger.info(f"Orcus Gate candidate {target_result['name']} matches existing target {existing.name}")
            names = {existing.name, *existing.aliases.values_list("name", flat=True)}
            # the candidate's own name (e.g., its LSST diaObjectId, if it has no TNS name) is not in its
            # aliases, so add it; otherwise we can't query the Orcus Gate photometry for the existing target
            if target_result["name"] not in names:
                target_result["aliases"] = [target_result["name"]] + target_result.get("aliases", [])
            # vet the existing target again once its Orcus Gate data are in (see to_reduced_datums),
            # but only the first time Orcus Gate finds it, not on every query that returns it
            existing._orcus_first_match = target_result["orcus_id"] not in names
            return existing
        return Target(
            name=target_result["name"],
            type="SIDEREAL",
            ra=target_result["ra"],
            dec=target_result["dec"],
        )

    def build_query_parameters_from_target(self, target, **kwargs):
        """The target's names that are Orcus Gate object IDs"""
        names = [target.name] + list(target.aliases.values_list("name", flat=True))
        return {"obj_ids": [n for n in names if ORCUS_OBJ_ID_PATTERN.match(n)]}

    def query_photometry(self, query_parameters, **kwargs):
        photometry = []
        for obj_id in query_parameters.get("obj_ids", []):
            try:
                photometry += self._get(f"sources/{obj_id}/photometry", {"format": "mag", "magsys": "ab"})
            except QueryServiceError as e:  # e.g., an alias that Orcus Gate doesn't know about
                logger.warning(f"Could not get Orcus Gate photometry for {obj_id}: {e}")
        self.photometry_results = photometry
        return photometry

    def to_reduced_datums(self, target, data_results=None, **kwargs):
        """Save the Orcus Gate data, then vet an existing target that Orcus Gate found for the first time"""
        reduced_datums = super().to_reduced_datums(target, data_results, **kwargs)
        # new targets are vetted by the target_post_save hook, but existing ones are not, so vet them here
        # (including the Slack alerts) as if they were new
        if getattr(target, "_orcus_first_match", False):
            target._orcus_first_match = False
            from custom_code.hooks import vet_or_post_error  # avoid a circular import
            try:
                vet_or_post_error(target=target, created=True)
            except Exception as e:  # don't stop ingesting the other candidates
                logger.error(f"Error vetting {target.name} after Orcus Gate matched it: {e}")
        return reduced_datums

    def create_reduced_datums_from_query(self, target, data=None, data_type="photometry", **kwargs):
        """Save the Orcus Gate forced photometry points that we don't already have"""
        # ONLY FORCED PHOTOMETRY IS INGESTED. THIS IS SPECIFIC TO SAGUARO.
        #
        # Orcus Gate serves two kinds of LSST/ZTF photometry for each object:
        #   - alert photometry (no origin): the difference-image detections from the survey alerts
        #   - forced photometry (origin "fp"): measured at the object's position in every visit,
        #     including the visits where it was not detected
        # SAGUARO already ingests the alert photometry from ANTARES, both from the ANTARES alert
        # stream (custom_code.alertstream_handlers.handle_antares_stream) and during vetting
        # (custom_code.hooks.vet_or_post_error), for every target. Storing the Orcus Gate copy too
        # duplicated each alert point. The copies cannot be matched up and removed reliably: the
        # two brokers' timestamps for the same exposure differ by up to ~40 s, which is comparable
        # to the gap between consecutive visits, and ANTARES re-inserts its points every time a
        # target is vetted. So we skip the alert photometry here and keep only the forced
        # photometry, which ANTARES does not provide. It is stored under its own source name
        # ("OrcusGate FP") so that it is labelled as forced photometry in the light curve.
        #
        # This is NOT appropriate for a TOM that does not also ingest ANTARES alert photometry:
        # there, objects would be missing their alert detections. To make this data service
        # reusable elsewhere, make ingesting the alert photometry a configuration option.
        if data_type != "photometry" or not data:
            return []
        existing = set(
            PhotometryReducedDatum.objects.filter(target=target, source_name=FORCED_PHOTOMETRY_SOURCE_NAME)
            .values_list("timestamp", "bandpass", "instrument", "brightness", "limit")
        )
        reduced_datums = []
        for point in data:
            if point.get("origin") != FORCED_PHOTOMETRY_ORIGIN:
                continue  # alert photometry, which we get from ANTARES (see above)
            # Orcus Gate returns a mag for any positive flux, however insignificant (e.g. forced
            # photometry), so only points above the detection threshold count as detections
            detected = point.get("snr") is not None and point["snr"] >= DETECTION_THRESHOLD_SNR
            mag = point.get("mag") if detected else None
            limit = None if mag is not None else point.get("limiting_mag")
            if mag is None and limit is None:
                continue
            timestamp = Time(point["mjd"], format="mjd", scale="utc").to_datetime(TimezoneInfo())
            instrument = point.get("instrument_name") or ""
            key = (timestamp, point["filter"], instrument, mag, limit)
            if key in existing:
                continue
            reduced_datums.append(PhotometryReducedDatum(
                target=target,
                timestamp=timestamp,
                bandpass=point["filter"],
                instrument=instrument,
                brightness=mag,
                brightness_error=point.get("magerr") if mag is not None else None,
                limit=limit,
                unit="mag",
                source_name=FORCED_PHOTOMETRY_SOURCE_NAME,
            ))
            existing.add(key)
        # one bulk insert instead of validating and saving each point (several queries per point);
        # ignore_conflicts skips points that are already stored from another source
        PhotometryReducedDatum.objects.bulk_create(reduced_datums, batch_size=1000, ignore_conflicts=True)
        logger.info(f"Added up to {len(reduced_datums)} new forced photometry points from Orcus Gate to {target.name}")
        return reduced_datums
